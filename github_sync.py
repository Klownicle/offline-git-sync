"""Sync public GitHub and compatible Forgejo/Gitea repositories on Windows."""

import argparse
from datetime import datetime, timezone
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
import zipfile
import github_dashboard as dashboard
from github_progress import Tracker
from github_https import urlopen
from github_sources import parse_repository, is_repository_key, normalize_release, remote_for
from github_releases import (classify_releases, default_release_policy, normalize_release_policy, resolve_include_prereleases,
                             resolve_release_limits, resolve_release_policy, select_releases)
import github_forgejo as forgejo


# Keep the application, saved settings and downloaded data together. Scheduled
# tasks use this script's absolute path, so their working directory is irrelevant.
BASE = Path(__file__).resolve().parent
CONFIG = BASE / "sync-config.json"
HEADERS = {"User-Agent": "Windows-GitHub-Sync", "Accept": "application/vnd.github+json"}
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")


def emit(message, *, error=False):
    if not re.match(r"^\d{4}-\d{2}-\d{2}T", message):
        message = f"{datetime.now(timezone.utc).isoformat()} {message}"
    with (BASE / "sync.log").open("a", encoding="utf-8") as output:
        output.write(message + "\n")
    stream = sys.stderr if error else sys.stdout
    if stream is not None:
        print(message, file=stream, flush=True)


def git_executable():
    found = shutil.which("git")
    if found:
        return Path(found)
    # A task can inherit PATH from before Git was installed. Search the usual
    # system and per-user Git for Windows locations as well.
    candidates = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "cmd" / "git.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Git" / "cmd" / "git.exe",
        Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        / "Programs" / "Git" / "cmd" / "git.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("Git was not found. Install Git for Windows or add it to PATH.")


def git_environment(executable):
    environment = os.environ.copy()
    helper = executable.parent.parent / "mingw64" / "bin"
    if (helper / "git-remote-https.exe").exists():
        environment["GIT_EXEC_PATH"] = str(helper)
    # Scheduled jobs may inherit an older PATH than an interactive terminal.
    candidates = [executable.parent, helper, BASE / ".tools" / "git-lfs",
                  Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git LFS",
                  Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
                  / "Programs" / "Git LFS"]
    environment["PATH"] = os.pathsep.join(
        [str(path) for path in candidates if path.is_dir()] + [environment.get("PATH", "")])
    return environment


def sync_lfs(source, run_git, available):
    """LFS hydration must not block source/release downloads; report incompleteness."""
    pointers = run_git("-C", str(source), "grep", "--cached", "-l",
                       "^version https://git-lfs.github.com/spec/v1$", "--",
                       allow_no_matches=True)
    if not pointers:
        return "none"
    if not available:
        emit(f"WARNING: {source}: Git LFS is unavailable; LFS-managed files remain "
             "pointers unless already downloaded. Source and releases will still sync.")
        return "unavailable"
    try:
        run_git("-C", str(source), "lfs", "pull", "origin", lfs_filters=True)
    except RuntimeError as error:
        emit(f"WARNING: {source}: LFS download incomplete; keeping available files "
             f"and continuing release downloads. Will retry next sync. {error}")
        return "incomplete"
    return "ok"


def safe_name(value):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .")
    if not name or name in {".", ".."}:
        raise ValueError(f"Unsafe name: {value!r}")
    return name


def release_page(owner, repo, page):
    url = f"https://api.github.com/repos/{owner}/{repo}/releases?per_page=100&page={page}"
    request = urllib.request.Request(url, headers=HEADERS)
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def repository_release_page(repository, page):
    """Use a fixed provider API while preserving the GitHub paging helper."""
    reference = parse_repository(repository, allow_url=False)
    if reference.provider == "github":
        return release_page(reference.owner, reference.name, page)
    request = urllib.request.Request(reference.release_page_url(page), headers=reference.headers)
    request._forgejo_reference = reference
    try:
        with forgejo.urlopen(request, timeout=30) as response:
            raw = response.read(8 * 1024 * 1024 + 1)
    except urllib.error.HTTPError as error:
        error.close()
        # A disabled releases unit returns 404 on otherwise public Forgejo
        # repositories. Confirm the capability; never treat arbitrary 404s as
        # an empty release list (especially during a destructive refresh).
        if error.code == 404 and forgejo.detect_repository(reference).get("has_releases") is False:
            raise RuntimeError(f"Releases are disabled for {repository} on {reference.host}; "
                               "the source checkout can still sync, but releases cannot be refreshed.") from None
        raise
    if len(raw) > 8 * 1024 * 1024:
        raise RuntimeError(f"{reference.host} release metadata exceeds the supported size")
    releases = json.loads(raw)
    if not isinstance(releases, list) or len(releases) > 100:
        raise RuntimeError(f"{reference.host} returned invalid release metadata")
    return [normalize_release(reference, release) for release in releases]


