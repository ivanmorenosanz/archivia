# Archivia — Anna's Archive Telegram Bot — Project Context

Read this before working on the repo.

## What it is

Telegram bot to search books by title/author/ISBN and get download links
from Anna's Archive. Runs 24/7 as systemd unit `archivia`.

## Stack

- Python 3.14 (`bot.py`), python-telegram-bot 21.x style long polling
- venv at ./venv; deps in requirements.txt
- Token in `.env` (BOT_TOKEN=..., from @BotFather) — SECRET

## Networking — Tor (CRITICAL, as of 2026-08-31)

Anna's Archive is DNS/network-blocked from this host's ISP. `data_fetcher.py`
routes **all** requests through Tor SOCKS5 at `127.0.0.1:9050` (socks5h). The
`requests` `Session` uses `socks5h://127.0.0.1:9050` proxies. Install via
`sudo apt-get install -y tor`; service auto-starts. Verify: `ss -tlnp | grep 9050`
and `curl --socks5-hostname 127.0.0.1:9050 https://check.torproject.org/api/ip`
(expect `"IsTor":true`). If Tor is down the bot returns "No working domain found."

## Working domain / scraping (as of 2026-08-31)

- The bot's historical domains (`.li`, `.se`, `.pm`, `.org`) are all dead/blocked.
- Current reachable mirror (no JS challenge via Tor): **`annas-archive.is`**.
  `.gl`/`.pk`/`.gd` sit behind a DDoS-Guard JS challenge and are unreliable via Tor.
- The site layout changed from `/md5/HASH` to **`/books/<id>-<slug>`** URLs, and
  direct downloads now **require login/membership** (everything routes to `/account`).
- `data_fetcher.py` parses result cards `div.flex.items-start` → title (`h3.font-bold`)
  + meta (`div.text-sm`: "Author · year · FORMAT · size").
- `search_books` returns each book's absolute URL (`/books/<id>-<slug>`), which
  the bot links directly; downloads require an account (everything routes to
  `/account`). `get_download_links(md5)` is only a debug helper now.

## Systemd service

Unit: `/etc/systemd/system/archivia.service` (User=ivanms, WorkingDirectory
`/srv/web-apps/Annas-Archive-Telegram-Bot`, After=tor.service).
Manage:
- Restart: `sudo systemctl restart archivia`
- Logs: `journalctl -u archivia -f`

GOTCHA: Python 3.14 removed auto-creation of the default asyncio event loop, which
breaks PTB 21.x `run_polling()` (crashes with "There is no current event loop").
`bot.py` fixes this by creating/setting a loop before `run_polling()`. If you see
that error, the loop setup was removed.

## Libgen results (2026-09-01)

- Bot searches **Libgen (`libgen.li`)** and **Anna's Archive** for every query
  and displays **both, labeled with their source** — Libgen on top (prioritized),
  Anna's Archive below. No more silent single-source fallback.
- `data_fetcher.libgen_search_books(query, preferred_format)` fetches
  `https://libgen.li/index.php` via Tor with `objects[]=f` (file rows) and
  `topics[]=l` (Libgen non-fiction) first, then `topics[]=f` (Fiction) if empty.
  This avoids the Scientific-Articles topic that pollutes loose queries.
- CRITICAL GOTCHA (verified 2026-09-01): the search **MUST send the columns as one
  comma-joined param `columns[]=t,a`**. Sending them as two separate params
  (`columns[]=t&columns[]=a`) silently BREAKS title search on libgen.li — known
  books (e.g. edition.php?id=138240955, "Hands-On Machine Learning") return 0
  rows. With the joined form, titles AND authors both match.
- Row parsing: title anchor → `edition.php?id=` (the browsable book download
  page); md5 comes from the `ads.php?md5=<32hex>` mirror badge. Deduped by title,
  capped at 20. Returns dicts with `source='libgen'`, `url` = absolute edition page.
