"""The agy adapter: protobuf steps, summaries, and the compacted fallback.

The fixtures encode the same wire shape the official CLI writes (measured
against agy 1.5.20), so the test does not depend on a real installation or on
any of the user's conversations.
"""

import json
import sqlite3

from nimrod.config import Config
from nimrod.models import ASSISTANT, FILE_READ, PROMPT, TOOL
from nimrod.sources import all_sources
from nimrod.sources.agy import AgySource, decode_step_payload, parse_conversation


# ---------------------------------------------------------------------------
# protobuf encoder (test-side; the adapter only decodes)
# ---------------------------------------------------------------------------


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        head = value & 0x7F
        value >>= 7
        out.append(head | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _field(number: int, wire: int, payload: bytes | int) -> bytes:
    key = _varint((number << 3) | wire)
    if wire == 0:
        return key + _varint(int(payload))
    return key + _varint(len(payload)) + payload  # type: ignore[arg-type]


def _stamp(seconds: int, nanos: int = 0) -> bytes:
    return _field(1, 2, _field(1, 0, seconds) + _field(2, 0, nanos))


def _step(step_type: int, body: bytes, status: int = 3) -> bytes:
    return (
        _field(1, 0, step_type)
        + _field(4, 0, status)
        + _field(5, 2, _stamp(1700000000) + body)
    )


def user_step(text: str) -> bytes:
    # The prompt text is a sibling of the body (#19), not a child of it.
    return (
        _field(1, 0, 14)
        + _field(4, 0, 3)
        + _field(5, 2, _stamp(1700000000))
        + _field(19, 2, _field(2, 2, text.encode()) + _field(3, 2, b"\n" + text.encode()))
    )


def model_step(text: str) -> bytes:
    return (
        _field(1, 0, 15)
        + _field(4, 0, 3)
        + _field(5, 2, _stamp(1700000000) + _field(9, 2, _field(1, 0, 1532)))
        + _field(20, 2, _field(1, 2, text.encode()))
    )


def tool_step(name: str, args: dict, call_id: str = "call_1") -> bytes:
    call = (
        _field(1, 2, call_id.encode())
        + _field(2, 2, name.encode())
        + _field(3, 2, json.dumps(args).encode())
    )
    return _step(132, _field(4, 2, call))


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


def _conversation_db(path, steps, workspace: str | None = None) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE trajectory_meta (trajectory_id text, cascade_id text,
            trajectory_type integer, source integer, PRIMARY KEY (trajectory_id));
        CREATE TABLE steps (idx integer, step_type integer NOT NULL DEFAULT 0,
            status integer NOT NULL DEFAULT 0, has_subtrajectory numeric NOT NULL DEFAULT false,
            metadata blob, error_details blob, permissions blob, task_details blob,
            render_info blob, step_payload blob, step_format integer NOT NULL DEFAULT 0);
        CREATE TABLE trajectory_metadata_blob (id text DEFAULT "main", data blob,
            PRIMARY KEY (id));
        """
    )
    for index, payload in enumerate(steps):
        conn.execute(
            "insert into steps (idx, step_type, status, step_payload, step_format)"
            " values (?,?,?,?,0)",
            (index, 0, 3, payload),
        )
    if workspace:
        blob = b"\n\x1f" + workspace.encode() + b"\x7f"
        conn.execute("insert into trajectory_metadata_blob values ('main', ?)", (blob,))
    conn.commit()
    conn.close()


def _summaries_db(path, rows) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE conversation_summaries (conversation_id text, title text NOT NULL
        DEFAULT "", preview text NOT NULL DEFAULT "", step_count integer NOT NULL DEFAULT 0,
        last_modified_time datetime NOT NULL, workspace_uris text NOT NULL,
        status text NOT NULL DEFAULT "", source text NOT NULL DEFAULT "",
        project_id text NOT NULL DEFAULT "", agent_name text NOT NULL DEFAULT "",
        parent_conversation_id text, nesting_depth integer, battle_id text,
        winning_conversation_id text, not_fully_idle integer, killed integer,
        last_user_input_time datetime, last_user_input_step_index integer,
        app_data_dir text, raw_summary blob, group_id text)"""
    )
    for row in rows:
        conn.execute(
            "insert into conversation_summaries (conversation_id, title, preview, step_count,"
            " last_modified_time, workspace_uris, last_user_input_time) values (?,?,?,?,?,?,?)",
            row,
        )
    conn.commit()
    conn.close()


def _store(tmp_path, conversation_id="conv-1", steps=None, workspace=None, summary=None,
           history=None):
    root = tmp_path / "agy"
    (root / "conversations").mkdir(parents=True)
    path = root / "conversations" / f"{conversation_id}.db"
    _conversation_db(path, steps or [], workspace=workspace)
    if summary is not None:
        _summaries_db(root / "conversation_summaries.db", [
            (conversation_id, summary["title"], summary.get("preview", ""),
             summary.get("step_count", 0), "2026-11-29 02:14:00+00:00",
             json.dumps([f"file://{summary['workspace']}"]),
             "2026-11-29 02:13:00+00:00"),
        ])
    if history is not None:
        (root / "history.jsonl").write_text(
            "\n".join(json.dumps(entry) for entry in history) + "\n", encoding="utf-8")
    return root, path


# ---------------------------------------------------------------------------
# decoding
# ---------------------------------------------------------------------------


