"""Stdlib ThreadingHTTPServer + SSE live event stream for AgentBoard v2."""
from __future__ import annotations

import json
import mimetypes
import threading
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from agentboard.api.commands import dispatch_command
from agentboard.api.snapshot import take_snapshot
from agentboard.core import config, db

_WEB_DIR = Path(__file__).resolve().parent
_STATIC_DIR = _WEB_DIR / "static"

_FAVICON_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none">'
    b'<rect width="24" height="24" rx="5" fill="#090b10"/>'
    b'<rect x="3" y="3" width="7.5" height="7.5" rx="2" stroke="#818cf8" stroke-width="2"/>'
    b'<rect x="13.5" y="3" width="7.5" height="7.5" rx="2" stroke="#06b6d4" stroke-width="2"/>'
    b'<rect x="3" y="13.5" width="7.5" height="7.5" rx="2" stroke="#10b981" stroke-width="2"/>'
    b'<path d="M13.5 17.25h7.5M17.25 13.5v7.5" stroke="#edf2f7" stroke-width="2" stroke-linecap="round"/>'
    b'</svg>'
)

_MIME_OVERRIDES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}

ALLOWED_WEB_COMMANDS = frozenset({
    "sys.runner",
    "sys.selfheal",
    "sys.config",
    "task.add",
    "task.edit",
    "task.approve",
    "task.deny",
    "task.retry",
    "task.cancel",
    "task.merge",
    "task.note",
    "task.done",
    "task.fail",
    "route.enable",
    "route.disable",
    "route.check",
    "projects",
})

ALLOWED_RUNNER_ACTIONS = frozenset({"status", "pause", "resume", "drain", "reload", "slots", "kill"})
ALLOWED_CONFIG_ACTIONS = frozenset({"ls", "get", "set"})
ALLOWED_TASK_ACTIONS = frozenset({"add", "retry", "cancel", "done", "note", "merge", "edit", "approve", "deny"})
ALLOWED_PROJECT_ACTIONS = frozenset({"ls", "add", "set", "rm"})


def _static_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _MIME_OVERRIDES:
        return _MIME_OVERRIDES[ext]
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def _tail_run_bytes(conn: Any, run_id: int, tail_bytes: int = 8000) -> dict[str, Any]:
    row = conn.execute("SELECT id, out_path, err_path FROM runs WHERE id=?", (int(run_id),)).fetchone()
    if row is None:
        return {"run_id": int(run_id), "text": ""}
    text = ""
    for col in ("out_path", "err_path"):
        p_str = row[col]
        if not p_str:
            continue
        p = Path(p_str)
        if not p.is_file():
            continue
        try:
            data = p.read_bytes()
            if len(data) > tail_bytes:
                data = data[-tail_bytes:]
            decoded = data.decode("utf-8", errors="replace")
            if decoded.strip():
                text = decoded
                break
        except OSError:
            continue
    return {"run_id": int(run_id), "text": text}


def _enrich_waves(conn: Any, waves_data: dict[str, Any]) -> dict[str, Any]:
    """Attach task metadata and dependency edges for the interactive SVG DAG view."""
    node_ids: set[str] = set()
    for wave in waves_data.get("waves") or []:
        for item in wave.get("tasks") or []:
            node_ids.add(str(item["id"]))

    if not node_ids:
        waves_data["edges"] = []
        return waves_data

    placeholders = ",".join("?" for _ in node_ids)
    id_list = sorted(node_ids)
    task_meta: dict[str, dict[str, Any]] = {}
    for r in conn.execute(
        f"SELECT id, type, complexity, goal_id, hold_reason, runnable, priority, route_pin "
        f"FROM tasks WHERE id IN ({placeholders})",
        id_list,
    ):
        task_meta[r["id"]] = {
            "type": r["type"],
            "complexity": r["complexity"],
            "goal_id": r["goal_id"],
            "hold_reason": r["hold_reason"],
            "runnable": bool(r["runnable"]),
            "priority": int(r["priority"] or 0),
            "route_pin": r["route_pin"],
        }

    deps_by_task: dict[str, list[str]] = {tid: [] for tid in node_ids}
    edges: list[dict[str, str]] = []
    for r in conn.execute("SELECT task_id, dep_id FROM deps ORDER BY dep_id, task_id"):
        tid = r["task_id"]
        did = r["dep_id"]
        if tid in node_ids and did in node_ids:
            deps_by_task[tid].append(did)
            edges.append({"from": did, "to": tid})

    for wave in waves_data.get("waves") or []:
        for item in wave.get("tasks") or []:
            tid = item["id"]
            meta = task_meta.get(tid, {})
            item.update(meta)
            item["deps"] = deps_by_task.get(tid, [])

    waves_data["edges"] = edges
    return waves_data


