"""Load a session's conversation as user messages with their pure LLM replies.

Two storage layouts are supported:

* v1: ``message`` + ``part`` rows, each part a JSON payload.
* v2: ``session_message`` rows whose ``data`` embeds the whole message. User
  messages carry ``text``; assistant messages carry a ``content`` array with
  ``text`` / ``reasoning`` / ``tool`` items.

Only text content is considered. Assistant ``reasoning`` / ``tool`` / ``patch``
/ ``file`` / ``compaction`` / system bookkeeping messages are ignored, so a
reply is the flat model output with no tool or thinking noise.
"""

from __future__ import annotations
import json
import sqlite3
from .model import MessageTurn

# v2 message types that map to transcript roles; everything else is bookkeeping.
_V2_ROLES = {"user": "user", "assistant": "assistant"}

def _load_v1_messages(connection: sqlite3.Connection, session_id: str) -> list[dict]:
    """Return ``[{"info": ..., "parts": [...]}]`` from the v1 tables."""
    parts_by_message: dict[str, list[dict]] = {}
    for row in connection.execute(
        "SELECT id, message_id, session_id, data FROM part WHERE session_id = ? "
        "ORDER BY time_created, id",
        (session_id,),
    ):
        try:
            part = json.loads(row["data"])
        except (TypeError, json.JSONDecodeError):
            part = {}
        if not isinstance(part, dict):
            part = {}
        part.setdefault("id", row["id"])
        part.setdefault("messageID", row["message_id"])
        part.setdefault("sessionID", row["session_id"])
        parts_by_message.setdefault(row["message_id"], []).append(part)

    message_rows = connection.execute(
        "SELECT id, session_id, data FROM message WHERE session_id = ? "
        "ORDER BY time_created, id",
        (session_id,),
    ).fetchall()
    messages: list[dict] = []
    for row in message_rows:
        try:
            info = json.loads(row["data"])
        except (TypeError, json.JSONDecodeError):
            info = {}
        if not isinstance(info, dict):
            info = {}
        info.setdefault("id", row["id"])
        info.setdefault("sessionID", row["session_id"])
        messages.append({"info": info, "parts": parts_by_message.get(row["id"], [])})
    return messages

def _tool_output(state: dict) -> str:
    """Return the textual output of a v2 tool state, if any."""
    metadata = state.get("metadata")
    if isinstance(metadata, dict):
        output = metadata.get("output")
        if isinstance(output, str) and output:
            return output
    chunks: list[str] = []
    content = state.get("content")
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "text" and item.get("text"):
                chunks.append(str(item["text"]))
            elif item.get("type") == "file" and item.get("uri"):
                chunks.append(str(item["uri"]))
    return "\n".join(chunks)

def _v2_part(item: dict) -> dict:
    """Convert one v2 assistant content item to the v1 part shape."""
    kind = item.get("type")
    if kind in ("text", "reasoning"):
        return {"type": kind, "text": str(item.get("text") or "")}
    if kind == "tool":
        raw_state = item.get("state")
        state = raw_state if isinstance(raw_state, dict) else {}
        normalized: dict = {"status": state.get("status"), "input": state.get("input")}
        output = _tool_output(state)
        if output:
            normalized["output"] = output
        error = state.get("error")
        message = error.get("message") if isinstance(error, dict) else None
        if message:
            normalized["error"] = str(message)
        return {"type": "tool", "tool": str(item.get("name") or ""), "state": normalized}
    return {}

def _v2_message(row: sqlite3.Row) -> dict | None:
    """Convert one ``session_message`` row to a transcript message, or ``None``."""
    role = _V2_ROLES.get(row["type"])
    if role is None:
        return None
    try:
        data = json.loads(row["data"])
    except (TypeError, json.JSONDecodeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    info: dict = {
        "id": row["id"],
        "sessionID": row["session_id"],
        "role": role,
        "time": data.get("time") if isinstance(data.get("time"), dict) else {},
    }
    for key in ("agent", "model", "providerID", "modelID"):
        value = data.get(key)
        if value is not None:
            info[key] = value
    if role == "user":
        text = str(data.get("text") or "")
        parts = [{"type": "text", "text": text}] if text else []
    else:
        content = data.get("content")
        items = content if isinstance(content, list) else []
        parts = [part for part in (_v2_part(item) for item in items if isinstance(item, dict)) if part]
    return {"info": info, "parts": parts}

def _load_v2_messages(connection: sqlite3.Connection, session_id: str) -> list[dict]:
    """Return ``[{"info": ..., "parts": [...]}]`` from ``session_message``."""
    try:
        rows = connection.execute(
            "SELECT id, session_id, type, data FROM session_message WHERE session_id = ? ORDER BY seq",
            (session_id,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    messages: list[dict] = []
    for row in rows:
        message = _v2_message(row)
        if message is not None:
            messages.append(message)
    return messages

def load_session_messages(
    connection: sqlite3.Connection, session_id: str
) -> list[dict]:
    """Return ``[{"info": ..., "parts": [...]}]`` in conversation order.

    The v2 store wins when it holds messages for the session; the v1 tables are
    used as a fallback so older databases keep working.
    """
    messages = _load_v2_messages(connection, session_id)
    if messages:
        return messages
    return _load_v1_messages(connection, session_id)

def _text_of(parts: list[dict]) -> str:
    """Join the plain ``text`` parts (skipping synthetic ones)."""
    chunks: list[str] = []
    for part in parts:
        if part.get("type") != "text" or part.get("synthetic"):
            continue
        text = str(part.get("text") or "").strip()
        if text:
            chunks.append(text)
    return "\n\n".join(chunks)

def conversation_turns(
    connection: sqlite3.Connection, session_id: str
) -> list[MessageTurn]:
    """Pair each user message with the assistant reply that follows it."""
    messages = load_session_messages(connection, session_id)
    turns: list[MessageTurn] = []
    current: dict | None = None
    reply_chunks: list[str] = []

    def flush() -> None:
        """Append the pending user turn and its reply, if any."""
        if current is None:
            return
        turns.append(
            MessageTurn(
                user_id=str(current["info"].get("id", "")),
                user_time=int((current["info"].get("time") or {}).get("created") or 0),
                user_text=_text_of(current["parts"]),
                reply_text="\n\n".join(reply_chunks),
            )
        )

    for message in messages:
        role = message["info"].get("role")
        if role == "user":
            flush()
            current = message
            reply_chunks = []
        elif role == "assistant" and current is not None:
            text = _text_of(message["parts"])
            if text:
                reply_chunks.append(text)
    flush()
    return turns
