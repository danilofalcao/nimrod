"""Read-only analytics engine for the Nimrod dashboard.

All metrics are computed directly from ``work.db`` in read-only mode so running
the dashboard never contends with live hooks or background ingestion.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .models import FILE_DELETE, FILE_EDIT, FILE_KINDS, FILE_READ, FILE_WRITE
from .projects import is_container_path

IDLE_GAP_MS = 10 * 60 * 1000
BURST_PAD_MS = 30 * 1000
PARALLEL_BUCKET_MS = 5 * 60 * 1000

_MULTI_SUBCMD = {
    "git", "docker", "podman", "cargo", "npm", "pnpm", "yarn", "uv", "pip",
    "pip3", "systemctl", "journalctl", "kubectl", "gh", "nimrod", "go",
    "apt", "apt-get", "pacman", "yay", "paru", "flutter", "adb", "brew",
    "terraform", "aws", "gcloud", "az", "hermes", "tmux", "mise", "asdf",
}
_WRAPPER_CMDS = {"env", "sudo", "nohup", "time", "nice", "ionice", "stdbuf", "exec"}
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_JS_HEAD_RE = re.compile(r"^(?:const|let|var|await|async|function|import|//)\b")
_JS_TOOL_RE = re.compile(r"\btools\.([A-Za-z0-9_]+)\s*\(")


def connect_readonly(db_path: Path | str) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Nimrod database not found at {path}")
    uri = f"file:{path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA query_only=ON")
    return conn


def _parse_json(raw: str | None) -> dict[str, Any]:
    if not raw or raw == "{}":
        return {}
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {}
    except Exception:
        return {}


def extract_command_head(raw: str | None) -> str:
    """Normalize a raw shell/codemode target into a readable command bucket."""
    if not raw:
        return "(empty)"
    s = raw.strip()
    if not s:
        return "(empty)"

    nl = s.find("\n")
    first_line = (s[:nl] if nl != -1 else s).strip()
    if _JS_HEAD_RE.match(first_line):
        m = _JS_TOOL_RE.search(s)
        if m:
            return f"codemode:{m.group(1)}"
        return "codemode (js)"

    # Unwrap chained leading `cd ... && ...` or `export ... && ...`
    for _ in range(4):
        m = re.match(r"^(?:cd|export|unset|set|ulimit)\b[^;&|]*(?:&&|;)\s*(.+)$", first_line)
        if m:
            first_line = m.group(1).strip()
        else:
            break

    # Stop at the first pipe/chain/redirect for tokenizing the head command.
    segment = re.split(r"(?:&&|\|\||;|\|)", first_line, maxsplit=1)[0].strip()
    if not segment:
        return "(empty)"

    if "'" in segment or '"' in segment or "\\" in segment:
        try:
            tokens = shlex.split(segment, posix=True)
        except ValueError:
            tokens = segment.split()
    else:
        tokens = segment.split()

    if not tokens:
        return "(empty)"

    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if _ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        base = os.path.basename(tok)
        if base in _WRAPPER_CMDS:
            idx += 1
            # Skip wrapper flags like `sudo -u root` or `env -i`
            while idx < len(tokens) and tokens[idx].startswith("-"):
                idx += 1
            continue
        if base == "timeout":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                idx += 1
            if idx < len(tokens):
                idx += 1  # duration
            continue
        break

    if idx >= len(tokens):
        # Pure env assignment like `PATH=...` or `export FOO=...`
        if _ENV_ASSIGN_RE.match(tokens[0]):
            return "env/export"
        return os.path.basename(tokens[0])[:40]

    cmd = os.path.basename(tokens[idx]).strip("\"'`()[]{}")
    if not cmd:
        return "(other)"

    # Normalize python3.12 -> python3
    if cmd.startswith("python3.") and cmd[8:].isdigit():
        cmd = "python3"

    if cmd in _MULTI_SUBCMD:
        # Find first non-flag subcommand token (skip short flag arguments like `git -C dir status`)
        j = idx + 1
        while j < len(tokens):
            t = tokens[j]
            if t in ("-C", "-c", "-f", "-n", "-p", "-u", "--project", "--file", "--namespace"):
                j += 2
                continue
            if t.startswith("-"):
                j += 1
                continue
            if re.match(r"^[A-Za-z][A-Za-z0-9_-]{0,24}$", t):
                return f"{cmd} {t}"
            break

    return cmd[:48]


def extract_mcp_server(tool_name: str | None) -> str | None:
    if not tool_name:
        return None
    if tool_name.startswith("mcp__"):
        parts = tool_name.split("__")
        return parts[1] if len(parts) >= 2 and parts[1] else None
    if tool_name.startswith("nimrod_"):
        return "nimrod"
    return None


def normalize_nimrod_tool(tool_name: str | None) -> str | None:
    if not tool_name:
        return None
    low = tool_name.lower()
    if "nimrod" not in low:
        return None
    for suffix in (
        "work_search", "work_context", "work_recent", "work_timeline",
        "work_session", "work_record", "work_note", "work_stats",
    ):
        if suffix in low:
            return suffix
    return "mcp__nimrod"


def _file_extension(path: str | None) -> str:
    if not path:
        return "(none)"
    name = os.path.basename(path.rstrip("/"))
    if not name:
        return "(none)"
    if name in ("Dockerfile", "Makefile", "Justfile", "Containerfile", "Procfile"):
        return name
    if name.startswith(".") and "." not in name[1:]:
        return name
    _, ext = os.path.splitext(name)
    if not ext or len(ext) > 12:
        return "(no ext)"
    return ext.lower()


def _day_str(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000).strftime("%Y-%m-%d")


def _week_str(d: date) -> str:
    # ISO week Monday date for clean chronological sorting & display
    monday = d - timedelta(days=d.weekday())
    return monday.isoformat()


def _compute_streaks(active_days: list[str]) -> tuple[int, int]:
    """Return (current_streak_days, longest_streak_days)."""
    if not active_days:
        return 0, 0
    dates = sorted({date.fromisoformat(d) for d in active_days})
    longest = 1
    run = 1
    for i in range(1, len(dates)):
        if (dates[i] - dates[i - 1]).days == 1:
            run += 1
            if run > longest:
                longest = run
        else:
            run = 1

    today = date.today()
    latest = dates[-1]
    if (today - latest).days > 1:
        return 0, longest
    cur = 1
    for i in range(len(dates) - 2, -1, -1):
        if (dates[i + 1] - dates[i]).days == 1:
            cur += 1
        else:
            break
    return cur, longest


def estimate_active_time_ms(
    timestamps: list[int],
    idle_gap_ms: int = IDLE_GAP_MS,
    burst_pad_ms: int = BURST_PAD_MS,
) -> int:
    """Estimate active working time from sorted event timestamps in a session."""
    if not timestamps:
        return 0
    ts_sorted = sorted(timestamps)
    acc = 0
    bursts = 1
    prev = ts_sorted[0]
    for cur in ts_sorted[1:]:
        d = cur - prev
        if 0 <= d <= idle_gap_ms:
            acc += d
        elif d > idle_gap_ms:
            bursts += 1
        prev = cur
    return acc + bursts * burst_pad_ms


def _session_where(
    *,
    days: int | None = None,
    start_ms: int | None = None,
    end_ms: int | None = None,
    agent: str | None = None,
    project: str | None = None,
    model: str | None = None,
    include_notes: bool = True,
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []

    if not include_notes:
        clauses.append("agent != 'note'")

    if days is not None and days > 0 and start_ms is None:
        start_ms = int((time.time() - days * 86400) * 1000)

    if start_ms is not None:
        clauses.append("COALESCE(started_at, ended_at, ingested_at) >= ?")
        params.append(int(start_ms))
    if end_ms is not None:
        clauses.append("COALESCE(started_at, ended_at, ingested_at) <= ?")
        params.append(int(end_ms))
    if agent and agent != "all":
        clauses.append("agent = ?")
        params.append(agent)
    if project and project != "all":
        clauses.append("(project_path = ? OR project_name = ?)")
        params.extend([project, project])
    if model and model != "all":
        clauses.append("model = ?")
        params.append(model)

    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    return where, params


def _db_health(conn: sqlite3.Connection, db_path: Path | None) -> dict[str, Any]:
    if db_path is None:
        row = conn.execute("PRAGMA database_list").fetchone()
        file_str = row["file"] if row and row["file"] else ""
        db_path = Path(file_str) if file_str else None

    db_size = db_path.stat().st_size if db_path and db_path.exists() else 0
    total_sessions = conn.execute(
        "SELECT COUNT(*) FROM sessions WHERE agent != 'note'"
    ).fetchone()[0]
    total_notes = conn.execute(
        "SELECT COUNT(*) FROM sessions WHERE agent = 'note'"
    ).fetchone()[0]
    total_events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    total_embeddings = conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]
    seen_files = conn.execute("SELECT COUNT(*) FROM seen_files").fetchone()[0]

    schema_row = conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'"
    ).fetchone()
    schema_version = schema_row["value"] if schema_row else "?"

    ingest_state = [
        {
            "source": r["source"],
            "last_ts": r["last_ts"],
            "updated_at": r["updated_at"],
        }
        for r in conn.execute(
            "SELECT source, last_ts, updated_at FROM ingest_state ORDER BY source"
        ).fetchall()
    ]

    last_by_agent = [
        {
            "agent": r["agent"],
            "sessions": r["c"],
            "earliest": r["earliest"],
            "latest": r["latest"],
            "last_ingested": r["last_ingested"],
        }
        for r in conn.execute(
            """
            SELECT agent, COUNT(*) c,
                   MIN(started_at) earliest,
                   MAX(COALESCE(ended_at, started_at)) latest,
                   MAX(ingested_at) last_ingested
            FROM sessions
            GROUP BY agent
            ORDER BY c DESC
            """
        ).fetchall()
    ]

    denom = total_sessions + total_notes
    cov = round((total_embeddings / denom) * 100, 1) if denom else 0.0

    return {
        "db_path": str(db_path) if db_path else ":memory:",
        "db_size_bytes": db_size,
        "total_sessions": total_sessions,
        "total_notes": total_notes,
        "total_events": total_events,
        "total_embeddings": total_embeddings,
        "embedding_coverage_pct": cov,
        "seen_files": seen_files,
        "schema_version": schema_version,
        "ingest_state": ingest_state,
        "sources": last_by_agent,
    }


def _filter_options(conn: sqlite3.Connection) -> dict[str, Any]:
    agents = [
        r["agent"]
        for r in conn.execute(
            "SELECT agent, COUNT(*) c FROM sessions WHERE agent != 'note' GROUP BY agent ORDER BY c DESC"
        ).fetchall()
    ]
    projects = []
    for r in conn.execute(
        """
        SELECT project_path, project_name, COUNT(*) c
        FROM sessions
        WHERE agent != 'note' AND project_path IS NOT NULL AND project_path != ''
        GROUP BY project_path
        ORDER BY c DESC
        """
    ).fetchall():
        pp = r["project_path"]
        projects.append({
            "path": pp,
            "name": r["project_name"] or os.path.basename(pp) or pp,
            "sessions": r["c"],
            "is_container": is_container_path(pp),
        })
    models = [
        {"model": r["model"], "sessions": r["c"]}
        for r in conn.execute(
            """
            SELECT model, COUNT(*) c
            FROM sessions
            WHERE agent != 'note' AND model IS NOT NULL AND model != ''
            GROUP BY model
            ORDER BY c DESC
            """
        ).fetchall()
    ]
    span = conn.execute(
        "SELECT MIN(started_at) min_ts, MAX(COALESCE(ended_at, started_at)) max_ts FROM sessions WHERE agent != 'note'"
    ).fetchone()
    return {
        "agents": agents,
        "projects": projects,
        "models": models,
        "earliest_ts": span["min_ts"] if span else None,
        "latest_ts": span["max_ts"] if span else None,
    }


def compute_dashboard(
    conn: sqlite3.Connection,
    *,
    days: int | None = None,
    start_ms: int | None = None,
    end_ms: int | None = None,
    agent: str | None = None,
    project: str | None = None,
    model: str | None = None,
    exclude_containers: bool = False,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Compute the full analytics payload for the Nimrod dashboard."""
    t0 = time.perf_counter()

    where, params = _session_where(
        days=days,
        start_ms=start_ms,
        end_ms=end_ms,
        agent=agent,
        project=project,
        model=model,
        include_notes=True,
    )

    # Pull lightweight session rows (never raw/summary)
    raw_sessions = conn.execute(
        f"""
        SELECT id, agent, session_id, project_path, project_name, git_branch,
               model, title, started_at, ended_at, duration_ms,
               prompt_count, tool_count, file_count, additions, deletions,
               tokens_input, tokens_output, cost, ingested_at
        FROM sessions
        {where}
        ORDER BY COALESCE(started_at, ended_at, ingested_at) DESC
        """,
        params,
    ).fetchall()

    # Notes follow the same time/project window even when an agent filter is set
    note_rows: list[sqlite3.Row] = []
    if agent and agent != "all":
        n_where, n_params = _session_where(
            days=days, start_ms=start_ms, end_ms=end_ms,
            agent="note", project=project, model=None, include_notes=True,
        )
        note_rows = conn.execute(
            f"""
            SELECT id, agent, project_path, project_name, title,
                   started_at, ended_at, ingested_at
            FROM sessions
            {n_where}
            """,
            n_params,
        ).fetchall()

    sessions_by_id: dict[str, dict[str, Any]] = {}
    notes: list[dict[str, Any]] = []

    for r in raw_sessions:
        pp = r["project_path"] or ""
        is_cont = is_container_path(pp) if pp else False
        if exclude_containers and is_cont:
            continue
        if r["agent"] == "note":
            if not (agent and agent != "all"):
                notes.append(dict(r))
            continue
        d = dict(r)
        d["is_container"] = is_cont
        d["active_ms"] = 0
        d["error_count"] = 0
        d["command_count"] = 0
        d["file_edit_count"] = 0
        d["file_write_count"] = 0
        d["file_read_count"] = 0
        sessions_by_id[d["id"]] = d

    if note_rows:
        for r in note_rows:
            pp = r["project_path"] or ""
            if exclude_containers and pp and is_container_path(pp):
                continue
            notes.append(dict(r))

    # Single-pass event scan over matching sessions
    session_ids = set(sessions_by_id.keys())
    use_all_events = (
        not where
        and not exclude_containers
        and len(session_ids) > 0
    )

    # Event-derived accumulators
    clock_events = [[0] * 24 for _ in range(7)]  # weekday 0=Mon..6=Sun x hour 0..23
    clock_sessions: list[list[set[str]]] = [[set() for _ in range(24)] for _ in range(7)]
    parallel_buckets: dict[int, set[str]] = defaultdict(set)
    parallel_by_day: dict[str, int] = defaultdict(int)

    cmd_counts: Counter[str] = Counter()
    cmd_sessions: dict[str, set[str]] = defaultdict(set)

    tool_calls: Counter[str] = Counter()
    tool_errors: Counter[str] = Counter()
    mcp_calls: Counter[str] = Counter()
    mcp_errors: Counter[str] = Counter()

    nimrod_by_tool: Counter[str] = Counter()
    nimrod_by_agent: Counter[str] = Counter()
    nimrod_by_project: Counter[str] = Counter()

    file_stats: dict[str, dict[str, Any]] = {}
    ext_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"edits": 0, "writes": 0, "reads": 0})
    distinct_files_touched: set[str] = set()

    errors_by_day: Counter[str] = Counter()
    errors_by_agent: Counter[str] = Counter()
    event_kind_counts: Counter[str] = Counter()

    # Active-time streaming per session (ordered by session_id, ts)
    prev_sid: str | None = None
    prev_ts = 0
    acc_ms = 0
    bursts = 0
    hour_cache: dict[int, tuple[int, int]] = {}
    meta_tool_cache: dict[str, str | None] = {}

    def _flush_active(sid: str | None, acc: int, b: int) -> None:
        if sid is not None and sid in sessions_by_id:
            sessions_by_id[sid]["active_ms"] = acc + b * BURST_PAD_MS

    if session_ids:
        if use_all_events:
            ev_iter = conn.execute(
                "SELECT session_id, kind, ts, target, meta FROM events ORDER BY session_id, ts"
            )
        else:
            # Chunked IN query keeps SQLite variable count safe even with thousands of sessions
            ev_rows: list[tuple[Any, ...]] = []
            sid_list = list(session_ids)
            CHUNK = 800
            for i in range(0, len(sid_list), CHUNK):
                chunk = sid_list[i:i + CHUNK]
                placeholders = ",".join("?" * len(chunk))
                ev_rows.extend(
                    conn.execute(
                        f"SELECT session_id, kind, ts, target, meta FROM events "
                        f"WHERE session_id IN ({placeholders}) ORDER BY session_id, ts",
                        chunk,
                    ).fetchall()
                )
            ev_iter = ev_rows

        for row in ev_iter:
            sid = row[0]
            sess = sessions_by_id.get(sid)
            if sess is None:
                continue
            kind = row[1]
            ts = row[2]
            target = row[3]
            meta_raw = row[4]

            event_kind_counts[kind] += 1

            # Active time + clock + parallelism
            if ts is not None:
                if sid != prev_sid:
                    _flush_active(prev_sid, acc_ms, bursts)
                    prev_sid = sid
                    prev_ts = ts
                    acc_ms = 0
                    bursts = 1
                else:
                    delta = ts - prev_ts
                    if 0 <= delta <= IDLE_GAP_MS:
                        acc_ms += delta
                    elif delta > IDLE_GAP_MS:
                        bursts += 1
                    prev_ts = ts

                hb = ts // 3600000
                wd_hr = hour_cache.get(hb)
                if wd_hr is None:
                    dt = datetime.fromtimestamp(ts / 1000)
                    wd_hr = (dt.weekday(), dt.hour)
                    hour_cache[hb] = wd_hr
                wd, hr = wd_hr
                clock_events[wd][hr] += 1
                clock_sessions[wd][hr].add(sid)

                bkt = ts // PARALLEL_BUCKET_MS
                parallel_buckets[bkt].add(sid)

            if meta_raw and meta_raw != "{}":
                if meta_raw in meta_tool_cache:
                    tool_name = meta_tool_cache[meta_raw]
                else:
                    meta = _parse_json(meta_raw)
                    t_val = meta.get("tool")
                    tool_name = t_val if isinstance(t_val, str) else None
                    if len(meta_tool_cache) < 4096:
                        meta_tool_cache[meta_raw] = tool_name
            else:
                tool_name = None

            if tool_name:
                mcp_srv = extract_mcp_server(tool_name)
                if kind == "error":
                    tool_errors[tool_name] += 1
                    if mcp_srv:
                        mcp_errors[mcp_srv] += 1
                else:
                    tool_calls[tool_name] += 1
                    if mcp_srv:
                        mcp_calls[mcp_srv] += 1

                nim_tool = normalize_nimrod_tool(tool_name)
                if nim_tool and kind != "error":
                    nimrod_by_tool[nim_tool] += 1
                    nimrod_by_agent[sess["agent"]] += 1
                    proj_label = sess["project_name"] or sess["project_path"] or "(unknown)"
                    nimrod_by_project[proj_label] += 1

            if kind == "command":
                sess["command_count"] += 1
                head = extract_command_head(target)
                cmd_counts[head] += 1
                cmd_sessions[head].add(sid)
            elif kind == "error":
                sess["error_count"] += 1
                errors_by_agent[sess["agent"]] += 1
                if ts is not None:
                    errors_by_day[_day_str(ts)] += 1
            elif kind in (FILE_EDIT, FILE_WRITE, FILE_READ, FILE_DELETE) and target:
                if kind == FILE_EDIT:
                    sess["file_edit_count"] += 1
                elif kind == FILE_WRITE:
                    sess["file_write_count"] += 1
                elif kind == FILE_READ:
                    sess["file_read_count"] += 1
                if kind in FILE_KINDS:
                    distinct_files_touched.add(target)

                fs = file_stats.get(target)
                if fs is None:
                    fs = {
                        "path": target,
                        "edits": 0,
                        "writes": 0,
                        "reads": 0,
                        "deletes": 0,
                        "sessions": set(),
                        "project_name": sess["project_name"] or "",
                    }
                    file_stats[target] = fs
                if kind == FILE_EDIT:
                    fs["edits"] += 1
                    ext_stats[_file_extension(target)]["edits"] += 1
                elif kind == FILE_WRITE:
                    fs["writes"] += 1
                    ext_stats[_file_extension(target)]["writes"] += 1
                elif kind == FILE_READ:
                    fs["reads"] += 1
                    ext_stats[_file_extension(target)]["reads"] += 1
                elif kind == FILE_DELETE:
                    fs["deletes"] += 1
                fs["sessions"].add(sid)

        _flush_active(prev_sid, acc_ms, bursts)

    # Parallelism peaks per day and overall
    max_parallel_sessions = 0
    for bkt, sids in parallel_buckets.items():
        n_par = len(sids)
        if n_par > max_parallel_sessions:
            max_parallel_sessions = n_par
        day = _day_str(bkt * PARALLEL_BUCKET_MS)
        if n_par > parallel_by_day[day]:
            parallel_by_day[day] = n_par

    # Aggregate session-level views
    sessions = list(sessions_by_id.values())

    # Daily map for heatmap, context switching & timeline
    day_agg: dict[str, dict[str, Any]] = {}
    agent_agg: dict[str, dict[str, Any]] = {}
    model_agg: dict[str, dict[str, Any]] = {}
    project_agg: dict[str, dict[str, Any]] = {}
    branch_counts: Counter[str] = Counter()
    branch_agents: set[str] = set()

    total_active_ms = 0
    total_wall_ms = 0
    total_prompts = 0
    total_tools = 0
    total_files_sum = 0
    total_edits = 0
    total_writes = 0
    total_reads = 0
    total_commands = 0
    total_errors = 0
    total_tok_in = 0
    total_tok_out = 0
    total_cost = 0.0
    total_additions = 0
    total_deletions = 0

    cost_agents: set[str] = set()
    cost_sessions = 0
    tok_out_by_agent: Counter[str] = Counter()
    tok_in_by_agent: Counter[str] = Counter()

    for s in sessions:
        ag = s["agent"]
        ts = s["started_at"] or s["ended_at"] or s["ingested_at"]
        act = s["active_ms"] or 0
        wall = s["duration_ms"] or 0
        prompts = s["prompt_count"] or 0
        tools = s["tool_count"] or 0
        files = s["file_count"] or 0
        edits = s["file_edit_count"] or 0
        writes = s["file_write_count"] or 0
        reads = s["file_read_count"] or 0
        cmds = s["command_count"] or 0
        errs = s["error_count"] or 0
        t_in = s["tokens_input"] or 0
        t_out = s["tokens_output"] or 0
        cost = float(s["cost"] or 0.0)
        adds = s["additions"] or 0
        dels = s["deletions"] or 0

        total_active_ms += act
        total_wall_ms += wall
        total_prompts += prompts
        total_tools += tools
        total_files_sum += files
        total_edits += edits
        total_writes += writes
        total_reads += reads
        total_commands += cmds
        total_errors += errs
        total_tok_in += t_in
        total_tok_out += t_out
        total_cost += cost
        total_additions += adds
        total_deletions += dels

        tok_in_by_agent[ag] += t_in
        tok_out_by_agent[ag] += t_out
        if cost > 0:
            cost_agents.add(ag)
            cost_sessions += 1

        if s["git_branch"]:
            branch_counts[s["git_branch"]] += 1
            branch_agents.add(ag)

        # Daily aggregation
        if ts:
            day = _day_str(ts)
            da = day_agg.get(day)
            if da is None:
                da = {
                    "date": day,
                    "sessions": 0,
                    "active_ms": 0,
                    "prompts": 0,
                    "tools": 0,
                    "commands": 0,
                    "errors": 0,
                    "tokens_input": 0,
                    "tokens_output": 0,
                    "cost": 0.0,
                    "projects": set(),
                    "by_agent": defaultdict(lambda: {
                        "sessions": 0, "active_ms": 0, "prompts": 0,
                        "tools": 0, "tokens": 0, "cost": 0.0, "errors": 0,
                    }),
                }
                day_agg[day] = da
            da["sessions"] += 1
            da["active_ms"] += act
            da["prompts"] += prompts
            da["tools"] += tools
            da["commands"] += cmds
            da["errors"] += errs
            da["tokens_input"] += t_in
            da["tokens_output"] += t_out
            da["cost"] += cost
            if s["project_path"]:
                da["projects"].add(s["project_path"])
            ba = da["by_agent"][ag]
            ba["sessions"] += 1
            ba["active_ms"] += act
            ba["prompts"] += prompts
            ba["tools"] += tools
            ba["tokens"] += t_in + t_out
            ba["cost"] += cost
            ba["errors"] += errs

        # Agent aggregation
        aa = agent_agg.get(ag)
        if aa is None:
            aa = {
                "agent": ag,
                "sessions": 0,
                "active_ms": 0,
                "wall_ms": 0,
                "prompts": 0,
                "tools": 0,
                "files_touched": 0,
                "file_edits": 0,
                "file_writes": 0,
                "file_reads": 0,
                "commands": 0,
                "errors": 0,
                "tokens_input": 0,
                "tokens_output": 0,
                "cost": 0.0,
                "earliest": ts,
                "latest": s["ended_at"] or ts,
            }
            agent_agg[ag] = aa
        aa["sessions"] += 1
        aa["active_ms"] += act
        aa["wall_ms"] += wall
        aa["prompts"] += prompts
        aa["tools"] += tools
        aa["files_touched"] += files
        aa["file_edits"] += edits
        aa["file_writes"] += writes
        aa["file_reads"] += reads
        aa["commands"] += cmds
        aa["errors"] += errs
        aa["tokens_input"] += t_in
        aa["tokens_output"] += t_out
        aa["cost"] += cost
        if ts and (aa["earliest"] is None or ts < aa["earliest"]):
            aa["earliest"] = ts
        end_ts = s["ended_at"] or ts
        if end_ts and (aa["latest"] is None or end_ts > aa["latest"]):
            aa["latest"] = end_ts

        # Model aggregation
        mdl = s["model"] or "(unknown)"
        ma = model_agg.get(mdl)
        if ma is None:
            ma = {
                "model": mdl,
                "agents": set(),
                "sessions": 0,
                "active_ms": 0,
                "prompts": 0,
                "tools": 0,
                "file_edits": 0,
                "errors": 0,
                "tokens_input": 0,
                "tokens_output": 0,
                "cost": 0.0,
            }
            model_agg[mdl] = ma
        ma["agents"].add(ag)
        ma["sessions"] += 1
        ma["active_ms"] += act
        ma["prompts"] += prompts
        ma["tools"] += tools
        ma["file_edits"] += edits + writes
        ma["errors"] += errs
        ma["tokens_input"] += t_in
        ma["tokens_output"] += t_out
        ma["cost"] += cost

        # Project aggregation
        pp = s["project_path"] or "(unknown)"
        pn = s["project_name"] or (os.path.basename(pp) if pp != "(unknown)" else "(unknown)")
        pa = project_agg.get(pp)
        if pa is None:
            pa = {
                "project_path": pp,
                "project_name": pn,
                "is_container": s["is_container"],
                "sessions": 0,
                "notes": 0,
                "active_ms": 0,
                "prompts": 0,
                "tools": 0,
                "files_touched": 0,
                "file_edits": 0,
                "file_writes": 0,
                "file_reads": 0,
                "commands": 0,
                "errors": 0,
                "tokens_input": 0,
                "tokens_output": 0,
                "cost": 0.0,
                "agents": set(),
                "last_active": end_ts,
            }
            project_agg[pp] = pa
        pa["sessions"] += 1
        pa["active_ms"] += act
        pa["prompts"] += prompts
        pa["tools"] += tools
        pa["files_touched"] += files
        pa["file_edits"] += edits
        pa["file_writes"] += writes
        pa["file_reads"] += reads
        pa["commands"] += cmds
        pa["errors"] += errs
        pa["tokens_input"] += t_in
        pa["tokens_output"] += t_out
        pa["cost"] += cost
        pa["agents"].add(ag)
        if end_ts and (pa["last_active"] is None or end_ts > pa["last_active"]):
            pa["last_active"] = end_ts

    # Notes aggregation
    notes_by_day: Counter[str] = Counter()
    notes_by_project: Counter[str] = Counter()
    for n in notes:
        ts = n.get("started_at") or n.get("ended_at") or n.get("ingested_at")
        if ts:
            notes_by_day[_day_str(ts)] += 1
        pp = n.get("project_path") or ""
        pn = n.get("project_name") or (os.path.basename(pp) if pp else "(global)")
        notes_by_project[pn] += 1
        if pp in project_agg:
            project_agg[pp]["notes"] += 1

    # Heatmap & streaks
    active_days_sorted = sorted(day_agg.keys())
    cur_streak, longest_streak = _compute_streaks(active_days_sorted)
    avg_projects_per_day = (
        round(
            sum(len(day_agg[d]["projects"]) for d in active_days_sorted)
            / len(active_days_sorted),
            2,
        )
        if active_days_sorted
        else 0.0
    )

    heatmap = [
        {
            "date": d,
            "sessions": day_agg[d]["sessions"],
            "active_min": round(day_agg[d]["active_ms"] / 60000, 1),
            "prompts": day_agg[d]["prompts"],
            "tools": day_agg[d]["tools"],
            "errors": day_agg[d]["errors"],
            "tokens": day_agg[d]["tokens_input"] + day_agg[d]["tokens_output"],
            "cost": round(day_agg[d]["cost"], 4),
            "projects": len(day_agg[d]["projects"]),
            "max_parallel": parallel_by_day.get(d, 0),
        }
        for d in active_days_sorted
    ]

    # Timeline buckets (daily up to 90 days span, weekly above that)
    timeline_granularity = "day"
    if len(active_days_sorted) >= 2:
        span_days = (
            date.fromisoformat(active_days_sorted[-1])
            - date.fromisoformat(active_days_sorted[0])
        ).days
        if span_days > 110:
            timeline_granularity = "week"

    tl_buckets: dict[str, dict[str, Any]] = {}
    for d in active_days_sorted:
        bkey = _week_str(date.fromisoformat(d)) if timeline_granularity == "week" else d
        tb = tl_buckets.get(bkey)
        if tb is None:
            tb = {
                "bucket": bkey,
                "sessions": 0,
                "active_min": 0.0,
                "prompts": 0,
                "tools": 0,
                "errors": 0,
                "tokens_input": 0,
                "tokens_output": 0,
                "cost": 0.0,
                "by_agent": defaultdict(lambda: {
                    "sessions": 0, "active_min": 0.0, "prompts": 0,
                    "tools": 0, "tokens": 0, "cost": 0.0, "errors": 0,
                }),
            }
            tl_buckets[bkey] = tb
        da = day_agg[d]
        tb["sessions"] += da["sessions"]
        tb["active_min"] = round(tb["active_min"] + da["active_ms"] / 60000, 1)
        tb["prompts"] += da["prompts"]
        tb["tools"] += da["tools"]
        tb["errors"] += da["errors"]
        tb["tokens_input"] += da["tokens_input"]
        tb["tokens_output"] += da["tokens_output"]
        tb["cost"] = round(tb["cost"] + da["cost"], 4)
        for ag, ba in da["by_agent"].items():
            tba = tb["by_agent"][ag]
            tba["sessions"] += ba["sessions"]
            tba["active_min"] = round(tba["active_min"] + ba["active_ms"] / 60000, 1)
            tba["prompts"] += ba["prompts"]
            tba["tools"] += ba["tools"]
            tba["tokens"] += ba["tokens"]
            tba["cost"] = round(tba["cost"] + ba["cost"], 4)
            tba["errors"] += ba["errors"]

    timeline = []
    for bkey in sorted(tl_buckets.keys()):
        tb = tl_buckets[bkey]
        tb["by_agent"] = dict(tb["by_agent"])
        timeline.append(tb)

    # Finalize agent table
    agents_list = []
    for aa in sorted(agent_agg.values(), key=lambda x: -x["sessions"]):
        s_cnt = aa["sessions"]
        p_cnt = aa["prompts"]
        action_denom = max(aa["tools"] + aa["commands"], aa["errors"], 1)
        agents_list.append({
            **aa,
            "cost": round(aa["cost"], 4),
            "avg_active_ms": int(aa["active_ms"] / s_cnt) if s_cnt else 0,
            "tools_per_prompt": round(aa["tools"] / p_cnt, 2) if p_cnt else 0.0,
            "edits_per_prompt": round(
                (aa["file_edits"] + aa["file_writes"]) / p_cnt, 2
            ) if p_cnt else 0.0,
            "error_rate_pct": round((aa["errors"] / action_denom) * 100, 2) if aa["errors"] else 0.0,
        })

    # Finalize models
    models_list = []
    for ma in sorted(model_agg.values(), key=lambda x: -x["sessions"])[:40]:
        p_cnt = ma["prompts"]
        models_list.append({
            "model": ma["model"],
            "agents": sorted(ma["agents"]),
            "sessions": ma["sessions"],
            "active_ms": ma["active_ms"],
            "prompts": p_cnt,
            "tools": ma["tools"],
            "tools_per_prompt": round(ma["tools"] / p_cnt, 2) if p_cnt else 0.0,
            "file_edits": ma["file_edits"],
            "errors": ma["errors"],
            "tokens_input": ma["tokens_input"],
            "tokens_output": ma["tokens_output"],
            "cost": round(ma["cost"], 4),
        })

    # Finalize projects
    projects_list = []
    for pa in sorted(project_agg.values(), key=lambda x: (-x["active_ms"], -x["sessions"]))[:50]:
        writes_total = pa["file_edits"] + pa["file_writes"]
        projects_list.append({
            **pa,
            "agents": sorted(pa["agents"]),
            "cost": round(pa["cost"], 4),
            "rw_ratio": round(pa["file_reads"] / writes_total, 2) if writes_total else None,
        })

    # File hotspots & extensions
    hotspots = []
    for fs in sorted(
        file_stats.values(),
        key=lambda x: (-(x["edits"] + x["writes"]), -x["reads"]),
    )[:30]:
        hotspots.append({
            "path": fs["path"],
            "edits": fs["edits"],
            "writes": fs["writes"],
            "reads": fs["reads"],
            "deletes": fs["deletes"],
            "total": fs["edits"] + fs["writes"] + fs["reads"] + fs["deletes"],
            "sessions": len(fs["sessions"]),
            "project_name": fs["project_name"],
        })

    extensions = [
        {
            "ext": ext,
            "edits": vals["edits"],
            "writes": vals["writes"],
            "reads": vals["reads"],
            "modifications": vals["edits"] + vals["writes"],
        }
        for ext, vals in sorted(
            ext_stats.items(),
            key=lambda kv: (-(kv[1]["edits"] + kv[1]["writes"]), -kv[1]["reads"]),
        )[:20]
    ]

    # Commands
    commands = [
        {"command": cmd, "count": cnt, "sessions": len(cmd_sessions[cmd])}
        for cmd, cnt in cmd_counts.most_common(30)
    ]

    # Tools & MCP
    all_tool_names = set(tool_calls.keys()) | set(tool_errors.keys())
    tools_list = []
    for tname in all_tool_names:
        calls = tool_calls[tname]
        errs = tool_errors[tname]
        tot = calls + errs
        tools_list.append({
            "tool": tname,
            "calls": calls,
            "errors": errs,
            "total": tot,
            "error_rate_pct": round((errs / tot) * 100, 2) if tot else 0.0,
            "mcp_server": extract_mcp_server(tname),
        })
    tools_list.sort(key=lambda x: -x["total"])

    all_mcp_names = set(mcp_calls.keys()) | set(mcp_errors.keys())
    mcp_servers = []
    for srv in all_mcp_names:
        c = mcp_calls[srv]
        e = mcp_errors[srv]
        tot = c + e
        mcp_servers.append({
            "server": srv,
            "calls": c,
            "errors": e,
            "error_rate_pct": round((e / tot) * 100, 2) if tot else 0.0,
        })
    mcp_servers.sort(key=lambda x: -(x["calls"] + x["errors"]))

    # Error breakdown
    errors_by_tool = [
        t for t in sorted(tools_list, key=lambda x: -x["errors"]) if t["errors"] > 0
    ][:20]

    def _brief_session(s: dict[str, Any]) -> dict[str, Any]:
        p_cnt = s["prompt_count"] or 0
        t_cnt = s["tool_count"] or 0
        return {
            "id": s["id"],
            "agent": s["agent"],
            "project_name": s["project_name"] or "(unknown)",
            "project_path": s["project_path"] or "",
            "model": s["model"] or "",
            "git_branch": s["git_branch"] or "",
            "title": s["title"] or "(untitled)",
            "started_at": s["started_at"],
            "ended_at": s["ended_at"],
            "active_ms": s["active_ms"],
            "duration_ms": s["duration_ms"] or 0,
            "prompt_count": p_cnt,
            "tool_count": t_cnt,
            "tools_per_prompt": round(t_cnt / p_cnt, 1) if p_cnt else 0.0,
            "file_count": s["file_count"] or 0,
            "error_count": s["error_count"] or 0,
            "tokens_input": s["tokens_input"] or 0,
            "tokens_output": s["tokens_output"] or 0,
            "cost": round(float(s["cost"] or 0.0), 4),
        }

    top_error_sessions = [
        _brief_session(s)
        for s in sorted(sessions, key=lambda x: -x["error_count"])[:15]
        if s["error_count"] > 0
    ]

    # Clock matrix summary
    peak_val = -1
    peak_wd = 0
    peak_hr = 0
    clock_grid = []
    for wd in range(7):
        row_cells = []
        for hr in range(24):
            ev_n = clock_events[wd][hr]
            se_n = len(clock_sessions[wd][hr])
            if ev_n > peak_val:
                peak_val = ev_n
                peak_wd = wd
                peak_hr = hr
            row_cells.append({"events": ev_n, "sessions": se_n})
        clock_grid.append(row_cells)

    # Coverage notes (honesty!)
    tok_out_missing_agents = sorted(
        ag for ag in agent_agg
        if tok_in_by_agent[ag] > 0 and tok_out_by_agent[ag] == 0
    )
    cost_missing_agents = sorted(ag for ag in agent_agg if ag not in cost_agents)
    total_sessions_n = len(sessions)
    action_total = max(total_tools + total_commands, total_errors, 1)
    writes_all = total_edits + total_writes

    coverage = {
        "cost_agents": sorted(cost_agents),
        "cost_missing_agents": cost_missing_agents,
        "cost_session_pct": round((cost_sessions / total_sessions_n) * 100, 1) if total_sessions_n else 0.0,
        "tokens_out_missing_agents": tok_out_missing_agents,
        "branch_agents": sorted(branch_agents),
        "loc_available": (total_additions + total_deletions) > 0,
    }

    # Highlights
    highlights = {
        "recent": [_brief_session(s) for s in sessions[:25]],
        "longest_active": [
            _brief_session(s)
            for s in sorted(sessions, key=lambda x: -x["active_ms"])[:12]
        ],
        "most_autonomous": [
            _brief_session(s)
            for s in sorted(
                (s for s in sessions if (s["prompt_count"] or 0) >= 2 and (s["tool_count"] or 0) > 0),
                key=lambda x: -(x["tool_count"] / max(x["prompt_count"], 1)),
            )[:12]
        ],
        "heaviest_tokens": [
            _brief_session(s)
            for s in sorted(
                (s for s in sessions if (s["tokens_input"] or 0) + (s["tokens_output"] or 0) > 0),
                key=lambda x: -((x["tokens_input"] or 0) + (x["tokens_output"] or 0)),
            )[:12]
        ],
    }

    # Context switching series
    context_switching = {
        "avg_projects_per_day": avg_projects_per_day,
        "max_parallel_sessions": max_parallel_sessions,
        "daily": [
            {
                "date": d,
                "projects": len(day_agg[d]["projects"]),
                "sessions": day_agg[d]["sessions"],
                "max_parallel": parallel_by_day.get(d, 0),
            }
            for d in active_days_sorted[-90:]
        ],
    }

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)

    return {
        "meta": {
            "generated_at": int(time.time() * 1000),
            "compute_ms": elapsed_ms,
            "filters": {
                "days": days,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "agent": agent or "all",
                "project": project or "all",
                "model": model or "all",
                "exclude_containers": exclude_containers,
            },
            "filter_options": _filter_options(conn),
            "health": _db_health(conn, db_path),
        },
        "kpis": {
            "sessions": total_sessions_n,
            "notes": len(notes),
            "active_ms": total_active_ms,
            "wall_ms": total_wall_ms,
            "prompts": total_prompts,
            "tools": total_tools,
            "commands": total_commands,
            "files_touched": total_files_sum,
            "distinct_files": len(distinct_files_touched),
            "file_edits": total_edits,
            "file_writes": total_writes,
            "file_reads": total_reads,
            "rw_ratio": round(total_reads / writes_all, 2) if writes_all else None,
            "errors": total_errors,
            "error_rate_pct": round((total_errors / action_total) * 100, 2) if total_errors else 0.0,
            "autonomy_tools_per_prompt": round(total_tools / total_prompts, 2) if total_prompts else 0.0,
            "edits_per_prompt": round(writes_all / total_prompts, 2) if total_prompts else 0.0,
            "tokens_input": total_tok_in,
            "tokens_output": total_tok_out,
            "tokens_io_ratio": round(total_tok_in / total_tok_out, 1) if total_tok_out else None,
            "cost_reported": round(total_cost, 4),
            "active_days": len(active_days_sorted),
            "current_streak_days": cur_streak,
            "longest_streak_days": longest_streak,
            "max_parallel_sessions": max_parallel_sessions,
            "avg_projects_per_day": avg_projects_per_day,
            "distinct_projects": len(project_agg),
            "distinct_models": len(model_agg),
            "coverage": coverage,
        },
        "event_kinds": dict(event_kind_counts.most_common()),
        "heatmap": heatmap,
        "clock_matrix": {
            "grid": clock_grid,
            "peak_weekday": peak_wd,
            "peak_hour": peak_hr,
            "peak_events": max(peak_val, 0),
        },
        "timeline": {
            "granularity": timeline_granularity,
            "series": timeline,
        },
        "agents": agents_list,
        "models": models_list,
        "projects": projects_list,
        "context_switching": context_switching,
        "files": {
            "hotspots": hotspots,
            "extensions": extensions,
            "branches": [
                {"branch": b, "sessions": c}
                for b, c in branch_counts.most_common(20)
            ],
            "branch_agents": sorted(branch_agents),
        },
        "commands": commands,
        "tools": tools_list[:35],
        "mcp_servers": mcp_servers[:20],
        "nimrod_roi": {
            "total_calls": sum(nimrod_by_tool.values()),
            "by_tool": [{"tool": k, "calls": v} for k, v in nimrod_by_tool.most_common()],
            "by_agent": [{"agent": k, "calls": v} for k, v in nimrod_by_agent.most_common()],
            "by_project": [{"project": k, "calls": v} for k, v in nimrod_by_project.most_common(12)],
            "notes_total": len(notes),
            "notes_by_day": [{"date": d, "count": notes_by_day[d]} for d in sorted(notes_by_day.keys())],
            "notes_by_project": [
                {"project": k, "count": v} for k, v in notes_by_project.most_common(15)
            ],
        },
        "errors": {
            "total": total_errors,
            "by_agent": [
                {"agent": a["agent"], "errors": a["errors"], "error_rate_pct": a["error_rate_pct"]}
                for a in agents_list
            ],
            "by_tool": errors_by_tool,
            "by_day": [{"date": d, "count": errors_by_day[d]} for d in sorted(errors_by_day.keys())],
            "top_sessions": top_error_sessions,
        },
        "highlights": highlights,
    }