def _config_payload(conn: Any) -> dict[str, Any]:
    def _spec_row(key: str) -> dict[str, Any]:
        spec = config.KEY_SPECS[key]
        return {
            "key": key,
            "type": spec.type_name,
            "tier": spec.tier,
            "value": config.get_cfg(conn, key),
            "default": spec.default,
            "description": spec.description,
            "choices": list(spec.choices),
        }

    return {
        "essential": [_spec_row(k) for k in config.ESSENTIAL_KEYS],
        "advanced": [_spec_row(k) for k in config.ADVANCED_KEYS],
        "values": config.all_cfg(conn, include_advanced=True),
    }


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

    def _send_bytes(self, status: int, body: bytes, content_type: str, *, cache_control: str = "no-cache") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", cache_control="no-store")

    def _serve_static(self, rel_path: str) -> None:
        static_root = _STATIC_DIR.resolve()
        clean_rel = rel_path.lstrip("/")
        candidate = (static_root / clean_rel).resolve()
        try:
            candidate.relative_to(static_root)
        except ValueError:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden static path"})
            return
        if not candidate.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"static asset not found: {rel_path}"})
            return
        self._send_bytes(HTTPStatus.OK, candidate.read_bytes(), _static_mime(candidate), cache_control="no-cache")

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
            self._serve_static("index.html")
            return

        if parsed.path == "/favicon.ico":
            self._send_bytes(HTTPStatus.OK, _FAVICON_SVG, "image/svg+xml", cache_control="public, max-age=86400")
            return

        if parsed.path.startswith("/static/"):
            self._serve_static(parsed.path[len("/static/"):])
            return

        if parsed.path == "/api/snapshot":
            self._handle_get_snapshot(qs)
            return

        if parsed.path.startswith("/api/task/"):
            tid = urllib.parse.unquote(parsed.path[len("/api/task/"):]).strip()
            self._handle_get_task(tid)
            return

        if parsed.path == "/api/waves":
            self._handle_get_waves(qs)
            return

        if parsed.path == "/api/outcomes":
            self._handle_get_outcomes(qs)
            return

        if parsed.path == "/api/config":
            conn = db.connect(db.db_path(self.server.ab_home))
            try:
                self._send_json(HTTPStatus.OK, _config_payload(conn))
            finally:
                conn.close()
            return

        if parsed.path == "/api/events":
            self._handle_sse(qs)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"not found: {parsed.path}"})

    def _handle_get_snapshot(self, qs: dict[str, list[str]]) -> None:
        project = qs.get("project", [None])[0] or None
        events_after_s = qs.get("events_after", [None])[0]
        closed_s = qs.get("closed", [None])[0]
        tail_param = qs.get("tail", [None])[0]
        tail_run_s = qs.get("tail_run", [None])[0]
        tail_bytes_s = qs.get("tail_bytes", [None])[0]

        try:
            tail_run: int | None = None
            tail_bytes = 4000
            if tail_param:
                if ":" in tail_param:
                    r_str, b_str = tail_param.split(":", 1)
                    tail_run = int(r_str)
                    if b_str:
                        tail_bytes = max(256, min(200_000, int(b_str)))
                else:
                    tail_run = int(tail_param)
            elif tail_run_s is not None:
                tail_run = int(tail_run_s)
                if tail_bytes_s:
                    tail_bytes = max(256, min(200_000, int(tail_bytes_s)))

            closed_limit = int(closed_s) if closed_s else 40
            events_after = int(events_after_s) if events_after_s is not None else None
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid query parameter: {exc}"})
            return

        conn = db.connect(db.db_path(self.server.ab_home))
        try:
            snap = take_snapshot(
                conn,
                project=project,
                closed_limit=closed_limit,
                events_after=events_after,
                tail_run=tail_run,
                tail_bytes=tail_bytes,
            )
            self._send_json(HTTPStatus.OK, snap)
        finally:
            conn.close()

    def _handle_get_task(self, tid: str) -> None:
        if not tid:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "task id is required"})
            return
        conn = db.connect(db.db_path(self.server.ab_home))
        try:
            out = dispatch_command(
                "task.show",
                {"task_id": tid},
                conn=conn,
                home=self.server.ab_home,
                actor="web",
                json_mode=True,
            )
            runs = out.get("runs") or []
            if runs:
                latest_id = runs[0].get("id")
                if latest_id is not None:
                    out["latest_tail"] = _tail_run_bytes(conn, int(latest_id), 8000)
            self._send_json(HTTPStatus.OK, out)
        except KeyError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        finally:
            conn.close()

    def _handle_get_waves(self, qs: dict[str, list[str]]) -> None:
        from agentboard.overseer import digest

        project = qs.get("project", [None])[0] or None
        goal_id = qs.get("goal_id", [None])[0] or None
        conn = db.connect(db.db_path(self.server.ab_home))
        try:
            waves = digest.compute_waves(conn, project=project, goal_id=goal_id)
            self._send_json(HTTPStatus.OK, _enrich_waves(conn, waves))
        finally:
            conn.close()

    def _handle_get_outcomes(self, qs: dict[str, list[str]]) -> None:
        from agentboard.routing import outcomes

        project = qs.get("project", [None])[0] or None
        since_raw = qs.get("since", ["7d"])[0]
        by_raw = qs.get("by", ["type,harness,route"])[0] or "type,harness,route"
        try:
            since_s = None if not since_raw or since_raw.lower() == "all" else db.parse_dur(since_raw)
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        conn = db.connect(db.db_path(self.server.ab_home))
        try:
            rep = outcomes.ledger(conn, since_s=since_s, by=by_raw, project=project)
            self._send_json(HTTPStatus.OK, rep)
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        finally:
            conn.close()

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
            self._handle_post_chat(body)
            return

        if parsed.path == "/api/goal":
            self._handle_post_goal(body)
            return

        if parsed.path == "/api/project":
            self._handle_post_project(body)
            return

        if parsed.path == "/api/task":
            self._handle_post_task(body)
            return

        if parsed.path == "/api/command":
            self._handle_post_command(body)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"not found: {parsed.path}"})

    def _handle_post_chat(self, body: dict[str, Any]) -> None:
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

    def _handle_post_goal(self, body: dict[str, Any]) -> None:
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

    def _handle_post_project(self, body: dict[str, Any]) -> None:
        action = str(body.get("action") or "add").strip()
        if action not in ALLOWED_PROJECT_ACTIONS:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid project action: {action!r}"})
            return
        args: dict[str, Any] = {
            "action": action,
            "name": body.get("name"),
            "workdir": body.get("workdir"),
            "description": body.get("description"),
            "autonomy": body.get("autonomy"),
            "cost_mode": body.get("cost_mode"),
            "budget": body.get("budget_usd") if "budget_usd" in body else body.get("budget"),
            "slots": body.get("max_slots") if "max_slots" in body else body.get("slots"),
            "paused": body.get("paused"),
            "instructions": body.get("instructions"),
            "allowed_routes": body.get("allowed_routes"),
        }
        try:
            out = dispatch_command(
                "projects",
                args,
                home=self.server.ab_home,
                actor=str(body.get("author") or "web"),
                json_mode=True,
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "project": out})
        except KeyError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    def _handle_post_task(self, body: dict[str, Any]) -> None:
        action = str(body.get("action") or "").strip()
        if action not in ALLOWED_TASK_ACTIONS:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid task action: {action!r}"})
            return

        args = {k: v for k, v in body.items() if k not in ("action", "author")}
        if action == "add":
            if "goal_id" in args and "goal" not in args:
                args["goal"] = args.pop("goal_id")
            if "deps" in args and "dep" not in args:
                args["dep"] = args.pop("deps")
            if "resources" in args and "resource" not in args:
                args["resource"] = args.pop("resources")
        elif action == "edit":
            if "deps" in args and "dep" not in args:
                args["dep"] = args.pop("deps")
            if "resources" in args and "resource" not in args:
                args["resource"] = args.pop("resources")
        elif action == "note":
            if "note" in args and "text" not in args:
                args["text"] = args.pop("note")

        try:
            out = dispatch_command(
                f"task.{action}",
                args,
                home=self.server.ab_home,
                actor=str(body.get("author") or "web"),
                project=args.get("project"),
                json_mode=True,
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "task": out})
        except KeyError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    def _handle_post_command(self, body: dict[str, Any]) -> None:
        cmd_name = str(body.get("command") or "").strip()
        if cmd_name == "route.discover":
            cmd_name = "route.check"
        if cmd_name not in ALLOWED_WEB_COMMANDS:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": f"command not allowlisted for web API: {cmd_name!r}"})
            return
        cmd_args = body.get("args") or {}
        if not isinstance(cmd_args, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "args must be a JSON object"})
            return

        if cmd_name == "sys.runner":
            action = str(cmd_args.get("action") or "status").strip()
            if action not in ALLOWED_RUNNER_ACTIONS:
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"error": f"command action not allowlisted for web API: sys.runner {action!r}"},
                )
                return
        elif cmd_name == "sys.config":
            action = str(cmd_args.get("action") or "ls").strip()
            if action not in ALLOWED_CONFIG_ACTIONS:
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"error": f"command action not allowlisted for web API: sys.config {action!r}"},
                )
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
        except KeyError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})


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
