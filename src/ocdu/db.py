"""Read-only SQLite access to the OpenCode database.

OpenCode v1 stores sessions in ``session`` and message payloads in ``message`` /
``part``. OpenCode v2 keeps sessions in ``session_v2`` and stores the whole
conversation in ``session_message`` (plus ``session_part`` / ``session_inbox`` /
``instruction_*``). Both layouts are read through this module so callers do not
have to care which one is installed.

All analytical queries run against a read-only connection so ocdu never
modifies the live database during inspection. Write operations (prune, VACUUM)
live in dedicated modules and open their own connection.
"""

from __future__ import annotations
import sqlite3
from contextlib import contextmanager
from collections.abc import Iterator
from pathlib import Path
from .model import LegacyGhostReport

# Store layouts reported by :meth:`Database.store_mode`.
MODE_V1 = "v1"
MODE_V2 = "v2"
MODE_UNCERTAIN = "uncertain"

# Tables that hold session-scoped payloads and their payload columns.
_PAYLOAD_COLUMNS: dict[str, tuple[str, ...]] = {
    "message": ("data",),
    "part": ("data",),
    "session_message": ("data",),
    "session_part": ("data",),
    "session_inbox": ("payload",),
    "instruction_entry": ("value",),
    "instruction_state": ("initial_values", "current_values"),
    "todo": ("content",),
}

# Tables that ``opencode session delete`` removes in v2 (cascades included).
V2_OWNED_TABLES = (
    "session_message",
    "session_part",
    "session_inbox",
    "instruction_entry",
    "instruction_state",
)

# Session columns shared by the v1 and v2 tables, used by every reader.
_SESSION_COLUMNS = (
    "id, parent_id, COALESCE(title, '') AS title, directory, time_updated, time_created, "
    "cost, tokens_input, tokens_output"
)

# Cache of computed session sizes keyed by the database file state, so repeated
# screen loads do not rescan every blob. Invalidated when the db/WAL changes.
_SIZE_CACHE: dict[tuple, dict[str, dict[str, int]]] = {}

def _change_counter(db_path: Path) -> int:
    """Return the SQLite header change counter (bytes 24-27) or 0."""
    try:
        with open(db_path, "rb") as handle:
            header = handle.read(28)
    except OSError:
        return 0
    if len(header) >= 28:
        return int.from_bytes(header[24:28], "big")
    return 0

def _database_state(db_path: Path) -> tuple:
    """Return (mtime, size, change counter) tuples for the db, WAL and SHM files."""
    state = []
    for suffix in ("", "-wal", "-shm"):
        path = Path(str(db_path) + suffix)
        try:
            stat = path.stat()
            state.append((stat.st_mtime_ns, stat.st_size, _change_counter(path)))
        except OSError:
            state.append((0, 0, 0))
    return tuple(state)

def _readonly_uri(db_path: Path) -> str:
    """Return the ``mode=ro`` SQLite URI for a database file."""
    return db_path.resolve().as_uri() + "?mode=ro"

