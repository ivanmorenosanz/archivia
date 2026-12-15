# Archivia — Telegram Book Search Bot — Project Context

Read this before working on the repo.

## What it is

**Archivia** is a Telegram bot to search books by title/author/ISBN and download them. Every search runs concurrently against LibGen, Anna's Archive, Project Gutenberg (Gutendex), and Open Library (catalog-only). Results are relevance-ranked and paginated (5 per page). Runs 24/7 as systemd unit `archivia`.

## Stack

- Python 3.14 (`bot.py`), python-telegram-bot 21.x long polling, HTML parse mode everywhere (no other parse mode anywhere in `bot.py`; escape all user/book data with `html.escape`)
- venv at `./venv`; deps in `requirements.txt` (includes `PySocks` for SOCKS5/Tor)
- Token in `.env` next to `bot.py` (`BOT_TOKEN=...`, from @BotFather) — SECRET, never read/log/commit it

## Networking — Tor (CRITICAL)

Anna's Archive and LibGen are DNS/network-blocked from this host's ISP. `data_fetcher.py` uses thread-local `requests.Session`s: a Tor session (`socks5h://127.0.0.1:9050`, from `TOR_PROXY`) with a browser user-agent for Anna's/LibGen, and a direct session (no proxy) for Gutendex/Open Library. Install Tor with `sudo apt-get install -y tor`; verify with `ss -tlnp | grep 9050` and `curl --socks5-hostname 127.0.0.1:9050 https://check.torproject.org/api/ip`. `/status` runs a Tor health check (`check_tor_health`). Every network call has an explicit timeout; `data_fetcher` must not call `logging.basicConfig` at import time (`bot.py` owns logging and silences `httpx`/`httpcore` to WARNING so tokens never leak into logs).

## Dynamic domain discovery (domain_resolver.py)

Domains rotate, so they are discovered, not hardcoded:

