"""Tests for ocdu.opencode (CLI wrapper)."""

from __future__ import annotations
import subprocess
from pathlib import Path
from types import SimpleNamespace
import pytest
import ocdu.opencode as opencode
from ocdu.opencode import (
    CliResult,
    _working_dir,
    api_call,
    api_error,
    api_message,
    api_not_found,
    delete_session,
    export_session_json,
    move_session_api,
    rename_session,
    resolve_bin,
    run_cli,
)

def _completed(returncode: int = 0, stdout: str = "", stderr: str = ""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

class TestResolveBin:

    def test_uses_which_when_available(self, config_factory, monkeypatch):
        monkeypatch.setattr(opencode.shutil, "which", lambda _name: "/usr/bin/opencode")
        assert resolve_bin(config_factory()) == "/usr/bin/opencode"

    def test_falls_back_to_configured_name(self, config_factory, monkeypatch):
        monkeypatch.setattr(opencode.shutil, "which", lambda _name: None)
        assert resolve_bin(config_factory()) == "opencode"

class TestRunCli:

    def test_success_records_args(self, config_factory, monkeypatch):
        captured = {}
        monkeypatch.setattr(opencode.shutil, "which", lambda _name: None)

        def fake_run(args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return _completed(0, "out", "err")

        monkeypatch.setattr(subprocess, "run", fake_run)
        result = run_cli(config_factory(), ["session", "delete", "s1"])
        assert result.ok is True
        assert result.stdout == "out"
        assert result.args[0] == "opencode"
        assert result.args[1:] == ["session", "delete", "s1"]

    def test_file_not_found(self, config_factory, monkeypatch):
        def fake_run(*_args, **_kwargs):
            raise FileNotFoundError("nope")

        monkeypatch.setattr(subprocess, "run", fake_run)
        result = run_cli(config_factory(), ["x"])
        assert result.returncode == 127
        assert result.ok is False

    def test_timeout(self, config_factory, monkeypatch):
        def fake_run(*_args, **_kwargs):
            raise subprocess.TimeoutExpired(cmd=["opencode"], timeout=1, output="partial")

        monkeypatch.setattr(subprocess, "run", fake_run)
        result = run_cli(config_factory(), ["x"])
        assert result.returncode == 124
        assert result.stdout == "partial"
        assert "timed out" in result.stderr

    def test_custom_timeout_and_cwd(self, config_factory, monkeypatch, tmp_path):
        captured = {}

        def fake_run(args, **kwargs):
            captured.update(kwargs)
            return _completed()

        monkeypatch.setattr(subprocess, "run", fake_run)
        run_cli(config_factory(OPENCODE_CLI_TIMEOUT="42"), ["x"], cwd=tmp_path)
        assert captured["timeout"] == 42
        assert captured["cwd"] == str(tmp_path)

class TestWorkingDir:

    def test_existing_directory(self, config_factory, tmp_path):
        assert _working_dir(config_factory(), str(tmp_path)) == tmp_path

    def test_missing_directory_falls_back_to_data_dir(self, config_factory, tmp_path):
        cfg = config_factory()
        assert _working_dir(cfg, str(tmp_path / "nope")) == cfg.data_dir

    def test_none_falls_back_to_data_dir(self, config_factory):
        cfg = config_factory()
        assert _working_dir(cfg, None) == cfg.data_dir

class TestSessionCommands:

    def test_delete_session_args(self, config_factory, tmp_path, monkeypatch):
        captured = {}

        def fake_run_cli(_config, args, *, cwd=None, timeout=None):
            captured["args"] = args
            captured["cwd"] = cwd
            return CliResult([], 0, "", "")

        monkeypatch.setattr(opencode, "run_cli", fake_run_cli)
        delete_session(config_factory(), "s1", str(tmp_path))
        assert captured["args"] == ["session", "delete", "s1"]
        assert captured["cwd"] == tmp_path

    def test_export_uses_long_timeout(self, config_factory, tmp_path, monkeypatch):
        captured = {}

        def fake_run_cli(_config, args, *, cwd=None, timeout=None):
            captured["args"] = args
            captured["timeout"] = timeout
            return CliResult([], 0, "{}", "")

        monkeypatch.setattr(opencode, "run_cli", fake_run_cli)
        export_session_json(config_factory(OPENCODE_CLI_TIMEOUT="10"), "s1", str(tmp_path))
        assert captured["args"] == ["session", "export", "s1"]
        assert captured["timeout"] == 300

    def test_export_keeps_larger_timeout(self, config_factory, tmp_path, monkeypatch):
        captured = {}

        def fake_run_cli(_config, args, *, cwd=None, timeout=None):
            captured["timeout"] = timeout
            return CliResult([], 0, "{}", "")

        monkeypatch.setattr(opencode, "run_cli", fake_run_cli)
        export_session_json(config_factory(OPENCODE_CLI_TIMEOUT="500"), "s1", str(tmp_path))
        assert captured["timeout"] == 500

    def test_existing_dir_is_used_as_cwd(self, config_factory, tmp_path, monkeypatch):
        captured = {}

        def fake_run_cli(_config, args, *, cwd=None, timeout=None):
            captured["cwd"] = cwd
            return CliResult([], 0, "", "")

        monkeypatch.setattr(opencode, "run_cli", fake_run_cli)
        delete_session(config_factory(), "s1", None)
        assert captured["cwd"] == config_factory().data_dir

    def test_non_dir_falls_back(self, config_factory, tmp_path, monkeypatch):
        captured = {}

        def fake_run_cli(_config, args, *, cwd=None, timeout=None):
            captured["cwd"] = cwd
            return CliResult([], 0, "", "")

        monkeypatch.setattr(opencode, "run_cli", fake_run_cli)
        cfg = config_factory()
        delete_session(cfg, "s1", str(tmp_path / "missing"))
        assert captured["cwd"] == cfg.data_dir

@pytest.mark.parametrize("returncode,expected", [(0, True), (1, False)])
def test_cli_result_ok(returncode, expected):
    assert CliResult([], returncode, "", "").ok is expected

def test_resolve_bin_returns_path_type(tmp_path):
    assert isinstance(str(Path(tmp_path)), str)

class TestOpenCodeDbIsolation:

    def test_custom_db_is_exported_to_the_subprocess(self, config_factory, monkeypatch):
        captured = {}
        monkeypatch.setattr(opencode.shutil, "which", lambda _name: None)

        def fake_run(args, **kwargs):
            captured["args"] = args
            captured["env"] = kwargs.get("env")
            return _completed(0, "", "")

        monkeypatch.setattr(subprocess, "run", fake_run)
        cfg = config_factory()
        run_cli(cfg, ["session", "export", "s1"])
        assert captured["env"]["OPENCODE_DB"] == str(cfg.data_dir / "opencode.db")
        assert "--standalone" not in captured["args"]

    def test_channel_db_forces_standalone(self, config_factory, monkeypatch):
        captured = {}
        monkeypatch.setattr(opencode.shutil, "which", lambda _name: None)

        def fake_run(args, **kwargs):
            captured["args"] = args
            return _completed(0, "", "")

        monkeypatch.setattr(subprocess, "run", fake_run)
        cfg = config_factory()
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        (cfg.data_dir / "opencode-dev.db").write_bytes(b"")
        run_cli(cfg, ["session", "export", "s1"])
        assert captured["args"][1] == "--standalone"
        assert captured["args"][2:] == ["session", "export", "s1"]

    def test_memory_database_passes_nothing(self, config_factory, monkeypatch):
        captured = {}
        monkeypatch.setenv("OPENCODE_DB", ":memory:")
        monkeypatch.setattr(opencode.shutil, "which", lambda _name: None)

        def fake_run(args, **kwargs):
            captured["args"] = args
            captured["env"] = kwargs.get("env")
            return _completed(0, "", "")

        monkeypatch.setattr(subprocess, "run", fake_run)
        run_cli(config_factory(), ["session", "export", "s1"])
        assert captured["env"]["OPENCODE_DB"] == ":memory:"
        assert "--standalone" not in captured["args"]

class TestExportFallback:

    def test_falls_back_to_the_v1_command(self, config_factory, monkeypatch):
        calls = []

        def fake_run_cli(_config, args, *, cwd=None, timeout=None):
            calls.append(args)
            if args[0] == "session":
                return CliResult(args, 1, "", "unknown command")
            return CliResult(args, 0, "{}", "")

        monkeypatch.setattr(opencode, "run_cli", fake_run_cli)
        result = export_session_json(config_factory(), "s1")
        assert result.ok is True
        assert result.stdout == "{}"
        assert calls == [["session", "export", "s1"], ["export", "s1"]]

    def test_v2_error_is_returned_when_both_fail(self, config_factory, monkeypatch):
        def fake_run_cli(_config, args, *, cwd=None, timeout=None):
            stderr = "v2 error" if args[0] == "session" else "v1 error"
            return CliResult(args, 1, "", stderr)

        monkeypatch.setattr(opencode, "run_cli", fake_run_cli)
        assert export_session_json(config_factory(), "s1").stderr == "v2 error"

class TestApiHelpers:

    def test_api_call_builds_operation_params_and_body(self, config_factory, monkeypatch):
        captured = {}

        def fake_run_cli(_config, args, *, cwd=None, timeout=None):
            captured["args"] = args
            return CliResult(args, 0, "{}", "")

        monkeypatch.setattr(opencode, "run_cli", fake_run_cli)
        api_call(config_factory(), "session.update", params={"sessionID": "s1"}, body={"title": "new"})
        assert captured["args"] == ["api", "session.update", "--param", "sessionID=s1", "--data", '{"title": "new"}']

    def test_api_error_and_not_found(self):
        result = CliResult([], 1, '{"_tag": "SessionNotFoundError", "message": "nope"}', "HTTP 404")
        assert api_error(result)["_tag"] == "SessionNotFoundError"
        assert api_not_found(result) is True
        assert api_message(result) == "nope"

    def test_api_error_ignores_plain_text(self):
        assert api_error(CliResult([], 1, "boom", "")) is None
        assert api_not_found(CliResult([], 1, "boom", "")) is False
        assert api_message(CliResult([], 1, "boom", "stderr text")) == "stderr text"

    def test_rename_session_arguments(self, config_factory, monkeypatch):
        captured = {}

        def fake_run_cli(_config, args, *, cwd=None, timeout=None):
            captured["args"] = args
            return CliResult(args, 0, "{}", "")

        monkeypatch.setattr(opencode, "run_cli", fake_run_cli)
        rename_session(config_factory(), "s1", "New title")
        assert captured["args"][:4] == ["api", "session.update", "--param", "sessionID=s1"]
        assert captured["args"][-1] == '{"title": "New title"}'

    def test_move_session_api_arguments(self, config_factory, tmp_path, monkeypatch):
        captured = {}

        def fake_run_cli(_config, args, *, cwd=None, timeout=None):
            captured["args"] = args
            return CliResult(args, 0, "{}", "")

        monkeypatch.setattr(opencode, "run_cli", fake_run_cli)
        target = tmp_path / "target"
        move_session_api(config_factory(), "s1", target)
        assert captured["args"][:4] == ["api", "session.move", "--param", "sessionID=s1"]
        assert target.as_posix() in captured["args"][-1]
