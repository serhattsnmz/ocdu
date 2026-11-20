"""Tests for ocdu.session_ops (session rename)."""

from __future__ import annotations
import sqlite3
import pytest
import ocdu.session_ops as session_ops
from ocdu.opencode import CliResult
from ocdu.session_ops import set_title
from tests.factories import ProjectFactory, SessionFactory, SessionV2Factory

def _config(config_factory, db_path):
    return config_factory(OPENCODE_DATA_DIR=str(db_path.parent), OPENCODE_DB_FILE=db_path.name)

def _rows() -> dict:
    return {
        "project": [ProjectFactory(id="prj0")],
        "session": [SessionFactory(id="ses1", project_id="prj0", title="old", time_updated=1)],
    }

class TestSetTitle:

    def test_renames_existing_session(self, make_db, config_factory):
        db_path = make_db(_rows())
        assert set_title(_config(config_factory, db_path), "ses1", "New title") is True
        connection = sqlite3.connect(db_path)
        try:
            title, updated = connection.execute(
                "SELECT title, time_updated FROM session WHERE id = 'ses1'"
            ).fetchone()
        finally:
            connection.close()
        assert title == "New title"
        assert updated > 1

    def test_missing_session_returns_false(self, make_db, config_factory):
        db_path = make_db(_rows())
        assert set_title(_config(config_factory, db_path), "ghost", "x") is False

    def test_empty_title_raises(self, make_db, config_factory):
        db_path = make_db(_rows())
        with pytest.raises(ValueError):
            set_title(_config(config_factory, db_path), "ses1", "")

    def test_whitespace_title_raises(self, make_db, config_factory):
        db_path = make_db(_rows())
        with pytest.raises(ValueError):
            set_title(_config(config_factory, db_path), "ses1", "   ")

    def test_title_is_stripped(self, make_db, config_factory):
        db_path = make_db(_rows())
        assert set_title(_config(config_factory, db_path), "ses1", "  New title  ") is True
        connection = sqlite3.connect(db_path)
        try:
            title = connection.execute(
                "SELECT title FROM session WHERE id = 'ses1'"
            ).fetchone()[0]
        finally:
            connection.close()
        assert title == "New title"

def _v2_rows() -> dict:
    return {
        "project": [ProjectFactory(id="prj0")],
        "session": [SessionFactory(id="ses1", project_id="prj0", title="old")],
        "session_v2": [SessionV2Factory(id="ses1", project_id="prj0", title="old")],
    }

class TestSetTitleV2:

    def test_delegates_to_the_api(self, make_db, config_factory, monkeypatch):
        calls = []

        def fake_rename(config, session_id, title, directory=None):
            calls.append((session_id, title))
            return CliResult([], 0, "{}", "")

        monkeypatch.setattr(session_ops, "rename_session", fake_rename)
        db_path = make_db(_v2_rows(), schema="v2")
        assert set_title(_config(config_factory, db_path), "ses1", " New ") is True
        assert calls == [("ses1", "New")]

    def test_not_found_returns_false(self, make_db, config_factory, monkeypatch):
        monkeypatch.setattr(
            session_ops,
            "rename_session",
            lambda *_args, **_kwargs: CliResult([], 1, '{"_tag": "SessionNotFoundError"}', ""),
        )
        db_path = make_db(_v2_rows(), schema="v2")
        assert set_title(_config(config_factory, db_path), "ghost", "x") is False

    def test_api_error_raises(self, make_db, config_factory, monkeypatch):
        monkeypatch.setattr(
            session_ops,
            "rename_session",
            lambda *_args, **_kwargs: CliResult([], 1, '{"_tag": "SessionBusyError", "message": "busy"}', ""),
        )
        db_path = make_db(_v2_rows(), schema="v2")
        with pytest.raises(RuntimeError, match="busy"):
            set_title(_config(config_factory, db_path), "ses1", "x")

    def test_uncertain_layout_is_rejected(self, make_db, config_factory):
        rows = {"project": [ProjectFactory(id="prj0")], "session": [SessionFactory(id="ses1", project_id="prj0")]}
        db_path = make_db(rows, schema="v2")
        with pytest.raises(RuntimeError, match="uncertain"):
            set_title(_config(config_factory, db_path), "ses1", "x")
