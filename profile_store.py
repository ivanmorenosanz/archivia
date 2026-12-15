import sqlite3
import time
import os

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "profiles.db")
VALID_FORMATS = ["ALL", "PDF+EPUB", "PDF", "EPUB", "MOBI"]
VALID_SORTS = ["relevance", "newest"]


def _connect(db_path=None):
    path = db_path or DB_PATH
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS profiles ("
        " user_id INTEGER PRIMARY KEY,"
        " format TEXT NOT NULL,"
        " updated_at INTEGER DEFAULT 0)"
    )
    columns = [row[1] for row in conn.execute("PRAGMA table_info(profiles)").fetchall()]
    if "sort_by" not in columns:
        conn.execute(
            "ALTER TABLE profiles ADD COLUMN sort_by TEXT NOT NULL DEFAULT 'relevance'"
        )
        conn.commit()
    return conn


def _resolve_db_path(db_path=None):
    return db_path or DB_PATH


def get_profile(user_id, db_path=None):
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT format, sort_by FROM profiles WHERE user_id = ?", (int(user_id),)
        ).fetchone()
        if not row:
            return None
        sort_by = row[1] if len(row) > 1 and row[1] else "relevance"
        if sort_by not in VALID_SORTS:
            sort_by = "relevance"
        return {"format": row[0], "sort_by": sort_by}
    finally:
        conn.close()


def get_format(user_id, db_path=None):
    profile = get_profile(user_id, db_path=db_path)
    return profile["format"] if profile else None


def set_format(user_id, fmt, db_path=None):
    fmt = str(fmt or "").strip().upper()
    if fmt not in VALID_FORMATS:
        raise ValueError(f"Unsupported format: {fmt}")
    conn = _connect(db_path)
    try:
        conn.execute(
            "INSERT INTO profiles (user_id, format, sort_by, updated_at) "
            "VALUES (?, ?, 'relevance', ?) "
            "ON CONFLICT(user_id) DO UPDATE SET format = excluded.format, "
            "updated_at = excluded.updated_at",
            (int(user_id), fmt, int(time.time())),
        )
        conn.commit()
    finally:
        conn.close()


def get_sort(user_id, db_path=None):
    profile = get_profile(user_id, db_path=db_path)
    if not profile:
        return "relevance"
    return profile.get("sort_by") or "relevance"


def set_sort(user_id, sort_by, db_path=None):
    sort_value = str(sort_by or "").strip().lower()
    if sort_value not in VALID_SORTS:
        raise ValueError(f"Unsupported sort: {sort_by}")
    conn = _connect(db_path)
    try:
        conn.execute(
            "INSERT INTO profiles (user_id, format, sort_by, updated_at) "
            "VALUES (?, 'ALL', ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET sort_by = excluded.sort_by, "
            "updated_at = excluded.updated_at",
            (int(user_id), sort_value, int(time.time())),
        )
        conn.commit()
    finally:
        conn.close()


def clear(user_id, db_path=None):
    conn = _connect(db_path)
    try:
        conn.execute("DELETE FROM profiles WHERE user_id = ?", (int(user_id),))
        conn.commit()
    finally:
        conn.close()


def reset_defaults(user_id, db_path=None):
    conn = _connect(db_path)
    try:
        conn.execute(
            "INSERT INTO profiles (user_id, format, sort_by, updated_at) "
            "VALUES (?, 'ALL', 'relevance', ?) "
            "ON CONFLICT(user_id) DO UPDATE SET format = 'ALL', "
            "sort_by = 'relevance', updated_at = excluded.updated_at",
            (int(user_id), int(time.time())),
        )
        conn.commit()
    finally:
        conn.close()
