"""Tests for ocdu.db (read-only SQLite access and size queries)."""

from __future__ import annotations
import sqlite3
import pytest
from ocdu.db import (
    MODE_UNCERTAIN,
    MODE_V1,
    MODE_V2,
    Database,
    _change_counter,
    _database_state,
    _readonly_uri,
)
from tests.factories import (
    EventFactory,
    InstructionEntryFactory,
    InstructionStateFactory,
    MessageFactory,
    PartFactory,
    ProjectFactory,
    SessionFactory,
    SessionInboxFactory,
    SessionMessageFactory,
    SessionPartFactory,
    SessionV2Factory,
    TodoFactory,
)

def blen(text: str) -> int:
    return len(text.encode("utf-8"))

def _base_rows() -> dict:
    return {
        "project": [ProjectFactory(id="prj0")],
        "session": [
            SessionFactory(id="ses1", project_id="prj0", directory="/d"),
            SessionFactory(id="ses2", project_id="prj0", directory="/d"),
        ],
    }

class TestReadonlyUri:

    def test_has_readonly_mode(self, tmp_path):
        uri = _readonly_uri(tmp_path / "x.db")
        assert uri.startswith("file:")
        assert uri.endswith("?mode=ro")

class TestConnection:

    def test_exists(self, make_db, tmp_path):
        assert Database(make_db()).exists() is True
        assert Database(tmp_path / "missing.db").exists() is False

    def test_row_factory_is_row(self, make_db):
        db = Database(make_db(_base_rows()))
        with db.open() as connection:
            row = connection.execute("SELECT id FROM session").fetchone()
            assert row["id"]


    def test_readonly_connection_rejects_writes(self, make_db):
        db = Database(make_db(_base_rows()))
        with db.open() as connection, pytest.raises(sqlite3.OperationalError):
            connection.execute(
                "INSERT INTO session "
                "(id, project_id, slug, directory, title, version, time_created, time_updated) "
                "VALUES ('x','prj0','s','/','t','1',0,0)"
            )

    def test_connect_missing_file_raises(self, tmp_path):
        with pytest.raises(sqlite3.OperationalError):
            Database(tmp_path / "missing.db").connect()

class TestPragmas:

    def test_page_size_and_freelist(self, make_db):
        db = Database(make_db(_base_rows()))
        with db.open() as connection:
            assert db.page_size(connection) > 0
            assert db.freelist_count(connection) >= 0

    def test_integrity_check_ok(self, make_db):
        db = Database(make_db(_base_rows()))
        with db.open() as connection:
            assert db.integrity_check(connection) == "ok"

class TestSizeBySession:

    def test_payload_bytes_per_table(self, make_db):
        rows = _base_rows()
        rows["event"] = [EventFactory(aggregate_id="ses1", data='{"a": 1}')]
        rows["message"] = [MessageFactory(id="m1", session_id="ses1", data="hello")]
        rows["part"] = [PartFactory(id="p1", message_id="m1", session_id="ses1", data="world")]
        rows["session_message"] = [SessionMessageFactory(id="sm1", session_id="ses1", data="xy")]
        rows["todo"] = [TodoFactory(session_id="ses1", content="task")]
        db = Database(make_db(rows))
        with db.open() as connection:
            sizes = db.size_by_session(connection)
        assert sizes["ses1"]["event"] == blen('{"a": 1}')
        assert sizes["ses1"]["message"] == blen("hello")
        assert sizes["ses1"]["part"] == blen("world")
        assert sizes["ses1"]["session_message"] == blen("xy")
        assert sizes["ses1"]["todo"] == blen("task")

    def test_multibyte_uses_utf8_length(self, make_db):
        rows = _base_rows()
        rows["message"] = [MessageFactory(id="m1", session_id="ses1", data="üü")]
        db = Database(make_db(rows))
        with db.open() as connection:
            sizes = db.size_by_session(connection)
        assert sizes["ses1"]["message"] == 4

    def test_cache_returns_same_object(self, make_db):
        db = Database(make_db(_base_rows()))
        with db.open() as connection:
            assert db.size_by_session(connection) is db.size_by_session(connection)

    def test_cache_invalidated_when_file_changes(self, make_db):
        rows = _base_rows()
        rows["event"] = [EventFactory(aggregate_id="ses1", data="aaa")]
        path = make_db(rows)
        db = Database(path)
        with db.open() as connection:
            first = db.size_by_session(connection)["ses1"]["event"]
        connection = sqlite3.connect(path)
        connection.execute(
            "INSERT INTO event (id, aggregate_id, seq, type, data) VALUES ('e2','ses1',2,'x',?)",
            ("z" * 200_000,),
        )
        connection.commit()
        connection.close()
        with db.open() as connection:
            second = db.size_by_session(connection)["ses1"]["event"]
        assert second > first

    def test_change_counter_changes_on_same_size_write(self, make_db):
        rows = _base_rows()
        rows["event"] = [EventFactory(id="e1", aggregate_id="ses1", data="aaa")]
        path = make_db(rows)
        before = _database_state(path)
        connection = sqlite3.connect(path)
        connection.execute("UPDATE event SET data = 'bbb' WHERE id = 'e1'")
        connection.commit()
        connection.close()
        after = _database_state(path)
        assert after[0][2] != before[0][2]