def test_decode_step_payload_reads_all_three_types():
    assert decode_step_payload(user_step("oi, tudo bem?"))["text"] == "oi, tudo bem?"
    assert decode_step_payload(model_step("Sim."))["text"] == "Sim."
    tool = decode_step_payload(tool_step("read_file", {"Path": "/tmp/x.txt"}))
    assert tool["tool"] == {"id": "call_1", "name": "read_file",
                            "args": '{"Path": "/tmp/x.txt"}'}
    assert tool["at"] == 1700000000000


def test_decode_ignores_garbage():
    assert decode_step_payload(b"")["text"] == ""
    assert decode_step_payload(b"\xff\xff\xff")["tool"] is None


# ---------------------------------------------------------------------------
# conversations
# ---------------------------------------------------------------------------


def test_parses_prompt_tool_and_answer(tmp_path):
    _, path = _store(
        tmp_path,
        steps=[
            user_step("read /tmp/x.txt"),
            tool_step("read_file", {"Path": "/tmp/x.txt"}),
            model_step("It says hello."),
        ],
        summary={"title": "Read a file", "workspace": "/home/me/proj", "step_count": 3},
    )
    parsed = parse_conversation(path, {"title": "Read a file", "step_count": 3,
                                      "workspace_uris": '["file:///home/me/proj"]'})
    kinds = [event.kind for event in parsed.events]
    assert kinds == [PROMPT, FILE_READ, ASSISTANT]
    assert parsed.events[1].target == "/tmp/x.txt"
    assert parsed.project_path == "/home/me/proj"
    assert parsed.project_name == "proj"
    assert parsed.title == "Read a file"
    assert parsed.prompt_count == 1 and parsed.tool_count == 1


def test_write_tool_maps_to_file_write(tmp_path):
    _, path = _store(tmp_path, steps=[tool_step("write_file", {"Path": "/home/me/proj/a.py"})])
    parsed = parse_conversation(path, None, [])
    assert parsed.events[0].kind == "file_write"
    assert parsed.events[0].target == "/home/me/proj/a.py"


def test_run_command_maps_to_command(tmp_path):
    _, path = _store(tmp_path, steps=[tool_step("run_command", {"Command": "cargo test"})])
    parsed = parse_conversation(path, None, [])
    assert parsed.events[0].kind == "command"
    assert parsed.events[0].target == "cargo test"


def test_unknown_tool_stays_tool(tmp_path):
    _, path = _store(tmp_path, steps=[tool_step("invoke_subagent", {"Prompt": "x"})])
    parsed = parse_conversation(path, None, [])
    assert parsed.events[0].kind == TOOL
    assert parsed.events[0].meta["tool"] == "invoke_subagent"


def test_compacted_conversation_keeps_prompts_from_history(tmp_path):
    """Compacted payloads: no steps, but history.jsonl still has the user's words."""
    root, path = _store(
        tmp_path,
        steps=[],
        summary={"title": "Capital da Bahia", "workspace": "/home/me/proj"},
        history=[
            {"display": "Qual a capital da Bahia?", "timestamp": 1795402360101},
            {"display": "e de Minas?", "timestamp": 1795402400000,
             "conversationId": "conv-1"},
        ],
    )
    parsed = parse_conversation(
        path,
        {"title": "Capital da Bahia", "workspace_uris": '["file:///home/me/proj"]'},
        [{"display": "e de Minas?", "timestamp": 1795402400000}],
    )
    assert [event.kind for event in parsed.events] == [PROMPT]
    assert parsed.events[0].text == "e de Minas?"
    assert parsed.title == "Capital da Bahia"
    assert parsed.raw["compacted"] is True


def test_empty_conversation_is_skipped(tmp_path):
    _, path = _store(tmp_path, steps=[])
    assert parse_conversation(path, None, []) is None


def test_workspace_falls_back_to_trajectory_blob(tmp_path):
    _, path = _store(tmp_path, steps=[user_step("oi")], workspace="/home/me/other")
    parsed = parse_conversation(path, None, [])
    assert parsed.project_path == "/home/me/other"


# ---------------------------------------------------------------------------
# source registration
# ---------------------------------------------------------------------------


def test_agy_source_reads_conversations_dir(tmp_path):
    root, path = _store(
        tmp_path,
        steps=[user_step("hi"), model_step("hello")],
        summary={"title": "Greeting", "workspace": "/home/me/proj"},
    )
    config = Config(home=tmp_path / "home", agy_root=root)
    source = AgySource(config)
    assert list(source.iter_files()) == [path]

    conn = sqlite3.connect(":memory:")
    sessions = list(source.iter_sessions(conn, force=True))
    assert len(sessions) == 1
    assert sessions[0].agent == "agy"
    assert sessions[0].session_id == "conv-1"
    assert sessions[0].source_path == str(path)


def test_agy_is_registered_with_the_other_sources(tmp_path):
    config = Config(home=tmp_path / "home", agy_root=tmp_path / "missing")
    names = [source.name for source in all_sources(config)]
    assert names[0] == "agy"
    assert "pi" in names and "claude" in names


def test_missing_store_is_not_an_error(tmp_path):
    config = Config(home=tmp_path / "home", agy_root=tmp_path / "nope")
    source = AgySource(config)
    assert list(source.iter_files()) == []
    assert list(source.iter_sessions(sqlite3.connect(":memory:"), force=True)) == []
