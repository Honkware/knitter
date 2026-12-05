# Changelog

## 0.2.0 - 2026-12-05

- Posts carry `links`, `images` (full-size `name=orig` twimg URLs, `/pic/` proxy paths unwrapped) and `videos`; truncated link labels are expanded to the full URL in `text`. `--media DIR` downloads images.
- Per-instance exponential cooldown (90 s doubling to 1 h, reset on success) replaces the flat 1 h block; `Retry-After` is honored in seconds or HTTP-date form.
- Per-instance AIMD pacing shared through the database, so concurrent knitter processes stay polite together. `--status` shows cooldowns, strikes and pace.
- `-p/--pages` follows Nitter's `Min-Id` cursor past the first page.
- `--since/--until` with several `-u` handles folds them into `(from:a OR from:b ...)` searches, five handles per request.
- Feeds are cached for the channel's `<ttl>` when it is longer than 15 minutes (Nitter sends 40), and searches whose `until:` date is two or more days back are cached forever; `--max-age` overrides both.
- A failed feed falls back to its cached copy in the CLI, and one failed feed no longer aborts the rest. `--wait MIN` sleeps through a short cooldown instead.
- TLS verifies against `KNITTER_CA_BUNDLE` or `certifi` when available instead of the OS store, which on some Windows machines fails Let's Encrypt hosts with "certificate has expired".
- A `404` from one instance no longer ends the lookup: the next instance is tried, and the feed is only treated as empty when none has it. Instances with search RSS switched off are skipped for searches for a day.
- `KNITTER_PREFER` puts instances (e.g. a self-hosted one) ahead of discovered ones. Loopback and private hosts skip `robots.txt` and pace at `KNITTER_SELF_DELAY` (0.25 s).

## 0.1.0 - 2026-11-24

- Initial release with polite Nitter RSS fetching (`robots.txt`, `ETag`/`If-Modified-Since`, 15-minute feed cache, 1-hour host cooldowns).
- Automatic healthy RSS instance discovery via `status.d420.de` (`0xpr03/nitter-status`) plus custom `-i` instance override.
- Single-file SQLite WAL archive (`--new` incremental scans and `--local` offline queries).
- Client-side boolean and phrase query planner (`AND`, `OR`, `NOT`, `-term`, `"phrase"`).
