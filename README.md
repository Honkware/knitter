# knitter

A zero-dependency Nitter RSS reader backed by a local SQLite archive with client-side boolean filtering.

It runs on Python 3.11+ stdlib alone and fetches `/rss` feeds while respecting `robots.txt`, `ETag`/`304` revalidation, and host rate limits. Healthy instances are discovered automatically from `status.d420.de` (cached for an hour), or you can pass your own instance URL with `-i`.

## Install

```bash
pip install -e .
```

Or run `python3 knitter.py` directly.

## Usage

```bash
knitter rust
knitter '(python OR rust) AND ("release notes" OR launch) -draft'
knitter -u github --new
knitter --local 'python OR rust'
knitter -i http://localhost:8080 -u github --json
knitter -u github -u python --since 2026-11-01 --until 2026-11-15 -p 3
knitter -u github --media ./img --wait 10
knitter --status
```

Each post comes with its outbound `links`, full-size `images` and `videos` (in `--json`, and listed under the post in text mode). `--media DIR` saves the images as `DIR/<handle>/<status id>_<n>.<ext>`.

Run `knitter --help` for flags. Optional env vars: `KNITTER_DB` (default `~/.cache/knitter/knitter.db`), `KNITTER_DELAY` (default `1.5`s), `KNITTER_PREFER` (comma-separated instances tried before discovered ones), `KNITTER_SELF_DELAY` (default `0.25`s, for self-hosted instances).

## Rate limits

Every instance gets its own pace and cooldown, stored in the database so separate runs share them. A `401`, `403` or `429` starts a 90 s cooldown that doubles on each repeat up to an hour (longer if the server's `Retry-After` says so), and a success clears it. The pace starts at `KNITTER_DELAY` (or the `Crawl-delay` in `robots.txt`), doubles on each rate limit and drops by 0.25 s per success. `knitter --status` shows where each instance stands.

Ways to need fewer requests:

- `-u a -u b --since ... --until ...` turns many handles into a few `from:` searches.
- Feeds stay cached for as long as the instance's `<ttl>` asks (Nitter sends 40 minutes), and searches that end two or more days ago never expire.
- When every instance is cooling down the CLI serves the cached copy of a feed, and `--wait MIN` waits out a short cooldown.

## Self-hosted Nitter

Public instances are few and rate limit hard. `deploy/nitter` runs a private Nitter bound to `127.0.0.1:8080`. Nitter needs at least one logged-in X session; use a spare account, since X can lock accounts used this way.

```bash
cd deploy/nitter
cp nitter.example.conf nitter.conf   # set hmacKey to the output of: openssl rand -hex 32
# sessions.jsonl: one {"kind": "cookie", "username": ..., "id": ..., "auth_token": ..., "ct0": ...} per line,
# made with tools/create_session_browser.py from github.com/zedeus/nitter
docker compose up -d
export KNITTER_PREFER=http://127.0.0.1:8080
knitter --status
```

`nitter.conf` and `sessions.jsonl` are git-ignored. knitter skips the `robots.txt` check for loopback and private-network hosts (Nitter's default one disallows everything) and paces them at `KNITTER_SELF_DELAY`.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT.
