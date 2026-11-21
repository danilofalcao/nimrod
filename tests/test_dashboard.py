"""Tests for the Nimrod analytics engine, HTTP dashboard server, and CLI."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from nimrod import cli, db
from nimrod.analytics import (
    BURST_PAD_MS,
    compute_dashboard,
    connect_readonly,
    estimate_active_time_ms,
    extract_command_head,
    extract_mcp_server,
    get_session_detail,
    list_sessions,
    normalize_nimrod_tool,
)
from nimrod.config import Config
from nimrod.dashboard import create_server, export_dashboard
from nimrod.embeddings import Embedder
from nimrod.models import (
    COMMAND,
    ERROR,
    FILE_EDIT,
    FILE_READ,
    FILE_WRITE,
    NOTE,
    PROMPT,
    TOOL,
    Event,
    ParsedSession,
)
from nimrod.store import Store


def _seed_db(tmp_path: Path) -> Config:
    cfg = Config(home=tmp_path / "nimrod_home")
    cfg.ensure()
    conn = db.connect(cfg.db_path)
    store = Store(conn, Embedder(enabled=False))

    now = int(time.time() * 1000)
    day_ms = 86_400_000

    # Session 1: Pi on a real repo, with cost, tools, Nimrod MCP recall, errors
    s1_start = now - 2 * day_ms
    s1 = ParsedSession(
        agent="pi",
        session_id="pi-1",
        project_path="/work/alpha",
        project_name="alpha",
        model="claude-opus-5-5",
        title="Refactor auth middleware",
        summary="Updated JWT middleware and added regression tests.",
        started_at=s1_start,
        ended_at=s1_start + 3_600_000,
        prompt_count=2,
        tool_count=6,
        tokens_input=500_000,
        tokens_output=12_000,
        cost=4.25,
        events=[
            Event(kind=PROMPT, ordinal=0, ts=s1_start, text="Refactor auth middleware"),
            Event(kind=TOOL, ordinal=1, ts=s1_start + 5_000, meta={"tool": "mcp__nimrod__work_context"}),
            Event(kind=FILE_READ, ordinal=2, ts=s1_start + 15_000, target="/work/alpha/auth.py", meta={"tool": "read"}),
            Event(kind=FILE_EDIT, ordinal=3, ts=s1_start + 45_000, target="/work/alpha/auth.py", meta={"tool": "edit"}),
            Event(kind=COMMAND, ordinal=4, ts=s1_start + 90_000, target="cd /work/alpha && pytest -q", meta={"tool": "bash"}),
            Event(kind=ERROR, ordinal=5, ts=s1_start + 100_000, text="AssertionError", meta={"tool": "bash"}),
            Event(kind=FILE_WRITE, ordinal=6, ts=s1_start + 140_000, target="/work/alpha/test_auth.py", meta={"tool": "write"}),
        ],
    )
    store.write_session(s1)

    # Session 2: Codex on a container dir (/tmp), missing tokens_output and cost
    s2_start = now - 1 * day_ms
    s2 = ParsedSession(
        agent="codex",
        session_id="codex-1",
        project_path="/tmp",
        project_name="tmp",
        git_branch="main",
        model="gpt-6-astra",
        title="Quick scratch check",
        started_at=s2_start,
        ended_at=s2_start + 120_000,
        prompt_count=1,
        tool_count=2,
        tokens_input=80_000,
        tokens_output=0,
        cost=0.0,
        events=[
            Event(kind=PROMPT, ordinal=0, ts=s2_start, text="Check git status"),
            Event(kind=COMMAND, ordinal=1, ts=s2_start + 10_000, target="git -C /work/alpha status --short", meta={"tool": "exec"}),
            Event(kind=TOOL, ordinal=2, ts=s2_start + 20_000, meta={"tool": "mcp__seekr__web_search"}),
        ],
    )
    store.write_session(s2)

    # Session 3: Claude on beta repo (older: 60 days ago), with git_branch, no cost
    s3_start = now - 60 * day_ms
    s3 = ParsedSession(
        agent="claude",
        session_id="claude-1",
        project_path="/work/beta",
        project_name="beta",
        git_branch="feat/dashboard",
        model="claude-opus-5",
        title="Build stats endpoint",
        started_at=s3_start,
        ended_at=s3_start + 900_000,
        prompt_count=3,
        tool_count=9,
        tokens_input=200_000,
        tokens_output=5_000,
        cost=0.0,
        events=[
            Event(kind=PROMPT, ordinal=0, ts=s3_start, text="Build stats endpoint"),
            Event(kind=FILE_EDIT, ordinal=1, ts=s3_start + 30_000, target="/work/beta/app.py", meta={"tool": "Edit"}),
            Event(kind=COMMAND, ordinal=2, ts=s3_start + 60_000, target="git diff --stat", meta={"tool": "Bash"}),
        ],
    )
    store.write_session(s3)

    # Note session (agent='note'): must be separated from agent sessions
    note_s = ParsedSession(
        agent="note",
        session_id="note-1",
        project_path="/work/alpha",
        project_name="alpha",
        title="Auth uses RS256",
        summary="Switched signing keys to RS256.",
        started_at=now - 1 * day_ms,
        ended_at=now - 1 * day_ms,
        prompt_count=1,
        events=[Event(kind=NOTE, ordinal=0, ts=now - 1 * day_ms, text="Switched signing keys to RS256.")],
    )
    store.write_session(note_s)

    conn.close()
    return cfg


def test_extract_command_head():
    assert extract_command_head("git status --short") == "git status"
    assert extract_command_head("git -C /repo diff --stat") == "git diff"
    assert extract_command_head("cd /work/alpha && env FOO=1 sudo pytest -q") == "pytest"
    assert extract_command_head("/usr/bin/python3.12 script.py") == "python3"
    assert extract_command_head('const r = await tools.web__run({q: "x"})') == "codemode:web__run"
    assert extract_command_head("const cmds = [1, 2]") == "codemode (js)"
    assert extract_command_head("PATH=/usr/bin") == "env/export"
    assert extract_command_head("docker compose up -d") == "docker compose"


def test_mcp_and_nimrod_tool_helpers():
    assert extract_mcp_server("mcp__nimrod__work_search") == "nimrod"
    assert extract_mcp_server("mcp__seekr__web_search") == "seekr"
    assert extract_mcp_server("nimrod_work_context") == "nimrod"
    assert extract_mcp_server("bash") is None

    assert normalize_nimrod_tool("mcp__nimrod__work_context") == "work_context"
    assert normalize_nimrod_tool("nimrod_work_search") == "work_search"
    assert normalize_nimrod_tool("mcp__nimrod") == "mcp__nimrod"
    assert normalize_nimrod_tool("mcp__seekr__fetch") is None


def test_estimate_active_time_ignores_idle_gaps():
    t0 = 1_700_000_000_000
    # 2 minutes active, then 3-hour idle gap, then 1 minute active -> 3 min + 2 burst pads
    ts = [t0, t0 + 60_000, t0 + 120_000, t0 + 3 * 3_600_000, t0 + 3 * 3_600_000 + 60_000]
    expected = 180_000 + 2 * BURST_PAD_MS
    assert estimate_active_time_ms(ts) == expected
    assert estimate_active_time_ms([]) == 0


def test_compute_dashboard_metrics_and_filters(tmp_path):
    cfg = _seed_db(tmp_path)
    conn = connect_readonly(cfg.db_path)
    try:
        d = compute_dashboard(conn, db_path=cfg.db_path)
        k = d["kpis"]
        # 3 agent sessions, 1 separate note
        assert k["sessions"] == 3
        assert k["notes"] == 1
        assert k["prompts"] == 6
        assert k["tools"] == 17
        assert k["errors"] == 1
        assert k["cost_reported"] == pytest.approx(4.25)

        # Coverage honesty
        cov = k["coverage"]
        assert cov["cost_agents"] == ["pi"]
        assert "codex" in cov["tokens_out_missing_agents"]
        assert set(cov["branch_agents"]) == {"claude", "codex"}
        assert cov["loc_available"] is False

        # Nimrod ROI & MCP servers
        assert d["nimrod_roi"]["total_calls"] == 1
        assert d["nimrod_roi"]["notes_total"] == 1
        mcp_names = {m["server"] for m in d["mcp_servers"]}
        assert mcp_names == {"nimrod", "seekr"}

        # Commands normalized
        cmd_names = {c["command"] for c in d["commands"]}
        assert {"pytest", "git status", "git diff"} <= cmd_names

        # Filter by days=7 excludes 60-day-old claude session
        d7 = compute_dashboard(conn, days=7, db_path=cfg.db_path)
        assert d7["kpis"]["sessions"] == 2

        # Filter exclude_containers drops /tmp codex session
        d_nc = compute_dashboard(conn, exclude_containers=True, db_path=cfg.db_path)
        assert d_nc["kpis"]["sessions"] == 2
        assert all(p["project_path"] != "/tmp" for p in d_nc["projects"])

        # Filter by agent
        d_pi = compute_dashboard(conn, agent="pi", db_path=cfg.db_path)
        assert d_pi["kpis"]["sessions"] == 1
        assert d_pi["agents"][0]["agent"] == "pi"
    finally:
        conn.close()


def test_compute_dashboard_empty_db(tmp_path):
    cfg = Config(home=tmp_path / "empty_home")
    cfg.ensure()
    db.connect(cfg.db_path).close()

    conn = connect_readonly(cfg.db_path)
    try:
        d = compute_dashboard(conn, db_path=cfg.db_path)
        assert d["kpis"]["sessions"] == 0
        assert d["kpis"]["notes"] == 0
        assert d["heatmap"] == []
        assert d["timeline"]["series"] == []
    finally:
        conn.close()


def test_list_sessions_and_detail(tmp_path):
    cfg = _seed_db(tmp_path)
    conn = connect_readonly(cfg.db_path)
    try:
        res = list_sessions(conn, query="auth")
        assert res["total"] == 1
        assert res["sessions"][0]["id"] == "pi:pi-1"
        assert res["sessions"][0]["error_count"] == 1

        det = get_session_detail(conn, "pi:pi-1")
        assert det is not None
        assert det["total_events"] == 7
        assert det["active_ms"] > 0
        assert any(f["path"] == "/work/alpha/auth.py" for f in det["top_files"])
        assert get_session_detail(conn, "nonexistent:id") is None
    finally:
        conn.close()


def test_dashboard_http_server_and_export(tmp_path, capsys):
    cfg = _seed_db(tmp_path)
    server = create_server(cfg, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        with urllib.request.urlopen(base + "/") as r:
            body = r.read().decode("utf-8")
            assert r.status == 200
            assert "Nimrod Analytics" in body

        with urllib.request.urlopen(base + "/api/health") as r:
            health = json.loads(r.read().decode("utf-8"))
            assert health["ok"] is True

        with urllib.request.urlopen(base + "/api/dashboard?exclude_containers=1") as r:
            dash = json.loads(r.read().decode("utf-8"))
            assert dash["kpis"]["sessions"] == 2

        with urllib.request.urlopen(base + "/api/sessions?q=Refactor") as r:
            ls = json.loads(r.read().decode("utf-8"))
            assert ls["total"] == 1

        with urllib.request.urlopen(base + "/api/session/pi%3Api-1") as r:
            det = json.loads(r.read().decode("utf-8"))
            assert det["id"] == "pi:pi-1"
            assert len(det["events"]) == 7

        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(base + "/api/session/missing")
        assert exc.value.code == 404
    finally:
        server.shutdown()
        server.server_close()

    # Static HTML export via CLI
    out_html = tmp_path / "report.html"
    rc = cli.main(["dashboard", "--home", str(cfg.home), "--export", str(out_html)])
    assert rc == 0
    html = out_html.read_text(encoding="utf-8")
    assert "Nimrod Analytics" in html
    assert '"sessions":3' in html
    assert "/*__NIMROD_SNAPSHOT__*/null" not in html

    # JSON dump via CLI
    capsys.readouterr()
    rc = cli.main(["dashboard", "--home", str(cfg.home), "--json", "--days", "7"])
    assert rc == 0
    j = json.loads(capsys.readouterr().out)
    assert j["kpis"]["sessions"] == 2
