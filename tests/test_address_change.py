"""Move review, approval, and subsequent runs in a disposable installation."""

from dataclasses import replace
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import github_address as address
import github_dashboard as dashboard
import github_dashboard_server as server
import github_forgejo as forgejo
import github_management as management
import github_progress as progress
import github_refresh as refresh
from github_sources import parse_repository
import github_sync as sync


OLD = parse_repository("git.previous.org/team/project")
NEW = parse_repository("publisher/NewName")


class AddressChangeTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path(__file__).parent)))
        self.enterContext(patch.object(sync, "BASE", self.base))
        self.enterContext(patch.object(sync, "CONFIG", self.base / "sync-config.json"))
        self.enterContext(patch.object(sync, "emit"))
        self.enterContext(patch.object(management, "_task_command", side_effect=AssertionError("Unexpected task access")))
        self.enterContext(patch.object(management, "_launch_saved", side_effect=AssertionError("Unexpected run")))
        self.enterContext(patch.object(management, "get_schedule", return_value={"every_minutes": 240}))
        self.detect = self.enterContext(patch.object(forgejo, "discover_redirect", return_value=NEW))
        self.verify = self.enterContext(patch.object(forgejo, "verify_destination", return_value={
            "id": 42, "default_branch": "main", "description": "New description", "full_name": NEW.slug}))
        self.job = {"asset_patterns": ["*.zip"], "last": 5, "every_minutes": 240, "start_time": "07:05",
                    "archived": False, "sync_generation": "b" * 32, "release_policy": sync.default_release_policy()}
        self.save()
        self.server = server.DashboardServer(self.base)
        self.addCleanup(self.server.server_close)

    def save(self, others=None):
        sync.CONFIG.write_text(json.dumps({OLD.key: self.job, **(others or {})}), encoding="utf-8")

    def review(self, url=""):
        return self.server.action({"action": "address-preview", "repository": OLD.key, "address": url})

    def approve(self, review, **changes):
        return self.server.action({"action": "address-approve", "repository": OLD.key,
                                   "token": review["token"], **changes})

    def test_review_is_read_only_and_approval_keeps_schedule_path_and_history(self):
        original = sync.CONFIG.read_bytes()
        note = OLD.releases_path(self.base) / "old" / "personal.txt"
        note.parent.mkdir(parents=True)
        note.write_bytes(b"personal")
        dashboard.atomic_write(dashboard.state_path(self.base, OLD.key), json.dumps({
            "status": "failed", "error": "The repository API redirected to a different host",
            "last_change": {"summary": "Old change"}, "suggested_url": NEW.web_url}))
        progress.queue(self.base, OLD.key)
        state = progress.snapshot(self.base, OLD.key)
        progress.launch_failed(self.base, OLD.key, state["id"], "old failure")
        review = self.review()
        self.assertEqual((review["old_url"], review["new_url"]), (OLD.web_url, NEW.web_url))
        self.assertTrue(review["automatic"])
        self.assertFalse(review["has_checkout"])
        self.assertEqual(sync.CONFIG.read_bytes(), original)
        self.assertNotIn("checkout", review)
        row = self.approve(review, address="https://github.com/ignored/other")["data"]["rows"][0]
        self.assertEqual((row["repository"], row["remote_repository"]), (OLD.key, NEW.key))
        self.assertEqual(row["description"], "New description")
        self.assertEqual(row["host"], "github.com")
        self.assertEqual(row["releases_url"], OLD.releases_path(self.base).resolve().as_uri())
        self.assertEqual(row["last_change"]["summary"], "Old change")
        self.assertTrue(row["address_pending"])
        self.assertFalse(row["error"] or row["first_sync"] or row["suggested_url"])
        self.assertEqual(note.read_bytes(), b"personal")
        self.assertFalse(NEW.source_path(self.base).exists())
        self.assertFalse(OLD.source_path(self.base).exists())
        self.assertEqual(sync.load_config(), {OLD.key: {**self.job, "remote_repository": NEW.key,
            "remote_id": 42, "address_changed_at": row["address_changed_at"]}})
        with self.assertRaisesRegex(ValueError, "missing or expired"):
            self.approve(review)

    def test_approval_rechecks_redirect_public_identity_and_changed_job(self):
        review = self.review()
        before = sync.CONFIG.read_bytes()
        self.detect.return_value = parse_repository("someone/other")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.approve(review)
        self.detect.return_value = NEW
        self.verify.return_value["id"] = 43
        with self.assertRaisesRegex(ValueError, "changed"):
            self.approve(review)
        self.assertEqual(sync.CONFIG.read_bytes(), before)
        self.verify.return_value["id"] = 42
        self.job["sync_generation"] = "c" * 32
        self.save()
        with self.assertRaisesRegex(ValueError, "changed"):
            self.approve(review)
        self.assertEqual(sync.load_config(), {OLD.key: self.job})

    def test_replaced_expired_forged_and_wrong_repository_tokens_fail(self):
        self.save({"another/repo": self.job})
        first = self.review()
        second = self.review()
        with self.assertRaisesRegex(ValueError, "missing or expired"):
            self.approve(first)
        with self.assertRaisesRegex(ValueError, "missing or expired"):
            self.approve(second, repository="another/repo")
        with self.assertRaisesRegex(ValueError, "missing or expired"):
            self.approve(second, token="unreviewed")
        token = second["token"]
        reviews = self.server.address_reviews
        reviews[token] = replace(reviews[token], created=reviews[token].created - 901)
        with self.assertRaisesRegex(ValueError, "expired"):
            self.approve(second)
        self.assertEqual(sync.load_config()[OLD.key], self.job)

    def test_manual_move_does_not_require_old_host_and_preserves_archive(self):
        self.job["archived"] = True
        self.job["branch"] = "development"
        self.save()
        review = self.review(NEW.clone_url.lower())
        self.assertFalse(review["automatic"])
        self.assertIn("development", review["branch_warning"])
        row = self.approve(review)["data"]["rows"][0]
        self.detect.assert_not_called()
        self.assertTrue(row["config"]["archived"])
        self.assertEqual(row["remote_repository"], NEW.key)
        with patch.object(sync, "_sync") as run:
            sync.sync(NEW.key, [], 1, saved=True)
            run.assert_not_called()
        with self.assertRaisesRegex(ValueError, "already"):
            management.add_sync(NEW.key.lower(), ["*"], 60, 1, run_now=False)

    def test_duplicate_unsafe_or_unchanged_address_rejected_without_destination_call(self):
        self.save({NEW.key.lower(): dict(self.job, archived=True)})
        for url in (NEW.web_url, OLD.clone_url, "http://site.org/t/n", "owner/repo",
                    "https://localhost/a/b", "https://user:password@example.org/a/b", "https://host.org/a/b?q=1"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.review(url)
        self.verify.assert_not_called()
        self.assertEqual(self.server.address_reviews, {})

    def test_running_and_queued_sync_block_approval(self):
        review = self.review()
        with management._locked(OLD.key), self.assertRaises(dashboard.LockBusy):
            self.approve(review)
        progress.queue(self.base, OLD.key)
        with self.assertRaisesRegex(ValueError, "pending"):
            self.approve(review)
        self.assertEqual(sync.load_config(), {OLD.key: self.job})

    def test_moved_previews_and_refresh_use_approved_repository(self):
        self.approve(self.review())
        with patch.object(server.asset_preview, "preview", return_value={}) as assets:
            self.server.asset_preview({"repository": OLD.key, "last": 5})
            self.server.release_types({"repository": OLD.key})
            self.assertEqual([call.args[0] for call in assets.call_args_list], [NEW.key, NEW.key])
        with patch.object(sync, "select_repository_releases", return_value=[]) as select:
            with self.assertRaisesRegex(ValueError, "No releases"):
                refresh.preview(OLD.key)
            self.assertEqual(select.call_args.args[0], NEW.key)

    def test_destination_takeover_stops_before_git_or_cleanup(self):
        self.approve(self.review())
        self.verify.return_value["id"] = 900
        with patch.object(sync, "git_executable") as git, patch.object(sync, "prune_old_releases") as prune:
            with self.assertRaisesRegex(RuntimeError, "different repository"):
                sync.sync(OLD.key, [], 1, saved=True)
            git.assert_not_called()
            prune.assert_not_called()
        row = self.server.snapshot()["rows"][0]
        self.assertFalse(row["address_pending"])
        self.assertEqual(row["status"], "failed")

    def test_followup_sync_uses_new_origin_and_avoids_same_size_asset_id_collision(self):
        self.approve(self.review())
        source = OLD.source_path(self.base)
        (source / ".git").mkdir(parents=True)
        folder = OLD.releases_path(self.base) / "v1"
        folder.mkdir(parents=True)
        release = {"tag_name": "v1", "zipball_url": NEW.api_url + "/zipball/v1",
                   "assets": [{"name": "other.exe", "size": 4, "id": 1}]}
        (folder / "release.json").write_text(json.dumps(release))
        (folder / "other.exe").write_bytes(b"old!")
        def git(command, **kwargs):
            value = NEW.clone_url if "get-url" in command else "main" if "--show-current" in command else "oid"
            return SimpleNamespace(returncode=0, stdout=value)
        with patch.object(sync.subprocess, "run", side_effect=git) as run, \
                patch.object(sync, "advance_source", return_value=("oid", "oid")), \
                patch.object(sync, "sync_lfs", return_value="none"), \
                patch.object(sync, "download_asset", return_value=True) as asset, \
                patch.object(sync, "download_source_archive", return_value=False), \
                patch.object(sync, "select_repository_releases", return_value=[release]) as releases:
            sync.sync(OLD.key, [], 1, saved=True)
            asset.assert_not_called()
            sync.sync(NEW.web_url, ["*.exe"], 1)
            sync.sync(NEW.key, ["*.exe"], 1)
        self.assertEqual([call.args[2] for call in asset.call_args_list], [None, 1])
        self.assertEqual(asset.call_args.args[1], folder / "other.exe")
        self.assertEqual(releases.call_args.args[0], NEW.key)
        self.assertIn("refs/heads/main:refs/remotes/origin/main",
                      next(call.args[0] for call in run.call_args_list if "fetch" in call.args[0]))
        self.assertFalse(NEW.source_path(self.base).exists())
        self.assertFalse(NEW.releases_path(self.base).exists())

    def test_cli_schedule_resolves_the_moved_address_before_saving(self):
        self.approve(self.review())
        with patch.object(sync.sys, "argv", ["github_sync.py", "schedule", NEW.web_url]), \
                patch.object(management, "configure_sync") as configure:
            sync.main()
        self.assertEqual(configure.call_args.args[0], OLD.key)

    def test_remote_config_requires_valid_canonical_address_and_id(self):
        self.approve(self.review())
        job = sync.load_config()[OLD.key]
        for field, value in (("remote_repository", NEW.web_url), ("remote_repository", "localhost/owner/name"),
                             ("remote_id", True), ("address_changed_at", "invalid")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                sync.validate_jobs({OLD.key: {**job, field: value}})
