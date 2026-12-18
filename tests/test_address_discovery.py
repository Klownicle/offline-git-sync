"""Repository moves must never make an ordinary sync follow a new host."""

from email.message import Message
import io
import json
import ssl
import unittest
from unittest.mock import patch
import urllib.response

import github_forgejo as forgejo
from github_sources import parse_repository


OLD = parse_repository("git.rekarina.dev/rekarina/rekarina")
NEW = parse_repository("hooxielooxie/Rekarina")
VERSION = f"https://{OLD.host}/api/v1/version"


def metadata(reference, **changes):
    return {"id": 8123, "private": False, "owner": {"login": reference.owner},
            "name": reference.name, "full_name": reference.slug, "clone_url": reference.clone_url,
            "description": None, "default_branch": "main", **changes}


class RedirectTests(unittest.TestCase):
    def setUp(self):
        # Exercise urllib's actual HTTP response and redirect dispatch, replacing
        # only the socket-opening step and local certificate context.
        self.responses = []
        self.requested = []
        self.replies = []
        context = patch.object(forgejo, "ssl_context", return_value=ssl.create_default_context())
        transport = patch.object(forgejo._PublicHTTPSHandler, "https_open", self.respond)
        context.start()
        transport.start()
        self.addCleanup(context.stop)
        self.addCleanup(transport.stop)

    def respond(self, request):
        self.requested.append(request.full_url)
        self.assertGreater(request.timeout, 0)
        self.assertLessEqual(request.timeout, 10)
        status, value = self.responses.pop(0)
        headers = Message()
        if 300 <= status < 400:
            headers["Location"] = value
        reply = urllib.response.addinfourl(
            io.BytesIO(json.dumps(value).encode()), headers, request.full_url, status)
        reply.msg = "reply"
        self.replies.append(reply)
        return reply

    def test_cross_provider_web_address_is_suggested_without_following(self):
        self.responses = [(301, NEW.web_url)]
        self.assertEqual(forgejo.discover_redirect(OLD), NEW)
        self.assertEqual(self.requested, [OLD.api_url])
        self.assertTrue(self.replies[0].closed)

    def test_normal_detection_still_blocks_but_reports_safe_web_hint(self):
        for replies, urls in (
            ([(301, NEW.web_url)], [VERSION]),
            ([(200, {"version": "1.23.0"}), (302, NEW.web_url)], [VERSION, OLD.api_url]),
            ([(308, "https://moved.example.org/api/v1/version")], [VERSION]),
        ):
            with self.subTest(replies=replies):
                self.responses = replies
                self.requested = []
                with self.assertRaisesRegex(forgejo.RepositoryRedirect, "different host") as blocked:
                    forgejo.detect_repository(OLD)
                expected = (NEW.web_url if self.replies[-1].headers["Location"] == NEW.web_url
                            else f"https://moved.example.org/{OLD.slug}")
                self.assertEqual(blocked.exception.suggested_url, expected)
                self.assertEqual(self.requested, urls)
                self.assertTrue(all(reply.closed for reply in self.replies))

    def test_redirect_with_query_never_exposes_hint_or_url(self):
        self.responses = [(301, NEW.web_url + "?token=secret")]
        with self.assertRaises(forgejo.RepositoryRedirect) as blocked:
            forgejo.detect_repository(OLD)
        self.assertIsNone(blocked.exception.suggested_url)
        self.assertNotIn("secret", str(blocked.exception))
        self.assertEqual(self.requested, [VERSION])

    def test_version_and_release_only_host_moves_preserve_slug(self):
        destination = parse_repository("new.example.org/rekarina/rekarina")
        self.responses = [(404, {}), (308, "https://new.example.org/api/v1/version")]
        self.assertEqual(forgejo.discover_redirect(OLD), destination)
        self.assertEqual(self.requested, [OLD.api_url, VERSION])
        self.responses = [(200, {}), (200, {}), (307, destination.release_page_url(1))]
        self.assertEqual(forgejo.discover_redirect(OLD), destination)
        self.assertEqual(self.requested[-3:], [OLD.api_url, VERSION, OLD.release_page_url(1)])

    def test_only_exact_repository_routes_are_recognized(self):
        for location, key in [
            ("https://example.org/api/v1/repos/Other/Repo", "example.org/Other/Repo"),
            ("/api/v1/repos/Other/Repo/", OLD.host + "/Other/Repo"),
            ("https://api.github.com/repos/Other/Repo", "Other/Repo"),
            ("https://github.com/Other/Repo.git", "Other/Repo"),
        ]:
            with self.subTest(location=location):
                self.responses = [(301, location)]
                self.assertEqual(forgejo.discover_redirect(OLD).key, key)

    def test_rejects_ambiguous_redirects_without_probing_the_target(self):
        for location in [
            "http://github.com/Other/Repo", "https://user:secret@github.com/Other/Repo",
            "https://github.com:443/Other/Repo", "https://github.com/Other/Repo/issues",
            "https://github.com/Other/%2fRepo", "https://evil.local/api/v1/repos/Other/Repo",
            "https://127.0.0.1/api/v1/repos/Other/Repo", "https://github.com/Other/Repo#secret",
            "https://github.com/Other/Repo?token=secret", "https://example.org/user/login",
            "https://example.org/api/v1/repos/Other/Repo/raw", "///github.com/Other/Repo",
            "https://github.com/Other/../Repo", "https://github.com/Other\\Repo",
            "https://api.github.com/repositories/8123",
        ]:
            with self.subTest(location=location):
                self.responses = [(301, location)]
                self.requested = []
                with self.assertRaises(ValueError) as invalid:
                    forgejo.discover_redirect(OLD)
                self.assertNotIn("secret", str(invalid.exception))
                self.assertEqual(self.requested, [OLD.api_url])
                self.assertTrue(self.replies[-1].closed)

    def test_no_redirect_never_guesses_a_destination(self):
        self.responses = [(200, {}), (200, {}), (404, {})]
        with self.assertRaisesRegex(ValueError, "manually"):
            forgejo.discover_redirect(OLD)
        self.assertTrue(all(reply.closed for reply in self.replies))

    def test_github_id_redirect_is_resolved_on_original_api_only(self):
        url = "https://api.github.com/repositories/8123"
        previous = parse_repository("Other/Repo")
        self.responses = [(301, url), (200, metadata(NEW))]
        self.assertEqual(forgejo.discover_redirect(previous), NEW)
        self.assertEqual(self.requested, [previous.api_url, url])
        self.responses = [(301, url), (200, metadata(NEW, id=9876))]
        with self.assertRaises(ValueError):
            forgejo.discover_redirect(previous)

    def test_github_verification_checks_public_identity_and_preserves_canonical_case(self):
        self.responses = [(200, metadata(NEW))]
        result = forgejo.verify_destination(NEW.key.lower())
        self.assertEqual(result["full_name"], NEW.slug)
        self.assertEqual(result["provider"], "github")
        self.assertEqual(self.requested, [NEW.api_url.lower()])
        for changes in [
            {"id": True}, {"private": True}, {"owner": {"login": "different"}},
            {"full_name": "different/Rekarina"}, {"name": "different"},
            {"clone_url": OLD.clone_url}, {"clone_url": NEW.clone_url + "?token=secret"},
        ]:
            with self.subTest(changes=changes):
                self.responses = [(200, metadata(NEW, **changes))]
                with self.assertRaises(ValueError):
                    forgejo.verify_destination(NEW)

    def test_destination_must_pass_its_own_provider_checks(self):
        self.responses = [(200, {"version": "1.23.0"}), (200, metadata(OLD))]
        self.assertEqual(forgejo.verify_destination(OLD)["provider"], "forgejo")
        self.assertEqual(self.requested, [VERSION, OLD.api_url])
        self.responses = [(301, OLD.api_url)]
        with self.assertRaisesRegex(ValueError, "different host"):
            forgejo.verify_destination(NEW)
        self.assertEqual(self.requested[-1], NEW.api_url)


if __name__ == "__main__":
    unittest.main()
