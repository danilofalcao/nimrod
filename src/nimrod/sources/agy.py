"""Antigravity CLI (``agy``) session adapter.

The official CLI keeps its state under ``~/.gemini/antigravity-cli``:

``conversations/<conversation-id>.db``
    One SQLite file per conversation. ``steps`` holds the timeline and every
    ``step_payload`` is a protobuf message (``step_format`` 0). ``steps`` is
    indexed by ``idx`` and survives rewrites; ``trajectory_meta`` names the
    cascade the steps belong to and ``trajectory_metadata_blob`` carries the
    workspace URI.
``conversation_summaries.db``
    Title, preview, ``step_count``, ``workspace_uris`` and timestamps for every
    conversation, *including* the ones whose step payloads were compacted away.
``history.jsonl``
    One line per submitted prompt: ``display``, ``timestamp``, ``workspace`` and
    (when the turn reached a conversation) ``conversationId``.

Decoding rules, measured against agy 1.5.20:

    step_payload           #1 step type, #4 status, #5 body
    body #1                created-at: #1 seconds, #2 nanoseconds
    type 14  (user)        #19 #2 prompt text      (sibling of the body)
    type 15  (model)       #20 #1 assistant text   (sibling of the body)
    type 132 (tool call)   body #4: #1 call id, #2 tool name, #3 JSON arguments

Everything is opened read-only: a running ``agy`` keeps these files open and
must never be disturbed. A conversation whose payloads were compacted still
yields a session -- metadata from the summaries row, prompts from
``history.jsonl`` -- because a worklog that silently drops old sessions is worse
than one with fewer events.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Iterator

from .. import db
from ..models import (
    ASSISTANT,
    COMMAND,
    ERROR,
    FILE_DELETE,
    FILE_EDIT,
    FILE_READ,
    FILE_WRITE,
    PROMPT,
    TOOL,
    Event,
    ParsedSession,
)
from .base import clip, fallback_title, first_line, project_name, to_epoch_ms

# step types, from the payload's own #1 field
STEP_USER = 14
STEP_MODEL = 15
STEP_TOOL_CALL = 132

FILE_READ_TOOLS = {"read_file", "read", "view_file", "read_many_files"}
FILE_WRITE_TOOLS = {"write_file", "create_file", "write"}
FILE_EDIT_TOOLS = {"replace_file", "edit_file", "edit", "apply_patch", "multi_edit"}
FILE_DELETE_TOOLS = {"delete_file", "delete", "remove_file"}
COMMAND_TOOLS = {"run_command", "bash", "shell", "execute_command"}
PATH_KEYS = ("Path", "path", "file_path", "filePath", "AbsolutePath", "absolute_path", "TargetFile")
COMMAND_KEYS = ("Command", "command", "CommandLine", "cmd", "Script")
# the workspace lives inside a blob as `file:///path`; the plain form is the fallback
_FILE_URI = re.compile(r"file://([^\x00\"'\s]+)")
_ABS_PATH = re.compile(r"(/[A-Za-z0-9._+-]+(?:/[A-Za-z0-9._+-]+)+)")


# ---------------------------------------------------------------------------
# Protobuf: just enough of the wire format
# ---------------------------------------------------------------------------


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while i < len(buf):
        byte = buf[i]
        result |= (byte & 0x7F) << shift
        i += 1
        if not byte & 0x80:
            return result, i
        shift += 7
        if shift > 63:
            break
    return result, i


def _fields(buf: bytes) -> list[tuple[int, int, Any]]:
    """Decode one message level into ``(field number, wire type, value)``.

    Wire types 0 (varint), 1 (fixed64), 2 (length-delimited) and 5 (fixed32) are
    enough for the CLI's messages; anything else ends the parse rather than
    inventing fields.
    """
    out: list[tuple[int, int, Any]] = []
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        if key == 0:
            break
        number, wire = key >> 3, key & 7
        if number == 0:
            break
        if wire == 0:
            value, i = _varint(buf, i)
        elif wire == 2:
            length, i = _varint(buf, i)
            if length < 0 or i + length > len(buf):
                break
            value = buf[i : i + length]
            i += length
        elif wire == 1:
            value = buf[i : i + 8]
            i += 8
        elif wire == 5:
            value = buf[i : i + 4]
            i += 4
        else:
            break
        out.append((number, wire, value))
    return out


def _sub(fields: list[tuple[int, int, Any]], number: int) -> bytes | None:
    for field, wire, value in fields:
        if field == number and wire == 2 and isinstance(value, bytes):
            return value
    return None


def _int(fields: list[tuple[int, int, Any]], number: int) -> int | None:
    for field, wire, value in fields:
        if field == number and wire == 0 and isinstance(value, int):
            return value
    return None


def _text(value: bytes | None) -> str:
    if not value:
        return ""
    return value.decode("utf-8", "replace").strip()


def _timestamp(body: list[tuple[int, int, Any]]) -> int | None:
    """body #1 is {#1 seconds, #2 nanoseconds}."""
    stamp = _sub(body, 1)
    if stamp is None:
        return None
    fields = _fields(stamp)
    seconds = _int(fields, 1)
    if seconds is None:
        return None
    nanos = _int(fields, 2) or 0
    if seconds > 1e12:  # already milliseconds
        return seconds
    return int(seconds * 1000 + nanos // 1_000_000)


def decode_step_payload(payload: bytes) -> dict[str, Any]:
    """Turn one ``steps.step_payload`` blob into a plain dict.

    The text lives beside the step body, not inside it: ``#19`` on a user step
    and ``#20`` on a model step are siblings of ``#5``. Reading them from the
    body yields empty strings without any error, which is why the fixture tests
    encode them at the outer level too.
    """
    outer = _fields(payload)
    step_type = _int(outer, 1)
    body = _fields(_sub(outer, 5) or b"")
    out: dict[str, Any] = {
        "type": step_type,
        "status": _int(outer, 4),
        "at": _timestamp(body),
        "text": "",
        "tool": None,
    }
    if step_type == STEP_USER:
        out["text"] = _text(_sub(_fields(_sub(outer, 19) or b""), 2))
    elif step_type == STEP_MODEL:
        out["text"] = _text(_sub(_fields(_sub(outer, 20) or b""), 1))
    elif step_type == STEP_TOOL_CALL:
        call = _fields(_sub(body, 4) or b"")
        out["tool"] = {
            "id": _text(_sub(call, 1)),
            "name": _text(_sub(call, 2)),
            "args": _text(_sub(call, 3)),
        }
    return out


# ---------------------------------------------------------------------------
# Mapping to worklog events
# ---------------------------------------------------------------------------


def _arg_value(args: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for key, value in args.items():
        if isinstance(value, str) and value.strip() and key.lower() in {k.lower() for k in keys}:
            return value.strip()
    return None


def tool_event(name: str, raw_args: str, ts: int | None, ordinal: int) -> Event:
    args: dict[str, Any] = {}
    if raw_args:
        try:
            loaded = json.loads(raw_args)
            if isinstance(loaded, dict):
                args = loaded
        except json.JSONDecodeError:
            args = {}
    path = _arg_value(args, PATH_KEYS)
    command = _arg_value(args, COMMAND_KEYS)
    kind = TOOL
    target = None
    if name in FILE_READ_TOOLS:
        kind, target = FILE_READ, path
    elif name in FILE_WRITE_TOOLS:
        kind, target = FILE_WRITE, path
    elif name in FILE_EDIT_TOOLS:
        kind, target = FILE_EDIT, path
    elif name in FILE_DELETE_TOOLS:
        kind, target = FILE_DELETE, path
    elif name in COMMAND_TOOLS:
        kind, target = COMMAND, command
    return Event(
        kind=kind,
        ordinal=ordinal,
        ts=ts,
        text=clip(command or raw_args or name, 1000),
        target=clip(target, 1000) if target else None,
        meta={"tool": name},
    )


# ---------------------------------------------------------------------------
# Locating and reading the store
# ---------------------------------------------------------------------------


def _open_ro(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def read_summaries(root: Path) -> dict[str, dict[str, Any]]:
    """``conversation_summaries`` keyed by conversation id (empty when absent)."""
    conn = _open_ro(root / "conversation_summaries.db")
    if conn is None:
        return {}
    out: dict[str, dict[str, Any]] = {}
    try:
        rows = conn.execute(
            "select conversation_id, title, preview, step_count, last_modified_time,"
            " workspace_uris, project_id, agent_name, last_user_input_time"
            " from conversation_summaries"
        )
        for row in rows:
            out[str(row["conversation_id"])] = dict(row)
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return out


def read_history(root: Path) -> dict[str, list[dict[str, Any]]]:
    """Prompts from ``history.jsonl`` grouped by conversation id.

    Lines without a ``conversationId`` (a turn that never reached a conversation)
    are kept under ``""`` so they are never attributed to the wrong session.
    """
    path = root / "history.jsonl"
    out: dict[str, list[dict[str, Any]]] = {}
    if not path.is_file():
        return out
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                key = str(entry.get("conversationId") or "")
                out.setdefault(key, []).append(entry)
    except OSError:
        return out
    return out


def _workspace(summary: dict[str, Any] | None, meta_blob: bytes | None) -> str | None:
    if summary:
        raw = summary.get("workspace_uris")
        if isinstance(raw, str) and raw.strip():
            try:
                uris = json.loads(raw)
            except json.JSONDecodeError:
                uris = [raw]
            if isinstance(uris, list):
                for uri in uris:
                    if isinstance(uri, str) and uri.startswith("file://"):
                        return uri[len("file://") :].rstrip("/") or None
                    if isinstance(uri, str) and uri.startswith("/"):
                        return uri.rstrip("/") or None
    if meta_blob:
        text = meta_blob.decode("utf-8", "replace")
        match = _FILE_URI.search(text)
        if match:
            return match.group(1).rstrip("/") or None
        match = _ABS_PATH.search(text)
        if match:
            return match.group(1).rstrip("/") or None
    return None


def parse_conversation(
    path: Path,
    summary: dict[str, Any] | None = None,
    history: list[dict[str, Any]] | None = None,
) -> ParsedSession | None:
    """One conversation file -> ParsedSession (``None`` when it holds nothing)."""
    conn = _open_ro(path)
    if conn is None:
        return None
    conversation_id = path.stem
    events: list[Event] = []
    meta_blob: bytes | None = None
    seen_prompts: set[str] = set()
    model = None
    try:
        try:
            row = conn.execute("select data from trajectory_metadata_blob limit 1").fetchone()
            meta_blob = row["data"] if row else None
        except sqlite3.Error:
            meta_blob = None
        try:
            steps = conn.execute(
                "select idx, step_payload from steps order by idx"
            ).fetchall()
        except sqlite3.Error:
            steps = []
    finally:
        conn.close()

    ordinal = 0
    ts_values: list[int] = []
    prompt_count = 0
    tool_count = 0
    for row in steps:
        payload = row["step_payload"] or b""
        if not isinstance(payload, (bytes, bytearray)):
            continue
        step = decode_step_payload(bytes(payload))
        ts = step["at"]
        text = step["text"]
        if step["type"] == STEP_USER and text:
            ordinal += 1
            prompt_count += 1
            seen_prompts.add(text)
            if ts:
                ts_values.append(ts)
            events.append(Event(kind=PROMPT, ordinal=ordinal, ts=ts, text=clip(text, 2000)))
        elif step["type"] == STEP_MODEL and text:
            ordinal += 1
            if ts:
                ts_values.append(ts)
            events.append(Event(kind=ASSISTANT, ordinal=ordinal, ts=ts, text=clip(text, 4000)))
        elif step["tool"]:
            tool = step["tool"]
            ordinal += 1
            tool_count += 1
            if ts:
                ts_values.append(ts)
            event = tool_event(tool.get("name") or "tool", tool.get("args") or "", ts, ordinal)
            events.append(event)
            # a failed tool call carries the error in the same step's status
            if step.get("status") not in (None, 3):
                events.append(
                    Event(
                        kind=ERROR,
                        ordinal=ordinal,
                        ts=ts,
                        text=clip(f"{tool.get('name')} failed (status {step.get('status')})", 500),
                    )
                )

    # Compacted payloads: recover the user's own prompts from history.jsonl so the
    # session keeps its intent instead of becoming a bare title.
    for entry in history or []:
        display = entry.get("display")
        if not isinstance(display, str) or not display.strip() or display in seen_prompts:
            continue
        seen_prompts.add(display)
        ordinal += 1
        prompt_count += 1
        ts = to_epoch_ms(entry.get("timestamp"))
        if ts:
            ts_values.append(ts)
        events.append(Event(kind=PROMPT, ordinal=ordinal, ts=ts, text=clip(display, 2000)))

    if not events and not (summary or {}).get("preview"):
        return None

    # A conversation compacted down to its summaries row still has a preview: the
    # first prompt, truncated by the CLI. Keep it as the intent rather than
    # dropping the session from the worklog entirely.
    if not events:
        preview = str((summary or {}).get("preview") or "").strip()
        if preview:
            ordinal += 1
            prompt_count += 1
            events.append(Event(kind=PROMPT, ordinal=ordinal, text=clip(preview, 2000)))

    p = ParsedSession(agent="agy", session_id=conversation_id)
    p.project_path = _workspace(summary, meta_blob)
    p.project_name = project_name(p.project_path)
    p.model = model
    title = (summary or {}).get("title") or (summary or {}).get("preview")
    p.title = (title.strip() if isinstance(title, str) else "") or fallback_title(p)
    p.prompt_count = prompt_count
    p.tool_count = tool_count
    p.started_at = min(ts_values) if ts_values else to_epoch_ms((summary or {}).get("last_user_input_time"))
    p.ended_at = max(ts_values) if ts_values else to_epoch_ms((summary or {}).get("last_modified_time"))
    p.events = events
    p.raw = {
        "store": str(path),
        "conversation_id": conversation_id,
        "step_count": (summary or {}).get("step_count"),
        "compacted": not steps,
    }
    if not steps and (summary or {}).get("preview"):
        p.raw["preview"] = first_line(str(summary["preview"]), 200)
    return p


class AgySource:
    name = "agy"

    def __init__(self, config):
        self.config = config

    def iter_files(self) -> Iterator[Path]:
        root = self.config.agy_conversations
        if not root.is_dir():
            return
        for path in sorted(root.glob("*.db")):
            if path.is_file():
                yield path

    def iter_sessions(self, conn, force: bool = False) -> Iterator[ParsedSession]:
        root = self.config.agy_root
        summaries = read_summaries(root)
        history = read_history(root)
        for path in self.iter_files():
            try:
                stat = path.stat()
            except OSError:
                continue
            if not force and db.file_unchanged(conn, str(path), stat.st_mtime, stat.st_size):
                continue
            conversation_id = path.stem
            parsed = parse_conversation(
                path,
                summaries.get(conversation_id),
                history.get(conversation_id, []),
            )
            if parsed is None:
                continue
            parsed.source_path = str(path)
            parsed.source_mtime = stat.st_mtime
            parsed.source_size = stat.st_size
            yield parsed