def list_sessions(
    conn: sqlite3.Connection,
    *,
    days: int | None = None,
    start_ms: int | None = None,
    end_ms: int | None = None,
    agent: str | None = None,
    project: str | None = None,
    model: str | None = None,
    date_str: str | None = None,
    query: str | None = None,
    exclude_containers: bool = False,
    include_notes: bool = False,
    sort: str = "started_at",
    limit: int = 40,
    offset: int = 0,
) -> dict[str, Any]:
    """Search and paginate sessions for the Explorer and drill-down views."""
    if date_str:
        try:
            d = date.fromisoformat(date_str)
            start_dt = datetime(d.year, d.month, d.day, 0, 0, 0)
            end_dt = start_dt + timedelta(days=1) - timedelta(milliseconds=1)
            start_ms = int(start_dt.timestamp() * 1000)
            end_ms = int(end_dt.timestamp() * 1000)
            days = None
        except ValueError:
            pass

    where, params = _session_where(
        days=days,
        start_ms=start_ms,
        end_ms=end_ms,
        agent=agent,
        project=project,
        model=model,
        include_notes=include_notes or (agent == "note"),
    )

    extra_clauses: list[str] = []
    if query and query.strip():
        q_like = f"%{query.strip()}%"
        extra_clauses.append(
            "(title LIKE ? OR project_name LIKE ? OR project_path LIKE ? OR model LIKE ? OR git_branch LIKE ?)"
        )
        params.extend([q_like, q_like, q_like, q_like, q_like])

    if extra_clauses:
        where = (where + " AND " if where else " WHERE ") + " AND ".join(extra_clauses)

    sort_map = {
        "started_at": "COALESCE(started_at, ended_at, ingested_at) DESC",
        "duration": "COALESCE(duration_ms, 0) DESC",
        "prompts": "prompt_count DESC",
        "tools": "tool_count DESC",
        "tokens": "(tokens_input + tokens_output) DESC",
        "cost": "cost DESC",
    }
    order_by = sort_map.get(sort, sort_map["started_at"])

    rows = conn.execute(
        f"""
        SELECT id, agent, project_name, project_path, model, git_branch,
               title, started_at, ended_at, duration_ms,
               prompt_count, tool_count, file_count,
               tokens_input, tokens_output, cost
        FROM sessions
        {where}
        ORDER BY {order_by}
        """,
        params,
    ).fetchall()

    filtered = []
    for r in rows:
        pp = r["project_path"] or ""
        if exclude_containers and pp and is_container_path(pp):
            continue
        filtered.append(dict(r))

    total = len(filtered)
    page = filtered[offset:offset + limit]

    # Attach exact active_ms and error_count for the page only (fast!)
    if page:
        pids = [s["id"] for s in page]
        placeholders = ",".join("?" * len(pids))
        ts_by_sid: dict[str, list[int]] = defaultdict(list)
        err_by_sid: Counter[str] = Counter()
        for r in conn.execute(
            f"SELECT session_id, kind, ts FROM events WHERE session_id IN ({placeholders})",
            pids,
        ).fetchall():
            if r["ts"] is not None:
                ts_by_sid[r["session_id"]].append(r["ts"])
            if r["kind"] == "error":
                err_by_sid[r["session_id"]] += 1
        for s in page:
            s["active_ms"] = estimate_active_time_ms(ts_by_sid.get(s["id"], []))
            s["error_count"] = err_by_sid.get(s["id"], 0)
            s["cost"] = round(float(s["cost"] or 0.0), 4)
            p_cnt = s["prompt_count"] or 0
            s["tools_per_prompt"] = round((s["tool_count"] or 0) / p_cnt, 1) if p_cnt else 0.0

    return {
        "total": total,
        "offset": offset,
        "limit": limit,
        "sessions": page,
    }


