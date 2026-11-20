"""Session metadata operations: rename."""

from __future__ import annotations
import sqlite3
import time
from .config import Config
from .db import MODE_UNCERTAIN, MODE_V2, Database
from .opencode import api_message, api_not_found, rename_session

def _connect(config: Config) -> sqlite3.Connection:
    """Open a writable connection with foreign keys enabled."""
    connection = sqlite3.connect(str(config.db_path), timeout=30.0)
    connection.execute("PRAGMA foreign_keys = ON")
    return connection

def _store_mode(config: Config) -> str:
    """Return the store layout that decides how writes are delegated."""
    db = Database(config.db_path)
    with db.open() as connection:
        return db.store_mode(connection)

def set_title(config: Config, session_id: str, title: str) -> bool:
    """Rename a session. Returns True if the session existed.

    Raises ``ValueError`` when ``title`` is empty or only whitespace, so the
    database never ends up with a blank session title. In v2 the rename is
    delegated to the OpenCode API so the event-sourced store stays consistent.
    """
    title = title.strip()
    if not title:
        raise ValueError("title must not be empty")
    mode = _store_mode(config)
    if mode == MODE_UNCERTAIN:
        raise RuntimeError("uncertain OpenCode database layout; renaming is disabled")
    if mode == MODE_V2:
        result = rename_session(config, session_id, title)
        if result.ok:
            return True
        if api_not_found(result):
            return False
        raise RuntimeError(api_message(result))
    connection = _connect(config)
    try:
        cursor = connection.execute(
            "UPDATE session SET title = ?, time_updated = ? WHERE id = ?",
            (title, int(time.time() * 1000), session_id),
        )
        connection.commit()
        return cursor.rowcount > 0
    finally:
        connection.close()
