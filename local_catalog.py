"""Local offline Anna's Archive metadata catalog (SQLite + FTS5).

Lightweight, low-RAM catalog over the official Anna's Archive AAC
metadata dumps (`zlib3_records`, `libgenli_records`,
`aa_derived_mirror_metadata`, ...). Dumps are streamed line-by-line
(never loaded whole into RAM); ``.jsonl.zst`` files are decompressed
via a `zstd -dc` subprocess pipe.

Search is read-only and zero-overhead when the DB does not exist yet:
``search_local_catalog`` returns ``{"results": [], "status": "empty"}``
immediately without touching the filesystem further.

Books found here carry ``source="annas_local"`` and an MD5, so
``data_fetcher.download_book`` can dispatch them to the LibGen MD5
download path when LibGen mirrors the same file, falling back (in the
bot UI) to the live Anna's Archive ``/md5/<md5>`` page link otherwise.
"""
import gzip
import io
import json
import logging
import os
import re
import sqlite3
import subprocess
from datetime import datetime, timezone

import config
import domain_resolver

logger = logging.getLogger(__name__)

_MD5_RE = re.compile(r"^[0-9a-f]{32}$")
_ISBN13_RE = re.compile(r"^97[89][0-9]{10}$")
_ISBN10_RE = re.compile(r"^[0-9]{9}[0-9X]$")
_ISBN_SEARCH_RE = re.compile(r"97[89][0-9]{10}|[0-9]{9}[0-9X]")
_FTS_TOKEN_RE = re.compile(r"[^\W_]+(?:'[^\W_]+)*", re.UNICODE)
_YEAR_RE = re.compile(r"\d{4}")
# Mirrors data_fetcher.extract_isbn (kept local so this module stays
# lightweight and import-order free; data_fetcher does not import us).
_ISBN_FULL_RE = re.compile(r"^(?:isbn(?:[\s:-]*1[03])?[\s:-]*)?([0-9][0-9\-\s]{8,16}[0-9Xx])$", re.I)

