"""Offline unit tests for knitter."""
from __future__ import annotations

import contextlib
import datetime as dt
import email.utils
import hashlib
import io
import pathlib
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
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

MEDIA_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <item>
      <title>R to @maren: github.com/acme/canvas-t\u2026</title>
      <dc:creator>@dev</dc:creator>
      <description><![CDATA[<p><a href="https://github.com/acme/canvas-tool">github.com/acme/canvas-t\u2026</a> thanks <a href="http://nitter.example.org/maren">@maren</a></p>
<hr/>
<b>Link</b><br>
<a href="https://github.com/acme/canvas-tool">
<img src="https://pbs.twimg.com/card_img/42/abc?format=jpg&amp;name=800x419" style="max-width:250px;" />
<br><b>canvas-tool</b></a>]]></description>
      <pubDate>Sat, 05 Dec 2026 17:03:36 GMT</pubDate>
      <link>http://nitter.example.org/dev/status/111#m</link>
    </item>
    <item>
      <title>pics</title>
      <dc:creator>@dev</dc:creator>
      <description><![CDATA[<p>three shots <a href="http://nitter.example.org/search?q=%23rustlang">#rustlang</a></p>
<img src="https://pbs.twimg.com/media/AbC123.jpg" />
<img src="http://nitter.example.org/pic/orig/media%2FXyZ789.png" />
<a href="http://nitter.example.org/pic/media%2FQqQ%3Fformat%3Dwebp%26name%3Dsmall"><img src="https://pbs.twimg.com/media/QqQ?format=webp&amp;name=small" /></a>
<a href="http://nitter.example.org/dev/status/222#m"><br>Video<br><img src="https://pbs.twimg.com/amplify_video_thumb/9/img/t.jpg" /></a>]]></description>
      <pubDate>Sat, 05 Dec 2026 17:04:54 GMT</pubDate>
      <link>http://nitter.example.org/dev/status/222#m</link>
    </item>
  </channel>
