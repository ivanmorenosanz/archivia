# Archivia 📚

**Archivia** is a Telegram bot to search and download books by title, author, or ISBN. It queries multiple catalogs concurrently — LibGen, Anna's Archive, forcoder.net, Project Gutenberg (via Gutendex), and Open Library — ranks downloadable results by relevance, and sends LibGen/Gutenberg files directly as Telegram documents.

## Features

- 🔍 **Search concurrently** across LibGen (non-fiction + fiction), Anna's Archive, forcoder.net, Gutendex, and Open Library.
- 💻 **forcoder.net** (`data_fetcher.forcoder_search_books`): searches the Cloudflare-fronted WordPress catalog via the shared FlareSolverr instance (session-reusing, direct egress with an empty per-request proxy so Tor isn't blocked), parses search cards into title/year/formats/size/ISBN results, filters out video courses and non-book posts, and returns **link-only** results (`💻 forcoder.net`) because download links require a browser captcha. Every results message also gets a `💻 Search on forcoder.net` URL button.
- 🗂 **Local offline catalog** (`local_catalog.py`): a lightweight SQLite + FTS5 database (`CATALOG_DB`, default `/mnt/HDD_WD/archivia/catalog.db`) built from official Anna's Archive AAC metadata dumps (`zlib3_records`, `libgenli_records`, ...). Import with `./venv/bin/python import_catalog.py /mnt/HDD_WD/archivia/dumps/*.zst --formats pdf,epub,mobi --langs en,es` — dumps (`.jsonl`, `.jsonl.gz`, `.jsonl.zst`) are streamed line-by-line at low constant memory, never loaded whole into RAM. Local hits (`🗂 Anna's Catalog`) merge into search results (deduped by MD5, LibGen preferred) and download via LibGen by MD5 when mirrored. With no catalog imported, search is unaffected (zero overhead) and `/status` shows `not imported yet`.
- 🎯 **Relevance ranking** (`ranking.py`): exact-title, ISBN, and token-coverage scoring with a newest-first tie-break, plus a `📅 Newest` sort mode. Title/author are normalized accent- and case-insensitively.
- 📄 **Per-user profile** (`/profile`): preferred format (`ALL` / `PDF` / `EPUB` / `MOBI`) and sort order (`relevance` / `newest`), stored in SQLite (`profiles.db`). First-time users pick a format before their first search, and that search then runs automatically.
- 📑 **Pagination**: 5 results per page with ◀️/▶️ navigation, compact ⬇️ download buttons, a sort toggle, and a guaranteed message-length budget. Tapping a button on an older search message still downloads the correct book (searches are keyed by a short session id, capped at 10).
- 🌐 **Dynamic domain discovery** (`domain_resolver.py`): Anna's Archive domains are discovered from English Wikipedia plus open-slum.org status pages, LibGen mirrors likewise from open-slum.org, merged with `ANNAS_DOMAINS` / `LIBGEN_DOMAINS` environment overrides and built-in defaults, ranked by reported status (`UP` > `DEGRADED` > `PROTECTED` > `UNKNOWN` > `DOWN`), demoting mirrors that recently failed. Results are cached for `DOMAIN_CACHE_TTL` seconds (default 6 hours, thread-safe). Anna's Archive's current official domains include `annas-archive.pk`, `annas-archive.gd`, and `annas-archive.gl`.
- 📡 **/status**: live snapshot of discovered Anna's Archive and LibGen domains with statuses, discovery sources, and Tor health, with a 🔄 Refresh button.
- ⬇️ **Direct downloads & library saving**: Every downloaded book (LibGen over Tor or Gutenberg EPUB/MOBI over direct HTTPS) is saved permanently to `BOOKS_DIR` (default `/mnt/HDD_WD/Media/Books`, up to `MAX_DOWNLOAD_BYTES` = 2 GB, atomic `.part` rename with collision avoidance). Files up to `MAX_TELEGRAM_BYTES` (50 MB on the standard Telegram Bot API, or up to 2 GB if `TELEGRAM_API_BASE_URL` points to a local Bot API server) are also attached directly in Telegram; larger files (`💾 N` button) save straight to `BOOKS_DIR` and confirm the saved path in chat. Anna's Archive results link to the official search/book pages — if an official domain is behind a DDoS-Guard challenge the bot never attempts a bypass and instead shows a `🌐 Search on Anna's Archive (<domain>)` button to the live official search URL.

> ⚠️ `annas-archive.is` (and `.cc` / `.su`) are **phishing clones**, not official Anna's Archive domains. Archivia blocklists them in `domain_resolver.PHISHING_BLOCKLIST` and never contacts or links to them.

## Commands

- `/start`, `/help` — welcome message with your active profile
- `/profile` — choose format and sort order (including `📚 ALL` and `🔄 Reset defaults`)
- `/status` — live domain discovery and Tor status
- Any plain text message — search for a title, author, or ISBN

## Setup

1. Clone the repository:
   ```bash
   git clone https://github.com/ivanmorenosanz/archivia.git
   cd archivia
   ```

2. Create a virtual environment and install dependencies:
   ```bash
   python3 -m venv venv
   ./venv/bin/pip install -r requirements.txt
   ```

3. Configure the bot:
   - Create a `.env` file next to `bot.py` (never commit it):
     ```env
     BOT_TOKEN=your_bot_token_here
     ```
   - Optional overrides:
     ```env
     TOR_PROXY=socks5h://127.0.0.1:9050
     ANNAS_DOMAINS=annas-archive.pk,annas-archive.gd
     LIBGEN_DOMAINS=libgen.li,libgen.gl
     DOMAIN_CACHE_TTL=21600
      CATALOG_DB=/mnt/HDD_WD/archivia/catalog.db
     FORCODER_BASE_URL=https://forcoder.net
     FLARE_SOLVERR_URL=http://127.0.0.1:8191/v1
     FLARE_SOLVERR_TIMEOUT_MS=45000
     ```

4. Tor is required for Anna's Archive and LibGen traffic from networks that block those domains:
   ```bash
   sudo apt-get install -y tor
   ss -tlnp | grep 9050
   curl --socks5-hostname 127.0.0.1:9050 https://check.torproject.org/api/ip
   ```

5. Run the bot:
   ```bash
   ./venv/bin/python bot.py
   ```

6. Tests (no network needed):
   ```bash
   ./venv/bin/python -m unittest discover -s tests -v
   ```

## Architecture

| Module | Role |
|---|---|
| `bot.py` | Telegram handlers, HTML rendering, pagination, profile/status UI |
| `config.py` | `.env` loading and shared constants |
| `domain_resolver.py` | Dynamic Anna's Archive / LibGen domain discovery, status ranking, phishing blocklist |
| `data_fetcher.py` | LibGen, Anna's Archive, forcoder.net (via FlareSolverr), Gutendex, and Open Library search + file downloads (thread-local Tor/direct sessions, explicit timeouts) |
| `ranking.py` | Pure relevance scoring, sorting, and deduplication |
| `profile_store.py` | Per-user format/sort persistence in SQLite |
| `local_catalog.py` | Offline Anna's Archive metadata catalog: SQLite + FTS5 (external-content over `books`), streaming `.jsonl`/`.gz`/`.zst` importer, ISBN/FTS search |
| `import_catalog.py` | CLI wrapper to import AAC dumps into `CATALOG_DB` (`--formats`, `--langs`, `--batch-size`, `--limit`, `--stats`) |

## Requirements

- Python 3.11+ (developed on 3.14; `bot.py` sets up the event loop explicitly)
- Telegram Bot Token (from @BotFather)
- Tor (`127.0.0.1:9050`) for blocked domains

## Disclaimer

This bot is for educational purposes only. Please respect copyright laws and the terms of service of the sites it searches.
