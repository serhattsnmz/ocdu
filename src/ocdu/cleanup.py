"""Cleanup: safe orphan removal, VACUUM and integrity checks."""

from __future__ import annotations
import sqlite3
import time
from pathlib import Path
from .analyze import orphan_report
from .backup import create_backup
from .config import Config
from .db import MODE_V1, MODE_V2, Database
from .model import LegacyGhostReport, PruneResult, VacuumResult
from .util import SECONDS_PER_DAY, file_size

def _chunks(values: list[str], size: int = 900) -> list[list[str]]:
    """Split ``values`` into chunks that fit SQLite's parameter limit."""
    return [values[index : index + size] for index in range(0, len(values), size)]

def _table_names(connection: sqlite3.Connection) -> set[str]:
    """Return the table names of an open database connection."""
    query = "SELECT name FROM sqlite_master WHERE type='table'"
    return {row[0] for row in connection.execute(query)}

def _db_total(config: Config) -> int:
    """Total size of the database file plus its WAL/SHM companions."""
    base = config.db_path
    return (
        file_size(base)
        + file_size(Path(str(base) + "-wal"))
        + file_size(Path(str(base) + "-shm"))
    )

def _connect_rw(config: Config) -> sqlite3.Connection:
    """Open a writable connection with foreign keys enabled."""
    if not config.db_path.is_file():
        raise FileNotFoundError(f"database not found: {config.db_path}")
    connection = sqlite3.connect(str(config.db_path), timeout=30.0)
    connection.execute("PRAGMA foreign_keys = ON")
    return connection

def delete_orphan_events(config: Config) -> tuple[int, int]:
    """Delete event rows for sessions that no longer exist.

    Returns ``(aggregate_count, freed_bytes)``. Only v1 stores are cleaned:
    OpenCode v2 manages its own event sequence rows and never writes ``event``
    payloads, so touching them there is pure risk with no space to reclaim.
    """
    db = Database(config.db_path)
    with db.open() as connection:
        if db.store_mode(connection) != MODE_V1:
            return 0, 0
        tables = _table_names(connection)
        if "event_sequence" not in tables:
            return 0, 0
        clauses = [
            f"es.aggregate_id NOT IN (SELECT id FROM {table})"
            for table in ("session", "session_v2")
            if table in tables
        ]
        where = " AND ".join(clauses)
        query = (
            "SELECT COUNT(DISTINCT es.aggregate_id), "
            "COALESCE(SUM(length(cast(e.data AS blob))), 0) "
            "FROM event_sequence es "
            "LEFT JOIN event e ON e.aggregate_id = es.aggregate_id "
            f"WHERE {where}"
        )
        row = connection.execute(query).fetchone()
        count = int(row[0] or 0) if row else 0
        freed = int(row[1] or 0) if row else 0
        ids = [row[0] for row in connection.execute(f"SELECT es.aggregate_id FROM event_sequence es WHERE {where}")]
    if not ids:
        return count, freed
    connection = _connect_rw(config)
    try:
        for chunk in _chunks(ids):
            placeholders = ", ".join("?" for _ in chunk)
            connection.execute(f"DELETE FROM event WHERE aggregate_id IN ({placeholders})", chunk)
            connection.execute(f"DELETE FROM event_sequence WHERE aggregate_id IN ({placeholders})", chunk)
        connection.commit()
    finally:
        connection.close()
    return count, freed

def delete_legacy_ghosts(config: Config) -> LegacyGhostReport:
    """Delete legacy v1 rows whose session no longer exists in v2.

    ``opencode session delete`` removes the v2 projection but leaves the v1
    ``session`` / ``message`` / ``part`` / ``todo`` rows behind. In v2 mode those
    rows are unreachable for OpenCode, so this opt-in prune reclaims them. The
    caller is responsible for taking a backup first; the CLI always does. The
    delete is refused when ``session_v2`` is empty, which would otherwise wipe
    every legacy session.
    """
    db = Database(config.db_path)
    with db.open() as connection:
        if db.store_mode(connection) != MODE_V2:
            return LegacyGhostReport()
        report = db.legacy_ghost_report(connection)
    if not report.sessions:
        return report
    connection = _connect_rw(config)
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT COUNT(*) FROM session_v2").fetchone()
        if not row or not int(row[0]):
            connection.rollback()
            raise RuntimeError("session_v2 is empty; refusing to delete legacy rows")
        # Re-read the ghost set inside the write transaction so a concurrent
        # migration cannot turn a live session into a deletion target.
        row = connection.execute("SELECT COUNT(*) FROM session WHERE id NOT IN (SELECT id FROM session_v2)").fetchone()
        if not row or not int(row[0]):
            connection.rollback()
            return report
        connection.execute("DELETE FROM session WHERE id NOT IN (SELECT id FROM session_v2)")
        connection.execute("DELETE FROM message WHERE session_id NOT IN (SELECT id FROM session_v2)")
        connection.execute("DELETE FROM part WHERE session_id NOT IN (SELECT id FROM session_v2)")
        connection.execute("DELETE FROM todo WHERE session_id NOT IN (SELECT id FROM session_v2)")
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()
    return report