def select_repository_releases(repository, last, include_prereleases=False, *,
                               separate_release_limits=False, stable_last=None, prerelease_last=None,
                               release_policy=None, on_discovery=None):
    """Read every release page, then apply the saved channel and count."""
    # Reject invalid options before contacting the remote service.
    options = {"separate_release_limits": separate_release_limits,
               "stable_last": stable_last, "prerelease_last": prerelease_last,
               "release_policy": release_policy}
    select_releases([], last, include_prereleases, **options)
    reference = parse_repository(repository, allow_url=False)
    published = []
    for page in range(1, 100):
        releases = repository_release_page(repository, page)
        if not isinstance(releases, list):
            raise RuntimeError("The repository host returned invalid release metadata")
        if not releases:
            break
        published.extend(releases)
        if reference.provider == "github" and len(releases) < 100:
            break
    else:
        raise RuntimeError("Release pagination limit reached")
    if on_discovery is not None:
        discovered = classify_releases(published, release_policy["type_rules"] if release_policy else None)
        on_discovery(discovered["release_types"])
    return select_releases(published, last, include_prereleases, **options)


def download_asset(asset, destination, previous_id, progress=None, *, headers=None, opener=None):
    if (destination.exists() and destination.stat().st_size == asset["size"]
            and previous_id == asset["id"]):
        return False
    temporary = destination.with_name(destination.name + ".part")
    digest = hashlib.sha256()
    request = urllib.request.Request(asset["browser_download_url"], headers=headers or HEADERS)
    try:
        with (opener or urlopen)(request, timeout=90) as source, temporary.open("wb") as target:
            received = 0
            while chunk := source.read(1024 * 1024):
                target.write(chunk)
                digest.update(chunk)
                received += len(chunk)
                if progress:
                    progress.transfer(received, asset["size"])
        if temporary.stat().st_size != asset["size"]:
            raise OSError(f"Incomplete download: {destination}")
        os.replace(temporary, destination)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    emit(f"Downloaded {destination}: SHA256 {digest.hexdigest()}")
    return True


def download_source_archive(url, destination, tag_oid, progress=None, *, headers=None, opener=None):
    tag_marker = destination.with_name(destination.name + ".tag")
    previous_oid = tag_marker.read_text(encoding="ascii").strip() if tag_marker.exists() else None
    if (destination.exists() and zipfile.is_zipfile(destination)
            and previous_oid == tag_oid):
        return False
    if previous_oid and previous_oid != tag_oid:
        emit(f"Tag changed for {destination.name}; refreshing source ZIP")
    temporary = destination.with_name(destination.name + ".part")
    request = urllib.request.Request(url, headers=headers or HEADERS)
    try:
        with (opener or urlopen)(request, timeout=90) as source, temporary.open("wb") as target:
            length = source.headers.get("Content-Length", "")
            total = int(length) if length.isdigit() else None
            received = 0
            while chunk := source.read(1024 * 1024):
                target.write(chunk)
                received += len(chunk)
                if progress:
                    progress.transfer(received, total)
        if not zipfile.is_zipfile(temporary):
            raise OSError(f"Invalid source ZIP: {destination}")
        os.replace(temporary, destination)
        tag_marker.write_text(tag_oid + "\n", encoding="ascii")
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    emit(f"Downloaded {destination}")
    return True


def prune_old_releases(releases_root, keep_tags):
    from github_management import prune_releases
    return prune_releases(releases_root, keep_tags)


def advance_source(source, branch, run_git):
    """Follow remote rewrites only when the old tip is known downloaded history."""
    target = f"refs/remotes/origin/{branch}"
    baseline = f"refs/github-sync/last/{branch}"
    before = run_git("-C", str(source), "rev-parse", "HEAD")
    after = run_git("-C", str(source), "rev-parse", target)
    if before != after:
        ahead = int(run_git("-C", str(source), "rev-list", "--count", f"{target}..HEAD"))
        if not ahead:
            run_git("-C", str(source), "merge", "--ff-only", target)
        else:
            saved = run_git("-C", str(source), "rev-parse", "--verify", "--quiet",
                            baseline, allow_no_matches=True)
            history = run_git("-C", str(source), "reflog", "show", "--format=%H", target)
            if before != saved and before not in history.splitlines():
                raise RuntimeError("Local branch has commits not identified as previously "
                                   "downloaded upstream history; refusing to replace them")
            if run_git("-C", str(source), "status", "--porcelain", "--untracked-files=normal"):
                raise RuntimeError("Upstream history changed, but this checkout has local "
                                   "changes; preserving them and stopping source update")
            recovery = f"refs/github-sync/backups/{branch}/{before}"
            run_git("-C", str(source), "update-ref", recovery, before)
            # --keep also refuses file conflicts if an edit appears after the check.
            run_git("-C", str(source), "reset", "--keep", after)
            emit(f"{source}: followed rewritten upstream history {before[:12]} -> "
                 f"{after[:12]}; previous revision retained at {recovery}")
    run_git("-C", str(source), "update-ref", baseline, after)
    return before, after


def _deleted_path(repository):
    identity = parse_repository(repository, allow_url=False).key.casefold()
    path = BASE.absolute() / ".sync-state" / (dashboard.key(identity) + ".deleted-sync.json")
    for entry in [*reversed(path.parents), path]:
        try:
            info = entry.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("Deleted sync records cannot use linked or redirected paths")
        if entry != path and not stat.S_ISDIR(info.st_mode):
            raise ValueError("Deleted sync record has an invalid parent directory")
        if entry == path and not stat.S_ISREG(info.st_mode):
            raise ValueError("Deleted sync record is not a regular file")
    return path


