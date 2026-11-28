"""Tests for AgentBoard v2 stdlib HTTP + SSE web UI server."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

from agentboard.core import db
from agentboard.web import server


def _http_raw(url: str, *, method: str = "GET", body: dict | None = None) -> tuple[int, dict[str, str], bytes]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read()


def _http_json(url: str, *, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    code, _hdrs, raw = _http_raw(url, method=method, body=body)
    return code, json.loads(raw.decode("utf-8"))


def test_web_server_full_api_and_static_assets(tmp_path: Path) -> None:
    home = tmp_path / "ab_home"
    srv = server.create_server("127.0.0.1", 0, home=home)
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        # 1. Static files & cache headers + traversal protection
        code, hdrs, raw_html = _http_raw(f"{base}/")
        assert code == 200
        assert "text/html" in hdrs.get("Content-Type", "")
        assert hdrs.get("Cache-Control") == "no-cache"
        html = raw_html.decode("utf-8")
        assert "AgentBoard v2" in html
        assert "/static/app.css" in html
        assert "/static/app.js" in html

        code, hdrs, raw_css = _http_raw(f"{base}/static/app.css")
        assert code == 200
        assert "text/css" in hdrs.get("Content-Type", "")
        assert hdrs.get("Cache-Control") == "no-cache"
        css_txt = raw_css.decode("utf-8")
        assert "--bg-canvas" in css_txt
        assert ".msg-expand-btn" in css_txt

        code, hdrs, raw_js = _http_raw(f"{base}/static/app.js")
        assert code == 200
        assert "javascript" in hdrs.get("Content-Type", "")
        assert hdrs.get("Cache-Control") == "no-cache"
        assert "renderMarkdown" in raw_js.decode("utf-8")
        js_txt = raw_js.decode("utf-8")
        assert "isVisibleChatMessage" in js_txt
        assert "isLongChatMessage" in js_txt
        assert "Show more" in js_txt and "Show less" in js_txt

        code, hdrs, raw_fav = _http_raw(f"{base}/favicon.ico")
        assert code == 200
        assert "svg" in hdrs.get("Content-Type", "")
        assert b"<svg" in raw_fav

        code, bad_static = _http_json(f"{base}/static/../server.py")
        assert code == 403
        assert "forbidden" in bad_static["error"]

        # 2. Project add & set
        code, proj_res = _http_json(
            f"{base}/api/project",
            method="POST",
            body={
                "action": "add",
                "name": "webdemo",
                "workdir": str(tmp_path / "repo"),
                "description": "Demo workspace",
                "autonomy": "balanced",
                "cost_mode": "eco",
                "budget_usd": 15.0,
                "max_slots": 3,
            },
        )
        assert code == 200
        assert proj_res["project"]["name"] == "webdemo"
        assert proj_res["project"]["budget_usd"] == 15.0

        code, proj_upd = _http_json(
            f"{base}/api/project",
            method="POST",
            body={"action": "set", "name": "webdemo", "paused": True},
        )
        assert code == 200
        assert proj_upd["project"]["paused"] is True

        # 3. Goal & Chat
        code, goal_res = _http_json(
            f"{base}/api/goal",
            method="POST",
            body={"title": "Build web dashboard", "brief": "Use SSE", "project": "webdemo"},
        )
        assert code == 200
        gid = goal_res["goal"]["id"]
        assert goal_res["goal"]["project"] == "webdemo"

        code, chat_res = _http_json(
            f"{base}/api/chat",
            method="POST",
            body={"message": "Check status please", "project": "webdemo"},
        )
        assert code == 200
        assert chat_res["message"]["scope"] == "project:webdemo"

        # 4. Task lifecycle: add -> edit -> note -> show -> waves -> cancel -> retry -> done
        code, t1_res = _http_json(
            f"{base}/api/task",
            method="POST",
            body={
                "action": "add",
                "project": "webdemo",
                "goal_id": gid,
                "title": "Design schema",
                "type": "plan",
                "complexity": "standard",
                "body": "Define tables",
            },
        )
        assert code == 200
        t1_id = t1_res["task"]["id"]

        code, t2_res = _http_json(
            f"{base}/api/task",
            method="POST",
            body={
                "action": "add",
                "project": "webdemo",
                "goal_id": gid,
                "title": "Implement API",
                "deps": [t1_id],
            },
        )
        assert code == 200
        t2_id = t2_res["task"]["id"]

        code, note_res = _http_json(
            f"{base}/api/task",
            method="POST",
            body={"action": "note", "task_id": t1_id, "text": "Initial note"},
        )
        assert code == 200
        assert note_res["task"]["body"] == "Initial note"

        code, edit_res = _http_json(
            f"{base}/api/task",
            method="POST",
            body={"action": "edit", "task_id": t1_id, "priority": 5},
        )
        assert code == 200
        assert edit_res["task"]["priority"] == 5

        # Seed a run with an output log file to test snapshot tail & task.show latest_tail
        log_file = tmp_path / "run1.log"
        log_file.write_text("line one\nline two\n", encoding="utf-8")
        conn = db.connect(db.db_path(home))
        try:
            db.upsert_route(conn, "claude:sonnet", "claude", model="sonnet", bucket="claude-sub", tier_hint="strong", cost_rank=20)
            run_obj = db.create_run(
                conn,
                task_id=t1_id,
                scope="worker",
                harness="claude",
                model="sonnet",
                bucket="claude-sub",
                route_key="claude:sonnet",
                out_path=str(log_file),
            )
            db.finish_run(conn, run_obj.id, exit_code=0, outcome="agent_done", input=100, output=50, cost_usd=0.01)
            run_id = int(run_obj.id)
            # Post task:* worker chatter on t2_id and verify snapshot excludes it even without project filter
            db.post_message(conn, f"task:{t2_id}", "worker", "codex#1", "noisy worker chatter")
            db.post_message(conn, "overseer", "overseer", "overseer", "All good.")
        finally:
            conn.close()

        code, all_snap = _http_json(f"{base}/api/snapshot")
        assert code == 200
        assert all(not m["scope"].startswith("task:") for m in all_snap["messages"])
        assert any(m["scope"] == "overseer" and m["body"] == "All good." for m in all_snap["messages"])

        code, show_res = _http_json(f"{base}/api/task/{t1_id}")
        assert code == 200
        assert show_res["id"] == t1_id
        assert t2_id in show_res["dependents"]
        assert len(show_res["notes"]) == 1
        assert len(show_res["runs"]) == 1
        assert "line two" in show_res["latest_tail"]["text"]

        code, missing_task = _http_json(f"{base}/api/task/t_doesnotexist")
        assert code == 404

        # 5. Snapshot with tail=RUN_ID:BYTES, waves, outcomes, config
        code, snap = _http_json(f"{base}/api/snapshot?project=webdemo&closed=40&events_after=0&tail={run_id}:500")
        assert code == 200
        assert snap["schema_version"] == 2
        assert "line one" in snap["tail"]["text"]

        code, waves = _http_json(f"{base}/api/waves?project=webdemo")
        assert code == 200
        assert waves["tasks"] == 2
        assert len(waves["waves"]) == 2
        assert {"from": t1_id, "to": t2_id} in waves["edges"]

        code, outcomes = _http_json(f"{base}/api/outcomes?project=webdemo&since=7d")
        assert code == 200
        assert "totals" in outcomes
        assert outcomes["totals"]["runs"] == 1

        code, cfg = _http_json(f"{base}/api/config")
        assert code == 200
        assert any(item["key"] == "slots" for item in cfg["essential"])
        assert "slots" in cfg["values"]

        # Cancel, retry, done
        code, cancel_res = _http_json(f"{base}/api/task", method="POST", body={"action": "cancel", "task_id": t2_id, "why": "test"})
        assert code == 200
        assert cancel_res["task"]["status"] == "cancelled"

        code, retry_res = _http_json(f"{base}/api/task", method="POST", body={"action": "retry", "task_id": t2_id})
        assert code == 200
        assert retry_res["task"]["status"] == "open"

        code, done_res = _http_json(f"{base}/api/task", method="POST", body={"action": "done", "task_id": t1_id, "result": "schema ready"})
        assert code == 200
        assert done_res["task"]["status"] == "done"

        # 6. Allowlisted commands + 403 guards
        code, cmd_res = _http_json(
            f"{base}/api/command",
            method="POST",
            body={"command": "sys.runner", "args": {"action": "pause"}},
        )
        assert code == 200
        assert cmd_res["result"]["paused"] is True

        code, slots_res = _http_json(
            f"{base}/api/command",
            method="POST",
            body={"command": "sys.runner", "args": {"action": "slots", "value": 4}},
        )
        assert code == 200
        assert slots_res["result"]["slots"] == 4

        code, kill_res = _http_json(
            f"{base}/api/command",
            method="POST",
            body={"command": "sys.runner", "args": {"action": "kill", "value": run_id}},
        )
        assert code == 200
        assert kill_res["result"]["kill_requested"] == run_id

        code, cfg_set_res = _http_json(
            f"{base}/api/command",
            method="POST",
            body={"command": "sys.config", "args": {"action": "set", "key": "budget_daily_usd", "value": 25.0}},
        )
        assert code == 200
        assert cfg_set_res["result"]["budget_daily_usd"] == 25.0

        code, rt_dis = _http_json(
            f"{base}/api/command",
            method="POST",
            body={"command": "route.disable", "args": {"route_key": "claude:sonnet"}},
        )
        assert code == 200
        assert rt_dis["result"]["enabled"] is False

        code, rt_en = _http_json(
            f"{base}/api/command",
            method="POST",
            body={"command": "route.enable", "args": {"route_key": "claude:sonnet"}},
        )
        assert code == 200
        assert rt_en["result"]["enabled"] is True

        code, sh_res = _http_json(
            f"{base}/api/command",
            method="POST",
            body={"command": "sys.selfheal", "args": {"force": True}},
        )
        assert code == 200
        assert sh_res["ok"] is True

        # Non-allowlisted commands & disallowed sub-actions return 403
        code, bad_cmd = _http_json(
            f"{base}/api/command",
            method="POST",
            body={"command": "down", "args": {"now": True}},
        )
        assert code == 403
        assert "not allowlisted" in bad_cmd["error"]

        code, bad_runner = _http_json(
            f"{base}/api/command",
            method="POST",
            body={"command": "sys.runner", "args": {"action": "stop"}},
        )
        assert code == 403
        assert "not allowlisted" in bad_runner["error"]

        code, bad_cfg = _http_json(
            f"{base}/api/command",
            method="POST",
            body={"command": "sys.config", "args": {"action": "unset", "key": "slots"}},
        )
        assert code == 403
        assert "not allowlisted" in bad_cfg["error"]

        # 7. SSE single-frame verification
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