def delete_orphan_session_diff(files: list[Path]) -> tuple[int, int]:
    """Delete orphaned ``session_diff`` files. Returns ``(count, freed_bytes)``."""
    removed = 0
    freed = 0
    for file_path in files:
        size = file_size(file_path)
        try:
            file_path.unlink()
            removed += 1
            freed += size
        except OSError:
            continue
    return removed, freed

def prune(
    config: Config,
    *,
    do_events: bool = True,
    do_session_diff: bool = True,
    do_legacy_ghosts: bool = False,
    backup: bool = False,
) -> PruneResult:
    """Remove provably-orphaned data, optionally backing up first.

    Legacy v1 leftovers are only removed when ``do_legacy_ghosts`` is set, so a
    default prune never touches rows a v1 binary could still read.
    """
    db = Database(config.db_path)
    with db.open() as connection:
        report = orphan_report(db, connection, config)

    if backup:
        create_backup(config, extra_files=report.orphan_session_diff_files)

    result = PruneResult()
    if do_events:
        result.orphan_event_sequences, result.orphan_event_bytes = delete_orphan_events(config)
    if do_session_diff:
        result.session_diff_files, result.session_diff_bytes = delete_orphan_session_diff(
            report.orphan_session_diff_files
        )
    if do_legacy_ghosts:
        result.legacy_ghosts = delete_legacy_ghosts(config)
    return result

def vacuum(config: Config) -> VacuumResult:
    """Checkpoint the WAL and VACUUM the database to reclaim disk space."""
    before = _db_total(config)
    connection = _connect_rw(config)
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("VACUUM")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()
    return VacuumResult(before_bytes=before, after_bytes=_db_total(config))

def vacuum_dry_run(config: Config) -> VacuumResult:
    """Report the current size and the reclaimable free pages without writing."""
    db = Database(config.db_path)
    with db.open() as connection:
        page_size = db.page_size(connection)
        freelist = db.freelist_count(connection)
    current = _db_total(config)
    reclaimable = page_size * freelist
    return VacuumResult(before_bytes=current, after_bytes=max(0, current - reclaimable))

def integrity_check(config: Config) -> str:
    """Run ``PRAGMA integrity_check`` on the database."""
    db = Database(config.db_path)
    with db.open() as connection:
        return db.integrity_check(connection)

def checkpoint(config: Config) -> VacuumResult:
    """Checkpoint the WAL (truncate) without a full VACUUM."""
    before = _db_total(config)
    connection = _connect_rw(config)
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()
    return VacuumResult(before_bytes=before, after_bytes=_db_total(config))

def clean_logs(
    config: Config,
    older_than_days: int | None = None,
    *,
    dry_run: bool = False,
) -> tuple[int, int]:
    """Delete (or preview, with ``dry_run``) log files older than a threshold.

    Returns ``(count, freed_bytes)``.
    """
    days = config.log_retention_days if older_than_days is None else older_than_days
    cutoff = time.time() - max(0, days) * SECONDS_PER_DAY
    log_dir = config.data_dir / "log"
    removed = 0
    freed = 0
    if not log_dir.is_dir():
        return 0, 0
    for file_path in log_dir.glob("*"):
        try:
            if not file_path.is_file() or file_path.stat().st_mtime >= cutoff:
                continue
            size = file_path.stat().st_size
            if not dry_run:
                file_path.unlink()
            removed += 1
            freed += size
        except OSError:
            continue
    return removed, freed