class Database:
    """Thin wrapper around the OpenCode SQLite database (read-only)."""

    def __init__(self, db_path: Path):
        """Store the path of the database to read."""
        self.db_path = db_path

    # -- connection ----------------------------------------------------------
    def connect(self) -> sqlite3.Connection:
        """Open a read-only connection with row access by name."""
        connection = sqlite3.connect(_readonly_uri(self.db_path), uri=True)
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def open(self) -> Iterator[sqlite3.Connection]:
        """Open a read-only connection and close it on exit."""
        connection = self.connect()
        try:
            yield connection
        finally:
            connection.close()

    def exists(self) -> bool:
        """Return whether the database file exists."""
        return self.db_path.is_file()

    # -- pragmas -------------------------------------------------------------
    def pragma(self, connection: sqlite3.Connection, name: str) -> int | str | None:
        """Return the first column of a ``PRAGMA`` result."""
        row = connection.execute(f"PRAGMA {name}").fetchone()
        return row[0] if row else None

    def page_size(self, connection: sqlite3.Connection) -> int:
        """Return the database page size in bytes."""
        return int(self.pragma(connection, "page_size") or 4096)

    def freelist_count(self, connection: sqlite3.Connection) -> int:
        """Return the number of unused pages in the database."""
        return int(self.pragma(connection, "freelist_count") or 0)

    def integrity_check(self, connection: sqlite3.Connection) -> str:
        """Run ``PRAGMA integrity_check`` and return its text result."""
        row = connection.execute("PRAGMA integrity_check").fetchone()
        return row[0] if row else "unknown"

    # -- layout detection ----------------------------------------------------
    def tables(self, connection: sqlite3.Connection) -> set[str]:
        """Return the names of every table in the database."""
        query = "SELECT name FROM sqlite_master WHERE type='table'"
        return {row[0] for row in connection.execute(query)}

    @staticmethod
    def _count(connection: sqlite3.Connection, table: str) -> int:
        """Return the row count of ``table``."""
        row = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        return int(row[0] or 0) if row else 0

    @staticmethod
    def _migration_completed(connection: sqlite3.Connection, tables: set[str]) -> bool:
        """Return whether the v1 -> v2 migration marker is present and completed."""
        if "kv" not in tables:
            return False
        row = connection.execute(
            "SELECT value FROM kv WHERE key = 'migration.v1-v2' AND value LIKE '%completed%'"
        ).fetchone()
        return row is not None

    def store_mode(self, connection: sqlite3.Connection) -> str:
        """Return the store layout: ``v1``, ``v2`` or ``uncertain``.

        ``uncertain`` covers half-migrated databases: v2 tables exist but the
        migration marker is missing, or ``session_v2`` is empty while the legacy
        ``session`` table still holds sessions. Destructive operations must be
        disabled in that state.
        """
        tables = self.tables(connection)
        if "session_v2" not in tables:
            return MODE_V1
        v2_count = self._count(connection, "session_v2")
        v1_count = self._count(connection, "session") if "session" in tables else 0
        if v2_count == 0:
            return MODE_V2 if v1_count == 0 else MODE_UNCERTAIN
        if not self._migration_completed(connection, tables):
            return MODE_UNCERTAIN
        return MODE_V2

    def _display_table(self, connection: sqlite3.Connection, mode: str) -> str:
        """Return the table that holds the sessions shown to the user."""
        if mode == MODE_V1:
            return "session"
        if mode == MODE_V2:
            return "session_v2"
        return "session_v2" if self._count(connection, "session_v2") else "session"

    def effective_mode(self, connection: sqlite3.Connection) -> str:
        """Return the layout actually used for reading (``v1`` or ``v2``)."""
        mode = self.store_mode(connection)
        if mode != MODE_UNCERTAIN:
            return mode
        return MODE_V2 if self._count(connection, "session_v2") else MODE_V1

    # -- sizes ---------------------------------------------------------------
    def size_by_session(
        self, connection: sqlite3.Connection
    ) -> dict[str, dict[str, int]]:
        """Return ``{session_id: {table_name: payload_bytes}}``.

        ``event`` is keyed by ``aggregate_id`` (which equals the session id in
        v1). Results are cached until the database file state changes.
        """
        key = _database_state(self.db_path)
        cached = _SIZE_CACHE.get(key)
        if cached is not None:
            return cached
        sizes = self._compute_size_by_session(connection)
        _SIZE_CACHE.clear()
        _SIZE_CACHE[key] = sizes
        return sizes

    def _compute_size_by_session(
        self, connection: sqlite3.Connection
    ) -> dict[str, dict[str, int]]:
        """Compute per-session payload sizes by table."""
        sizes: dict[str, dict[str, int]] = {}
        tables = self.tables(connection)

        def bump(session_id: str, key: str, value: int) -> None:
            """Record a payload size for one session and table."""
            sizes.setdefault(session_id, {})[key] = value

        if "event" in tables:
            query = (
                "SELECT aggregate_id, SUM(length(cast(data AS blob))) "
                "FROM event GROUP BY aggregate_id"
            )
            for session_id, total in connection.execute(query):
                bump(session_id, "event", int(total or 0))

        for table, columns in _PAYLOAD_COLUMNS.items():
            if table not in tables:
                continue
            expression = " + ".join(
                f"length(cast(COALESCE({column}, '') AS blob))" for column in columns
            )
            query = f"SELECT session_id, SUM({expression}) FROM {table} GROUP BY session_id"
            for session_id, total in connection.execute(query):
                bump(session_id, table, int(total or 0))

        return sizes

    def size_by_directory(
        self, connection: sqlite3.Connection
    ) -> dict[str, int]:
        """Return ``{directory: total_bytes}`` across all session payloads."""
        per_session = self.size_by_session(connection)
        directory_by_session = {
            row["id"]: row["directory"] for row in self.session_rows(connection)
        }
        totals: dict[str, int] = {}
        for session_id, parts in per_session.items():
            directory = directory_by_session.get(session_id)
            if directory is None:
                continue
            totals[directory] = totals.get(directory, 0) + sum(parts.values())
        return totals

    # -- orphans -------------------------------------------------------------
    def orphan_event_bytes(self, connection: sqlite3.Connection) -> tuple[int, int]:
        """Return ``(aggregate_count, event_bytes)`` for orphaned event aggregates.

        v2 manages its own event sequence rows (and leaves the ``event`` table
        empty), so there is nothing safe for ocdu to clean there.
        """
        tables = self.tables(connection)
        mode = self.store_mode(connection)
        if mode == MODE_V2 or "event_sequence" not in tables:
            return 0, 0
        known_clauses = [
            f"es.aggregate_id NOT IN (SELECT id FROM {table})"
            for table in ("session", "session_v2")
            if table in tables
        ]
        where = " AND ".join(known_clauses)
        query = (
            "SELECT COUNT(DISTINCT es.aggregate_id), "
            "COALESCE(SUM(length(cast(e.data AS blob))), 0) "
            "FROM event_sequence es "
            "LEFT JOIN event e ON e.aggregate_id = es.aggregate_id "
            f"WHERE {where}"
        )
        row = connection.execute(query).fetchone()
        if not row:
            return 0, 0
        return int(row[0] or 0), int(row[1] or 0)

    def legacy_ghost_report(self, connection: sqlite3.Connection) -> LegacyGhostReport:
        """Return legacy v1 rows whose session no longer exists in v2.

        ``opencode session delete`` removes ``session_v2`` rows (and their v2
        cascades) but leaves the legacy ``session`` / ``message`` / ``part`` /
        ``todo`` rows behind. In v2 mode those rows are unreachable for
        OpenCode, which makes them safe for ocdu's opt-in prune.
        """
        report = LegacyGhostReport()
        tables = self.tables(connection)
        if self.store_mode(connection) != MODE_V2 or "session" not in tables or "session_v2" not in tables:
            return report
        query = "SELECT id FROM session WHERE id NOT IN (SELECT id FROM session_v2) ORDER BY id"
        report.session_ids = [row[0] for row in connection.execute(query)]
        report.sessions = len(report.session_ids)
        if not report.sessions:
            return report
        for table, column in (("message", "data"), ("part", "data"), ("todo", "content")):
            if table not in tables:
                continue
            query = (
                f"SELECT COUNT(*), COALESCE(SUM(length(cast({column} AS blob))), 0) "
                f"FROM {table} WHERE session_id NOT IN (SELECT id FROM session_v2)"
            )
            row = connection.execute(query).fetchone()
            if table == "message":
                report.messages = int(row[0] or 0)
            elif table == "part":
                report.parts = int(row[0] or 0)
            else:
                report.todos = int(row[0] or 0)
            report.bytes += int(row[1] or 0)
        return report

    def session_ids(self, connection: sqlite3.Connection) -> set[str]:
        """Return every known session id across the v1 and v2 tables."""
        ids: set[str] = set()
        tables = self.tables(connection)
        for table in ("session", "session_v2"):
            if table in tables:
                ids.update(row[0] for row in connection.execute(f"SELECT id FROM {table}"))
        return ids

    # -- session metadata ----------------------------------------------------
    def session_rows(self, connection: sqlite3.Connection) -> list[dict]:
        """Return the sessions shown to the user with their aggregate metadata."""
        mode = self.store_mode(connection)
        table = self._display_table(connection, mode)
        query = f"SELECT {_SESSION_COLUMNS} FROM {table}"
        return [dict(row) for row in connection.execute(query)]

    def session_row(
        self, connection: sqlite3.Connection, session_id: str
    ) -> dict | None:
        """Return one session row by id, or ``None`` when it is not visible."""
        mode = self.store_mode(connection)
        table = self._display_table(connection, mode)
        query = f"SELECT {_SESSION_COLUMNS} FROM {table} WHERE id = ?"
        row = connection.execute(query, (session_id,)).fetchone()
        return dict(row) if row else None

    def message_counts(self, connection: sqlite3.Connection) -> dict[str, int]:
        """Return the number of messages per session for the active layout."""
        mode = self.store_mode(connection)
        table = self._display_table(connection, mode)
        if table == "session_v2":
            query = (
                "SELECT session_id, COUNT(*) FROM session_message "
                "WHERE type IN ('user', 'assistant') GROUP BY session_id"
            )
        else:
            query = "SELECT session_id, COUNT(*) FROM message GROUP BY session_id"
        return {row[0]: int(row[1]) for row in connection.execute(query)}

    def root_session_ids(self, connection: sqlite3.Connection, directory: str) -> list[str]:
        """Return the root session ids that belong to one working directory."""
        mode = self.store_mode(connection)
        table = self._display_table(connection, mode)
        query = f"SELECT id FROM {table} WHERE parent_id IS NULL AND directory = ?"
        return [row[0] for row in connection.execute(query, (directory,))]
