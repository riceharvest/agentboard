"""Tests for AgentBoard v2 stdlib HTTP + SSE web UI server."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

from agentboard.core import db
from agentboard.web import server


def _http_json(url: str, *, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def test_web_server_snapshot_chat_goal_command_and_sse(tmp_path: Path) -> None:
    home = tmp_path / "ab_home"
    srv = server.create_server("127.0.0.1", 0, home=home)
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            assert "AgentBoard v2" in html
            assert "Overseer Chat" in html

        code, snap = _http_json(f"{base}/api/snapshot")
        assert code == 200
        assert snap["schema_version"] == 2

        code, goal_res = _http_json(
            f"{base}/api/goal",
            method="POST",
            body={"title": "Build web dashboard", "brief": "Use SSE", "project": "webdemo"},
        )
        assert code == 200
        assert goal_res["goal"]["project"] == "webdemo"

        code, chat_res = _http_json(
            f"{base}/api/chat",
            method="POST",
            body={"message": "Check status please", "project": "webdemo"},
        )
        assert code == 200
        assert chat_res["message"]["scope"] == "project:webdemo"

        # Allowlisted command works; non-allowlisted command returns 403
        code, cmd_res = _http_json(
            f"{base}/api/command",
            method="POST",
            body={"command": "sys.runner", "args": {"action": "pause"}},
        )
        assert code == 200
        assert cmd_res["result"]["paused"] is True

        code, bad_cmd = _http_json(
            f"{base}/api/command",
            method="POST",
            body={"command": "sys.config", "args": {"action": "set", "key": "slots", "value": 99}},
        )
        assert code == 403
        assert "not allowlisted" in bad_cmd["error"]

        # SSE single-frame verification
        with urllib.request.urlopen(f"{base}/api/events?once=1", timeout=5) as sse:
            assert sse.status == 200
            assert "text/event-stream" in sse.headers.get("Content-Type", "")
            body = sse.read().decode("utf-8")
            assert "event: snapshot" in body
            assert "events_cursor" in body

        conn = db.connect(db.db_path(home))
        try:
            assert len(db.list_goals(conn, project="webdemo")) == 1
        finally:
            conn.close()
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)
