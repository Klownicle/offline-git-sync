"""Local-only Git tests for reviewing and committing an approved address change."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import github_origin as origin
from github_sources import parse_repository
import github_sync as sync


class OriginTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.enterContext(patch.object(sync, "BASE", self.base))
        git_environment = sync.git_environment
        self.enterContext(patch.object(sync, "git_environment", side_effect=lambda exe: {
            **git_environment(exe), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}))
        self.local = parse_repository("git.old.org/Owner/Repo")
        self.target = parse_repository("git.new.org/Owner/Repo")
        self.source = self.local.source_path(self.base)
        self.config = self.source / ".git" / "config"
        self.args = (sync, self.local, self.local, self.target)

    def git(self, *args):
        exe = sync.git_executable()
        return subprocess.run([str(exe), "-C", str(self.source), "-c", f"safe.directory={self.source}",
                               "-c", "protocol.allow=never", *args],
                              env=sync.git_environment(exe), text=True, check=True, capture_output=True,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()

    def checkout(self):
        self.source.mkdir(parents=True)
        self.git("init", "--quiet", "--initial-branch=main")
        self.git("remote", "add", "origin", self.local.clone_url)

    def test_no_checkout_stays_absent_and_a_new_checkout_invalidates_review(self):
        info = origin.inspect_origin(*self.args)
        self.assertFalse(info["has_checkout"])
        with origin.change_origin(*self.args, info):
            self.assertFalse(self.source.exists())
        self.checkout()
        with self.assertRaisesRegex(ValueError, "changed"):
            with origin.change_origin(*self.args, info):
                self.fail("A checkout appeared after review")
        self.assertEqual(self.git("remote", "get-url", "origin"), self.local.clone_url)

    def test_update_preserves_unrelated_settings_and_working_files(self):
        self.checkout()
        self.git("config", "custom.preserved", "yes")
        (self.source / "local.txt").write_text("unchanged")
        info = origin.inspect_origin(*self.args)
        self.assertEqual(info["branch"], "main")
        self.assertEqual(info, json.loads(json.dumps(info)))
        self.assertEqual(self.git("remote", "get-url", "origin"), self.local.clone_url)
        with origin.change_origin(*self.args, info):
            self.assertEqual(self.git("remote", "get-url", "origin"), self.target.clone_url)
        self.assertEqual(self.git("config", "custom.preserved"), "yes")
        self.assertEqual((self.source / "local.txt").read_text(), "unchanged")
        self.assertEqual(origin.inspect_origin(sync, self.local, self.target, self.local)["origin"],
                         self.target.clone_url)
        self.assertFalse(self.target.source_path(self.base).exists())

    def test_failed_settings_write_restores_original_byte_for_byte(self):
        self.checkout()
        self.git("remote", "set-url", "origin", self.local.web_url + "/")
        original = self.config.read_bytes()
        info = origin.inspect_origin(*self.args)
        with self.assertRaisesRegex(OSError, "write failed"):
            with origin.change_origin(*self.args, info):
                raise OSError("write failed")
        self.assertEqual(self.config.read_bytes(), original)
        self.assertFalse(self.config.with_name("config.lock").exists())

    def test_rollback_will_not_overwrite_a_concurrent_edit(self):
        self.checkout()
        info = origin.inspect_origin(*self.args)
        with self.assertRaisesRegex(RuntimeError, "could not be restored"):
            with origin.change_origin(*self.args, info):
                self.git("config", "custom.edited", "keep")
                raise OSError("write failed")
        self.assertEqual(self.git("config", "custom.edited"), "keep")

    def test_rejects_a_busy_config_or_an_edit_after_review(self):
        self.checkout()
        info = origin.inspect_origin(*self.args)
        lock = self.config.with_name("config.lock")
        lock.write_text("busy")
        with self.assertRaisesRegex(ValueError, "locked"):
            with origin.change_origin(*self.args, info):
                self.fail("Git is writing its configuration")
        self.assertEqual(lock.read_text(), "busy")
        lock.unlink()
        self.git("config", "custom.edited", "yes")
        with self.assertRaisesRegex(ValueError, "changed"):
            with origin.change_origin(*self.args, info):
                self.fail("Stale review")
        self.assertEqual(self.git("remote", "get-url", "origin"), self.local.clone_url)

    def test_rejects_unsafe_or_ambiguous_origins_without_exposing_secrets(self):
        self.checkout()
        original = self.config.read_bytes()
        for args in [("remote.origin.url", "https://secret@git.old.org/Owner/Repo.git"),
                     ("remote.origin.url", "git@other.org:Owner/Repo"),
                     ("remote.origin.url", "https://git.old.org/Owner/Another"),
                     ("--add", "remote.origin.url", self.local.clone_url),
                     ("remote.origin.pushurl", self.local.clone_url),
                     ("url.https://other.org/.insteadOf", "https://git.old.org/"),
                     ("url.https://other.org/.insteadOf", "https://git.new.org/")]:
            with self.subTest(args=args):
                self.config.write_bytes(original)
                self.git("config", *args)
                with self.assertRaises(ValueError) as caught:
                    origin.inspect_origin(*self.args)
                self.assertNotIn("secret", str(caught.exception))

    def test_rejects_unmanaged_shared_or_linked_checkouts(self):
        self.source.mkdir(parents=True)
        (self.source / ".git").write_text("gitdir: ../other")
        with self.assertRaisesRegex(ValueError, "standalone"):
            origin.inspect_origin(*self.args)
        (self.source / ".git").unlink()
        self.source.rmdir()
        self.checkout()
        shared = self.source / ".git" / "worktrees"
        shared.mkdir()
        with self.assertRaisesRegex(ValueError, "Shared"):
            origin.inspect_origin(*self.args)
        shared.rmdir()
        # No filesystem-specific hard-link privilege needed for this check.
        shared_file = SimpleNamespace(st_mode=self.config.stat().st_mode, st_nlink=2)
        with patch.object(Path, "lstat", return_value=shared_file), self.assertRaisesRegex(ValueError, "unshared"):
            origin._stamp(self.config)


if __name__ == "__main__":
    unittest.main()
