"""Offline unit tests for knitter."""
from __future__ import annotations

import io
import pathlib
import tempfile
import unittest
import urllib.error
from unittest import mock

import knitter

SAMPLE_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <item>
      <title>Short title</title>
      <dc:creator>@maren</dc:creator>
      <description>&lt;p&gt;Two more weeks until the release notes are finalized.&lt;/p&gt;</description>
      <pubDate>Tue, 24 Nov 2026 15:00:00 GMT</pubDate>
      <link>http://nitter.example.org/maren/status/12344#m</link>
    </item>
    <item>
      <title>Second post</title>
      <dc:creator>@tomas</dc:creator>
      <description>&lt;p&gt;Saved the thread locally before it scrolled off page ten.&lt;/p&gt;</description>
      <pubDate>Tue, 24 Nov 2026 16:00:00 GMT</pubDate>
      <link>https://nitter.example.org/tomas/status/67890#m</link>
    </item>
  </channel>
</rss>
"""


class KnitterTests(unittest.TestCase):
    def test_parse_rss_normalizes_links_and_strips_html(self) -> None:
        posts = knitter._parse_rss(SAMPLE_RSS, "https://nitter.example.org", limit=10)
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0].author, "@maren")
        self.assertEqual(posts[0].url, "https://x.com/maren/status/12344")
        self.assertEqual(
            posts[0].text,
            "Two more weeks until the release notes are finalized.",
        )
        self.assertEqual(posts[1].url, "https://x.com/tomas/status/67890")

    def test_boolean_parser_and_evaluator(self) -> None:
        ast = knitter.parse_expr('(python OR rust) AND ("release notes" OR launch) -draft')
        self.assertTrue(knitter.eval_expr(ast, "rust release notes are out"))
        self.assertFalse(knitter.eval_expr(ast, "rust release notes draft"))
        self.assertFalse(knitter.eval_expr(ast, "go release notes"))

    def test_plan_seeds_picks_selective_branch(self) -> None:
        ast = knitter.parse_expr("(HollowKnight OR Silksong) AND (news OR soon)")
        self.assertEqual(knitter.plan_seeds(ast), ["HollowKnight", "Silksong"])

        phrase_ast = knitter.parse_expr('rust AND "release notes"')
        self.assertEqual(knitter.plan_seeds(phrase_ast), ['"release notes"'])

    def test_store_deduplicates_and_marks_new_posts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = knitter.Store(pathlib.Path(tmp) / "test.db")
            posts = knitter._parse_rss(SAMPLE_RSS, "https://nitter.example.org", limit=10)

            first = store.save_posts(posts)
            self.assertTrue(all(p.is_new for p in first))

            second = store.save_posts(knitter._parse_rss(SAMPLE_RSS, "https://nitter.example.org", limit=10))
            self.assertTrue(all(not p.is_new for p in second))

            archived = store.all_posts(limit=10)
            self.assertEqual(len(archived), 2)

            store.set_kv("instances", ["https://a.example", "https://b.example"])
            self.assertEqual(store.get_kv("instances", max_age=60), ["https://a.example", "https://b.example"])
            self.assertIsNone(store.get_kv("instances", max_age=0))

    def test_client_respects_robots_and_fails_over_on_bot_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = knitter.Store(pathlib.Path(tmp) / "test.db")
            client = knitter.RSSClient(
                store,
                instances=[
                    "https://disallowed.example",
                    "https://gated.example",
                    "https://good.example",
                ],
            )

            def fake_http(url: str, timeout: float = 8.0, headers=None):
                if url == "https://disallowed.example/robots.txt":
                    return b"User-agent: *\nDisallow: /\n", {}
                if url.endswith("/robots.txt"):
                    return b"User-agent: *\nAllow: /\n", {}
                if url.startswith("https://gated.example/"):
                    return b"<html><title>Verify</title></html>", {}
                if url.startswith("https://good.example/"):
                    return SAMPLE_RSS, {"ETag": '"abc"'}
                raise AssertionError(f"unexpected url: {url}")

            with mock.patch.object(knitter, "_http_get", side_effect=fake_http), mock.patch.object(
                knitter, "REQUEST_DELAY", 0.0
            ):
                posts = client.user("alice", limit=5)

            self.assertEqual(len(posts), 2)
            self.assertEqual(posts[0].source, "https://good.example")
            self.assertIsNotNone(store.get_kv("cd:user:https://gated.example"))
            self.assertIsNone(store.get_kv("cd:search:https://gated.example"))

    def test_client_handles_user_404_empty_and_429_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = knitter.Store(pathlib.Path(tmp) / "test.db")
            client = knitter.RSSClient(store, instances=["https://one.example", "https://two.example"])

            def fake_http(url: str, timeout: float = 8.0, headers=None):
                if url.endswith("/robots.txt"):
                    return b"", {}
                if url.startswith("https://one.example/"):
                    raise urllib.error.HTTPError(
                        url, 429, "Too Many Requests", {"Retry-After": "120"}, io.BytesIO(b"")
                    )
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b""))

            with mock.patch.object(knitter, "_http_get", side_effect=fake_http), mock.patch.object(
                knitter, "REQUEST_DELAY", 0.0
            ):
                posts = client.user("missinguser", limit=5)

            self.assertEqual(posts, [])
            self.assertIsNotNone(store.get_kv("cd:user:https://one.example"))
            self.assertIsNone(store.get_kv("cd:search:https://one.example"))

    def test_search_cooldown_does_not_block_user_feeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = knitter.Store(pathlib.Path(tmp) / "test.db")
            client = knitter.RSSClient(
                store, instances=["https://netbub.example", "https://pixora.example"]
            )

            def fake_http(url: str, timeout: float = 8.0, headers=None):
                if url.endswith("/robots.txt"):
                    return b"User-agent: *\nAllow: /\n", {}
                if url == "https://netbub.example/search/rss?f=tweets&q=test":
                    return b"<html><title>Just a moment...</title></html>", {}
                if url == "https://pixora.example/search/rss?f=tweets&q=test":
                    return SAMPLE_RSS, {}
                if url == "https://netbub.example/alice/rss":
                    return SAMPLE_RSS, {}
                raise AssertionError(f"unexpected url: {url}")

            with mock.patch.object(knitter, "_http_get", side_effect=fake_http), mock.patch.object(
                knitter, "REQUEST_DELAY", 0.0
            ):
                search_posts = client.search("test", limit=5)
                user_posts = client.user("alice", limit=5)

            self.assertEqual(len(search_posts), 2)
            self.assertEqual(search_posts[0].source, "https://pixora.example")
            self.assertIsNotNone(store.get_kv("cd:search:https://netbub.example"))
            self.assertIsNone(store.get_kv("cd:user:https://netbub.example"))
            self.assertEqual(len(user_posts), 2)
            self.assertEqual(user_posts[0].source, "https://netbub.example")

    def test_search_404_cools_down_and_fails_over(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = knitter.Store(pathlib.Path(tmp) / "test.db")
            client = knitter.RSSClient(
                store, instances=["https://mizuki.example", "https://pixora.example"]
            )
            calls: list[str] = []

            def fake_http(url: str, timeout: float = 8.0, headers=None):
                calls.append(url)
                if url.endswith("/robots.txt"):
                    return b"User-agent: *\nAllow: /\n", {}
                if url.startswith("https://mizuki.example/search/rss"):
                    raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b""))
                if url.startswith("https://pixora.example/search/rss"):
                    return SAMPLE_RSS, {}
                if url == "https://mizuki.example/alice/rss":
                    return SAMPLE_RSS, {}
                raise AssertionError(f"unexpected url: {url}")

            with mock.patch.object(knitter, "_http_get", side_effect=fake_http), mock.patch.object(
                knitter, "REQUEST_DELAY", 0.0
            ):
                search_posts = client.search("qwen", limit=5)
                user_posts = client.user("alice", limit=5)

            self.assertEqual(len(search_posts), 2)
            self.assertEqual(search_posts[0].source, "https://pixora.example")
            self.assertIsNotNone(store.get_kv("cd:search:https://mizuki.example"))
            self.assertIsNone(store.get_kv("cd:user:https://mizuki.example"))
            self.assertEqual(len(user_posts), 2)
            self.assertEqual(user_posts[0].source, "https://mizuki.example")
            self.assertIn("https://pixora.example/search/rss?f=tweets&q=qwen", calls)

    def test_parse_rss_extracts_images_and_pull_images_fails_over(self) -> None:
        rss_with_img = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <item>
      <title>Photo post</title>
      <dc:creator>@maren</dc:creator>
      <description>&lt;p&gt;Look at this chart&lt;/p&gt;&lt;img src="https://gated.example/pic/media%2Fchart.png" /&gt;</description>
      <pubDate>Tue, 24 Nov 2026 15:00:00 GMT</pubDate>
      <link>https://gated.example/maren/status/999#m</link>
    </item>
  </channel>
</rss>
"""
        posts = knitter._parse_rss(rss_with_img, "https://gated.example", limit=5)
        self.assertEqual(posts[0].images, ["https://gated.example/pic/media%2Fchart.png"])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            store = knitter.Store(tmp_path / "test.db")
            store.save_posts(posts)
            reloaded = store.all_posts(limit=5)
            self.assertEqual(reloaded[0].images, posts[0].images)

            client = knitter.RSSClient(
                store, instances=["https://gated.example", "https://pixora.example"]
            )
            png_bytes = b"\x89PNG\r\n\x1a\nfake"

            def fake_http(url: str, timeout: float = 8.0, headers=None):
                if url.endswith("/robots.txt"):
                    return b"User-agent: *\nAllow: /\n", {}
                if url == "https://gated.example/pic/media%2Fchart.png":
                    return b"<html>Verify</html>", {"Content-Type": "text/html"}
                if url == "https://pixora.example/pic/media%2Fchart.png":
                    return png_bytes, {"Content-Type": "image/png"}
                raise AssertionError(f"unexpected url: {url}")

            with mock.patch.object(knitter, "_http_get", side_effect=fake_http), mock.patch.object(
                knitter, "REQUEST_DELAY", 0.0
            ):
                saved = client.pull_images(reloaded, tmp_path / "imgs")

            self.assertIn("https://x.com/maren/status/999", saved)
            saved_path = saved["https://x.com/maren/status/999"][0]
            self.assertEqual(saved_path.suffix, ".png")
            self.assertEqual(saved_path.read_bytes(), png_bytes)
            self.assertIsNotNone(store.get_kv("cd:media:https://gated.example"))
            self.assertIsNone(store.get_kv("cd:user:https://gated.example"))

    def test_probe_reports_all_instance_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = knitter.Store(pathlib.Path(tmp) / "test.db")
            client = knitter.RSSClient(
                store, instances=["https://mizuki.example", "https://pixora.example"]
            )

            def fake_http(url: str, timeout: float = 8.0, headers=None):
                if url.endswith("/robots.txt"):
                    return b"User-agent: *\nAllow: /\n", {}
                if url == "https://mizuki.example/search/rss?f=tweets&q=test":
                    raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b""))
                return SAMPLE_RSS, {}

            with mock.patch.object(knitter, "_http_get", side_effect=fake_http), mock.patch.object(
                knitter, "REQUEST_DELAY", 0.0
            ):
                report = client.probe(handle="alice", query="test")

            self.assertEqual(
                report,
                [
                    {"instance": "https://mizuki.example", "user": "ok", "search": "HTTP 404"},
                    {"instance": "https://pixora.example", "user": "ok", "search": "ok"},
                ],
            )


if __name__ == "__main__":
    unittest.main()
