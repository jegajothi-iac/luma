"""SQLite storage. One file, data/assistant.db, holds everything."""
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from app import config

PATH = config.DATA / "assistant.db"
HISTORY_CHARS = 24_000  # how much old conversation we resend to the model


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connect():
    db = sqlite3.connect(PATH, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    try:
        with db:  # commits on success, rolls back on error
            yield db
    finally:
        db.close()


def rows(sql: str, *args) -> list[dict]:
    with connect() as db:
        return [dict(r) for r in db.execute(sql, args)]


def run(sql: str, *args) -> int:
    with connect() as db:
        return db.execute(sql, args).lastrowid


def setup(script: str) -> None:
    with connect() as db:
        db.executescript(script)


setup("""
PRAGMA journal_mode = WAL;
CREATE TABLE IF NOT EXISTS conversations (
  id TEXT PRIMARY KEY, title TEXT NOT NULL, created TEXT NOT NULL,
  unread INTEGER NOT NULL DEFAULT 0,
  public INTEGER NOT NULL DEFAULT 0  -- 1: a Gemini chat, which must never hold private data
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY, created TEXT NOT NULL,
  conv_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  role TEXT NOT NULL CHECK (role IN ('user', 'assistant')), text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_conv ON messages(conv_id, id);
""")


def new_conversation(title: str, public: bool = False) -> str:
    conv_id = uuid.uuid4().hex
    run("INSERT INTO conversations (id, title, created, public) VALUES (?, ?, ?, ?)", conv_id, title, now(), public)
    return conv_id


def add_message(conv_id: str, role: str, text: str) -> None:
    run("INSERT INTO messages (conv_id, role, text, created) VALUES (?, ?, ?, ?)",
        conv_id, role, text, now())


def history(conv_id: str) -> list[dict]:
    """The newest messages that fit the budget, oldest first, starting with a user message."""
    picked, used = [], 0
    for m in rows("SELECT role, text FROM messages WHERE conv_id = ? ORDER BY id DESC", conv_id):
        used += len(m["text"])
        if picked and used > HISTORY_CHARS:
            break
        picked.append(m)
    picked.reverse()
    while picked and picked[0]["role"] != "user":
        picked.pop(0)
    return picked
