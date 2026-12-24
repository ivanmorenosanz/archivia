# Archivia — Telegram Book Search Bot — Project Context

Read this before working on the repo.

## What it is

**Archivia** is a Telegram bot to search books by title/author/ISBN and download them. Every search runs concurrently against LibGen, Anna's Archive, forcoder.net (link-only), ebook-hunter.org, OceanofPDF, scanlibs.com, coderprog.com, Free Magazines (freemagazines.top), GetComics (getcomics.org), Project Gutenberg (Gutendex), and Open Library (catalog-only). Results are relevance-ranked and paginated (5 per page). Runs 24/7 as systemd unit `archivia`.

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
- Downloads: `download_book` dispatches LibGen books to `download_libgen_book`, which tries the book's `libgen_domain` first, then resolver fallbacks: `ads.php?md5=` → `get.php?md5=...&key=...` → stream directly to `BOOKS_DIR` (default `/mnt/HDD_WD/Media/Books`) with a hidden `.archivia_<key>.part` atomic rename and filename collision avoidance. Each mirror's resolved URL is actually streamed; if the file CDN fails (seen: HTTP 500/502 from `libgen.bz`/`libgen.vg`/`cdn5.booksdl.lc` while `libgen.li` worked), the loop moves on to the next mirror and only raises after all mirrors fail (`All LibGen mirrors failed…`). `MAX_DOWNLOAD_BYTES` defaults to 2 GB (disk save cap); files `<= MAX_TELEGRAM_BYTES` (50 MB standard Bot API, or 2 GB when `TELEGRAM_API_BASE_URL` is configured) are also attached in Telegram (kept permanently on disk; never deleted after sending). Files `> MAX_TELEGRAM_BYTES` display a `💾 N` button and save straight to `BOOKS_DIR`. Direct `download_url` books (Gutendex EPUB/MOBI) stream via the direct session the same way.

## Gutendex and Open Library