def mark_deleted(repository):
    """Prevent a queued legacy task from recreating data after config removal.

    The caller holds this repository's run lock through marker/config changes.
    Case-insensitive identity matches the Windows paths used by the checkout.
    """
    path = _deleted_path(repository)
    dashboard.atomic_write(path, json.dumps({"version": 1,
        "repository": parse_repository(repository, allow_url=False).key.casefold(),
        "deleted_at": dashboard.now()}) + "\n")


def is_deleted(repository):
    path = _deleted_path(repository)
    try:
        if path.stat().st_size > 4096:
            raise ValueError("record exceeds the supported size")
        data = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or type(data.get("version")) is not int
                or data["version"] != 1
                or data.get("repository") != parse_repository(repository, allow_url=False).key.casefold()
                or not isinstance(data.get("deleted_at"), str)
                or datetime.fromisoformat(data["deleted_at"]).tzinfo is None):
            raise ValueError("record does not match this sync")
    except FileNotFoundError:
        return False
    except (ValueError, TypeError) as error:
        raise ValueError(f"Invalid deleted sync record; add this sync again to reset it: {error}") from error
    return True


def clear_deleted(repository):
    """Clear the marker after an explicit add/configure commits successfully."""
    _deleted_path(repository).unlink(missing_ok=True)


def _configured_repository(repository, jobs=None):
    if jobs is None:
        jobs = load_config() if CONFIG.exists() else {}
    matches = [key for key, job in jobs.items()
               if repository.casefold() in {key.casefold(), remote_for(key, job).key.casefold()}]
    if len(matches) > 1:
        raise ValueError("Multiple configured syncs use the same Windows folder identity")
    return matches[0] if matches else repository


def sync(repository, asset_patterns, last, branch=None, source_only=False, *, saved=False,
         include_prereleases=None, separate_release_limits=None, stable_last=None,
         prerelease_last=None, release_policy=None, before_releases=None, recreate=False):
    requested = parse_repository(repository).key
    repository = _configured_repository(requested)
    # Also prevents manual run-all from overlapping the same scheduled job.
    job_lock = BASE / ".sync-state" / (dashboard.key(repository) + ".run.lock")
    try:
        with dashboard.lock(job_lock, timeout=0):
            jobs = load_config() if CONFIG.exists() else {}
            if _configured_repository(requested, jobs) != repository:
                raise RuntimeError("Saved sync identity changed while starting; retry this sync")
            configured = jobs.get(repository)
            if configured is None and not recreate and is_deleted(repository):
                if before_releases is not None:
                    raise RuntimeError("This sync was deleted; refresh cancelled")
                emit(f"{repository}: sync was deleted; invocation skipped. Add it again to resume syncing.")
                return
            if configured and configured.get("archived", False):
                if before_releases is not None:
                    raise RuntimeError("This sync is archived; resume it before refreshing releases")
                emit(f"{repository}: sync is archived; invocation skipped")
                return
            if saved:
                if configured is None:
                    if before_releases is not None:
                        raise RuntimeError("This sync is no longer configured; refresh cancelled")
                    emit(f"{repository}: sync is no longer configured; invocation skipped")
                    return
                asset_patterns, last = configured["asset_patterns"], configured["last"]
                branch, source_only = configured.get("branch"), configured.get("source_only", False)
            policy = resolve_release_policy(configured, None if saved else release_policy,
                legacy=not saved and any(value is not None for value in (
                    include_prereleases, separate_release_limits, stable_last, prerelease_last)))
            include_prereleases = resolve_include_prereleases(
                configured, None if saved else include_prereleases)
            limits = resolve_release_limits(configured, last=last,
                separate_release_limits=None if saved else separate_release_limits,
                stable_last=None if saved else stable_last,
                prerelease_last=None if saved else prerelease_last)
            if before_releases is not None and source_only:
                raise RuntimeError("Source-only syncs cannot refresh release downloads")
            report = dashboard.Report(BASE, repository, {
                "asset_patterns": asset_patterns, "last": last,
                "address_changed_at": (configured or {}).get("address_changed_at"),
                "branch": branch, "source_only": source_only,
                "include_prereleases": include_prereleases, **limits,
                **({"release_policy": policy} if policy is not None else {})}, emit)
            progress = Tracker(BASE, repository, emit)
            try:
                report.start()
                if not (configured or {}).get("remote_repository"):
                    report.safe(lambda: dashboard.refresh_metadata(BASE, repository))
                result = _sync(repository, asset_patterns, last, branch, source_only, report, progress,
                               include_prereleases=include_prereleases, before_releases=before_releases,
                               release_policy=policy, address_job=configured, **limits)
            except Exception as error:
                progress.finish(error)
                report.finish(error)
                raise
            progress.finish(warnings=bool(report.state.get("warnings")))
            try:
                report.finish()
            except Exception as error:
                progress.finish(error)
                raise
            return result
    except dashboard.LockBusy:
        if before_releases is not None:
            raise RuntimeError(f"{repository}: sync already running; refresh cancelled") from None
        emit(f"{repository}: sync already running; skipped duplicate invocation")
    except Exception as error:
        raise RuntimeError(f"{repository}: {error}") from error


