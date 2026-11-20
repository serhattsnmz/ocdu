"""Tests for ocdu.conversation (pairing user turns with assistant replies)."""

from __future__ import annotations
import json
from ocdu.conversation import conversation_turns, load_session_messages
from ocdu.db import Database
from tests.factories import (
    MessageFactory,
    PartFactory,
    ProjectFactory,
    SessionMessageFactory,
    SessionV2Factory,
)

def _msg(mid: str, role: str, created: int = 1000, session: str = "s") -> dict:
    return MessageFactory(
        id=mid, session_id=session, time_created=created,
        data=json.dumps({"role": role, "time": {"created": created}}),
    )

def _part(pid: str, mid: str, data: dict, session: str = "s") -> dict:
    return PartFactory(id=pid, message_id=mid, session_id=session, data=json.dumps(data))

def _turns(make_db, rows: dict) -> list:
    db = Database(make_db(rows))
    with db.open() as connection:
        return conversation_turns(connection, "s")

class TestLoadSessionMessages:

    def test_orders_by_time_then_id(self, make_db):
        rows = {"message": [_msg("m2", "assistant", 200), _msg("m1", "user", 100)], "part": []}
        db = Database(make_db(rows))
        with db.open() as connection:
            messages = load_session_messages(connection, "s")
        assert [message["info"]["id"] for message in messages] == ["m1", "m2"]

    def test_invalid_json_message_data(self, make_db):
        rows = {"message": [MessageFactory(id="m1", session_id="s", data="{bad")]}
        db = Database(make_db(rows))
        with db.open() as connection:
            messages = load_session_messages(connection, "s")
        assert messages[0]["info"]["id"] == "m1"
        assert messages[0]["info"]["sessionID"] == "s"

    def test_other_sessions_excluded(self, make_db):
        rows = {"message": [_msg("m1", "user", session="other")], "part": []}
        db = Database(make_db(rows))
        with db.open() as connection:
            assert load_session_messages(connection, "s") == []

class TestConversationTurns:

    def test_pairs_user_and_assistant(self, make_db):
        rows = {
            "message": [_msg("m1", "user", 1000), _msg("m2", "assistant", 1100), _msg("m3", "user", 1200)],
            "part": [
                _part("p1", "m1", {"type": "text", "text": "hello"}),
                _part("p2", "m2", {"type": "text", "text": "hi there"}),
                _part("p3", "m3", {"type": "text", "text": "second"}),
            ],
        }
        turns = _turns(make_db, rows)
        assert len(turns) == 2
        assert turns[0].user_text == "hello"
        assert turns[0].reply_text == "hi there"
        assert turns[1].user_text == "second"
        assert turns[1].reply_text == ""

    def test_assistant_before_first_user_ignored(self, make_db):
        rows = {
            "message": [_msg("m1", "assistant", 100)],
            "part": [_part("p1", "m1", {"type": "text", "text": "orphan"})],
        }
        assert _turns(make_db, rows) == []

    def test_consecutive_assistant_messages_concatenate(self, make_db):
        rows = {
            "message": [_msg("m1", "user", 100), _msg("m2", "assistant", 110), _msg("m3", "assistant", 120)],
            "part": [
                _part("p1", "m2", {"type": "text", "text": "a"}),
                _part("p2", "m3", {"type": "text", "text": "b"}),
            ],
        }
        assert _turns(make_db, rows)[0].reply_text == "a\n\nb"

    def test_consecutive_user_messages(self, make_db):
        rows = {
            "message": [_msg("m1", "user", 100), _msg("m2", "user", 110)],
            "part": [
                _part("p1", "m1", {"type": "text", "text": "first"}),
                _part("p2", "m2", {"type": "text", "text": "second"}),
            ],
        }
        turns = _turns(make_db, rows)
        assert [turn.user_text for turn in turns] == ["first", "second"]
        assert turns[0].reply_text == ""

    def test_synthetic_and_non_text_parts_skipped(self, make_db):
        rows = {
            "message": [_msg("m1", "user", 100), _msg("m2", "assistant", 110)],
            "part": [
                _part("p1", "m1", {"type": "text", "text": "real"}),
                _part("p2", "m1", {"type": "text", "text": "synthetic", "synthetic": True}),
                _part("p3", "m2", {"type": "reasoning", "text": "thinking"}),
                _part("p4", "m2", {"type": "tool", "tool": "bash"}),
                _part("p5", "m2", {"type": "text", "text": "answer"}),
            ],
        }
        turns = _turns(make_db, rows)
        assert turns[0].user_text == "real"
        assert turns[0].reply_text == "answer"

    def test_multiple_text_parts_joined(self, make_db):
        rows = {
            "message": [_msg("m1", "user", 100)],
            "part": [
                _part("p1", "m1", {"type": "text", "text": "x"}),
                _part("p2", "m1", {"type": "text", "text": "y"}),
            ],
        }
        assert _turns(make_db, rows)[0].user_text == "x\n\ny"

    def test_user_time_defaults_to_zero(self, make_db):
        rows = {"message": [MessageFactory(id="m1", session_id="s", data='{"role": "user"}')], "part": []}
        assert _turns(make_db, rows)[0].user_time == 0

    def test_invalid_part_data_ignored(self, make_db):
        rows = {
            "message": [_msg("m1", "user", 100), _msg("m2", "assistant", 110)],
            "part": [
                _part("p1", "m1", {"type": "text", "text": "q"}),
                PartFactory(id="p2", message_id="m2", session_id="s", data="{bad"),
            ],
        }
        assert _turns(make_db, rows)[0].reply_text == ""

    def test_non_dict_message_data_treated_as_empty(self, make_db):
        rows = {"message": [MessageFactory(id="m1", session_id="s", data="[]")], "part": []}
        db = Database(make_db(rows))
        with db.open() as connection:
            messages = load_session_messages(connection, "s")
        assert messages[0]["info"]["id"] == "m1"

    def test_non_dict_part_data_ignored(self, make_db):
        rows = {
            "message": [_msg("m1", "user", 100), _msg("m2", "assistant", 110)],
            "part": [
                _part("p1", "m1", {"type": "text", "text": "q"}),
                PartFactory(id="p2", message_id="m2", session_id="s", data="[]"),
            ],
        }
        assert _turns(make_db, rows)[0].reply_text == ""