class TestSizeByDirectory:

    def test_groups_by_directory_and_skips_payloadless_sessions(self, make_db):
        rows = _base_rows()
        rows["event"] = [EventFactory(aggregate_id="ses1", data="abcd")]
        db = Database(make_db(rows))
        with db.open() as connection:
            totals = db.size_by_directory(connection)
        assert totals == {"/d": blen("abcd")}

    def test_orphan_aggregate_without_session_is_skipped(self, make_db):
        rows = _base_rows()
        rows["event"] = [
            EventFactory(id="e1", aggregate_id="ses1", data="ab"),
            EventFactory(id="e2", aggregate_id="ghost", data="zzzz"),
        ]
        db = Database(make_db(rows))
        with db.open() as connection:
            totals = db.size_by_directory(connection)
        assert totals == {"/d": blen("ab")}

class TestChangeCounter:

    def test_missing_file_is_zero(self, tmp_path):
        assert _change_counter(tmp_path / "absent.db") == 0

    def test_short_header_is_zero(self, tmp_path):
        path = tmp_path / "short.db"
        path.write_bytes(b"tiny")
        assert _change_counter(path) == 0

    def test_reads_header_bytes(self, tmp_path):
        path = tmp_path / "header.db"
        payload = bytearray(28)
        payload[24:28] = (7).to_bytes(4, "big")
        path.write_bytes(bytes(payload))
        assert _change_counter(path) == 7


class TestOrphanEventBytes:

    def test_reports_orphans(self, make_db):
        rows = _base_rows()
        rows["event_sequence"] = [
            {"aggregate_id": "ses1", "seq": 1},
            {"aggregate_id": "ghost", "seq": 1},
        ]
        rows["event"] = [
            EventFactory(id="e1", aggregate_id="ses1", data="aa"),
            EventFactory(id="e2", aggregate_id="ghost", data="bbbb"),
        ]
        db = Database(make_db(rows))
        with db.open() as connection:
            count, total = db.orphan_event_bytes(connection)
        assert count == 1
        assert total == blen("bbbb")

    def test_orphan_sequence_without_events_counts_with_zero_bytes(self, make_db):
        rows = _base_rows()
        rows["event_sequence"] = [{"aggregate_id": "ghost", "seq": 1}]
        db = Database(make_db(rows))
        with db.open() as connection:
            count, total = db.orphan_event_bytes(connection)
        assert count == 1
        assert total == 0

    def test_no_orphans(self, make_db):
        rows = _base_rows()
        rows["event_sequence"] = [{"aggregate_id": "ses1", "seq": 1}]
        rows["event"] = [EventFactory(id="e1", aggregate_id="ses1", data="aa")]
        db = Database(make_db(rows))
        with db.open() as connection:
            assert db.orphan_event_bytes(connection) == (0, 0)

class TestMetadataQueries:

    def test_session_ids(self, make_db):
        db = Database(make_db(_base_rows()))
        with db.open() as connection:
            assert db.session_ids(connection) == {"ses1", "ses2"}

    def test_session_rows(self, make_db):
        db = Database(make_db(_base_rows()))
        with db.open() as connection:
            records = {record["id"]: record for record in db.session_rows(connection)}
        assert set(records) == {"ses1", "ses2"}
        assert set(records["ses2"]) >= {"id", "parent_id", "title", "directory", "cost"}
        assert records["ses1"]["directory"] == "/d"

    def test_message_counts(self, make_db):
        rows = _base_rows()
        rows["message"] = [
            MessageFactory(id="m1", session_id="ses1"),
            MessageFactory(id="m2", session_id="ses1"),
        ]
        db = Database(make_db(rows))
        with db.open() as connection:
            assert db.message_counts(connection) == {"ses1": 2}

    def test_root_session_ids_filters_parent_and_directory(self, make_db):
        rows = _base_rows()
        rows["session"].append(SessionFactory(id="ses3", parent_id="ses1", directory="/d"))
        db = Database(make_db(rows))
        with db.open() as connection:
            assert db.root_session_ids(connection, "/d") == ["ses1", "ses2"]

def _v2_rows() -> dict:
    return {
        "project": [ProjectFactory(id="prj0")],
        "session": [SessionFactory(id="ses1", project_id="prj0", directory="/d", title="legacy title")],
        "session_v2": [SessionV2Factory(id="ses1", project_id="prj0", directory="/d", title="v2 title")],
    }