def _is_transient_fetch_error(message):
    """Retry known transport failures, never an accompanying permanent error."""
    text = message.lower()
    permanent = (
        r"authentication failed|authorization failed|could not read (?:username|password)|terminal prompts disabled",
        r"certificate|permission denied|insufficient permission|access denied|repository not found|not a git repository",
        r"cannot lock|could not lock|unable to (?:create|acquire)|unable to update local ref",
        r"cannot update (?:the )?ref|(?:unable|failed|cannot|could not) (?:to )?(?:write|open)|write error",
        r"no space left on device|disk quota exceeded|input/output error|read-only file system",
        r"invalid refspec|could(?: not|n't) find remote ref|bad object|would be overwritten",
        r"(?:http(?:/[0-9.]+)?\s+|returned error:\s*|response(?: code)?\s+)(?:401|403|404)\b",
    )
    if any(re.search(pattern, text) for pattern in permanent):
        return False
    transient = (
        r"connection (?:was )?(?:aborted|reset|timed out)\b",
        r"operation timed out\b|could not resolve host\b",
        r"unexpected disconnect while reading sideband packet",
        r"http/?2 stream \d+ (?:was not closed cleanly|was reset)",
        r"error in the http/?2 framing layer",
        r"(?:http(?:/[0-9.]+)?\s+|returned error:\s*)(?:500|502|503|504)\b",
    )
    return any(re.search(pattern, text) for pattern in transient)