- Sources (direct HTTPS, no Tor, 10s timeout): English Wikipedia's Anna's Archive article wikitext (`fetch_wikipedia_annas_domains`) and open-slum.org status pages (`fetch_openslum_statuses`, Anna's + LibGen statuses).
- Merge order: `ANNAS_DOMAINS` / `LIBGEN_DOMAINS` env overrides → Wikipedia / open-slum → built-in defaults (`annas-archive.pk/.gd/.gl`; `libgen.li/.gl/.la/.bz/.vg`).
- Ranking by status `UP(0) > DEGRADED(1) > PROTECTED(2) > UNKNOWN(3) > DOWN(4)`; `mark_domain_failed(kind, domain)` demotes a mirror for the current cache window. Cache TTL is `DOMAIN_CACHE_TTL` (default 6h), guarded by a `threading.Lock`.
- `software.annas-archive.*` is not a search mirror and is excluded. LibGen Randombook mirrors (`libgen.pw/.me/.xyz`) are excluded from the LibGen list.
- **Phishing blocklist:** `annas-archive.is`, `annas-archive.cc`, and `annas-archive.su` are scam clones (this repo previously hardcoded `.is` — that was wrong and has been removed). They are in `PHISHING_BLOCKLIST` and must never be contacted or linked, even if a source returns them.
- `/status` shows the live snapshot (`get_status_snapshot`) plus Tor health, with a 🔄 Refresh button (`st:refresh`).

## Anna's Archive searching (data_fetcher.annas_search_books)

- Tries up to 2 candidate domains via Tor, building URLs with `build_annas_search_url(domain, query, preferred_format)` (`q=` URL-encoded, plus `ext=` for PDF/EPUB/MOBI).
- Parses `/md5/<32hex>` result cards (older `/books/<id>-<slug>` cards are a fallback), filters by format, then dedupes.
- **Never bypass anti-bot protection.** If a domain returns 403/429/503 or a DDoS-Guard/Cloudflare challenge page (`is_challenge_page`), the result status is `protected` and the bot surfaces the official search URL button (`🌐 Search on Anna's Archive (<live_domain>)`) instead of trying to get past the challenge. Downloads on Anna's Archive are login-gated; results are link-only.

## LibGen searching and downloads (data_fetcher.libgen_search_books)

- Tries mirrors from `domain_resolver.get_libgen_domains()` in ranked order; a mirror that fails (error, non-200, or challenge) is demoted via `mark_domain_failed("libgen", domain)` and the next mirror is tried.
- On the working mirror it fetches BOTH `topics[]=l` (non-fiction) and `topics[]=f` (fiction) with `objects[]=f`, `res=50`.
- CRITICAL GOTCHA (verified 2026-09-01): the search **MUST send the columns as one comma-joined param `columns[]=t,a`**. Sending two separate `columns[]` params silently breaks title search on libgen.li.
- Row parsing must NOT drop format variants by title: parse every row, filter by the preferred format FIRST, then dedupe with `ranking.dedupe_books` (by md5, else title+author+extension+source). (Dropping by title during parsing used to lose the PDF row when an EPUB row for the same title came first.)
- Downloads: `download_book` dispatches LibGen books to `download_libgen_book`, which tries the book's `libgen_domain` first, then resolver fallbacks: `ads.php?md5=` → `get.php?md5=...&key=...` → stream directly to `BOOKS_DIR` (default `/mnt/HDD_WD/Media/Books`) with a hidden `.archivia_<key>.part` atomic rename and filename collision avoidance. `MAX_DOWNLOAD_BYTES` defaults to 2 GB (disk save cap); files `<= MAX_TELEGRAM_BYTES` (50 MB standard Bot API, or 2 GB when `TELEGRAM_API_BASE_URL` is configured) are also attached in Telegram (kept permanently on disk; never deleted after sending). Files `> MAX_TELEGRAM_BYTES` display a `💾 N` button and save straight to `BOOKS_DIR`. Direct `download_url` books (Gutendex EPUB/MOBI) stream via the direct session the same way.

## Gutendex and Open Library

- `gutendex_search_books`: direct GET `https://gutendex.com/books?search=...`; picks EPUB (`application/epub+zip`), then MOBI (`application/x-mobipocket-ebook`), then HTML for `ALL`; `PDF` preference returns empty cleanly (Gutenberg serves no PDF). Downloadable only for EPUB/MOBI.
- `openlibrary_search_books`: direct GET `https://openlibrary.org/search.json` (`limit=15`, fixed `fields=`); catalog entries only (`extension=''`, `downloadable=False`, `url=https://openlibrary.org<key>`). Shown after the primary results, or alone (with a LibGen/Anna's status note) when no downloadable results exist; appended only when primary results number fewer than 5, labeled `🏛 Open Library (catalog)`.

## Ranking (ranking.py)

Pure functions, heavily unit-tested: `normalize_text` (NFKD, accent/case-insensitive), `tokenize`, `extract_year` (1000–2099), `relevance_score` (ISBN exact match +120; exact title +100 / prefix +70 / substring +55; token coverage in title + author; small downloadable/year/author tie-breakers), `sort_results` (`relevance` or `newest`, never mutates input), `dedupe_books`.

## Profile / preferences (profile_store.py)

- SQLite `profiles.db`: `profiles(user_id, format, updated_at)` plus migrated `sort_by TEXT NOT NULL DEFAULT 'relevance'` (idempotent `PRAGMA table_info` migration in `_connect`, so legacy DBs upgrade in place). All functions accept `db_path=None` for tests with temp DBs.
- `VALID_FORMATS = [ALL, PDF, EPUB, MOBI]`, `VALID_SORTS = [relevance, newest]`; invalid values raise `ValueError`.
- `/profile` inline keyboard: format row (`📚 ALL`, `📄 PDF`, `📖 EPUB`, `📱 MOBI`, current marked ✅), sort row (`🎯 Relevance`, `📅 Newest`), and `🔄 Reset defaults` (sets ALL + relevance). `clear(user_id)` deletes the row; the ALL button is the in-UI way back to unfiltered results — users must never get stuck in a format loop.
- Before the first search, a user with no profile is asked to pick a format; the pending query is stored in `context.user_data['pending_query']` and runs automatically once they pick (`fmt:<FMT>` callback).

## Bot UI / callbacks (bot.py)

- 100% HTML parse mode (see Stack). `render_search_page(state, page)` is a pure helper guaranteeing `<= 3900` chars (titles/URLs truncated adaptively), 5 per page, compact `⬇️ N` download buttons (`dl:<sid>:<idx>`, ≤5 per row), nav + sort toggle (`pg:<sid>:<page>`, `so:<sid>:<mode>`, `noop`), and the Anna's Archive URL-button row.
- Searches live in `context.user_data['searches']` (OrderedDict, capped at 10, 6-char hex sid) so buttons on older messages still resolve to the right book.
- Single `query.answer()` per callback: the dispatcher never answers unconditionally; each specific handler answers exactly once. Callback families: `fmt:`, `srt:`, `pg:`, `so:`, `dl:`, `st:refresh`, `reset:defaults`, `noop`.
- Logging silences `httpx`/`httpcore` to WARNING immediately after `basicConfig` so bot tokens cannot leak via request URLs.

## Systemd service

Unit: `/etc/systemd/system/archivia.service` (User=ivanms, WorkingDirectory `/srv/web-apps/archivia`, After=tor.service). Manage with `sudo systemctl restart archivia`; logs via `journalctl -u archivia -f`.

GOTCHA: Python 3.14 removed auto-creation of the default asyncio event loop, which breaks PTB 21.x `run_polling()`. `bot.py` creates/sets a loop before `run_polling()` — keep that (single top-level `import asyncio`).

## Tests

```bash
./venv/bin/python -m unittest discover -s tests -v
```

`tests/test_archivia.py` covers domain parsing/blocklist, ranking/dedupe, profile migration, LibGen parsing/filter-before-dedupe, challenge detection, and bot rendering (HTML escaping, pagination, single-answer callbacks, log silencing) — all offline with mocks.

- Restarting the bot mid-poll is safe but may drop an in-flight update.
- Educational-purpose project: respect copyright / ToS.
