"""Wrapper around the official OpenCode CLI.

Destructive operations are delegated to the real ``opencode`` binary so that
OpenCode's own cascade rules (child sessions, events, projections) are applied
exactly as intended.
"""

from __future__ import annotations
import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from .config import Config

@dataclass
class CliResult:
    """Outcome of an OpenCode CLI invocation."""

    args: list[str]
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        """Return whether the CLI invocation succeeded."""
        return self.returncode == 0

def resolve_bin(config: Config) -> str:
    """Resolve the OpenCode executable path (falls back to the configured name)."""
    return shutil.which(config.opencode_bin) or config.opencode_bin

def _resolved_db(config: Config) -> Path | None:
    """Return the absolute database path ocdu is reading, or ``None`` for memory."""
    resolved = Path(config.db_path)
    if resolved == Path(":memory:"):
        return None
    return resolved if resolved.is_absolute() else config.data_dir / resolved

def _cli_env(config: Config) -> dict[str, str]:
    """Return the subprocess environment that binds OpenCode to ocdu's database."""
    database = _resolved_db(config)
    env = dict(os.environ)
    if database is not None:
        env["OPENCODE_DB"] = str(database)
    return env

def _global_flags(config: Config) -> list[str]:
    """Return global flags that keep the CLI on ocdu's database.

    Without ``--standalone`` the CLI talks to the shared background service,
    which may be bound to a different database file (another channel, or the
    default ``opencode.db`` while ocdu resolved a custom one). The default path
    keeps the shared service so ordinary calls stay fast.
    """
    database = _resolved_db(config)
    if database is None or database == config.data_dir / "opencode.db":
        return []
    return ["--standalone"]

def run_cli(
    config: Config,
    args: list[str],
    *,
    cwd: Path | None = None,
    timeout: int | None = None,
) -> CliResult:
    """Run an OpenCode CLI command and capture its output."""
    executable = resolve_bin(config)
    full_args = [executable, *_global_flags(config), *args]
    try:
        completed = subprocess.run(
            full_args,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout or config.opencode_cli_timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env=_cli_env(config),
        )
    except FileNotFoundError as error:
        return CliResult(full_args, 127, "", str(error))
    except subprocess.TimeoutExpired as error:
        return CliResult(full_args, 124, error.stdout or "", "timed out")
    return CliResult(full_args, completed.returncode, completed.stdout, completed.stderr)

def _working_dir(config: Config, directory: str | None) -> Path:
    """Return the working directory for a CLI call."""
    if directory:
        candidate = Path(directory)
        if candidate.is_dir():
            return candidate
    return config.data_dir

def delete_session(config: Config, session_id: str, directory: str | None = None) -> CliResult:
    """Delete a session using ``opencode session delete``."""
    return run_cli(
        config,
        ["session", "delete", session_id],
        cwd=_working_dir(config, directory),
    )

def export_session_json(config: Config, session_id: str, directory: str | None = None) -> CliResult:
    """Export a session as JSON via ``opencode session export``.

    OpenCode v2 moved the command under ``session``; the v1 spelling is retried
    as a fallback so both installations keep working.
    """
    cwd = _working_dir(config, directory)
    timeout = max(config.opencode_cli_timeout, 300)
    result = run_cli(config, ["session", "export", session_id], cwd=cwd, timeout=timeout)
    if result.ok:
        return result
    legacy = run_cli(config, ["export", session_id], cwd=cwd, timeout=timeout)
    return legacy if legacy.ok else result

def api_call(
    config: Config,
    operation: str,
    *,
    params: dict[str, str] | None = None,
    body: dict | None = None,
    directory: str | None = None,
) -> CliResult:
    """Call an OpenCode HTTP API operation through the ``opencode api`` CLI."""
    args = ["api", operation]
    for key, value in (params or {}).items():
        args.extend(["--param", f"{key}={value}"])
    if body is not None:
        args.extend(["--data", json.dumps(body, ensure_ascii=False)])
    return run_cli(config, args, cwd=_working_dir(config, directory))

def api_error(result: CliResult) -> dict | None:
    """Return the JSON error body printed by ``opencode api``, if any."""
    text = (result.stdout or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    return data if "_tag" in data or "error" in data else None

def api_not_found(result: CliResult) -> bool:
    """Return whether the API call failed because the session does not exist."""
    body = api_error(result)
    return bool(body and body.get("_tag") == "SessionNotFoundError")

def api_message(result: CliResult) -> str:
    """Return a human readable message for a failed API call."""
    body = api_error(result) or {}
    message = body.get("message")
    if isinstance(message, str) and message:
        return message
    return (result.stderr or "").strip() or "opencode api failed"

def rename_session(config: Config, session_id: str, title: str, directory: str | None = None) -> CliResult:
    """Rename a session through ``session.update`` (v2)."""
    return api_call(
        config,
        "session.update",
        params={"sessionID": session_id},
        body={"title": title},
        directory=directory,
    )

def move_session_api(
    config: Config, session_id: str, target: Path, directory: str | None = None
) -> CliResult:
    """Move a session to another directory through ``session.move`` (v2)."""
    return api_call(
        config,
        "session.move",
        params={"sessionID": session_id},
        body={"directory": target.as_posix()},
        directory=directory,
    )