_BOOK_SELECT = (
    "SELECT b.md5 AS md5, b.title AS title, b.author AS author, b.year AS year, "
    "b.extension AS extension, b.filesize AS filesize, b.language AS language, "
    "b.collection AS collection, "
    "(SELECT GROUP_CONCAT(isbn) FROM (SELECT isbn FROM book_isbns WHERE md5 = b.md5 ORDER BY isbn)) AS isbns_csv "
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS books (
    md5 TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    year INTEGER NOT NULL DEFAULT 0,
    extension TEXT NOT NULL DEFAULT '',
    filesize INTEGER NOT NULL DEFAULT 0,
    language TEXT NOT NULL DEFAULT '',
    collection TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS book_isbns (
    isbn TEXT NOT NULL,
    md5 TEXT NOT NULL,
    PRIMARY KEY (isbn, md5)
);
CREATE INDEX IF NOT EXISTS idx_book_isbns_isbn ON book_isbns(isbn);
CREATE TABLE IF NOT EXISTS catalog_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS books_fts USING fts5(
    title, author,
    content='books',
    content_rowid='rowid',
    tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS books_ai AFTER INSERT ON books BEGIN
    INSERT INTO books_fts(rowid, title, author) VALUES (new.rowid, new.title, new.author);
END;
CREATE TRIGGER IF NOT EXISTS books_ad AFTER DELETE ON books BEGIN
    INSERT INTO books_fts(books_fts, rowid, title, author) VALUES('delete', old.rowid, old.title, old.author);
END;
CREATE TRIGGER IF NOT EXISTS books_au AFTER UPDATE ON books BEGIN
    INSERT INTO books_fts(books_fts, rowid, title, author) VALUES('delete', old.rowid, old.title, old.author);
    INSERT INTO books_fts(rowid, title, author) VALUES (new.rowid, new.title, new.author);
END;
"""

_UPSERT_BOOK = """
INSERT INTO books (md5, title, author, year, extension, filesize, language, collection)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(md5) DO UPDATE SET
    title = excluded.title,
    author = excluded.author,
    year = excluded.year,
    extension = excluded.extension,
    filesize = excluded.filesize,
    language = excluded.language,
    collection = excluded.collection
"""


def _resolve_db_path(db_path=None) -> str:
    return str(db_path or getattr(config, "CATALOG_DB", "/mnt/HDD_WD/archivia/catalog.db"))


def _connect(db_path=None, init=False):
    path = _resolve_db_path(db_path)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    if init:
        _init_schema(conn)
    return conn


def _init_schema(conn) -> None:
    conn.executescript(_SCHEMA)
    conn.commit()


def init_schema(db_path=None):
    """Create (if needed) the catalog schema at db_path. Returns the path."""
    conn = _connect(db_path, init=True)
    try:
        return _resolve_db_path(db_path)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Record parsing
# ---------------------------------------------------------------------------

def _clean_md5(value):
    if value is None:
        return None
    cleaned = str(value).strip().lower()
    return cleaned if _MD5_RE.match(cleaned) else None


def _first_value(sources, keys):
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key in keys:
            if key in src and src[key] is not None:
                return src[key]
    return None


def _as_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return ""
    return str(value).strip()


def _author_to_str(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        parts = []
        for item in value:
            text = _author_to_str(item)
            if text:
                parts.append(text)
        return ", ".join(parts)
    if isinstance(value, dict):
        for key in ("name", "author", "Author", "title"):
            if value.get(key):
                return _author_to_str(value[key])
        return ""
    return _as_text(value)


def _extract_year(value) -> int:
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value if 1000 <= value <= 2099 else 0
    if isinstance(value, float):
        value = int(value)
        return value if 1000 <= value <= 2099 else 0
    for match in _YEAR_RE.findall(str(value)):
        year = int(match)
        if 1000 <= year <= 2099:
            return year
    return 0


def _extract_extension(value) -> str:
    text = _as_text(value)
    if not text:
        return ""
    if "/" in text:  # MIME type such as application/pdf
        text = text.rsplit("/", 1)[-1]
    text = text.lstrip(".").strip().upper()
    match = re.match(r"[A-Z0-9]+", text)
    return match.group(0) if match else ""


def _extract_filesize(value) -> int:
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value if value > 0 else 0
    if isinstance(value, float):
        return int(value) if value > 0 else 0
    text = str(value).strip().replace(",", "").replace(" ", "")
    if not text:
        return 0
    try:
        number = int(text)
        return number if number > 0 else 0
    except ValueError:
        pass
    match = re.match(r"^([\d.]+)(B|KB|MB|GB|TB)?$", text, re.I)
    if not match:
        return 0
    try:
        number = float(match.group(1))
    except ValueError:
        return 0
    unit = (match.group(2) or "B").upper()
    mult = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4}[unit]
    return int(number * mult) if number > 0 else 0


def _clean_isbn_token(text) -> list:
    cleaned = re.sub(r"[-\s]", "", str(text or "")).upper()
    if _ISBN13_RE.match(cleaned) or _ISBN10_RE.match(cleaned):
        return [cleaned]
    return [m.group(0) for m in _ISBN_SEARCH_RE.finditer(cleaned)]


def _collect_isbns(value, out, seen) -> None:
    if value is None:
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _collect_isbns(item, out, seen)
        return
    if isinstance(value, dict):
        for item in value.values():
            _collect_isbns(item, out, seen)
        return
    for part in re.split(r"[,;]", str(value)):
        for isbn in _clean_isbn_token(part):
            if isbn not in seen:
                seen.add(isbn)
                out.append(isbn)


def extract_aac_record(obj: dict) -> dict | None:
    """Parse one AAC dump record (wrapped or flat) into a catalog row.

    Returns None when there is no valid 32-hex MD5 or no title.
    """
    if not isinstance(obj, dict):
        return None
    metadata = obj.get("metadata")
    data = metadata if isinstance(metadata, dict) and metadata else obj
    sources = [data] if data is obj else [data, obj]

    # Collection from aacid, e.g. aacid__zlib3_records__2024... -> zlib3_records
    collection = ""
    aacid = _as_text(_first_value(sources, ("aacid",)))
    if aacid:
        parts = aacid.split("__")
        if len(parts) >= 3 and parts[0] == "aacid" and parts[1].strip():
            collection = parts[1].strip()
    if not collection:
        collection = _as_text(_first_value(sources, ("collection", "Collection")))

    md5 = None
    for key in ("md5", "md5_reported"):
        md5 = _clean_md5(_first_value(sources, (key,)))
        if md5:
            break
    if not md5:
        for src in sources:
            nested = src.get("file_unified_data") if isinstance(src, dict) else None
            if isinstance(nested, dict):
                md5 = _clean_md5(nested.get("md5"))
                if md5:
                    break
    if not md5:
        return None

    title = _as_text(_first_value(sources, ("title", "Title")))
    if not title:
        return None

    author = ""
    for key in ("author", "Author", "authors"):
        author = _author_to_str(_first_value(sources, (key,)))
        if author:
            break

    year = 0
    for key in ("year", "Year", "date"):
        year = _extract_year(_first_value(sources, (key,)))
        if year:
            break

    extension = _extract_extension(_first_value(sources, ("extension", "Extension", "format")))

    filesize = 0
    for key in ("filesize", "filesize_reported", "size"):
        filesize = _extract_filesize(_first_value(sources, (key,)))
        if filesize:
            break

    language = _as_text(_first_value(sources, ("language", "Language", "lang"))).lower()

    isbns = []
    seen = set()
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key in ("isbns", "isbn", "isbn13", "isbn10", "identifier", "Identifier"):
            if key in src:
                _collect_isbns(src[key], isbns, seen)

    return {
        "md5": md5,
        "title": title,
        "author": author,
        "year": year,
        "extension": extension,
        "filesize": filesize,
        "language": language,
        "collection": collection,
        "isbns": isbns,
    }


# ---------------------------------------------------------------------------
# Streaming import
# ---------------------------------------------------------------------------

def iter_jsonl_lines(path: str):
    """Yield lines from a .jsonl / .jsonl.gz / .jsonl.zst file, streaming.

    `.zst` is decompressed through a `zstd -dc` subprocess pipe so the
    file is never loaded into RAM.
    """
    path_str = str(path)
    lower = path_str.lower()
    if lower.endswith(".zst"):
        proc = subprocess.Popen(
            ["zstd", "-dc", "--", path_str], stdout=subprocess.PIPE
        )
        stream = io.TextIOWrapper(proc.stdout, encoding="utf-8", errors="replace")
        try:
            for line in stream:
                yield line
        finally:
            try:
                stream.close()
            except Exception:
                pass
            if proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
            try:
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        return
    if lower.endswith(".gz"):
        with gzip.open(path_str, "rt", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                yield line
        return
    with open(path_str, "r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            yield line


def _normalize_formats(formats):
    if not formats:
        return None
    cleaned = {
        str(f).strip().upper().lstrip(".") for f in formats if str(f).strip().lstrip(".")
    }
    return cleaned or None


def _normalize_languages(languages):
    if not languages:
        return None
    cleaned = {str(lang).strip().lower() for lang in languages if str(lang).strip()}
    return cleaned or None


def _matches_language(language, wanted) -> bool:
    lang = str(language or "").strip().lower()
    if not lang:
        return False
    tokens = [tok for tok in re.split(r"[,;/\s]+", lang) if tok]
    # "en" matches "en", "eng", and "english" — NOT substrings like "french" or "chinese".
    return any(
        tok == pref or tok.startswith(pref) or pref.startswith(tok)
        for tok in tokens
        for pref in wanted
    )


def _flush_batch(conn, batch) -> None:
    if not batch:
        return
    with conn:
        conn.executemany(
            _UPSERT_BOOK,
            [
                (
                    r["md5"], r["title"], r["author"], r["year"], r["extension"],
                    r["filesize"], r["language"], r["collection"],
                )
                for r in batch
            ],
        )
        conn.executemany(
            "DELETE FROM book_isbns WHERE md5 = ?", [(r["md5"],) for r in batch]
        )
        isbn_rows = [
            (isbn, r["md5"]) for r in batch for isbn in r["isbns"]
        ]
        if isbn_rows:
            conn.executemany(
                "INSERT OR IGNORE INTO book_isbns (isbn, md5) VALUES (?, ?)", isbn_rows
            )


def import_dump_file(path: str, db_path: str | None = None, formats=None,
                     languages=None, batch_size: int = 5000, limit: int | None = None) -> dict:
    """Stream one dump file into the catalog. Returns seen/imported/skipped."""
    formats_norm = _normalize_formats(formats)
    languages_norm = _normalize_languages(languages)
    batch_size = max(1, int(batch_size or 5000))
    seen = 0
    imported = 0
    skipped = 0
    conn = _connect(db_path, init=True)
    try:
        batch = []
        for line in iter_jsonl_lines(path):
            if limit is not None and seen >= int(limit):
                break
            if not line or not line.strip():
                continue
            seen += 1
            try:
                obj = json.loads(line)
            except (ValueError, TypeError):
                skipped += 1
                continue
            record = extract_aac_record(obj)
            if record is None:
                skipped += 1
                continue
            if formats_norm is not None and record["extension"] not in formats_norm:
                skipped += 1
                continue
            if languages_norm is not None and not _matches_language(
                record["language"], languages_norm
            ):
                skipped += 1
                continue
            batch.append(record)
            imported += 1
            if len(batch) >= batch_size:
                _flush_batch(conn, batch)
                batch = []
        _flush_batch(conn, batch)

        now_iso = datetime.now(timezone.utc).isoformat()
        with conn:
            row = conn.execute(
                "SELECT value FROM catalog_meta WHERE key = 'imported_files'"
            ).fetchone()
            try:
                count = int(row[0]) if row else 0
            except (TypeError, ValueError):
                count = 0
            conn.executemany(
                "INSERT INTO catalog_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                [
                    ("updated_at", now_iso),
                    ("imported_files", str(count + 1)),
                    ("last_imported_file", str(path)),
                ],
            )
    finally:
        conn.close()
    return {"seen": seen, "imported": imported, "skipped": skipped}


# ---------------------------------------------------------------------------
# Query API
# ---------------------------------------------------------------------------

def get_catalog_stats(db_path: str | None = None) -> dict:
    path = _resolve_db_path(db_path)
    if not os.path.exists(path):
        return {"exists": False, "books": 0, "isbns": 0, "size_bytes": 0, "path": path}
    size_bytes = 0
    try:
        size_bytes = os.path.getsize(path)
    except OSError:
        size_bytes = 0
    books = 0
    isbns = 0
    try:
        conn = _connect(path)
        try:
            try:
                books = int(conn.execute("SELECT COUNT(*) FROM books").fetchone()[0])
            except sqlite3.Error:
                books = 0
            try:
                isbns = int(conn.execute("SELECT COUNT(*) FROM book_isbns").fetchone()[0])
            except sqlite3.Error:
                isbns = 0
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return {
        "exists": True,
        "books": books,
        "isbns": isbns,
        "size_bytes": size_bytes,
        "path": path,
    }


def _extract_isbn(query) -> str | None:
    """Local equivalent of data_fetcher.extract_isbn (no circular import)."""
    if not query:
        return None
    match = _ISBN_FULL_RE.match(str(query).strip())
    if not match:
        return None
    cleaned = re.sub(r"[-\s]", "", match.group(1)).upper()
    if len(cleaned) == 13 and cleaned.isdigit() and cleaned.startswith(("978", "979")):
        return cleaned
    if len(cleaned) == 10 and cleaned[:9].isdigit() and (cleaned[9].isdigit() or cleaned[9] == "X"):
        return cleaned
    return None


def _allowed_formats(preferred_format):
    fmt = str(preferred_format or "").strip().upper()
    if not fmt or fmt == "ALL":
        return None
    parts = [p.strip() for p in re.split(r"[+,/]", fmt) if p.strip()]
    return set(parts) if parts else None


def _human_size(num_bytes) -> str:
    value = float(num_bytes or 0)
    if value >= 1024 * 1024 * 1024:
        return f"{value / (1024 * 1024 * 1024):.2f} GB"
    if value >= 1024 * 1024:
        return f"{value / (1024 * 1024):.1f} MB"
    if value >= 1024:
        return f"{value / 1024:.1f} KB"
    return f"{int(value)} B"


def _fts_tokens(query) -> list:
    return _FTS_TOKEN_RE.findall(str(query or ""))


def _fts_expr(tokens, operator) -> str:
    return f" {operator} ".join(
        '"' + str(t).replace('"', '""') + '"' for t in tokens
    )


def _isbn_rows(conn, isbn, allowed, limit):
    sql = (
        _BOOK_SELECT
        + "FROM book_isbns i JOIN books b ON b.md5 = i.md5 WHERE i.isbn = ?"
    )
    params = [isbn]
    if allowed:
        placeholders = ", ".join("?" for _ in allowed)
        sql += f" AND b.extension IN ({placeholders})"
        params.extend(sorted(allowed))
    sql += " ORDER BY b.title LIMIT ?"
    params.append(int(limit))
    return conn.execute(sql, params).fetchall()


def _fts_rows(conn, expr, allowed, limit):
    sql = (
        _BOOK_SELECT
        + "FROM books_fts JOIN books b ON b.rowid = books_fts.rowid "
        + "WHERE books_fts MATCH ?"
    )
    params = [expr]
    if allowed:
        placeholders = ", ".join("?" for _ in allowed)
        sql += f" AND b.extension IN ({placeholders})"
        params.extend(sorted(allowed))
    sql += " ORDER BY bm25(books_fts) LIMIT ?"
    params.append(int(limit))
    return conn.execute(sql, params).fetchall()


def _row_to_result(row, domain_holder) -> dict:
    md5 = str(row["md5"] or "")
    filesize = int(row["filesize"] or 0)
    year = int(row["year"] or 0)
    isbns_csv = row["isbns_csv"] if "isbns_csv" in row.keys() else None
    isbns = sorted({p.strip() for p in str(isbns_csv or "").split(",") if p.strip()})
    if "domain" not in domain_holder:
        try:
            domain_holder["domain"] = domain_resolver.get_primary_annas_domain()
        except Exception:
            domain_holder["domain"] = domain_resolver.DEFAULT_ANNAS_DOMAINS[0]
    domain = str(domain_holder.get("domain") or domain_resolver.DEFAULT_ANNAS_DOMAINS[0])
    max_bytes = getattr(config, "MAX_DOWNLOAD_BYTES", 2 * 1024 * 1024 * 1024)
    return {
        "title": str(row["title"] or ""),
        "author": str(row["author"] or ""),
        "year": str(year) if year else "",
        "extension": str(row["extension"] or "").upper(),
        "size": _human_size(filesize) if filesize > 0 else "",
        "size_bytes": filesize if filesize > 0 else None,
        "md5": md5,
        "isbn": isbns,
        "url": f"https://{domain}/md5/{md5}",
        "source": "annas_local",
        "domain": domain,
        "downloadable": bool(md5 and (not filesize or filesize <= max_bytes)),
        "download_url": "",
    }


def search_local_catalog(query: str, preferred_format: str | None = None,
                         limit: int = 25, db_path: str | None = None) -> dict:
    """Search the local catalog. Zero-overhead when the DB does not exist."""
    path = _resolve_db_path(db_path)
    if not os.path.exists(path):
        return {"results": [], "status": "empty"}
    try:
        limit = max(1, int(limit or 25))
    except (TypeError, ValueError):
        limit = 25
    allowed = _allowed_formats(preferred_format)
    fmt_display = str(preferred_format or "").strip().upper()
    isbn = _extract_isbn(query)
    rows = []
    fell_back = False
    conn = None
    try:
        conn = _connect(path)
        if isbn:
            rows = _isbn_rows(conn, isbn, allowed, limit)
            if not rows and allowed is not None:
                rows = _isbn_rows(conn, isbn, None, limit)
                fell_back = bool(rows)
        else:
            tokens = _fts_tokens(query)
            if not tokens:
                return {"results": [], "status": "ok"}
            and_expr = _fts_expr(tokens, "AND")
            or_expr = _fts_expr(tokens, "OR")
            rows = _fts_rows(conn, and_expr, allowed, limit)
            if not rows and len(tokens) > 2:
                rows = _fts_rows(conn, or_expr, allowed, limit)
            if not rows and allowed is not None:
                rows = _fts_rows(conn, and_expr, None, limit)
                if not rows and len(tokens) > 2:
                    rows = _fts_rows(conn, or_expr, None, limit)
                fell_back = bool(rows)
        domain_holder = {}
        results = [_row_to_result(row, domain_holder) for row in rows]
        out = {"results": results, "status": "ok"}
        if fell_back:
            out["note"] = f"No {fmt_display} in local catalog — showing available formats"
        return out
    except sqlite3.Error as exc:
        logger.warning(f"[annas_local] Search failed: {exc}")
        return {"results": [], "status": "empty"}
    finally:
        if conn is not None:
            conn.close()