- UI: results show **both sources, each labeled in the message text** — a Libgen
  block on top (prioritized), then an Anna's Archive block. Each result is a
  **hyperlinked title** (HTML `<a href>` → the book page). Both blocks are sorted
  **newest first by year** (`bot._year_key`; unknown/empty years last). If a
  source has no matches it states "no **<FORMAT>** results for this query".
  Libgen results carry an **⬇️ Download button** (see "Libgen auto-download"
  below); **Anna's Archive** results stay link-only (downloads are login-gated).
- Note: some titles only exist on other topics (scientific articles `a`, etc.)
  and won't appear — by design.

## Libgen auto-download (2026-09-02)

- Each displayed Libgen result (`L1..L10`) gets an inline button
  `⬇️ Download L#N` (callback `dl_L#N`). Tapping it makes the bot fetch the
  actual file through Tor and send it to the user as a Telegram **document**.
- Flow (VERIFIED 2026-09-02 on libgen.li): fetch `ads.php?md5=<md5>` → parse the
  `get.php?md5=<md5>&key=<KEY>` link (libgen.li's no-login direct file URL) →
  stream it to `/tmp/archivia_<md5>_<title>.<ext>` → `send_document`.
- `data_fetcher.download_libgen_book(book)` returns `(path, filename, size)` and
  raises `data_fetcher.DownloadError` on failure. `resolve_libgen_download_url(md5)`
  does just the link resolution. `_get_retry()` retries flaky Tor fetches.
- Limits: Telegram can't send documents > 50 MB, so `MAX_DOWNLOAD_BYTES` = 48 MB —
  enforced both from the result's size string (`data_fetcher.parse_size_bytes`)
  and while streaming. Buttons are omitted for results whose metadata already
  shows > 48 MB. On failure the bot replies with the error + the book's edition
  URL so the user can still get it in their own browser.
- Books are keyed by short `L#N` indexes in `context.user_data['libgen_results']`
  (6-byte callback data — well under the 64-byte Telegram cap; keep it that way).
- libgen.li over Tor is flaky: it has dropped streams mid-download during
  testing. The downloader errors out cleanly and falls back to giving the link.
- LIMITATION: libgen.li's search is otherwise just the site's own; some titles
  still fall outside topics `l`/`f` (e.g. scientific articles topic `a`) and
  won't appear — by design. (The earlier "0 for multi-word phrases" theory was
  WRONG: the real cause was the `columns[]` param form, fixed above.)

## Folder structure / gotchas

- bot.py: entry point, handlers, inline buttons UI
- data_fetcher.py: Anna's Archive + Libgen search, Libgen file download, download-link queries (via Tor)
- profile_store.py: per-user preferred-file-format persistence (SQLite `profiles.db`)
- config.py: reads .env

## Profile / format preference (2026-08-31)
- Each user has a preferred file format (PDF / EPUB / MOBI), stored in
  `/srv/web-apps/Annas-Archive-Telegram-Bot/profiles.db` keyed by Telegram user_id.
- Before the first search, the bot asks the user to pick a format (inline buttons,
  callback `fmt_<FORMAT>` / `fmt_clear`).
- `search_books(query, preferred_format)` filters results to only that format
  (matches on the `extension` field, case-insensitive).
- `/profile` command shows/changes/clears the format. `profile_store` API:
  `get_format(user_id)`, `set_format(user_id, fmt)`, `clear(user_id)`.
  Only formats in `profile_store.VALID_FORMATS` are accepted.

GOTCHA: buttons are used by `/profile` (callback `fmt_<FORMAT>` / `fmt_clear`)
and by Libgen search results (callback `dl_L#N` → `handle_download_callback`).
Download state lives in `context.user_data['libgen_results']` (short `L#N` keys).

- Restarting the bot mid-poll is safe but may drop an in-flight update.
- Educational-purpose project: respect copyright / ToS.

