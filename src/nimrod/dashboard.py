"""On-demand local web server and static HTML exporter for Nimrod analytics."""

from __future__ import annotations

import importlib.resources
import json
import socket
import sys
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .analytics import (
    compute_dashboard,
    connect_readonly,
    get_session_detail,
    list_sessions,
)
from .config import Config

_SNAPSHOT_SENTINEL = "/*__NIMROD_SNAPSHOT__*/null"
_INITIAL_SENTINEL = "/*__NIMROD_INITIAL__*/null"


def load_dashboard_template() -> str:
    return (
        importlib.resources.files("nimrod")
        .joinpath("static/dashboard.html")
        .read_text(encoding="utf-8")
    )


def _safe_json_for_script(obj: Any) -> str:
    return (
        json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        .replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_dashboard_html(
    *,
    snapshot: dict[str, Any] | None = None,
    initial_filters: dict[str, Any] | None = None,
) -> str:
    html = load_dashboard_template()
    snap_js = _safe_json_for_script(snapshot) if snapshot is not None else "null"
    init_js = _safe_json_for_script(initial_filters) if initial_filters is not None else "null"
    return html.replace(_SNAPSHOT_SENTINEL, snap_js, 1).replace(_INITIAL_SENTINEL, init_js, 1)


def export_dashboard(
    cfg: Config,
    output: Path | str,
    *,
    days: int | None = None,
    agent: str | None = None,
    project: str | None = None,
    model: str | None = None,
    exclude_containers: bool = False,
) -> Path:
    conn = connect_readonly(cfg.db_path)
    try:
        payload = compute_dashboard(
            conn,
            days=days,
            agent=agent,
            project=project,
            model=model,
            exclude_containers=exclude_containers,
            db_path=cfg.db_path,
        )
    finally:
        conn.close()

    html = render_dashboard_html(snapshot=payload, initial_filters=payload["meta"]["filters"])
    out_path = Path(output).expanduser()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")
    return out_path


def _q_str(qs: dict[str, list[str]], key: str) -> str | None:
    vals = qs.get(key)
    if not vals:
        return None
    val = vals[0].strip()
    return val if val else None


def _q_int(qs: dict[str, list[str]], key: str) -> int | None:
    s = _q_str(qs, key)
    if s is None:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def _q_bool(qs: dict[str, list[str]], key: str) -> bool:
    s = (_q_str(qs, key) or "").lower()
    return s in ("1", "true", "yes", "on")


class _DashboardServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        db_path: Path,
        initial_filters: dict[str, Any] | None = None,
    ) -> None:
        self.db_path = db_path
        self.initial_filters = initial_filters or {}
        super().__init__(server_address, _DashboardHandler)


class _DashboardHandler(BaseHTTPRequestHandler):
    server: _DashboardServer

    def log_message(self, format: str, *args: Any) -> None:
        # Keep terminal quiet unless there's an error.
        return

    def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, data: Any) -> None:
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        try:
            if path in ("/", "/index.html"):
                html = render_dashboard_html(
                    snapshot=None,
                    initial_filters=self.server.initial_filters,
                ).encode("utf-8")
                self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html)
                return

            if path == "/api/health":
                self._send_json(HTTPStatus.OK, {"ok": True, "db": str(self.server.db_path)})
                return

            if path == "/api/dashboard":
                conn = connect_readonly(self.server.db_path)
                try:
                    data = compute_dashboard(
                        conn,
                        days=_q_int(qs, "days"),
                        start_ms=_q_int(qs, "start_ms"),
                        end_ms=_q_int(qs, "end_ms"),
                        agent=_q_str(qs, "agent"),
                        project=_q_str(qs, "project"),
                        model=_q_str(qs, "model"),
                        exclude_containers=_q_bool(qs, "exclude_containers"),
                        db_path=self.server.db_path,
                    )
                finally:
                    conn.close()
                self._send_json(HTTPStatus.OK, data)
                return

            if path == "/api/sessions":
                conn = connect_readonly(self.server.db_path)
                try:
                    limit = _q_int(qs, "limit") or 40
                    limit = max(1, min(limit, 200))
                    offset = max(0, _q_int(qs, "offset") or 0)
                    data = list_sessions(
                        conn,
                        days=_q_int(qs, "days"),
                        start_ms=_q_int(qs, "start_ms"),
                        end_ms=_q_int(qs, "end_ms"),
                        agent=_q_str(qs, "agent"),
                        project=_q_str(qs, "project"),
                        model=_q_str(qs, "model"),
                        date_str=_q_str(qs, "date"),
                        query=_q_str(qs, "q"),
                        exclude_containers=_q_bool(qs, "exclude_containers"),
                        include_notes=_q_bool(qs, "include_notes"),
                        sort=_q_str(qs, "sort") or "started_at",
                        limit=limit,
                        offset=offset,
                    )
                finally:
                    conn.close()
                self._send_json(HTTPStatus.OK, data)
                return

            if path.startswith("/api/session/"):
                sid = unquote(path[len("/api/session/"):])
                conn = connect_readonly(self.server.db_path)
                try:
                    detail = get_session_detail(conn, sid)
                finally:
                    conn.close()
                if detail is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "session not found"})
                else:
                    self._send_json(HTTPStatus.OK, detail)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        except FileNotFoundError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})


def create_server(
    cfg: Config,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    initial_filters: dict[str, Any] | None = None,
) -> _DashboardServer:
    if not cfg.db_path.exists():
        raise FileNotFoundError(
            f"Nimrod database not found at {cfg.db_path}. Run `nimrod ingest` first."
        )
    return _DashboardServer((host, port), cfg.db_path, initial_filters=initial_filters)


def serve_dashboard(
    cfg: Config,
    *,
    host: str = "127.0.0.1",
    port: int | None = None,
    open_browser: bool = True,
    initial_filters: dict[str, Any] | None = None,
) -> int:
    if not cfg.db_path.exists():
        print(
            f"Nimrod database not found at {cfg.db_path}. Run `nimrod ingest` first.",
            file=sys.stderr,
        )
        return 1

    desired_port = 8765 if port is None else port
    try:
        httpd = create_server(cfg, host=host, port=desired_port, initial_filters=initial_filters)
    except OSError:
        if port is not None:
            raise
        httpd = create_server(cfg, host=host, port=0, initial_filters=initial_filters)

    actual_host, actual_port = httpd.server_address[:2]
    url = f"http://{actual_host}:{actual_port}/"
    print(f"Nimrod dashboard running at {url}  (Ctrl+C to stop)", flush=True)

    if open_browser:
        threading.Timer(0.25, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.", flush=True)
    finally:
        httpd.server_close()
    return 0