def _sync(repository, asset_patterns, last, branch=None, source_only=False, report=None, progress=None,
          *, include_prereleases=True, separate_release_limits=False, stable_last=None,
          prerelease_last=None, release_policy=None, before_releases=None, address_job=None):
    local = parse_repository(repository)
    repository = local.key
    reference = remote_for(repository, address_job)
    migrated = bool(address_job and address_job.get("remote_repository"))
    releases_disabled = False
    if migrated:
        # Do not silently adopt a new project if an approved address is reused.
        metadata = forgejo.verify_destination(reference)
        if metadata["id"] != address_job["remote_id"]:
            raise ValueError("The approved address now identifies a different repository. "
                             "Check its new address in Manage sync.")
        if report:
            report.safe(lambda: dashboard.cache_remote_description(BASE, repository, reference, metadata))
    elif reference.provider != "github":
        metadata = forgejo.detect_repository(reference)
    if reference.provider != "github":
        releases_disabled = metadata.get("has_releases") is False
        if releases_disabled and before_releases is not None:
            raise RuntimeError(f"Releases are disabled for {repository} on {reference.host}; "
                               "existing release downloads were not changed.")
    source = local.source_path(BASE)
    releases_root = local.releases_path(BASE)
    download_options = ({"headers": reference.headers,
                         "opener": lambda request, *, timeout: forgejo.urlopen(
                             request, timeout=timeout, allow_cross_host_redirects=True)}
                        if reference.provider != "github" else {})
    source.parent.mkdir(parents=True, exist_ok=True)
    git = git_executable()
    environment = git_environment(git)
    lfs_available = shutil.which("git-lfs", path=environment["PATH"]) is not None

    def run_git(*arguments, lfs_filters=False, allow_no_matches=False, retry_fetch=False):
        command = [str(git), "-c", "http.sslBackend=openssl",
                   "-c", f"safe.directory={source}",
                   "-c", f"core.hooksPath={os.devnull}"]
        if migrated or reference.provider != "github":
            command += ["-c", "http.followRedirects=false", "-c", "protocol.allow=never",
                        "-c", "protocol.https.allow=always"]
        if not lfs_filters:
            # Check out LFS pointers first. Hydrate separately, so a missing server
            # object cannot leave clone/merge half-finished or block release sync.
            command += ["-c", "filter.lfs.process=", "-c", "filter.lfs.smudge=",
                        "-c", "filter.lfs.required=false"]
            if not lfs_available:
                command += ["-c", "filter.lfs.clean="]
        command += list(arguments)
        for attempt in range(3 if retry_fetch else 1):
            result = subprocess.run(command, env=environment, text=True, capture_output=True,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if allow_no_matches and result.returncode == 1:
                return ""
            if not result.returncode:
                return result.stdout.strip()
            message = result.stderr.strip() or f"Git failed: {result.returncode}"
            if not retry_fetch or attempt == 2 or not _is_transient_fetch_error(message):
                raise RuntimeError(message)
            delay = (2, 5)[attempt]
            detail = " ".join(message.split())[:240]
            emit(f"{repository}: temporary Git fetch failure; retry {attempt + 2}/3 "
                 f"in {delay}s: {detail}")
            time.sleep(delay)

    initial = not source.exists()
    if initial:
        clone_options = ["--branch", branch, "--single-branch"] if branch else []
        run_git("clone", *clone_options, reference.clone_url, str(source))
    elif not (source / ".git").is_dir():
        raise RuntimeError(f"{source} exists but is not a Git checkout")
    elif migrated or reference.provider != "github":
        origin = run_git("-C", str(source), "remote", "get-url", "origin")
        try:
            matches = origin.startswith("https://") and parse_repository(origin).key.casefold() == reference.key.casefold()
        except ValueError:
            matches = False
        if not matches:
            raise RuntimeError(f"{source} has a different origin URL; check its Git remote before syncing")
    before = run_git("-C", str(source), "rev-parse", "HEAD")
    current_branch = run_git("-C", str(source), "branch", "--show-current")
    if not current_branch:
        raise RuntimeError("Checkout is detached; cannot update source files")
    if branch and current_branch != branch:
        raise RuntimeError(f"{source} is on {current_branch}, expected {branch}; refusing to switch it")
    selected_branch = branch or current_branch
    if branch or migrated:
        fetch_args = ["-C", str(source), "fetch", "--force", "origin",
                      f"refs/heads/{selected_branch}:refs/remotes/origin/{selected_branch}"]
        if not source_only:
            fetch_args.append("--tags")
        run_git(*fetch_args, retry_fetch=True)
    else:
        # Release sync tracks tags, including tags that maintainers move.
        run_git("-C", str(source), "fetch", "--force", "origin", "--tags", retry_fetch=True)
    before, after = advance_source(source, selected_branch, run_git)
    if report:
        report.source(before, after, selected_branch, initial, run_git, source)
    if progress:
        progress.stage("lfs", "Downloading Git LFS files")
    lfs_status = sync_lfs(source, run_git, lfs_available)
    if report:
        report.lfs(lfs_status)

    if source_only:
        emit(f"{datetime.now(timezone.utc).isoformat()} {repository} "
             f"branch={selected_branch} source={'updated' if initial or before != after else 'unchanged'} "
             f"{after} lfs={lfs_status} releases=skipped")
        return

    if releases_disabled:
        if progress:
            progress.plan(0)
        emit(f"{repository} source={'updated' if initial or before != after else 'unchanged'} {after} "
             f"lfs={lfs_status}; releases are disabled on {reference.host}, retaining existing downloads")
        return

    releases_root.mkdir(exist_ok=True)
    if progress:
        progress.stage("releases", "Finding releases and matching assets")
    def remember_types(descriptions):
        try:
            from github_release_catalog import update
            update(BASE, repository, descriptions)
        except Exception as error:
            message = f"Release type catalog could not update: {error}"
            emit(f"WARNING: {repository}: {message}")
            if report and isinstance(report.state, dict):
                report.state.setdefault("warnings", []).append(message)

    selected = select_repository_releases(reference.key, last, include_prereleases,
        separate_release_limits=separate_release_limits, stable_last=stable_last,
        prerelease_last=prerelease_last, release_policy=release_policy, on_discovery=remember_types)
    if before_releases is not None:
        # The caller's reviewed refresh executes under the repository lock.
        # Source/network preflight has succeeded, but no release files have
        # been replaced yet. Empty selections must be handled by that caller.
        before_releases(selected)
    if not selected:
        if progress:
            progress.plan(0)
        emit(f"{datetime.now(timezone.utc).isoformat()} {repository} "
             f"source={'updated' if initial or before != after else 'unchanged'} {after} "
             f"releases=0 lfs={lfs_status}; no matching published releases, retaining existing downloads")
        return
    if progress:
        progress.plan(sum(1 + sum(any(fnmatch.fnmatch(asset["name"].lower(), pattern.lower())
                                     for pattern in asset_patterns) for asset in release["assets"])
                          for release in selected))
    downloaded = 0
    for release in selected:
        folder = releases_root / safe_name(release["tag_name"])
        folder.mkdir(exist_ok=True)
        metadata = folder / "release.json"
        previous_assets = {}
        if metadata.exists():
            old = json.loads(metadata.read_text(encoding="utf-8"))
            # Numeric asset IDs are local to each provider. A pre-move record
            # must never cause a different host's same-size asset to be skipped.
            if migrated and (old.get("_sync_repository"), old.get("_sync_remote_id")) == (
                    reference.key, address_job["remote_id"]):
                previous_assets = old.get("_sync_downloaded_assets", {})
            elif not migrated and old.get("_sync_repository", repository) == reference.key:
                previous_assets = {asset["name"]: asset["id"] for asset in old.get("assets", [])}
        downloaded_assets = {}
        for asset in release["assets"]:
            if any(fnmatch.fnmatch(asset["name"].lower(), pattern.lower())
                   for pattern in asset_patterns):
                destination = folder / safe_name(asset["name"])
                if progress:
                    progress.file(release["tag_name"], destination.name, asset["size"])
                changed = download_asset(asset, destination, previous_assets.get(asset["name"]), progress,
                                         **download_options)
                downloaded_assets[asset["name"]] = asset["id"]
                if progress:
                    progress.completed(changed)
                if changed:
                    downloaded += 1
                    if report:
                        report.downloaded(release["tag_name"], destination.name)
        source_zip = folder / f"Source-code-{safe_name(release['tag_name'])}.zip"
        tag_oid = run_git("-C", str(source), "rev-parse",
                          f"refs/tags/{release['tag_name']}^{{commit}}")
        if progress:
            progress.file(release["tag_name"], source_zip.name)
        changed = download_source_archive(release["zipball_url"], source_zip, tag_oid, progress,
                                          **download_options)
        if progress:
            progress.completed(changed)
        if changed:
            downloaded += 1
            if report:
                report.downloaded(release["tag_name"], source_zip.name)
        record = dict(release)
        for key in ("_sync_repository", "_sync_remote_id", "_sync_downloaded_assets"):
            record.pop(key, None)
        if migrated:
            record["_sync_repository"] = reference.key
            record["_sync_remote_id"] = address_job["remote_id"]
            record["_sync_downloaded_assets"] = downloaded_assets
        metadata.write_text(json.dumps(record, indent=2), encoding="utf-8")
    if progress:
        progress.stage("cleanup", "Finishing release retention")
    # Refresh already removed exactly the folders its confirmed preview covered.
    # Do not expand that deletion to folders created externally during downloads.
    removed = (prune_old_releases(releases_root, {safe_name(item["tag_name"]) for item in selected})
               if before_releases is None else 0)
    if report:
        report.removed(removed)
    summary = (f"{datetime.now(timezone.utc).isoformat()} {repository} "
               f"source={'updated' if initial or before != after else 'unchanged'} {after} "
               f"releases={len(selected)} new_files={downloaded} old_releases_removed={removed} "
               f"lfs={lfs_status}")
    emit(summary)


def install_task(repository, asset_patterns, minutes, last, branch=None, source_only=False,
                 start_time=None):
    reference = parse_repository(repository)
    repository = reference.key
    task_name = reference.task_name
    windowless_python = Path(sys.executable).with_name("pythonw.exe")
    if not windowless_python.is_file():
        raise FileNotFoundError(f"Windowless Python is missing: {windowless_python}")
    action = (f'"{windowless_python}" "{Path(__file__).resolve()}" '
              f'run-saved "{repository}"')
    # Task Scheduler rejects 1440 with /SC MINUTE; use a daily trigger.
    schedule = ["/SC", "DAILY", "/MO", "1"] if minutes == 1440 else [
        "/SC", "MINUTE", "/MO", str(minutes)]
    command = ["schtasks.exe", "/Create", "/F", *schedule,
               "/TN", task_name, "/TR", action]
    if start_time is not None:
        command += ["/ST", start_time]
    result = subprocess.run(command, capture_output=True, text=True,
                            timeout=15,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "Task creation failed")
    emit(f"Installed or updated Windows task: {task_name} (every {minutes} minutes; hidden window)")


def load_config():
    if not CONFIG.is_file():
        raise FileNotFoundError(f"No sync configuration found: {CONFIG}")
    jobs = json.loads(CONFIG.read_text(encoding="utf-8"))
    validate_jobs(jobs)
    return jobs


def validate_jobs(jobs):
    if not isinstance(jobs, dict):
        raise ValueError(f"Invalid sync configuration: {CONFIG}")
    addresses = {}
    for repository, job in jobs.items():
        patterns = job.get("asset_patterns") if isinstance(job, dict) else None
        last = job.get("last") if isinstance(job, dict) else None
        branch = job.get("branch") if isinstance(job, dict) else None
        source_only = job.get("source_only", False) if isinstance(job, dict) else None
        archived = job.get("archived", False) if isinstance(job, dict) else None
        include_prereleases = job.get("include_prereleases", True) if isinstance(job, dict) else None
        minutes = job.get("every_minutes") if isinstance(job, dict) else None
        start_time = job.get("start_time") if isinstance(job, dict) else None
        generation = job.get("sync_generation") if isinstance(job, dict) else None
        if (not is_repository_key(repository) or not isinstance(patterns, list)
                or not patterns or any(not isinstance(p, str) or not re.fullmatch(
                    r"[A-Za-z0-9.*?_-]+", p) for p in patterns)
                or type(last) is not int or not 1 <= last <= 100
                or (branch is not None and (not isinstance(branch, str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", branch)
                    or ".." in branch or "//" in branch or branch.endswith(("/", ".lock"))))
                or type(source_only) is not bool or type(archived) is not bool
                or type(include_prereleases) is not bool
                or ("sync_generation" in job and (not isinstance(generation, str)
                    or not re.fullmatch(r"[0-9a-f]{32}", generation)))
                or (minutes is not None and (type(minutes) is not int or not 5 <= minutes <= 1440))
                or (start_time is not None and (not isinstance(start_time, str)
                    or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", start_time)))):
            raise ValueError(f"Invalid sync configuration for {repository!r}")
        try:
            resolve_release_limits(job, last=last)
            resolve_release_policy(job)
            if {"remote_repository", "address_changed_at", "remote_id"} & job.keys():
                if ("remote_repository" not in job or type(job.get("remote_id")) is not int
                        or job["remote_id"] <= 0 or not isinstance(job.get("address_changed_at"), str)
                        or datetime.fromisoformat(job["address_changed_at"]).tzinfo is None):
                    raise ValueError("Invalid approved sync address")
            remote = remote_for(repository, job)
        except ValueError:
            raise ValueError(f"Invalid sync configuration for {repository!r}") from None
        for key in {repository.casefold(), remote.key.casefold()}:
            if key in addresses:
                raise ValueError("Multiple configured syncs use the same local or remote repository address")
            addresses[key] = repository
    return jobs


def resolve_run_branch(repository, branch):
    # Explicit, user-approved migrations let existing Windows task commands
    # keep working even when Task Scheduler cannot be edited in this session.
    if branch is None or not CONFIG.exists():
        return branch
    job = load_config().get(repository, {})
    redirects = job.get("branch_redirects", {})
    if not isinstance(redirects, dict):
        raise ValueError(f"Invalid branch redirects for {repository}")
    target = redirects.get(branch)
    if target is None:
        return branch
    if not isinstance(target, str) or not target or target != job.get("branch"):
        raise ValueError(f"Branch redirect for {repository} must match its configured branch")
    emit(f"{repository}: using approved branch migration {branch} -> {target}")
    return target


def save_config(repository, asset_patterns, last, branch=None, source_only=False,
                every_minutes=None, start_time=None, include_prereleases=None, *,
                separate_release_limits=None, stable_last=None, prerelease_last=None, release_policy=None):
    with dashboard.lock(BASE / ".sync-state" / (dashboard.key(repository) + ".run.lock"), timeout=0):
        with dashboard.lock(BASE / ".sync-state" / "config.lock", timeout=0):
            jobs = load_config() if CONFIG.exists() else {}
            job = dict(jobs.get(repository, {}))
            if repository not in jobs:
                job["sync_generation"] = uuid.uuid4().hex
            policy = resolve_release_policy(jobs.get(repository), release_policy,
                legacy=any(value is not None for value in (
                    include_prereleases, separate_release_limits, stable_last, prerelease_last)))
            channel = resolve_include_prereleases(jobs.get(repository), include_prereleases)
            limits = resolve_release_limits(jobs.get(repository), last=last,
                separate_release_limits=separate_release_limits, stable_last=stable_last,
                prerelease_last=prerelease_last)
            job.update(asset_patterns=asset_patterns, last=last, branch=branch,
                       source_only=source_only, archived=False, include_prereleases=channel, **limits)
            if policy is None:
                job.pop("release_policy", None)
            else:
                job["release_policy"] = policy
            if every_minutes is not None:
                job.update(every_minutes=every_minutes, start_time=start_time)
            redirects = job.get("branch_redirects", {})
            if isinstance(redirects, dict):
                job["branch_redirects"] = {old: new for old, new in redirects.items() if new == branch}
            jobs[repository] = job
            validate_jobs(jobs)
            dashboard.atomic_write(CONFIG, json.dumps(jobs, indent=2) + "\n")
    try:
        dashboard.render(BASE)
    except Exception as error:
        emit(f"WARNING: dashboard could not update: {error}")


def run_all():
    jobs = load_config()
    if not jobs:
        raise RuntimeError(f"No repositories configured in {CONFIG}")
    failures = []
    for repository, job in jobs.items():
        if job.get("archived", False):
            continue
        try:
            sync(repository, job["asset_patterns"], job["last"],
                 job.get("branch"), job.get("source_only", False), saved=True)
        except Exception as error:
            emit(f"{repository} failed: {error}", error=True)
            failures.append(repository)
    if failures:
        raise RuntimeError("Sync failed for: " + ", ".join(failures))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("run-all", help="Sync every repository in sync-config.json now")
    page = subparsers.add_parser("dashboard", help="Rebuild the local dashboard without syncing")
    page.add_argument("--open", action="store_true", help="Open the page in your default browser")
    page.add_argument("--serve", action="store_true", help="Run the local dashboard management server")
    saved = subparsers.add_parser("run-saved", help="Sync one repository using its saved settings")
    saved.add_argument("repository", help="GitHub owner/repository or a supported repository URL")
    for name in ("run", "setup", "schedule"):
        sub = subparsers.add_parser(name)
        sub.add_argument("repository", help="GitHub owner/repository or a supported repository URL")
        sub.add_argument("--asset-pattern", action="append", dest="asset_patterns",
                         help="Release filename or wildcard; repeat for multiple files")
        sub.add_argument("--last", type=int, default=5,
                         help="Keep the latest N releases matching the channel (default: 5)")
        channel = sub.add_mutually_exclusive_group()
        channel.add_argument("--include-prereleases", dest="include_prereleases", action="store_true",
                             help="Include prereleases alongside stable releases")
        channel.add_argument("--stable-only", dest="include_prereleases", action="store_false",
                             help="Download stable releases only")
        sub.set_defaults(include_prereleases=None)
        limit_mode = sub.add_mutually_exclusive_group()
        limit_mode.add_argument("--separate-release-limits", dest="separate_release_limits", action="store_true",
                                help="Use independent stable and prerelease counts")
        limit_mode.add_argument("--joint-release-limit", dest="separate_release_limits", action="store_false",
                                help="Use --last as the combined release count")
        sub.set_defaults(separate_release_limits=None)
        sub.add_argument("--stable-last", type=int, help="Stable release count in separate mode (1–100)")
        sub.add_argument("--prerelease-last", type=int, help="Prerelease count in separate mode (1–100)")
        types = sub.add_mutually_exclusive_group()
        types.add_argument("--release-type", dest="release_types", action="append",
                           help="Select only this discovered type ID; repeat to select multiple types")
        types.add_argument("--all-release-types", action="store_true",
                           help="Include every discovered release type, including future types")
        sub.add_argument("--type-limit", action="append", dest="type_limits", metavar="TYPE=COUNT",
                         help="Set a per-type release count (1–100); repeat for multiple types")
        policy_limits = sub.add_mutually_exclusive_group()
        policy_limits.add_argument("--per-type-release-limits", dest="policy_limit_mode", action="store_const",
                                   const="per_type", help="Apply independent counts to each discovered type")
        policy_limits.add_argument("--joint-release-limits", dest="policy_limit_mode", action="store_const",
                                   const="joint", help="Apply --last across the selected release types together")
        sub.add_argument("--branch", help="Track this branch instead of the default branch")
        sub.add_argument("--source-only", action="store_true",
                         help="Sync the branch without requiring published releases")
        if name in ("setup", "schedule"):
            sub.add_argument("--every-minutes", type=int, default=240,
                             help="Sync interval in minutes (default: 240)")
            sub.add_argument("--start-time", help="Local Windows start time, HH:MM")
    args = parser.parse_args()
    if args.command == "dashboard":
        if args.serve or args.open:
            import github_dashboard_server
            if args.serve:
                github_dashboard_server.serve(BASE)
            else:
                github_dashboard_server.open_dashboard(BASE)
            return
        destination = dashboard.render(BASE)
        emit(f"Dashboard updated: {destination}")
        return
    if args.command == "run-all":
        run_all()
        return
    try:
        args.repository = parse_repository(args.repository).key
        if args.command in ("setup", "schedule", "run"):
            args.repository = _configured_repository(args.repository)
    except ValueError as error:
        parser.error(str(error))
    if args.command == "run-saved":
        sync(args.repository, [], 1, saved=True)
        return
    if args.command == "run":
        args.branch = resolve_run_branch(args.repository, args.branch)
    if args.branch:
        git = git_executable()
        valid_branch = subprocess.run([str(git), "check-ref-format", "--branch", args.branch],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if valid_branch.returncode:
            parser.error("invalid git branch name")
    asset_patterns = args.asset_patterns or ["*windows*x64*.zip"]
    if args.source_only and args.asset_patterns:
        emit("Note: --source-only skips releases; --asset-pattern is ignored.")
    if any(not re.fullmatch(r"[A-Za-z0-9.*?_-]+", pattern) for pattern in asset_patterns):
        parser.error("asset patterns may contain letters, numbers, dots, dashes, underscores, * and ?")
    if args.command in ("setup", "schedule") and not 5 <= args.every_minutes <= 1440:
        parser.error("every-minutes must be between 5 and 1440")
    if not 1 <= args.last <= 100:
        parser.error("last must be between 1 and 100")
    for label, value in (("stable-last", args.stable_last), ("prerelease-last", args.prerelease_last)):
        if value is not None and not 1 <= value <= 100:
            parser.error(f"{label} must be between 1 and 100")
    policy = None
    if args.release_types is not None or args.all_release_types or args.type_limits or args.policy_limit_mode:
        if any(value is not None for value in (args.include_prereleases, args.separate_release_limits,
                                               args.stable_last, args.prerelease_last)):
            parser.error("Release-type options cannot be combined with legacy stable/prerelease options")
        configured = load_config().get(args.repository) if CONFIG.exists() else None
        policy = resolve_release_policy(configured) or default_release_policy()
        if args.release_types is not None:
            policy.update(mode="selected", selected_types=list(dict.fromkeys(args.release_types)))
        elif args.all_release_types:
            policy.update(mode="all", selected_types=[])
        if args.type_limits:
            policy["limit_mode"] = "per_type"
            for value in args.type_limits:
                identifier, separator, count = value.rpartition("=")
                if not separator or not count.isascii() or not count.isdecimal():
                    parser.error("type-limit must be TYPE=COUNT with a count of 1–100")
                policy["limits"][identifier] = int(count)
        if args.policy_limit_mode:
            policy["limit_mode"] = args.policy_limit_mode
        try:
            policy = normalize_release_policy(policy)
        except ValueError as error:
            parser.error(str(error))
    if args.command == "setup" and CONFIG.exists() and load_config().get(args.repository, {}).get("archived", False):
        parser.error("This sync is archived. Resume it on the dashboard, or use schedule before running it.")
    if args.command != "schedule":
        sync(args.repository, asset_patterns, args.last, args.branch, args.source_only,
             include_prereleases=args.include_prereleases, separate_release_limits=args.separate_release_limits,
             stable_last=args.stable_last, prerelease_last=args.prerelease_last, release_policy=policy,
             recreate=args.command == "setup")
    if args.command in ("setup", "schedule"):
        from github_management import configure_sync
        configure_sync(args.repository, asset_patterns, args.every_minutes, args.last,
                       args.branch, args.source_only, args.start_time,
                       include_prereleases=args.include_prereleases,
                       separate_release_limits=args.separate_release_limits,
                       stable_last=args.stable_last, prerelease_last=args.prerelease_last, release_policy=policy)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        emit(f"GitHub sync failed: {error}", error=True)
        sys.exit(1)
