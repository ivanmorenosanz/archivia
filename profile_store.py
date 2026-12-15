import sqlite3
import os

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "profiles.db")
VALID_FORMATS = ["PDF", "EPUB", "MOBI"]

def _connect():
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS profiles ("
        " user_id INTEGER PRIMARY KEY,"
        " format TEXT NOT NULL,"
        " updated_at INTEGER DEFAULT 0)"
    )
    return conn

def get_format(user_id):
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT format FROM profiles WHERE user_id = ?", (int(user_id),)
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()

def set_format(user_id, fmt):
    fmt = fmt.upper()
    if fmt not in VALID_FORMATS:
        raise ValueError(f"Unsupported format: {fmt}")
    conn = _connect()
    try:
        conn.execute(
            "INSERT INTO profiles (user_id, format, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET format = excluded.format, "
            "updated_at = excluded.updated_at",
            (int(user_id), fmt, int(__import__("time").time())),
        )
        conn.commit()
    finally:
        conn.close()

def clear(user_id):
    conn = _connect()
    try:
        conn.execute("DELETE FROM profiles WHERE user_id = ?", (int(user_id),))
        conn.commit()
    finally:
        conn.close()