def _v2_rows(*messages: dict) -> dict:
    return {
        "project": [ProjectFactory(id="prj0")],
        "session_v2": [SessionV2Factory(id="s", project_id="prj0")],
        "session_message": list(messages),
    }

def _v2_msg(mid: str, kind: str, seq: int, payload: dict) -> dict:
    return SessionMessageFactory(id=mid, session_id="s", type=kind, seq=seq, data=json.dumps(payload))

def _v2_turns(make_db, messages: list[dict]) -> list:
    db = Database(make_db(_v2_rows(*messages), schema="v2"))
    with db.open() as connection:
        return conversation_turns(connection, "s")

class TestV2Messages:

    def test_orders_by_seq_and_skips_bookkeeping(self, make_db):
        rows = _v2_rows(
            _v2_msg("m2", "assistant", 2, {"time": {"created": 2}, "content": [{"type": "text", "text": "reply"}]}),
            _v2_msg("m1", "user", 1, {"time": {"created": 1}, "text": "question"}),
            _v2_msg("m3", "system", 3, {"time": {"created": 3}, "text": "bookkeeping"}),
            _v2_msg("m4", "compaction", 4, {"time": {"created": 4}}),
        )
        db = Database(make_db(rows, schema="v2"))
        with db.open() as connection:
            messages = load_session_messages(connection, "s")
        assert [message["info"]["id"] for message in messages] == ["m1", "m2"]
        assert [message["info"]["role"] for message in messages] == ["user", "assistant"]

    def test_pairs_turns_from_v2_store(self, make_db):
        turns = _v2_turns(
            make_db,
            [
                _v2_msg("m1", "user", 0, {"time": {"created": 10}, "text": "hello"}),
                _v2_msg("m2", "assistant", 1, {"time": {"created": 11}, "content": [{"type": "text", "text": "hi"}]}),
                _v2_msg("m3", "user", 2, {"time": {"created": 12}, "text": "again"}),
            ],
        )
        assert [turn.user_text for turn in turns] == ["hello", "again"]
        assert turns[0].reply_text == "hi"

    def test_tool_state_is_normalized(self, make_db):
        payload = {
            "time": {"created": 11},
            "content": [
                {
                    "type": "tool",
                    "name": "shell",
                    "state": {
                        "status": "completed",
                        "input": {"command": "dir"},
                        "content": [{"type": "text", "text": "listing"}],
                        "metadata": {"output": "listing"},
                    },
                },
                {
                    "type": "tool",
                    "name": "bash",
                    "state": {
                        "status": "error",
                        "input": {},
                        "error": {"type": "tool.execution", "message": "denied"},
                    },
                },
            ],
        }
        rows = _v2_rows(
            _v2_msg("m1", "user", 0, {"time": {"created": 10}, "text": "q"}),
            _v2_msg("m2", "assistant", 1, payload),
        )
        db = Database(make_db(rows, schema="v2"))
        with db.open() as connection:
            parts = load_session_messages(connection, "s")[1]["parts"]
        assert parts[0]["state"]["output"] == "listing"
        assert parts[0]["state"]["status"] == "completed"
        assert parts[1]["state"]["error"] == "denied"

    def test_v1_tables_are_the_fallback(self, make_db):
        rows = {"message": [_msg("m1", "user", 100)], "part": [_part("p1", "m1", {"type": "text", "text": "old"})]}
        db = Database(make_db(rows))
        with db.open() as connection:
            messages = load_session_messages(connection, "s")
        assert messages[0]["info"]["role"] == "user"