def get_session_detail(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    event_limit: int = 300,
) -> dict[str, Any] | None:
    """Return full details and timeline events for a single session."""
    row = conn.execute(
        """
        SELECT id, agent, session_id, project_path, project_name, git_branch,
               git_sha, model, title, summary, started_at, ended_at, duration_ms,
               prompt_count, tool_count, file_count, additions, deletions,
               tokens_input, tokens_output, cost, source_path
        FROM sessions
        WHERE id = ? OR session_id = ?
        LIMIT 1
        """,
        (session_id, session_id),
    ).fetchone()
    if row is None:
        return None

    data = dict(row)
    sid = data["id"]

    ev_rows = conn.execute(
        "SELECT ordinal, kind, ts, text, target, meta FROM events WHERE session_id = ? ORDER BY ordinal, id",
        (sid,),
    ).fetchall()

    timestamps: list[int] = []
    kind_counts: Counter[str] = Counter()
    file_counts: Counter[str] = Counter()
    events_out: list[dict[str, Any]] = []

    for idx, r in enumerate(ev_rows):
        kind = r["kind"]
        ts = r["ts"]
        target = r["target"]
        kind_counts[kind] += 1
        if ts is not None:
            timestamps.append(ts)
        if kind in FILE_KINDS and target:
            file_counts[target] += 1
        if idx < event_limit:
            meta = _parse_json(r["meta"])
            events_out.append({
                "ordinal": r["ordinal"],
                "kind": kind,
                "ts": ts,
                "target": target,
                "tool": meta.get("tool") if isinstance(meta.get("tool"), str) else None,
                "text": (r["text"] or "")[:600],
            })

    data["active_ms"] = estimate_active_time_ms(timestamps)
    data["cost"] = round(float(data["cost"] or 0.0), 4)
    data["total_events"] = len(ev_rows)
    data["events_truncated"] = len(ev_rows) > event_limit
    data["event_kinds"] = dict(kind_counts.most_common())
    data["error_count"] = kind_counts.get("error", 0)
    data["top_files"] = [{"path": p, "count": c} for p, c in file_counts.most_common(30)]
    data["events"] = events_out
    return data
