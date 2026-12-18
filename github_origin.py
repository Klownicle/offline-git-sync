"""Review and transactionally update the HTTPS origin of a managed checkout."""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import stat
import subprocess

from github_management import _no_links
from github_sources import parse_repository


_STALE = "The local Git checkout changed. Review this sync address again."
_ORIGIN = ("The checkout must have one local HTTPS origin matching its saved address, "
           "without a separate push URL or a Git URL rewrite.")


def _git(sync, source, *args):
    """Only local Git commands are used. Never surface stderr or raw config values."""
    executable = sync.git_executable()
    env = sync.git_environment(executable)
    if any(key in env for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE",
                                  "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                                  "GIT_CONFIG")):
        raise ValueError("A Git environment override prevents verifying this checkout.")
    try:
        result = subprocess.run(
            [str(executable), "-C", str(source), "-c", f"safe.directory={source}",
             "-c", f"core.hooksPath={os.devnull}", "-c", "protocol.allow=never", *args],
            env=env, capture_output=True, check=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return result.stdout.decode("utf-8")
    except (subprocess.SubprocessError, OSError, UnicodeError):
        raise ValueError("Git could not verify or update this checkout. Check its local origin and permissions.") from None


def _stamp(config):
    info = _no_links(config).lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4 * 1024 * 1024:
        raise ValueError("The checkout needs a regular, unshared Git configuration file.")
    return [info.st_dev, info.st_ino, info.st_mtime_ns, hashlib.sha256(config.read_bytes()).hexdigest()]


def inspect_origin(sync, local, current, target):
    """Return a private review record, without querying or changing any remote."""
    source = _no_links(local.source_path(sync.BASE))
    if not source.exists():
        return {"has_checkout": False}
    if not source.is_dir():
        raise ValueError("The source path is not a directory.")
    git_dir = _no_links(source / ".git")
    if not git_dir.is_dir():
        raise ValueError("The source folder is not a standalone Git checkout.")
    for name in ("commondir", "gitdir", "worktrees", "config.worktree",
                 "objects/info/alternates", "objects/info/http-alternates"):
        if _no_links(git_dir / name).exists():
            raise ValueError("Shared Git checkouts and linked worktrees cannot change address here.")
    config = _no_links(git_dir / "config")
    if not config.is_file():
        raise ValueError("The checkout has no regular Git configuration file.")
    stamp = _stamp(config)
    roots = _git(sync, source, "rev-parse", "--show-toplevel", "--absolute-git-dir").splitlines()
    if [Path(path) for path in roots] != [source, git_dir]:
        raise ValueError("The checkout points to a different working tree or Git directory.")

    # Compare the file itself, Git's merged configuration (including includes),
    # and the effective URL after any insteadOf rules. Reject ambiguity.
    raw = _git(sync, source, "config", "--file", str(config), "--no-includes", "--null",
               "--get-all", "remote.origin.url")
    url = raw.removesuffix("\0")
    try:
        matches = (url.startswith("https://") and url.strip() == url
                   and parse_repository(url).key.casefold() == current.key.casefold())
    except ValueError:
        matches = False
    if not matches:
        raise ValueError(_ORIGIN)
    merged = _git(sync, source, "config", "--null", "--get-regexp", r"^remote\.origin\.(url|pushurl|vcs)$")
    if (merged != f"remote.origin.url\n{url}\0"
            or _git(sync, source, "remote", "get-url", "--all", "origin").splitlines() != [url]
            # --get-url expands insteadOf locally and exits before transport.
            or _git(sync, source, "ls-remote", "--get-url", target.clone_url).splitlines() != [target.clone_url]):
        raise ValueError(_ORIGIN)
    branch = _git(sync, source, "branch", "--show-current").strip() or None
    if _stamp(config) != stamp:
        raise ValueError(_STALE)
    return {"has_checkout": True, "origin": url, "branch": branch, "config": stamp,
            "source_id": source.lstat().st_ino, "git_id": git_dir.lstat().st_ino}


def _replace(sync, source, expected, contents, *, change=None):
    """Use Git's exclusive config lock so other writers cannot race our comparison."""
    config = source / ".git" / "config"
    lock = _no_links(config.with_name("config.lock"))
    try:
        handle = lock.open("xb")
    except FileExistsError:
        raise ValueError("The Git configuration is locked. Wait for Git to finish and try again.") from None
    committed = False
    try:
        with handle:
            handle.write(contents)
        if change:
            old_url, new_url = change
            _git(sync, source, "config", "--file", str(lock), "--fixed-value", "--replace-all",
                 "remote.origin.url", new_url, old_url)
        if _stamp(config) != expected:
            raise ValueError(_STALE)
        lock.chmod(stat.S_IMODE(config.lstat().st_mode))
        written = _stamp(lock)
        os.replace(lock, config)
        committed = True
        return written
    finally:
        if not committed:
            lock.unlink(missing_ok=True)


@contextmanager
def change_origin(sync, local, current, target, expected):
    """Caller holds the sync and config locks and writes the job inside this block."""
    if inspect_origin(sync, local, current, target) != expected:
        raise ValueError(_STALE)
    if not expected["has_checkout"]:
        yield
        return
    source = _no_links(local.source_path(sync.BASE))
    original = _no_links(source / ".git" / "config").read_bytes()
    written = _replace(sync, source, expected["config"], original,
                       change=(expected["origin"], target.clone_url))
    try:
        # A changed URL can activate includeIf rules. Recheck the effective
        # origin and checkout before the caller commits its saved settings.
        updated = inspect_origin(sync, local, target, target)
        if (updated.get("origin") != target.clone_url or updated.get("config") != written
                or any(updated.get(key) != expected[key] for key in ("source_id", "git_id", "branch"))):
            raise ValueError(_STALE)
        yield
    except BaseException:
        try:
            _replace(sync, source, written, original)
        except Exception as error:
            raise RuntimeError("The sync address was not saved and the original Git origin could not be "
                               "restored. Check the checkout's Git configuration before syncing again.") from error
        raise
