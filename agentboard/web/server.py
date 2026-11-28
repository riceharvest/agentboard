"""Stdlib ThreadingHTTPServer + SSE live event stream for AgentBoard v2."""
from __future__ import annotations

import json
import threading
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from agentboard.api.commands import dispatch_command
from agentboard.api.snapshot import take_snapshot
from agentboard.core import db

_STATIC_HTML = Path(__file__).resolve().parent / "index.html"

ALLOWED_WEB_COMMANDS = frozenset({
    "sys.runner",
    "sys.selfheal",
    "task.retry",
    "task.cancel",
    "task.merge",
    "task.note",
    "task.done",
    "task.fail",
    "route.enable",
    "route.disable",
    "projects",
})


class AgentBoardWebServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], *, home: Path | str | None = None) -> None:
        self.ab_home = db.ab_home(home)
        self.stop_event = threading.Event()
        super().__init__(server_address, _WebHandler)

    def shutdown(self) -> None:
        self.stop_event.set()
        super().shutdown()


class _WebHandler(BaseHTTPRequestHandler):
    server: AgentBoardWebServer  # type: ignore[assignment]

    def log_message(self, fmt: str, *args: Any) -> None:  # pragma: no cover - quiet HTTP logs
        return

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > 1_048_576:
            raise ValueError("request body too large")
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path in ("/", "/index.html"):
            html = _STATIC_HTML.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if parsed.path == "/api/snapshot":
            project = qs.get("project", [None])[0] or None
            events_after_s = qs.get("events_after", [None])[0]
            tail_run_s = qs.get("tail_run", [None])[0]
            closed_s = qs.get("closed", [None])[0]
            conn = db.connect(db.db_path(self.server.ab_home))
            try:
                snap = take_snapshot(
                    conn,
                    project=project,
                    closed_limit=int(closed_s) if closed_s else 40,
                    events_after=int(events_after_s) if events_after_s is not None else None,
                    tail_run=int(tail_run_s) if tail_run_s is not None else None,
                )
                self._send_json(HTTPStatus.OK, snap)
            finally:
                conn.close()
            return

        if parsed.path == "/api/events":
            self._handle_sse(qs)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"not found: {parsed.path}"})

    def _handle_sse(self, qs: dict[str, list[str]]) -> None:
        project = qs.get("project", [None])[0] or None
        last_id_s = qs.get("events_after", [None])[0] or self.headers.get("Last-Event-ID")
        cursor = int(last_id_s) if last_id_s is not None else None
        once = qs.get("once", ["0"])[0] == "1"

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close" if once else "keep-alive")
        self.end_headers()
        if once:
            self.close_connection = True

        ticks = 0
        try:
            while not self.server.stop_event.is_set():
                conn = db.connect(db.db_path(self.server.ab_home))
                try:
                    snap = take_snapshot(conn, project=project, closed_limit=20, events_after=cursor)
                finally:
                    conn.close()
                new_cursor = int(snap.get("events_cursor") or 0)
                if cursor is None or new_cursor > cursor or ticks == 0:
                    cursor = new_cursor
                    payload = json.dumps(
                        {
                            "events_cursor": cursor,
                            "events": snap["events"],
                            "ts": snap["ts"],
                        },
                        default=str,
                    )
                    frame = f"id: {cursor}\nevent: snapshot\ndata: {payload}\n\n".encode("utf-8")
                    self.wfile.write(frame)
                    self.wfile.flush()
                elif ticks % 15 == 0:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                if once:
                    break
                ticks += 1
                if self.server.stop_event.wait(1.0):
                    break
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if parsed.path == "/api/chat":
            msg = str(body.get("message") or "").strip()
            if not msg:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "message is required"})
                return
            conn = db.connect(db.db_path(self.server.ab_home))
            try:
                from agentboard.overseer import engine

                res = engine.send_user_message(
                    conn,
                    msg,
                    project=body.get("project") or None,
                    goal_id=body.get("goal_id") or None,
                    author=str(body.get("author") or "user"),
                    run_sync=bool(body.get("run_sync")),
                )
                self._send_json(HTTPStatus.OK, res)
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            finally:
                conn.close()
            return

        if parsed.path == "/api/goal":
            title = str(body.get("title") or "").strip()
            if not title:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "title is required"})
                return
            conn = db.connect(db.db_path(self.server.ab_home))
            try:
                from agentboard.overseer import engine

                res = engine.create_user_goal(
                    conn,
                    title,
                    brief=str(body.get("brief") or ""),
                    project=body.get("project") or None,
                    workdir=str(body.get("workdir") or ""),
                    autonomy=body.get("autonomy") or None,
                    cost_mode=body.get("cost_mode") or None,
                    author=str(body.get("author") or "user"),
                    run_sync=bool(body.get("run_sync")),
                )
                self._send_json(HTTPStatus.OK, res)
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            finally:
                conn.close()
            return

        if parsed.path == "/api/command":
            cmd_name = str(body.get("command") or "").strip()
            if cmd_name not in ALLOWED_WEB_COMMANDS:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": f"command not allowlisted for web API: {cmd_name!r}"})
                return
            cmd_args = body.get("args") or {}
            if not isinstance(cmd_args, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "args must be a JSON object"})
                return
            try:
                out = dispatch_command(
                    cmd_name,
                    cmd_args,
                    home=self.server.ab_home,
                    actor=str(body.get("author") or "web"),
                    project=cmd_args.get("project"),
                    json_mode=True,
                )
                self._send_json(HTTPStatus.OK, {"ok": True, "result": out})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"not found: {parsed.path}"})


def create_server(host: str = "127.0.0.1", port: int = 7420, *, home: Path | str | None = None) -> AgentBoardWebServer:
    """Create a configured AgentBoardWebServer (use port=0 in tests)."""
    return AgentBoardWebServer((host, int(port)), home=home)


def serve_web(
    host: str = "127.0.0.1",
    port: int = 7420,
    *,
    home: Path | str | None = None,
    open_browser: bool = False,
) -> None:
    """Start the local AgentBoard Web UI + SSE server and serve until Ctrl-C."""
    srv = create_server(host=host, port=port, home=home)
    url = f"http://{host}:{srv.server_address[1]}/"
    print(f"AgentBoard Web UI listening at {url}", flush=True)
    if open_browser:
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.shutdown()
        srv.server_close()
