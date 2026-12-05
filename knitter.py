#!/usr/bin/env python3
"""knitter: polite, zero-dependency Nitter RSS reader with SQLite archive."""
from __future__ import annotations

import argparse
import datetime as dt
import email.utils
import hashlib
import html
import ipaddress
import json
import os
import pathlib
import re
import sqlite3
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field

USER_AGENT = "knitter/0.7 (+polite-rss-reader)"
STATUS_API = "https://status.d420.de/api/v1/instances"
DEFAULT_DB = pathlib.Path(
    os.environ.get("KNITTER_DB", pathlib.Path.home() / ".cache" / "knitter" / "knitter.db")
)


def _env_list(name: str) -> tuple[str, ...]:
    return tuple(u.strip().rstrip("/") for u in os.environ.get(name, "").split(",") if u.strip())


ENV_INSTANCES = _env_list("KNITTER_INSTANCES")
PREFER_INSTANCES = _env_list("KNITTER_PREFER")

INSTANCES_TTL = 3600
FEED_TTL = 900
COOLDOWN_SEC = 3600
BACKOFF_BASE = 90.0
REQUEST_DELAY = float(os.environ.get("KNITTER_DELAY", "1.5"))
SELF_DELAY = float(os.environ.get("KNITTER_SELF_DELAY", "0.25"))
PACE_STEP = 0.25
PACE_MAX = 60.0
HTTP_TIMEOUT = 8.0
MAX_SEEDS = 6
FROM_BATCH = 5

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_TOKEN_RE = re.compile(r'\(|\)|"[^"]+"|[^\s()]+')
_ANCHOR_RE = re.compile(r'<a\s[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.S)
_SRC_RE = re.compile(r'<(img|video|source)\s[^>]*src="([^"]+)"')
_UNTIL_RE = re.compile(r"until:(\d{4}-\d{2}-\d{2})")
_TTL_RE = re.compile(r"<ttl>\s*(\d+)\s*</ttl>")


@dataclass
class Post:
    author: str
    published: str
    text: str
    url: str
    source: str
    is_new: bool = False
    links: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    videos: list[str] = field(default_factory=list)


class Store:
    """Single SQLite store for archived posts, ETag cache, instances, and cooldowns."""

    def __init__(self, path: pathlib.Path = DEFAULT_DB) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path)
        # Media lives in its own table so older readers that insert six-column
        # rows into posts keep working against the same file.
        self.db.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS kv (
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL,
                ts REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS feeds (
                k TEXT PRIMARY KEY,
                inst TEXT NOT NULL,
                etag TEXT,
                lm TEXT,
                xml TEXT NOT NULL,
                ts REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS posts (
                url TEXT PRIMARY KEY,
                author TEXT NOT NULL,
                published TEXT NOT NULL,
                text TEXT NOT NULL,
                source TEXT NOT NULL,
                first_seen REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS media (
                url TEXT PRIMARY KEY,
                links TEXT NOT NULL,
                images TEXT NOT NULL,
                videos TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_posts_seen ON posts(first_seen DESC);
            """
        )

    def get_kv(self, key: str, max_age: float | None = None):
        row = self.db.execute("SELECT v, ts FROM kv WHERE k = ?", (key,)).fetchone()
        if not row or (max_age is not None and time.time() - row[1] >= max_age):
            return None
        return json.loads(row[0])

    def set_kv(self, key: str, val) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO kv VALUES (?, ?, ?)",
            (key, json.dumps(val), time.time()),
        )
        self.db.commit()

    def del_kv(self, key: str) -> None:
        self.db.execute("DELETE FROM kv WHERE k = ?", (key,))
        self.db.commit()

    def get_feed(self, key: str):
        return self.db.execute(
            "SELECT inst, etag, lm, xml, ts FROM feeds WHERE k = ?", (key,)
        ).fetchone()

    def set_feed(
        self, key: str, inst: str, etag: str | None, lm: str | None, xml: str
    ) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO feeds VALUES (?, ?, ?, ?, ?, ?)",
            (key, inst, etag, lm, xml, time.time()),
        )
        self.db.commit()

    def save_posts(self, posts: list[Post]) -> list[Post]:
        now = time.time()
        with self.db:
            for post in posts:
                cur = self.db.execute(
                    "INSERT OR IGNORE INTO posts VALUES (?, ?, ?, ?, ?, ?)",
                    (post.url, post.author, post.published, post.text, post.source, now),
                )
                post.is_new = cur.rowcount == 1
                if post.links or post.images or post.videos:
                    self.db.execute(
                        "INSERT OR REPLACE INTO media VALUES (?, ?, ?, ?)",
                        (post.url, *map(json.dumps, (post.links, post.images, post.videos))),
                    )
        return posts

    def all_posts(self, limit: int = 500) -> list[Post]:
        rows = self.db.execute(
            "SELECT p.author, p.published, p.text, p.url, p.source, m.links, m.images, m.videos "
            "FROM posts p LEFT JOIN media m ON m.url = p.url "
            "ORDER BY p.first_seen DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            Post(*row[:5], links=json.loads(row[5] or "[]"), images=json.loads(row[6] or "[]"),
                 videos=json.loads(row[7] or "[]"))
            for row in rows
        ]


def _unique(*seqs: list[str] | tuple[str, ...]) -> list[str]:
    return list(dict.fromkeys(u.rstrip("/") for seq in seqs for u in seq if u))


def _tls_context() -> ssl.SSLContext:
    """Verify against one CA file when available instead of the OS store.

    Some Windows stores still hold an expired ISRG Root X1 cross-sign that
    OpenSSL prefers over the valid chain, failing Let's Encrypt hosts with
    "certificate has expired". A single Mozilla bundle avoids that; hostname
    and chain checks stay on either way.
    """
    cafile = os.environ.get("KNITTER_CA_BUNDLE")
    if not cafile:
        try:
            import certifi

            cafile = certifi.where()
        except ImportError:
            pass
    return ssl.create_default_context(cafile=cafile)


TLS_CONTEXT = _tls_context()


def _http_get(
    url: str,
    timeout: float = HTTP_TIMEOUT,
    headers: dict[str, str] | None = None,
) -> tuple[bytes, dict[str, str]]:
    hdrs = {"User-Agent": USER_AGENT, **(headers or {})}
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout, context=TLS_CONTEXT) as resp:
        return resp.read(), dict(resp.headers.items())


def _header(headers, name: str) -> str | None:
    for k, v in (headers or {}).items():
        if k.lower() == name.lower():
            return v
    return None


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    if value.strip().isdigit():
        return float(value)
    try:
        return email.utils.parsedate_to_datetime(value).timestamp() - time.time()
    except (TypeError, ValueError):
        return None


def is_owned(base: str) -> bool:
    """Loopback and private-network instances are self-hosted, not public."""
    host = urllib.parse.urlparse(base).hostname or ""
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr.is_loopback or addr.is_private


def discover_instances(store: Store) -> list[str]:
    """Return healthy RSS instances from status.d420.de ranked by score and latency."""
    if ENV_INSTANCES:
        return list(ENV_INSTANCES)
    if cached := store.get_kv("instances", max_age=INSTANCES_TTL):
        return _unique(cached)

    try:
        raw, _ = _http_get(STATUS_API, headers={"Accept": "application/json"})
        hosts = [
            h
            for h in json.loads(raw).get("hosts", [])
            if h.get("healthy")
            and h.get("rss")
            and not h.get("is_bad_host")
            and isinstance(h.get("url"), str)
            and h["url"].startswith("https://")
        ]
        hosts.sort(key=lambda h: (-int(h.get("points") or 0), int(h.get("ping_avg") or 99999)))
        if urls := [h["url"].rstrip("/") for h in hosts]:
            store.set_kv("instances", urls)
            return _unique(urls)
    except Exception:
        # Fall back to stale cached discovery if status.d420.de is temporarily unreachable.
        if stale := store.get_kv("instances"):
            return _unique(stale)

    if PREFER_INSTANCES:
        return []
    raise RuntimeError("no RSS instances discovered; pass -i <url> or set KNITTER_INSTANCES")


def _media_url(src: str, inst_host: str) -> str:
    """Map a feed image to its canonical full-size twimg URL."""
    p = urllib.parse.urlparse(src)
    if p.netloc == inst_host and p.path.startswith("/pic/"):
        # Proxied form: /pic/media%2FABC.jpg or /pic/orig/media%2FABC.jpg
        inner = urllib.parse.unquote(p.path[len("/pic/"):]).removeprefix("orig/")
        p = urllib.parse.urlparse(f"https://pbs.twimg.com/{inner}")
    if p.netloc == "pbs.twimg.com" and p.path.startswith("/media/"):
        stem, dot, ext = p.path.rpartition(".")
        if dot and "/" not in ext:
            return f"https://pbs.twimg.com{stem}?format={ext}&name=orig"
        fmt = urllib.parse.parse_qs(p.query).get("format", ["jpg"])[0]
        return f"https://pbs.twimg.com{p.path}?format={fmt}&name=orig"
    return urllib.parse.urlunparse(p)


def _extract(desc: str, inst_host: str, self_url: str) -> tuple[str, list[str], list[str], list[str]]:
    """Split a Nitter item description into plain text, outbound links, images and videos."""
    links: list[str] = []

    def anchor(m: re.Match) -> str:
        href, inner = html.unescape(m.group(1)), m.group(2)
        p = urllib.parse.urlparse(href)
        if p.netloc == inst_host:
            if p.path.startswith(("/search", "/pic/", "/hashtag")):
                return inner
            href = f"https://x.com{p.path}"
        if href != self_url:
            links.append(href)
        # Nitter cuts long link labels with an ellipsis, sometimes mangled to
        # U+FFFD by a byte-level cut; put the full URL back in the text.
        label = html.unescape(_TAG_RE.sub("", inner)).strip().rstrip("\u2026\ufffd.")
        bare = href.split("://", 1)[-1].removeprefix("www.")
        return href if label and "<img" not in inner and bare.startswith(label) else inner

    body = _ANCHOR_RE.sub(anchor, desc)
    found = [(t, _media_url(html.unescape(u), inst_host)) for t, u in _SRC_RE.findall(desc)]
    images = [u for t, u in found if t == "img"]
    videos = [u for t, u in found if t != "img"]
    text = _WS_RE.sub(" ", html.unescape(_TAG_RE.sub(" ", body))).strip()
    return text, *(list(dict.fromkeys(x)) for x in (links, images, videos))


def _parse_rss(xml_bytes: bytes, instance: str, limit: int) -> list[Post]:
    inst_host = urllib.parse.urlparse(instance).netloc
    posts: list[Post] = []

    for item in ET.fromstring(xml_bytes).findall(".//item")[:limit]:
        author = (
            item.findtext("{http://purl.org/dc/elements/1.1/}creator")
            or item.findtext("author")
            or ""
        ).strip()
        title = (item.findtext("title") or "").strip()
        published = (item.findtext("pubDate") or "").strip()

        link = (item.findtext("link") or "").strip()
        parsed = urllib.parse.urlparse(link)
        url = f"https://x.com{parsed.path}" if parsed.netloc == inst_host else link

        desc, links, images, videos = _extract(item.findtext("description") or "", inst_host, url)
        body = desc if len(desc) >= len(title) else title
        posts.append(Post(author, published, body, url, instance, False, links, images, videos))

    return posts


def feed_ttl(path: str, default: float = FEED_TTL) -> float:
    """Searches bounded by an until: date two or more days back never change."""
    m = _UNTIL_RE.search(urllib.parse.unquote(path))
    if m and "cursor=" not in path:
        until = dt.date.fromisoformat(m.group(1))
        if until <= dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=2):
            return float("inf")
    return default


class RSSClient:
    """Polite RSS client honoring robots.txt, ETags, TTL cache, and backoff.

    Each instance carries its own pace (AIMD: +PACE_STEP faster per success,
    doubled per rate limit) and exponential cooldown strikes, both kept in the
    store so separate processes sharing one database stay polite together.
    """

    def __init__(self, store: Store, instances: list[str] | None = None) -> None:
        self.store = store
        if instances:
            self.instances = _unique(instances)
        else:
            self.instances = _unique(PREFER_INSTANCES, discover_instances(store))
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self._last: dict[str, float] = {}

    def _cooldown(
        self, base: str, seconds: float | None = None, retry_after: float | None = None
    ) -> None:
        strikes = int(self.store.get_kv(f"bo:{base}") or 0)
        if seconds is None:
            seconds = min(COOLDOWN_SEC, BACKOFF_BASE * 2**strikes)
        seconds = max(60.0, seconds, retry_after or 0.0)
        self.store.set_kv(f"cd:{base}", time.time() + seconds)
        self.store.set_kv(f"bo:{base}", strikes + 1)
        pace = float(self.store.get_kv(f"pace:{base}") or REQUEST_DELAY)
        self.store.set_kv(f"pace:{base}", min(PACE_MAX, pace * 2))

    def _succeeded(self, base: str, floor: float) -> None:
        if self.store.get_kv(f"bo:{base}") is not None:
            self.store.del_kv(f"bo:{base}")
        pace = float(self.store.get_kv(f"pace:{base}") or floor)
        if pace > floor:
            self.store.set_kv(f"pace:{base}", max(floor, pace - PACE_STEP))

    def cooling_until(self, base: str) -> float:
        until = self.store.get_kv(f"cd:{base}")
        return float(until) if until and float(until) > time.time() else 0.0

    def next_open(self) -> float:
        """Epoch time the first instance comes off cooldown, 0 if one is open now."""
        ends = [self.cooling_until(b) for b in self.instances]
        return min(ends) if ends else 0.0

    def _robots_check(self, base: str, url: str) -> tuple[bool, float]:
        if is_owned(base):
            return True, 0.0
        if base not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            try:
                raw, _ = _http_get(f"{base}/robots.txt", timeout=5.0)
                rp.parse(raw.decode("utf-8", errors="replace").splitlines())
                self._robots[base] = rp
            except urllib.error.HTTPError as exc:
                self._robots[base] = None
                if exc.code in (401, 403, 429):
                    self._cooldown(base)
                    return False, 0.0
            except Exception:
                self._robots[base] = None

        rp = self._robots.get(base)
        if rp is None:
            return True, 0.0

        allowed = rp.can_fetch(USER_AGENT, url) and rp.can_fetch("*", url)
        delay = float(rp.crawl_delay(USER_AGENT) or rp.crawl_delay("*") or 0.0)
        return allowed, delay

    def _pace(self, base: str, floor: float) -> None:
        wait = max(floor, float(self.store.get_kv(f"pace:{base}") or floor))
        last = max(self._last.get(base, 0.0), float(self.store.get_kv(f"last:{base}") or 0.0))
        if last > 0 and (remaining := wait - (time.time() - last)) > 0:
            time.sleep(remaining)
        self._last[base] = time.time()
        self.store.set_kv(f"last:{base}", self._last[base])

    def fetch(
        self,
        path: str,
        limit: int = 15,
        pages: int = 1,
        max_age: float | None = None,
        stale_ok: bool = False,
    ) -> list[Post]:
        """Fetch a feed, following Nitter's Min-Id cursor for up to `pages` pages."""
        posts: list[Post] = []
        cursor = ""
        for _ in range(max(1, pages)):
            page_path = path
            if cursor:
                sep = "&" if "?" in path else "?"
                page_path = f"{path}{sep}cursor={urllib.parse.quote(cursor, safe='')}"
            got, cursor = self._fetch_page(page_path, limit, max_age, stale_ok)
            posts.extend(got)
            if not got or not cursor:
                break
        return posts

    def _fetch_page(
        self, path: str, limit: int, max_age: float | None, stale_ok: bool
    ) -> tuple[list[Post], str]:
        key = hashlib.sha256(path.encode()).hexdigest()[:24]
        cached = self.store.get_feed(key)
        ttl = max_age
        if ttl is None:
            # The channel <ttl> (minutes) is how long the instance asks readers to cache.
            m = _TTL_RE.search(cached[3][:2048]) if cached else None
            ttl = feed_ttl(path, max(FEED_TTL, int(m.group(1)) * 60 if m else 0))
        if cached and (time.time() - cached[4]) < ttl:
            posts = _parse_rss(cached[3].encode(), cached[0], limit)
            return self.store.save_posts(posts), self.store.get_kv(f"cur:{key}") or ""

        errors: list[str] = []
        missing = ""
        kind = "search" if path.startswith("/search") else "feed"
        for base in self.instances:
            if self.store.get_kv(f"no{kind}:{base}", max_age=86400):
                errors.append(f"{base}: no {kind} RSS")
                continue
            if until := self.cooling_until(base):
                errors.append(f"{base}: cooldown {(until - time.time()) / 60:.0f}m")
                continue

            url = f"{base}{path}"
            allowed, crawl_delay = self._robots_check(base, url)
            if not allowed:
                errors.append(f"{base}: disallowed by robots.txt")
                continue

            headers = {"Accept": "application/rss+xml, application/xml, text/xml"}
            if cached and cached[0] == base:
                if cached[1]:
                    headers["If-None-Match"] = cached[1]
                if cached[2]:
                    headers["If-Modified-Since"] = cached[2]

            floor = SELF_DELAY if is_owned(base) else max(REQUEST_DELAY, crawl_delay)
            self._pace(base, floor)
            try:
                raw, resp_hdrs = _http_get(url, headers=headers)
                head = raw[:512].lower()
                if b"<rss" not in head and b"<feed" not in head:
                    self._cooldown(base, COOLDOWN_SEC)
                    errors.append(f"{base}: non-RSS response")
                    continue

                posts = self.store.save_posts(_parse_rss(raw, base, limit))
                self.store.set_feed(
                    key,
                    base,
                    _header(resp_hdrs, "ETag"),
                    _header(resp_hdrs, "Last-Modified"),
                    raw.decode("utf-8", errors="replace"),
                )
                cursor = _header(resp_hdrs, "Min-Id") or ""
                self.store.set_kv(f"cur:{key}", cursor)
                self._succeeded(base, floor)
                return posts, cursor
            except urllib.error.HTTPError as exc:
                if exc.code == 304 and cached:
                    self.store.set_feed(key, base, cached[1], cached[2], cached[3])
                    self._succeeded(base, floor)
                    posts = _parse_rss(cached[3].encode(), base, limit)
                    return self.store.save_posts(posts), self.store.get_kv(f"cur:{key}") or ""
                if exc.code == 404:
                    # One instance's 404 may just mean that feed type is switched
                    # off there; only call the feed empty if no instance has it.
                    missing = missing or base
                    if kind == "search":
                        self.store.set_kv(f"no{kind}:{base}", True)
                    errors.append(f"{base}: HTTP 404")
                    continue
                if exc.code in (401, 403, 429):
                    self._cooldown(base, retry_after=_retry_after(_header(exc.headers, "Retry-After")))
                elif exc.code >= 500:
                    self._cooldown(base, min(COOLDOWN_SEC, 30.0 * 2 ** int(self.store.get_kv(f"bo:{base}") or 0)))
                errors.append(f"{base}: HTTP {exc.code}")
            except Exception as exc:
                errors.append(f"{base}: {exc}")

        if missing:
            self.store.set_feed(key, missing, None, None, "<rss><channel></channel></rss>")
            return [], ""
        if stale_ok and cached:
            age = (time.time() - cached[4]) / 60
            print(f"knitter: serving {age:.0f}m old cache for {path}", file=sys.stderr)
            posts = _parse_rss(cached[3].encode(), cached[0], limit)
            return self.store.save_posts(posts), self.store.get_kv(f"cur:{key}") or ""
        raise RuntimeError("no open RSS instance succeeded: " + " | ".join(errors))

    def search(self, query: str, limit: int = 15, **kw) -> list[Post]:
        encoded = urllib.parse.quote(query.strip(), safe="")
        return self.fetch(f"/search/rss?f=tweets&q={encoded}", limit, **kw)

    def user(self, handle: str, limit: int = 15, **kw) -> list[Post]:
        clean = urllib.parse.quote(handle.lstrip("@").strip())
        return self.fetch(f"/{clean}/rss", limit, **kw)


def from_queries(handles: list[str], since: str = "", until: str = "") -> list[str]:
    """Fold many handles into a few `from:a OR from:b` searches, one request each."""
    window = " ".join(f for f in (since and f"since:{since}", until and f"until:{until}") if f)
    clean = [h.lstrip("@").strip() for h in handles if h.strip()]
    return [
        f"({' OR '.join(f'from:{h}' for h in clean[i : i + FROM_BATCH])}) {window}".strip()
        for i in range(0, len(clean), FROM_BATCH)
    ]


# -- Universal boolean and phrase query planner --


def _specificity(seed: str) -> float:
    raw = seed.strip('"')
    score = float(len(raw))
    if any(ch.isdigit() for ch in raw):
        score += 4.0
    if any(ch in raw for ch in "._-/#@"):
        score += 3.0
    if any(ch.isupper() for ch in raw):
        score += 3.0 + (2.0 if any(ch.isupper() for ch in raw[1:]) else 0.0)
    if seed.startswith('"') and " " in raw:
        score += 3.0
    return score


def parse_expr(expr: str) -> tuple:
    tokens = _TOKEN_RE.findall(expr)
    if not tokens:
        raise ValueError("empty query")
    pos = 0

    def peek() -> str | None:
        return tokens[pos] if pos < len(tokens) else None

    def pop() -> str:
        nonlocal pos
        tok = tokens[pos]
        pos += 1
        return tok

    def parse_or() -> tuple:
        node = parse_and()
        while (peek() or "").upper() == "OR":
            pop()
            node = ("OR", node, parse_and())
        return node

    def parse_and() -> tuple:
        node = parse_not()
        while peek() not in (None, ")") and (peek() or "").upper() != "OR":
            if (peek() or "").upper() == "AND":
                pop()
            node = ("AND", node, parse_not())
        return node

    def parse_not() -> tuple:
        tok = peek()
        if tok is None:
            raise ValueError("unexpected end of query")
        if tok.upper() == "NOT":
            pop()
            return ("NOT", parse_not())
        if tok.startswith("-") and len(tok) > 1:
            pop()
            term = tok[1:].strip('"')
            return ("NOT", ("TERM", term.lower(), term, False))

        tok = pop()
        if tok == "(":
            inner = parse_or()
            if peek() != ")":
                raise ValueError("missing ')'")
            pop()
            return inner

        quoted = len(tok) >= 2 and tok[0] == '"' and tok[-1] == '"'
        raw = tok[1:-1] if quoted else tok
        return ("TERM", raw.lower(), raw, quoted)

    root = parse_or()
    if peek() is not None:
        raise ValueError(f"unexpected token {peek()!r}")
    return root


def plan_seeds(node: tuple) -> list[str]:
    op = node[0]
    if op == "TERM":
        return [f'"{node[2]}"'] if (node[3] or " " in node[2]) else [node[2]]
    if op == "NOT":
        return []
    if op == "OR":
        return _unique(plan_seeds(node[1]), plan_seeds(node[2]))

    left, right = plan_seeds(node[1]), plan_seeds(node[2])
    if not left or not right:
        return left or right

    def rank(seeds: list[str]) -> tuple[int, float]:
        return (len(seeds), -(sum(_specificity(s) for s in seeds) / len(seeds)))

    return left if rank(left) <= rank(right) else right


def eval_expr(node: tuple, low_text: str) -> bool:
    op = node[0]
    if op == "TERM":
        return node[1] in low_text
    if op == "NOT":
        return not eval_expr(node[1], low_text)
    if op == "AND":
        return eval_expr(node[1], low_text) and eval_expr(node[2], low_text)
    return eval_expr(node[1], low_text) or eval_expr(node[2], low_text)


def _haystack(p: Post) -> str:
    return " ".join([p.author, p.text, *p.links]).lower()


def save_media(posts: list[Post], out: pathlib.Path) -> int:
    """Download post images to out/<author>/<status id>_<n>.<ext>; returns new files."""
    got = 0
    for post in posts:
        sid = post.url.rstrip("/").rsplit("/", 1)[-1]
        for i, src in enumerate(post.images):
            fmt = urllib.parse.parse_qs(urllib.parse.urlparse(src).query).get("format", [""])[0]
            ext = fmt or src.split("?")[0].rpartition(".")[2] or "jpg"
            dest = out / post.author.lstrip("@") / f"{sid}_{i}.{ext[:4]}"
            if dest.exists():
                continue
            try:
                raw, _ = _http_get(src, timeout=20.0)
            except OSError as exc:
                print(f"knitter: image {src}: {exc}", file=sys.stderr)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
            got += 1
            time.sleep(0.3)
    return got


def print_status(client: RSSClient) -> None:
    now = time.time()
    for base in client.instances:
        until = client.cooling_until(base)
        state = f"cooldown {(until - now) / 60:.0f}m" if until else "open"
        strikes = int(client.store.get_kv(f"bo:{base}") or 0)
        pace = float(client.store.get_kv(f"pace:{base}") or REQUEST_DELAY)
        owned = " self-hosted" if is_owned(base) else ""
        print(f"{base}  {state}  strikes={strikes}  pace={pace:.2f}s{owned}")


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="knitter",
        description="Polite Nitter RSS reader with SQLite archive and boolean filtering.",
    )
    parser.add_argument(
        "query",
        nargs="?",
        default="",
        help='Search term or boolean expression, e.g. \'(python OR rust) AND ("release notes" OR launch)\'',
    )
    parser.add_argument("-u", "--user", action="append", default=[], help="Account handle (repeatable)")
    parser.add_argument("-i", "--instance", action="append", default=[], help="Custom instance URL (repeatable)")
    parser.add_argument("-n", "--limit", type=int, default=15, help="Max posts per feed page (default: 15)")
    parser.add_argument("-p", "--pages", type=int, default=1, help="Feed pages to follow per query (default: 1)")
    parser.add_argument("--since", default="", help="Only posts on or after YYYY-MM-DD (search side)")
    parser.add_argument("--until", default="", help="Only posts before YYYY-MM-DD (search side)")
    parser.add_argument("--max-age", type=float, help="Reuse cached feeds younger than this many seconds")
    parser.add_argument("--wait", type=float, default=0.0, help="Wait up to this many minutes for a cooldown to end")
    parser.add_argument("--media", type=pathlib.Path, help="Download post images into this directory")
    parser.add_argument("--new", action="store_true", help="Only show posts not seen before")
    parser.add_argument("--local", action="store_true", help="Search local SQLite archive only")
    parser.add_argument("--status", action="store_true", help="Show instance cooldowns and pacing, then exit")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args()

    store = Store(DEFAULT_DB)
    ast = parse_expr(args.query) if args.query else None

    if args.status:
        print_status(RSSClient(store, args.instance or None))
        return 0

    failed = 0
    if args.local:
        posts = store.all_posts(max(args.limit, 500))
        if ast:
            posts = [p for p in posts if eval_expr(ast, _haystack(p))]
        posts = posts[: args.limit]
    else:
        if not args.query and not args.user:
            parser.error("provide a query, --user, or --local")

        client = RSSClient(store, args.instance or None)
        window = " ".join(
            f for f in (args.since and f"since:{args.since}", args.until and f"until:{args.until}") if f
        )
        jobs: list[tuple[str, str]] = []
        if args.user and window:
            jobs += [("search", q) for q in from_queries(args.user, args.since, args.until)]
        else:
            jobs += [("user", h) for h in args.user]
        if ast and not args.user:
            jobs += [("search", f"{s} {window}".strip()) for s in plan_seeds(ast)[:MAX_SEEDS]]

        kw = {"pages": args.pages, "max_age": args.max_age, "stale_ok": True}
        by_url: dict[str, Post] = {}
        for kind, target in jobs:
            fetch = client.search if kind == "search" else client.user
            for attempt in range(2):
                try:
                    for post in fetch(target, args.limit, **kw):
                        by_url.setdefault(post.url, post)
                    break
                except RuntimeError as exc:
                    reopen = client.next_open()
                    if attempt == 0 and reopen and reopen - time.time() <= args.wait * 60:
                        nap = max(0.0, reopen - time.time()) + 1
                        print(f"knitter: all instances cooling down, waiting {nap / 60:.1f}m", file=sys.stderr)
                        time.sleep(nap)
                        continue
                    print(f"knitter: {target}: {exc}", file=sys.stderr)
                    failed += 1
                    break

        posts = list(by_url.values())
        if ast:
            posts = [p for p in posts if eval_expr(ast, _haystack(p))]
        if args.new:
            posts = [p for p in posts if p.is_new]
        if failed == len(jobs) and jobs:
            return 1

    if args.media:
        print(f"knitter: {save_media(posts, args.media)} new images in {args.media}", file=sys.stderr)

    if args.json:
        print(json.dumps([asdict(p) for p in posts], indent=2))
    else:
        for post in posts:
            prefix = "[NEW] " if post.is_new else ""
            print(f"{prefix}[{post.published}] {post.author}: {post.text}\n  {post.url}")
            for link in post.links:
                print(f"  link: {link}")
            for img in post.images:
                print(f"  image: {img}")
            for vid in post.videos:
                print(f"  video: {vid}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