- `gutendex_search_books`: direct GET `https://gutendex.com/books?search=...`; picks EPUB (`application/epub+zip`), then MOBI (`application/x-mobipocket-ebook`), then HTML for `ALL`; `PDF` preference returns empty cleanly (Gutenberg serves no PDF). Downloadable only for EPUB/MOBI.
- `openlibrary_search_books`: direct GET `https://openlibrary.org/search.json` (`limit=15`, fixed `fields=`); catalog entries only (`extension=''`, `downloadable=False`, `url=https://openlibrary.org<key>`). Shown after the primary results, or alone (with a LibGen/Anna's status note) when no downloadable results exist; appended only when primary results number fewer than 5, labeled `🏛 Open Library (catalog)`.

## Local offline catalog (local_catalog.py / import_catalog.py)

- SQLite + FTS5 catalog at `CATALOG_DB` (config, default `/mnt/HDD_WD/archivia/catalog.db`) over official Anna's Archive AAC dumps (`zlib3_records`, `libgenli_records`, `aa_derived_mirror_metadata`, ...). Tables: `books` (md5 PK), `book_isbns`, `catalog_meta` (`updated_at`, `imported_files`, `last_imported_file`), and `books_fts` as an **external-content** FTS5 table (`content='books'`, `tokenize='unicode61 remove_diacritics 2'`) kept in sync by insert/update/delete triggers; WAL + `synchronous=NORMAL`.
- `extract_aac_record(obj)` is pure: accepts wrapped `{"aacid": "aacid__<collection>__...", "metadata": {...}}` or flat dicts; MD5 from `md5`/`md5_reported`/`file_unified_data.md5` (valid 32-hex or the record is skipped, as is any title-less record); author lists join with `, `; year 1000–2099 else 0; extension uppercased/dot-stripped; ISBNs cleaned/deduped from `isbns`/`isbn`/`isbn13`/`isbn10`/`identifier`.
- Streaming import only — never load a dump into RAM: `.zst` pipes through `zstd -dc -- <path>`, `.gz` via `gzip.open(..., errors="replace")`, plain text otherwise. `import_dump_file` upserts in batches (default 5000), skips malformed lines, optionally filters `--formats`/`--langs` (`en` matches `en`/`eng`/`english`). CLI: `./venv/bin/python import_catalog.py dumps/*.zst --formats pdf,epub,mobi --langs en,es [--db PATH] [--limit N] [--stats]`.
- `search_local_catalog(query, preferred_format)`: if the DB file does not exist it returns `{"results": [], "status": "empty"}` immediately (zero overhead — safe before any import). ISBN queries hit `book_isbns` exactly; other queries build a sanitized FTS5 query (each token double-quoted so `C++`, `O'Reilly`, colons cannot break FTS5 syntax), AND first with an OR fallback for >2 tokens, preferred-format filtering with an available-formats fallback note. Results are standard-shape with `source="annas_local"` and `url=https://<primary-annas-domain>/md5/<md5>`.
- Wiring: `bot._execute_search` runs the local search concurrently with the other sources and merges it into the primary results through `ranking.dedupe_books` (LibGen first, so a shared MD5 keeps the LibGen entry); badge `🗂 Anna's Catalog`. `/status` shows `🗂 Local catalog: N books (size)` or `not imported yet — run import_catalog.py`. `data_fetcher.download_book` dispatches `annas_local` + MD5 to `download_libgen_book` (LibGen mirror by MD5 first; the bot's error path surfaces the live Anna's `/md5/<md5>` link otherwise).

## forcoder.net (data_fetcher.forcoder_search_books)

- forcoder.net is a Cloudflare-fronted WordPress book/course catalog. Search is `GET https://forcoder.net/?s=<query>` (`build_forcoder_search_url`); cards are `article` elements with `h2.title a` and a `.front-view-content p` metadata line (`English | 2026 | ISBN: ... | 334 Pages | PDF, EPUB | 363 MB`).
- Fetched through the host's shared FlareSolverr API (`FLARE_SOLVERR_URL`, default `http://127.0.0.1:8191/v1`). CRITICAL: the existing FlareSolverr container sets `PROXY_URL=http://127.0.0.1:8118` (Privoxy→Tor) for Jackett, and Cloudflare blocks Tor exits for this site (challenge never solves). `_forcoder_fetch_html` uses a persistent FlareSolverr session `archivia-forcoder` created with `"proxy": {"url": ""}`, which overrides the env proxy per request/ session so only forcoder traffic egresses directly from the host; the session keeps `cf_clearance`, so the first request takes ~12s and later searches <1s. Do NOT change the shared container's `PROXY_URL` (would break Jackett indexers); do NOT remove the empty-proxy override.
- Parser `parse_forcoder_results(soup, page_url, preferred_format)`: skips video/course posts by requiring a recognized book format token (PDF/EPUB/MOBI/AZW3/...). `extension` joins the matched formats (e.g. `"PDF, EPUB"`); when the user has a preferred format (PDF/EPUB/MOBI/PDF+EPUB), only entries containing it are kept and `extension` shows the matched format(s). Extracts metadata year, ISBN/ISBNs, format list, size (`size_bytes` via `parse_size_bytes`), and detail-page URL. No author is available in search cards.
- Results are **link-only** (`source="forcoder"`, `downloadable=False`): detail-page download links require a browser captcha ("Resolve the captcha to access the links!"), which the bot never attempts to solve. Clicking the title opens the book page. Every results message has a `💻 Search on forcoder.net` URL button appended after the Anna's Archive button.
- Status handling: FlareSolverr connection failure / HTTP error → `unavailable`; unsolved challenge / "timeout after" → `protected` (no retry loop). `_forcoder_fetch_html` retries once with a fresh session when FlareSolverr restarted or dropped the session. Empty results add "forcoder.net protected by Cloudflare" / "forcoder.net unreachable" to the note.

## Megathread sources + DoH proxy + captcha solver

Added from the r/Piracy books megathread (2025 snapshot). New sources are implemented in `data_fetcher.py` alongside the old ones and merged into `bot._execute_search` (`_EXTRA_SOURCE_LABELS` drives notes/status rendering).

- **Shared FlareSolverr helpers** (`data_fetcher._flare_get_solution` / `_flare_fetch_html` / `_session_from_solution`): generic successor to the forcoder-specific helpers. Per-session persistent sessions (`archivia-<site>`), per-session locks (different sites run concurrently), and the proxy is fixed at session creation (`_FLARE_SESSION_PROXY`) — changing it recreates the session. Cloudflare challenge pages raise `FlareBlocked`. `_session_from_solution` replays FlareSolverr's `cf_clearance` cookies + UA into a `requests.Session` so AJAX/POST steps can be done directly.
- **DoH proxy** (`doh_proxy.py`): this host's ISP transparently hijacks DNS for several megathread domains (oceanofpdf.com, pdfdrive.to, pdfroom.com, downmagaz.net, ...) returning `212.128.117.23` (court block page); plain DNS to 1.1.1.1/9.9.9.9 is hijacked too, but DoH to `dns.google` works. `doh_proxy` starts a tiny localhost HTTP proxy (`CONNECT` + absolute-URI) that resolves hostnames via DoH (with OS fallback + 30 min cache) and is handed to the OceanofPDF FlareSolverr session as its per-session proxy (FlareSolverr runs `--network host`, so `127.0.0.1:<port>` reaches us). `doh_proxy.proxies()` is available for direct `requests` calls to blocked domains. `DOH_ENABLED=0` disables it.
- **Captcha solver** (`captcha_solver.py`): optional 2Captcha-compatible client (`CAPTCHA_SOLVER_API_KEY`, `CAPTCHA_SOLVER_URL`, `CAPTCHA_SOLVER_TIMEOUT`). Supports `solve_hcaptcha`, `solve_recaptcha_v2`, `solve_turnstile`. When no key is set, captcha-gated downloads raise `CaptchaBlockedError` (subclass of `DownloadError`) — and `download_book` then **automatically falls back** to a downloadable copy: `_download_captcha_source_with_fallback` catches `CaptchaBlockedError`, calls `_find_fallback_book` (strips parentheticals/stopwords from the title, searches LibGen + local catalog by cleaned title and ISBN, matches candidates by title-token signature `_matches_fallback_title` — >=80% of query tokens for 3+ token titles), and streams it via `download_libgen_book`. On success it sets `book["fallback_note"/"fallback_source"/"fallback_title"/"fallback_md5"]`, which the bot shows in the saved-file caption. If no matching fallback exists the original `CaptchaBlockedError` propagates (message tells the user about `CAPTCHA_SOLVER_API_KEY` + book page link). `/status` shows whether the solver is configured.
- **hCaptcha on tiny-files is not locally solvable** (verified 2026-12-24): clicking the checkbox with a headed Chromium in the FlareSolverr container (after stripping the site's click-hijack overlay `[donto]/[znid]`) always yields a randomized hCaptcha visual challenge ("Drag the letter…", "Click on the letter that is part of this group: …"), and the server validates tokens with hCaptcha's siteverify (`invalid-input-response`). Do not attempt to bypass this with browser automation; use the `CAPTCHA_SOLVER_API_KEY` route or the LibGen fallback.
- **ebook-hunter.org** (`ebookhunter_search_books`, `parse_ebookhunter_results`): direct GET `https://ebook-hunter.org/search/?keyword=<q>`; cards are `article.index_box` with `.index_box_title a` and `.index_box_info` (`epub | eng | 2025-03-18 | Author: X`; author suffix is stripped from the title). Download: detail page `.download-block a[href]` → `tiny-files.com` → `_download_tiny_files` parses the `op=download2` form, solves `.h-captcha[data-sitekey]` (or `.g-recaptcha`) via `captcha_solver`, POSTs `h-captcha-response`/`g-recaptcha-response` and follows the returned redirect/JS link. No solver key → `CaptchaBlockedError` (which triggers the LibGen/local fallback in `download_book`).
- **OceanofPDF** (`oceanofpdf_search_books`, `parse_oceanofpdf_results`): Cloudflare-fronted; GET `https://oceanofpdf.com/?s=<q>` via FlareSolverr session `archivia-oceanofpdf` using `proxy=doh_proxy.proxy_url()`. Cards are `article` with `h2.entry-title a[href]`, `time`, and `.postmetainfo` (`Author: ... Language: ... Genre: ...`). Download: detail form `form[action*=Fetching_Resource.php]` (`id` + `filename`) → FlareSolverr `request.post` (same session cookies) → verification page embeds `var DOWNLOAD_URL = "https://fsN.oceanofpdf.com/...?md5=...&expires=..."` (the 4-char human code is JS-only) → stream directly from `fsN.oceanofpdf.com` (resolves normally; no captcha).
- **scanlibs.com / coderprog.com** (`scanlibs_search_books`, `coderprog_search_books`): same WordPress theme as forcoder; search via FlareSolverr and reuses `parse_forcoder_results` (set `source` + `downloadable=True`). Download (`download_wp_captcha_book`): FlareSolverr detail page → replay cookies → read `input[name=csrf_token]`, `input[name=token_timestamp]`, `const postId`, `.h-captcha[data-sitekey]` → `captcha_solver.solve_hcaptcha` → POST `wp-admin/admin-ajax.php` with `action=captcha&post_id=..&token=..&csrf_token=..&token_timestamp=..` + `X-Requested-With`/`Referer`/`Origin` headers (required; without them the site says "Invalid CSRF token data") → response JSON `html` holds the download links → stream the link matching the book's format.
- **freemagazines.top** (`freemagazines_search_books`, `parse_freemagazines_results`): direct GET `https://freemagazines.top/?s=<q>`; cards `article h2.entry-title a`; extension PDF (excluded when the user's preferred format has no PDF). Download: detail page → anchor containing `easyupload.us/.../preview` → GET preview → `<meta name="csrf-token">` → POST `https://easyupload.us/<id>/download/create` with `X-CSRF-TOKEN` + `_token` → JSON `download_link` (direct PDF) → stream. No captcha.
- **getcomics.org** (`getcomics_search_books`, `parse_getcomics_results`): direct GET `https://getcomics.org/?s=<q>`; cards `article .post-title a`, `.post-excerpt` carries `Year : YYYY | Size : N MB`. Download: detail page → prefer the `/dls/` anchor labelled "DOWNLOAD NOW" → GET with `Referer` and `allow_redirects=False` → `Location` (e.g. `https://fs3.comicfiles.ru/...cbz`) is the direct file; extension comes from that URL. No captcha.
- Not added (unreachable/dead/closed as of 2026-12-24): pdfroom.com ("search engine has closed"), pdfdrive.to (Cloudflare 522), pdfstop.com (520), downmagaz.net (downloads via novafile with reCAPTCHA), pdfmagazines.club (empty template), Z-Library/Sci-Hub (login/paper lookup), NovelBuddy (reading only), ReadComicOnline (DNS fails).

## Networking — DoH, FlareSolverr, captcha solver

- ISP DNS hijack: oceanofpdf.com/pdfdrive.to/pdfroom.com/pdfstop.com/downmagaz.net/pdfmagazines.club resolve to the court block page; DoH via `doh_proxy.resolve_host` returns real Cloudflare IPs and the IPs are reachable.
- FlareSolverr container is `--network host` with `PROXY_URL=http://127.0.0.1:8118` (Privoxy→Tor) for Jackett (see forcoder section). Never change the container's global `PROXY_URL`. Per-session `"proxy": {"url": ""}` (direct) or `"proxy": {"url": "http://127.0.0.1:<doh_proxy port>"}` overrides it for that session only.
- `captcha_solver` uses the 2captcha.com protocol (`/in.php`, `/res.php`, `json=1`); tests mock its `_http_post`/`_http_get_json`.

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

`tests/test_archivia.py` covers domain parsing/blocklist, ranking/dedupe, profile migration, LibGen parsing/filter-before-dedupe, challenge detection, bot rendering (HTML escaping, pagination, single-answer callbacks, log silencing), the local catalog (AAC record extraction, plain/`.gz`/`.zst` streaming import with format/language filters, FTS5/ISBN search incl. punctuation and format fallback, `annas_local` download dispatch, bot badge/merge/​status), the megathread sources (`doh_proxy` resolution/caching/local server, `captcha_solver` submit/poll/timeout, ebook-hunter/tiny-files hCaptcha form, OceanofPDF forms + signed URL extraction, Free Magazines/easyupload CSRF flow, GetComics `/dls/` redirect, scanlibs/coderprog search + admin-ajax captcha flow, download dispatch, source badges/status notes, a bot merge flow), and the captcha fallback / LibGen mirror retry (title-token matching, fallback selection, fallback caption, retry across mirrors) — all offline with mocks and temp DBs.

- Restarting the bot mid-poll is safe but may drop an in-flight update.
- Educational-purpose project: respect copyright / ToS.
