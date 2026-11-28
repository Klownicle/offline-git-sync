"""Repositories with explicitly disabled Forgejo releases remain usable for source sync."""

from contextlib import ExitStack
import io
import json
import unittest
from unittest.mock import patch
import urllib.error

import github_asset_preview as preview


REPOSITORY = "https://codeberg.org/507kaz/Project-507"
KEY = "codeberg.org/507kaz/Project-507"
MESSAGE = ("This repository has releases disabled on codeberg.org. "
           "The source checkout will still sync; existing release downloads are retained.")


class CodebergPreviewTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.detect = self.stack.enter_context(patch.object(
            preview.forgejo, "detect_repository", return_value={"has_releases": False}))
        self.opener = self.stack.enter_context(patch.object(preview.forgejo, "urlopen"))
        self.github = self.stack.enter_context(patch.object(preview, "urlopen"))

    def test_explicitly_disabled_releases_return_honest_empty_preview_without_paging(self):
        with patch.object(preview._MetadataReader, "page", side_effect=AssertionError("No release request")):
            result = preview.preview(REPOSITORY, 5)
        self.assertEqual(result["repository"], KEY)
        self.assertFalse(result["source_only"])
        self.assertEqual(result["last"], 5)
        self.assertEqual(result["releases"], [])
        self.assertEqual(result["release_types"], [])
        self.assertEqual(result["message"], MESSAGE)
        self.assertEqual(result["release_policy"]["mode"], "all")
        self.detect.assert_called_once()
        self.opener.assert_not_called()
        self.github.assert_not_called()

    def test_release_type_discovery_reports_disabled_releases_without_paging(self):
        result = preview.discover(REPOSITORY)
        self.assertEqual(result["release_types"], [])
        self.assertEqual(result["releases"], [])
        self.assertEqual(result["message"], MESSAGE)
        self.assertFalse(result["source_only"])
        self.opener.assert_not_called()

    def test_source_only_retains_existing_behavior_and_never_pages(self):
        for metadata in ({"has_releases": False}, {"has_releases": True}, {}):
            with self.subTest(metadata=metadata):
                self.detect.return_value = metadata
                result = preview.preview(REPOSITORY, 5, source_only=True)
                self.assertTrue(result["source_only"])
                self.assertEqual(result["releases"], [])
                self.assertIn("Source-only syncs", result["message"])
                self.assertIn("without downloading", result["message"])
        self.opener.assert_not_called()

    def test_unknown_enabled_or_non_boolean_flags_do_not_hide_release_404(self):
        for metadata in ({}, {"has_releases": True}, {"has_releases": None},
                         {"has_releases": 0}, {"has_releases": "false"}):
            with self.subTest(metadata=metadata):
                self.detect.return_value = metadata
                self.opener.reset_mock()
                self.opener.side_effect = urllib.error.HTTPError(
                    "https://codeberg.org/api/v1/repos/507kaz/Project-507/releases", 404, "missing", {}, None)
                with self.assertRaisesRegex(RuntimeError, "not found or is private"):
                    preview.preview(REPOSITORY, 5)
                self.opener.assert_called_once()

    def test_discovery_does_not_hide_unknown_release_404(self):
        self.detect.return_value = {}
        self.opener.side_effect = urllib.error.HTTPError(
            "https://codeberg.org/api/v1/repos/507kaz/Project-507/releases", 404, "missing", {}, None)
        with self.assertRaisesRegex(RuntimeError, "not found or is private"):
            preview.discover(REPOSITORY)
        self.opener.assert_called_once()

    def test_enabled_releases_use_normal_preview_paging(self):
        self.detect.return_value = {"has_releases": True}
        release = {"id": 1, "name": "Version one", "tag_name": "v1",
            "published_at": "2026-11-28T12:00:00Z", "prerelease": False, "draft": False,
            "assets": [{"id": 2, "name": "project.zip", "size": 123,
                "browser_download_url": REPOSITORY + "/releases/download/v1/project.zip"}]}
        self.opener.side_effect = [io.BytesIO(json.dumps([release]).encode()), io.BytesIO(b"[]")]
        result = preview.preview(REPOSITORY, 5)
        self.assertEqual([item["tag"] for item in result["releases"]], ["v1"])
        self.assertEqual(result["releases"][0]["assets"][0]["name"], "project.zip")
        self.assertEqual(result["message"], "")
        self.assertEqual(self.opener.call_count, 2)

    def test_detection_errors_are_not_reinterpreted_as_disabled_releases(self):
        self.detect.side_effect = ValueError("Repository identity did not match")
        with self.assertRaisesRegex(ValueError, "identity did not match"):
            preview.preview(REPOSITORY, 5)
        self.opener.assert_not_called()


if __name__ == "__main__":
    unittest.main()