class TestStoreMode:

    def test_v1_when_session_v2_is_missing(self, make_db):
        db = Database(make_db(_base_rows()))
        with db.open() as connection:
            assert db.store_mode(connection) == MODE_V1

    def test_v2_with_completed_migration(self, make_db):
        db = Database(make_db(_v2_rows(), schema="v2"))
        with db.open() as connection:
            assert db.store_mode(connection) == MODE_V2

    def test_both_empty_counts_as_v2(self, make_db):
        db = Database(make_db(schema="v2"))
        with db.open() as connection:
            assert db.store_mode(connection) == MODE_V2

    def test_empty_v2_with_legacy_rows_is_uncertain(self, make_db):
        rows = {"project": [ProjectFactory(id="prj0")], "session": [SessionFactory(id="ses1")]}
        db = Database(make_db(rows, schema="v2"))
        with db.open() as connection:
            assert db.store_mode(connection) == MODE_UNCERTAIN
            assert db.effective_mode(connection) == MODE_V1

    def test_missing_migration_marker_is_uncertain(self, make_db):
        db = Database(make_db(_v2_rows(), schema="v2", migration=False))
        with db.open() as connection:
            assert db.store_mode(connection) == MODE_UNCERTAIN
            assert db.effective_mode(connection) == MODE_V2

class TestV2Reads:

    def test_session_rows_prefer_the_v2_table(self, make_db):
        db = Database(make_db(_v2_rows(), schema="v2"))
        with db.open() as connection:
            rows = db.session_rows(connection)
        assert [row["title"] for row in rows] == ["v2 title"]

    def test_session_row_finds_v2_only_session(self, make_db):
        rows = _v2_rows()
        rows["session_v2"].append(SessionV2Factory(id="ses2", project_id="prj0", directory="/d", title="new"))
        db = Database(make_db(rows, schema="v2"))
        with db.open() as connection:
            assert db.session_row(connection, "ses2")["title"] == "new"
            assert db.session_row(connection, "ghost") is None

    def test_message_counts_use_transcript_types(self, make_db):
        rows = _v2_rows()
        rows["session_message"] = [
            SessionMessageFactory(id="sm1", session_id="ses1", type="user", data="{}", seq=0),
            SessionMessageFactory(id="sm2", session_id="ses1", type="assistant", data="{}", seq=1),
            SessionMessageFactory(id="sm3", session_id="ses1", type="system", data="{}", seq=2),
            SessionMessageFactory(id="sm4", session_id="ses1", type="idle", data="{}", seq=3),
        ]
        db = Database(make_db(rows, schema="v2"))
        with db.open() as connection:
            assert db.message_counts(connection) == {"ses1": 2}

    def test_size_includes_every_v2_payload_table(self, make_db):
        rows = _v2_rows()
        rows["session_message"] = [SessionMessageFactory(id="sm1", session_id="ses1", data="msg")]
        rows["session_part"] = [SessionPartFactory(message_id="sm1", session_id="ses1", data="part")]
        rows["session_inbox"] = [SessionInboxFactory(id="in1", session_id="ses1", payload="inbox")]
        rows["instruction_entry"] = [InstructionEntryFactory(session_id="ses1", key="k", value="entry")]
        rows["instruction_state"] = [
            InstructionStateFactory(session_id="ses1", initial_values="aa", current_values="bbb")
        ]
        db = Database(make_db(rows, schema="v2"))
        with db.open() as connection:
            parts = db.size_by_session(connection)["ses1"]
        assert parts["session_message"] == blen("msg")
        assert parts["session_part"] == blen("part")
        assert parts["session_inbox"] == blen("inbox")
        assert parts["instruction_entry"] == blen("entry")
        assert parts["instruction_state"] == blen("aa") + blen("bbb")

    def test_orphan_events_are_ignored_in_v2(self, make_db):
        rows = _v2_rows()
        rows["event_sequence"] = [{"aggregate_id": "gone", "seq": 1}]
        rows["event"] = [EventFactory(id="e1", aggregate_id="gone", data="aaaa")]
        db = Database(make_db(rows, schema="v2"))
        with db.open() as connection:
            assert db.orphan_event_bytes(connection) == (0, 0)

    def test_legacy_ghost_report(self, make_db):
        rows = _v2_rows()
        rows["session"].append(SessionFactory(id="ghost", project_id="prj0"))
        rows["message"] = [MessageFactory(id="gm", session_id="ghost", data="mmmm")]
        rows["part"] = [PartFactory(id="gp", message_id="gm", session_id="ghost", data="ppp")]
        rows["todo"] = [TodoFactory(session_id="ghost", content="todo")]
        db = Database(make_db(rows, schema="v2"))
        with db.open() as connection:
            report = db.legacy_ghost_report(connection)
        assert report.sessions == 1
        assert report.session_ids == ["ghost"]
        assert report.messages == 1
        assert report.parts == 1
        assert report.todos == 1
        assert report.bytes == blen("mmmm") + blen("ppp") + blen("todo")

    def test_session_ids_merge_both_tables(self, make_db):
        rows = _v2_rows()
        rows["session_v2"].append(SessionV2Factory(id="ses2", project_id="prj0"))
        db = Database(make_db(rows, schema="v2"))
        with db.open() as connection:
            assert db.session_ids(connection) == {"ses1", "ses2"}