</rss>
""".encode()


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
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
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
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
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
            self.assertIsNotNone(store.get_kv("cd:https://gated.example"))

    def test_client_handles_404_empty_and_429_cooldown(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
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
                posts = client.search("rareterm", limit=5)

            self.assertEqual(posts, [])
            self.assertIsNotNone(store.get_kv("cd:https://one.example"))

    def test_404_on_one_instance_falls_through_to_the_next(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = knitter.Store(pathlib.Path(tmp) / "test.db")
            client = knitter.RSSClient(store, instances=["https://nosearch.example", "https://good.example"])

            def fake_http(url: str, timeout: float = 8.0, headers=None):
                if url.endswith("/robots.txt"):
                    return b"", {}
                if url.startswith("https://nosearch.example/"):
                    raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b""))
                return SAMPLE_RSS, {}

            with mock.patch.object(knitter, "_http_get", side_effect=fake_http), mock.patch.object(
                knitter, "REQUEST_DELAY", 0.0
            ):
                posts = client.search("rareterm", limit=5)

            self.assertEqual(len(posts), 2)
            self.assertEqual(posts[0].source, "https://good.example")
            # Search RSS being off is remembered, so the next search skips that host.
            self.assertTrue(store.get_kv("nosearch:https://nosearch.example"))

    def test_extract_keeps_links_and_full_size_images(self) -> None:
        posts = knitter._parse_rss(MEDIA_RSS, "https://nitter.example.org", limit=10)
        self.assertEqual(len(posts), 2)
        card, pics = posts

        self.assertEqual(card.url, "https://x.com/dev/status/111")
        self.assertIn("https://github.com/acme/canvas-tool", card.text)
        self.assertNotIn("canvas-t\u2026", card.text)
        self.assertEqual(
            card.links, ["https://github.com/acme/canvas-tool", "https://x.com/maren"]
        )
        self.assertEqual(card.images, ["https://pbs.twimg.com/card_img/42/abc?format=jpg&name=800x419"])

        self.assertEqual(pics.links, [])  # self link, hashtag and /pic/ anchors are dropped
        self.assertEqual(
            pics.images,
            [
                "https://pbs.twimg.com/media/AbC123?format=jpg&name=orig",
                "https://pbs.twimg.com/media/XyZ789?format=png&name=orig",
                "https://pbs.twimg.com/media/QqQ?format=webp&name=orig",
                "https://pbs.twimg.com/amplify_video_thumb/9/img/t.jpg",
            ],
        )
        self.assertIn("#rustlang", pics.text)

    def test_extract_splits_gif_video_from_images(self) -> None:
        desc = (
            '<p>loop</p><video poster="https://pbs.twimg.com/tweet_video_thumb/G1.jpg" '
            'src="https://video.twimg.com/tweet_video/G1.mp4" autoplay muted loop></video>'
        )
        text, links, images, videos = knitter._extract(desc, "nitter.example.org", "")
        self.assertEqual((text, links, images), ("loop", [], []))
        self.assertEqual(videos, ["https://video.twimg.com/tweet_video/G1.mp4"])

    def test_extract_expands_label_cut_mid_character(self) -> None:
        desc = '<p><a href="https://github.com/acme/canvi">github.com/acme/c\ufffd</a></p>'
        self.assertEqual(knitter._extract(desc, "n.example", "")[0], "https://github.com/acme/canvi")

    def test_store_round_trips_media_and_accepts_legacy_rows(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = knitter.Store(pathlib.Path(tmp) / "test.db")
            store.save_posts(knitter._parse_rss(MEDIA_RSS, "https://nitter.example.org", limit=10))
            # Older knitter builds insert six-column rows into posts.
            store.db.execute(
                "INSERT INTO posts VALUES (?, ?, ?, ?, ?, ?)",
                ("https://x.com/old/status/1", "@old", "", "legacy", "https://a.example", 0.0),
            )
            by_url = {p.url: p for p in store.all_posts(10)}
            self.assertEqual(by_url["https://x.com/dev/status/111"].links[0], "https://github.com/acme/canvas-tool")
            self.assertEqual(len(by_url["https://x.com/dev/status/222"].images), 4)
            self.assertEqual(by_url["https://x.com/old/status/1"].images, [])

    def test_backoff_doubles_per_strike_and_resets_on_success(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = knitter.Store(pathlib.Path(tmp) / "test.db")
            client = knitter.RSSClient(store, instances=["https://one.example"])
            base = "https://one.example"

            spans = []
            with mock.patch.object(knitter, "REQUEST_DELAY", 1.5):
                for _ in range(8):
                    t0 = time.time()
                    client._cooldown(base)
                    spans.append(round(float(store.get_kv(f"cd:{base}")) - t0))
            self.assertEqual(spans, [90, 180, 360, 720, 1440, 2880, 3600, 3600])
            self.assertEqual(store.get_kv(f"pace:{base}"), knitter.PACE_MAX)

            client._cooldown(base, retry_after=7200)
            self.assertGreaterEqual(float(store.get_kv(f"cd:{base}")) - time.time(), 7190)

            client._succeeded(base, floor=1.5)
            self.assertIsNone(store.get_kv(f"bo:{base}"))
            self.assertEqual(store.get_kv(f"pace:{base}"), knitter.PACE_MAX - knitter.PACE_STEP)

            store.del_kv(f"cd:{base}")
            store.set_kv(f"pace:{base}", 1.6)
            client._succeeded(base, floor=1.5)
            self.assertEqual(store.get_kv(f"pace:{base}"), 1.5)

    def test_retry_after_accepts_seconds_and_http_dates(self) -> None:
        self.assertEqual(knitter._retry_after("120"), 120.0)
        later = email.utils.formatdate(time.time() + 600, usegmt=True)
        self.assertAlmostEqual(knitter._retry_after(later), 600, delta=2)
        self.assertIsNone(knitter._retry_after("soon"))

    def test_fetch_follows_min_id_cursor_and_reuses_cache(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = knitter.Store(pathlib.Path(tmp) / "test.db")
            client = knitter.RSSClient(store, instances=["http://127.0.0.1:8080"])
            seen: list[str] = []

            def fake_http(url: str, timeout: float = 8.0, headers=None):
                seen.append(url)
                if "cursor=" not in url:
                    return SAMPLE_RSS, {"min-id": "DAAB/c=="}
                return MEDIA_RSS, {}

            with mock.patch.object(knitter, "_http_get", side_effect=fake_http), mock.patch.object(
                knitter, "SELF_DELAY", 0.0
            ):
                first = client.user("dev", limit=10, pages=3)
                again = client.user("dev", limit=10, pages=3)

            # No robots.txt request for a self-hosted instance, two pages, then cursor ends.
            self.assertEqual(
                seen, ["http://127.0.0.1:8080/dev/rss", "http://127.0.0.1:8080/dev/rss?cursor=DAAB%2Fc%3D%3D"]
            )
            self.assertEqual(len(first), 4)
            self.assertEqual([p.url for p in again], [p.url for p in first])

    def test_stale_cache_served_when_every_instance_is_down(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = knitter.Store(pathlib.Path(tmp) / "test.db")
            client = knitter.RSSClient(store, instances=["https://one.example"])
            key = hashlib.sha256(b"/dev/rss").hexdigest()[:24]
            store.set_feed(key, "https://one.example", None, None, SAMPLE_RSS.decode())
            store.db.execute("UPDATE feeds SET ts = 0")
            store.set_kv("cd:https://one.example", time.time() + 600)

            with self.assertRaises(RuntimeError):
                client.user("dev")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(len(client.user("dev", stale_ok=True)), 2)
            self.assertGreater(client.next_open(), time.time())

    def test_channel_ttl_extends_cache_lifetime(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = knitter.Store(pathlib.Path(tmp) / "test.db")
            client = knitter.RSSClient(store, instances=["https://one.example"])
            key = hashlib.sha256(b"/dev/rss").hexdigest()[:24]
            ttl_rss = SAMPLE_RSS.replace(b"<channel>", b"<channel><ttl>40</ttl>")
            store.set_feed(key, "https://one.example", None, None, ttl_rss.decode())
            store.db.execute("UPDATE feeds SET ts = ?", (time.time() - 30 * 60,))

            with mock.patch.object(knitter, "_http_get", side_effect=AssertionError("network")):
                self.assertEqual(len(client.user("dev")), 2)

            store.db.execute("UPDATE feeds SET ts = ?", (time.time() - 41 * 60,))
            store.set_kv("cd:https://one.example", time.time() + 600)
            with self.assertRaises(RuntimeError):
                client.user("dev")

    def test_closed_date_windows_never_expire(self) -> None:
        old = (dt.date.today() - dt.timedelta(days=10)).isoformat()
        today = dt.date.today().isoformat()
        q = urllib.parse.quote(f"from:dev since:2026-01-01 until:{old}")
        self.assertEqual(knitter.feed_ttl(f"/search/rss?f=tweets&q={q}"), float("inf"))
        self.assertEqual(knitter.feed_ttl(f"/search/rss?q={q}&cursor=x"), knitter.FEED_TTL)
        open_q = urllib.parse.quote(f"from:dev until:{today}")
        self.assertEqual(knitter.feed_ttl(f"/search/rss?q={open_q}"), knitter.FEED_TTL)

    def test_from_queries_batches_handles(self) -> None:
        handles = [f"@h{i}" for i in range(7)]
        self.assertEqual(
            knitter.from_queries(handles, since="2026-11-01", until="2026-11-08"),
            [
                "(from:h0 OR from:h1 OR from:h2 OR from:h3 OR from:h4) since:2026-11-01 until:2026-11-08",
                "(from:h5 OR from:h6) since:2026-11-01 until:2026-11-08",
            ],
        )
        self.assertEqual(knitter.from_queries(["a"]), ["(from:a)"])

    def test_tls_context_verifies_against_bundle_only(self) -> None:
        bundle = pathlib.Path(__file__).with_name("no_such_bundle.pem")
        with mock.patch.dict(knitter.os.environ, {"KNITTER_CA_BUNDLE": str(bundle)}):
            with self.assertRaises(FileNotFoundError):
                knitter._tls_context()
        ctx = knitter.TLS_CONTEXT
        self.assertEqual(ctx.verify_mode, knitter.ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

    def test_owned_hosts(self) -> None:
        for url in ("http://127.0.0.1:8080", "http://localhost:8080", "http://192.168.1.9", "http://nitter.local"):
            self.assertTrue(knitter.is_owned(url), url)
        for url in ("https://nitter.example.org", "https://8.8.8.8"):
            self.assertFalse(knitter.is_owned(url), url)


if __name__ == "__main__":
    unittest.main()
