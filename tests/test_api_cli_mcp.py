"""Tests for AgentBoard v2 unified commands, CLI, auto-generated MCP parity, snapshot, and v1 import."""
from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from agentboard.api import cli, commands, import_v1, mcp, snapshot
from agentboard.core import db


def _isolated_env(home: Path) -> dict[str, str]:
    import os

    env = dict(os.environ)
    env["AB_HOME"] = str(home)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    return env


def test_cli_mcp_parity_and_schema() -> None:
    parser = cli.build_parser()
    assert parser is not None

    exposed = commands.mcp_commands()
    tools = mcp.mcp_tools()
    assert len(tools) == len(exposed)
    by_name = {t["name"]: t for t in tools}

    for expected_tool in (
        "ab_goal",
        "ab_chat",
        "ab_status",
        "ab_projects",
        "ab_sys_snapshot",
        "ab_task_add",
        "ab_route_ls",
        "ab_import_v1",
    ):
        assert expected_tool in by_name

    for cmd in exposed:
        tool = by_name[cmd.mcp_name]
        props = tool["inputSchema"]["properties"]
        assert set(props) == {a.name for a in cmd.args}
        expected_req = [a.name for a in cmd.args if a.required]
        assert tool["inputSchema"].get("required", []) == expected_req
        for a in cmd.args:
            if a.choices:
                assert props[a.name]["enum"] == list(a.choices)

    # All task.*, route.*, sys.* commands must be exposed in MCP
    for cmd in commands.COMMANDS:
        if cmd.group in ("task", "route", "sys"):
            assert cmd.mcp_expose is True
            assert cmd.mcp_name in by_name


def test_snapshot_structure_against_schema(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "ab_home"
    monkeypatch.setenv("AB_HOME", str(home))
    conn = db.connect()
    try:
        db.create_project(conn, "proj1", workdir=str(tmp_path))
        g = db.create_goal(conn, "proj1", "Goal 1")
        t1 = db.create_task(conn, "proj1", "Task 1", goal_id=g.id, verify="true")
        t2 = db.create_task(conn, "proj1", "Task 2", goal_id=g.id, deps=[t1.id])
        db.update_task(conn, t1.id, park={"kind": "pid", "pid": 999999, "note": "job"})
        log_file = tmp_path / "run.log"
        log_file.write_text("line1\nline2\n", encoding="utf-8")
        run = db.create_run(conn, task_id=t1.id, harness="codex", model="gpt-5", out_path=str(log_file))
        db.post_message(conn, f"goal:{g.id}", "user", "user", "hi overseer")
        db.upsert_route(conn, "codex:gpt-5", "codex", model="gpt-5", bucket="codex")
        db.upsert_route(conn, "claude:sonnet", "claude", model="claude-sonnet-4-6", bucket="claude-sub")
        db.kv_set(
            conn,
            "_plan",
            {
                "data": {
                    "five_hour": 42.0,
                    "seven_day": 19.0,
                    "five_hour_resets": "2099-01-01T12:00:00Z",
                    "seven_day_resets": "2099-01-06T12:00:00Z",
                },
                "ts": db.now(),
            },
        )

        snap = snapshot.take_snapshot(conn, project="proj1", events_after=0, tail_run=run.id, tail_bytes=200)
        schema_path = Path(__file__).resolve().parent.parent / "agentboard" / "api" / "snapshot.schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        for req_key in schema["required"]:
            assert req_key in snap
        assert snap["schema_version"] == 2
        assert snap["runner"]["active"] == 1
        assert len(snap["runner"]["jobs"]) == 1
        assert snap["tail"] == {"run_id": run.id, "text": "line1\nline2\n"}
        states = {t["id"]: t["state"] for t in snap["tasks"]}
        assert states[t1.id] == "running"
        assert states[t2.id] == "waiting"
        buckets_by_name = {b["bucket"]: b for b in snap["usage"]["buckets"]}
        assert "claude-sub" in buckets_by_name
        assert [w["name"] for w in buckets_by_name["claude-sub"]["windows"]] == ["5h", "7d"]
        assert buckets_by_name["claude-sub"]["windows"][0]["used"] == 42.0
    finally:
        conn.close()


def test_cli_end_to_end_and_chat_repl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "ab_home"
    repo_root = Path(__file__).resolve().parent.parent
    env = _isolated_env(home)

    def run_ab(*args: str) -> dict | list:
        proc = subprocess.run(
            [sys.executable, str(repo_root / "ab"), "--home", str(home), "--json", *args],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        return json.loads(proc.stdout)

    ver = run_ab("sys", "version")
    assert ver["version"] == "2.0.0"
    assert ver["schema_version"] == 2

    proj_dir = tmp_path / "sample_repo"
    proj_dir.mkdir()
    init_res = run_ab("init", "--workdir", str(proj_dir), "--project", "sample", "--here")
    assert init_res["project"]["name"] == "sample"

    p_ls = run_ab("projects", "ls")
    assert [p["name"] for p in p_ls] == ["sample"]

    goal_res = run_ab("goal", "Build widget", "--brief", "With tests", "-p", "sample")
    gid = goal_res["goal"]["id"]
    assert gid.startswith("g_")

    chat_res = run_ab("chat", "Prioritize tests", "-p", "sample", "--goal", gid)
    assert chat_res["message"]["scope"] == f"goal:{gid}"

    plan_json = json.dumps([
        {"key": "a", "title": "Write code", "verify": "true", "goal_id": gid},
        {"key": "b", "title": "Review code", "type": "review", "deps": ["a"], "goal_id": gid},
    ])
    plan_res = run_ab("task", "plan", "-p", "sample", "--json-plan", plan_json)
    assert plan_res["created"] == 2
    t_a, t_b = plan_res["tasks"][0]["id"], plan_res["tasks"][1]["id"]

    # Verify fail blocks `task done`, passing verify succeeds
    run_ab("task", "edit", t_a, "--verify", "false")
    fail_proc = subprocess.run(
        [sys.executable, str(repo_root / "ab"), "--home", str(home), "--json", "task", "done", t_a, "done"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert fail_proc.returncode == 1
    run_ab("task", "edit", t_a, "--verify", "true")
    done_res = run_ab("task", "done", t_a, "verified ok")
    assert done_res["status"] == "done"

    waves = run_ab("task", "waves", "-p", "sample")
    assert "waves" in waves

    rt = run_ab("route", "add", "claude:sonnet", "--tier", "standard", "--cost-rank", "40")
    assert rt["route_key"] == "claude:sonnet"
    dis = run_ab("route", "disable", "claude:sonnet", "--reason", "test")
    assert dis["enabled"] is False and dis["health_state"] == "disabled"
    en = run_ab("route", "enable", "claude:sonnet")
    assert en["enabled"] is True and en["health_state"] == "healthy"
    assert run_ab("route", "limits") == []

    status = run_ab("status", "-p", "sample")
    assert status["goals"][0]["id"] == gid

    # sys runner kill queues run_id into kv._kill_runs
    kill_res = run_ab("sys", "runner", "kill", "42")
    assert kill_res["kill_requested"] == 42
    assert 42 in kill_res["kill_runs"]

    # Chat REPL mode
    monkeypatch.setenv("AB_HOME", str(home))
    monkeypatch.setattr(sys, "stdin", io.StringIO("Hello from REPL\n/quit\n"))
    rc = cli.main(["--home", str(home), "-p", "sample", "chat"])
    assert rc == 0


def test_mcp_stdio_protocol(tmp_path: Path) -> None:
    home = tmp_path / "ab_home"
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "ab_goal", "arguments": {"title": "Ship MCP", "project": "mcpproj"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "ab_task_add", "arguments": {"title": "Add test", "project": "mcpproj"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "ab_sys_snapshot", "arguments": {"project": "mcpproj"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "ab_nonexistent", "arguments": {}},
        },
    ]
    in_buf = io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n")
    out_buf = io.StringIO()
    rc = mcp.serve_stdio(in_buf, out_buf, home=home, actor="mcp")
    assert rc == 0

    responses = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
    assert len(responses) == 6  # notification produces no response
    assert responses[0]["result"]["serverInfo"]["name"] == "agentboard"
    assert any(t["name"] == "ab_goal" for t in responses[1]["result"]["tools"])
    assert responses[2]["result"]["isError"] is False
    assert responses[3]["result"]["isError"] is False
    snap = responses[4]["result"]["structuredContent"]
    assert snap["schema_version"] == 2
    assert len(snap["goals"]) == 1 and len(snap["tasks"]) == 1
    assert responses[5]["error"]["code"] == -32602


def test_import_v1_database(tmp_path: Path) -> None:
    v1_path = tmp_path / "legacy_v1.sqlite"
    v1 = sqlite3.connect(str(v1_path))
    v1.executescript(
        """
        CREATE TABLE boards(name TEXT PRIMARY KEY, description TEXT, paused INTEGER, max_slots INTEGER, default_workdir TEXT, routes TEXT);
        CREATE TABLE tasks(
          id TEXT PRIMARY KEY, board TEXT, title TEXT, body TEXT, status TEXT, priority INTEGER,
          labels TEXT, tier TEXT, harness TEXT, model TEXT, workdir TEXT, runnable INTEGER,
          attempts INTEGER, max_attempts INTEGER, not_before REAL, cmd TEXT, key TEXT, verify TEXT,
          created_by TEXT, created_at REAL, updated_at REAL
        );
        CREATE TABLE deps(task_id TEXT, dep_id TEXT, PRIMARY KEY(task_id, dep_id));
        """
    )
    v1.execute(
        "INSERT INTO boards VALUES(?, ?, 0, 3, ?, ?)",
        ("alpha", "Alpha project", str(tmp_path), '["claude:sonnet"]'),
    )
    v1.execute("INSERT INTO boards VALUES('empty_idle', '', 0, NULL, '', NULL)")
    v1.execute(
        "INSERT INTO tasks VALUES('t_goal0001', 'alpha', 'Launch alpha', 'Full brief', 'open', 5, ?, 'high', NULL, NULL, NULL, 1, 0, 3, NULL, NULL, 'gkey', NULL, 'user', 1.0, 1.0)",
        ('{"type": "goal"}',),
    )
    v1.execute(
        "INSERT INTO tasks VALUES('t_work0001', 'alpha', 'Build core', 'Do work', 'claimed', 2, ?, 'high', 'codex', 'gpt-5', NULL, 1, 1, 4, NULL, NULL, NULL, 'pytest -q', 'user', 2.0, 2.0)",
        ('{"type": "code", "gpu": "1"}',),
    )
    v1.execute(
        "INSERT INTO tasks VALUES('t_work0002', 'alpha', 'Verify core', 'Check', 'open', 1, ?, 'low', NULL, NULL, NULL, 1, 0, 3, NULL, 'echo ok', NULL, NULL, 'user', 3.0, 3.0)",
        ('{"goal": "alpha-release"}',),
    )
    v1.execute(
        "INSERT INTO tasks VALUES('t_done9999', 'alpha', 'Old done', '', 'done', 0, '{}', 'medium', NULL, NULL, NULL, 1, 0, 3, NULL, NULL, NULL, NULL, 'user', 0.5, 0.5)"
    )
    v1.execute("INSERT INTO deps VALUES('t_work0001', 't_goal0001')")
    v1.execute("INSERT INTO deps VALUES('t_work0002', 't_work0001')")
    v1.commit()
    v1.close()

    v2 = db.connect(tmp_path / "v2.sqlite")
    try:
        dry = import_v1.import_v1_db(v1_path, v2, dry_run=True)
        assert dry["projects_imported"] == 1
        assert dry["goals_imported"] == 2
        assert dry["tasks_imported"] == 2
        assert dry["closed_skipped"] == 1
        assert db.list_projects(v2) == []

        res = import_v1.import_v1_db(v1_path, v2, dry_run=False)
        assert res["tasks_imported"] == 2
        assert res["deps_imported"] == 1

        proj = db.get_project(v2, "alpha")
        assert proj is not None and proj.max_slots == 3
        t1 = db.get_task(v2, "t_work0001")
        t2 = db.get_task(v2, "t_work0002")
        assert t1 is not None
        assert t1.status == "open"
        assert t1.complexity == "hard"
        assert t1.resources == ["gpu"]
        assert t1.route_pin == "codex:gpt-5"
        assert t1.goal_id == "g_goal0001"
        assert t2 is not None
        assert t2.type == "cmd"
        assert t2.deps == ["t_work0001"]
    finally:
        v2.close()


def test_route_caps_cli_and_mcp(tmp_path: Path) -> None:
    home = tmp_path / "ab_home"
    repo_root = Path(__file__).resolve().parent.parent
    env = _isolated_env(home)

    def run_ab(*args: str) -> dict | list:
        proc = subprocess.run(
            [sys.executable, str(repo_root / "ab"), "--home", str(home), "--json", *args],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        return json.loads(proc.stdout)

    assert run_ab("route", "caps", "ls") == {"caps": {}}

    res1 = run_ab(
        "route",
        "caps",
        "set",
        "claude-sub",
        "--window",
        "5h",
        "--max-5h-pct",
        "97",
        "--max-7d-pct",
        "97",
        "--pace-lead-h",
        "0.25",
        "--pace-7d-lead-h",
        "1",
        "--ignore-7d-until",
        "+12h",
    )
    c_sub = res1["caps"]["claude-sub"]
    assert c_sub["window"] == "5h"
    assert c_sub["max_5h_pct"] == 97.0
    assert c_sub["max_7d_pct"] == 97.0
    assert c_sub["pace_lead_h"] == 0.25
    assert c_sub["pace_7d_lead_h"] == 1.0
    assert isinstance(c_sub["ignore_7d_until"], float)

    # Partial update preserves existing fields and can clear ignore_7d_until
    res2 = run_ab("route", "caps", "set", "claude-sub", "--max-5h-pct", "90", "--ignore-7d-until", "clear")
    assert res2["caps"]["claude-sub"]["max_5h_pct"] == 90.0
    assert res2["caps"]["claude-sub"]["max_7d_pct"] == 97.0
    assert "ignore_7d_until" not in res2["caps"]["claude-sub"]

    res3 = run_ab(
        "route",
        "caps",
        "set",
        "hermes-opencode-go",
        "--provider",
        "opencode-go",
        "--windows",
        '{"7d": 40, "30d": 85}',
        "--max-pct",
        '{"5h": 90, "7d": 90, "30d": 90}',
        "--pace-lead-h",
        "1",
    )
    assert res3["cap"]["provider"] == "opencode-go"
    assert res3["cap"]["windows"] == {"7d": 40.0, "30d": 85.0}
    assert res3["cap"]["max_pct"] == {"5h": 90.0, "7d": 90.0, "30d": 90.0}

    res4 = run_ab(
        "route",
        "caps",
        "set",
        "api-bucket",
        "--window",
        "24h",
        "--max-output",
        "50000",
        "--max-cost",
        "4.5",
        "--max-runs",
        "10",
        "--max-calls",
        "25",
    )
    assert res4["cap"] == {
        "window": "24h",
        "max_output": 50000,
        "max_cost": 4.5,
        "max_runs": 10,
        "max_calls": 25,
    }

    ls_filtered = run_ab("route", "caps", "ls", "api-bucket")
    assert list(ls_filtered["caps"]) == ["api-bucket"]

    cleared = run_ab("route", "caps", "clear", "api-bucket")
    assert cleared["cleared"] == "api-bucket" and cleared["existed"] is True
    assert "api-bucket" not in cleared["caps"]
    assert "claude-sub" in cleared["caps"]

    # MCP parity for ab_route_caps
    tools = {t["name"]: t for t in mcp.mcp_tools()}
    caps_props = tools["ab_route_caps"]["inputSchema"]["properties"]
    for field in (
        "action",
        "bucket",
        "window",
        "max_output",
        "max_cost",
        "max_runs",
        "max_calls",
        "max_5h_pct",
        "max_7d_pct",
        "pace_lead_h",
        "pace_7d_lead_h",
        "ignore_7d_until",
        "provider",
        "windows",
        "max_pct",
    ):
        assert field in caps_props

    resp = mcp.handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "ab_route_caps",
                "arguments": {
                    "action": "set",
                    "bucket": "openai-codex",
                    "window": "5h",
                    "pace_lead_h": 6.0,
                },
            },
        },
        home=home,
    )
    assert resp is not None and resp["result"]["isError"] is False
    assert resp["result"]["structuredContent"]["caps"]["openai-codex"] == {
        "window": "5h",
        "pace_lead_h": 6.0,
    }


def test_import_v1_preserves_caps_and_usage_rates(tmp_path: Path) -> None:
    from agentboard.core import config

    v1_path = tmp_path / "v1_control.sqlite"
    v1 = sqlite3.connect(str(v1_path))
    v1.executescript(
        """
        CREATE TABLE tasks(
          id TEXT PRIMARY KEY, board TEXT, title TEXT, body TEXT, status TEXT, priority INTEGER,
          labels TEXT, tier TEXT, harness TEXT, model TEXT, workdir TEXT, runnable INTEGER,
          attempts INTEGER, max_attempts INTEGER, not_before REAL, cmd TEXT, key TEXT, verify TEXT,
          created_by TEXT, created_at REAL, updated_at REAL
        );
        CREATE TABLE control(key TEXT PRIMARY KEY, value TEXT);
        """
    )
    v1.execute(
        "INSERT INTO control VALUES('caps', ?)",
        (json.dumps({"claude-sub": {"max_5h_pct": 97.0}, "openai-codex": {"pace_lead_h": 6.0}}),),
    )
    v1.execute(
        "INSERT INTO control VALUES('usage_rates', ?)",
        (json.dumps({"hermes-opencode-go": {"input": 0.15, "output": 0.6}, "custom-api": {"input": 1.0, "output": 2.0}}),),
    )
    v1.commit()
    v1.close()

    v2 = db.connect(tmp_path / "v2.sqlite")
    try:
        # Pre-seed one bucket in each so merge must NOT clobber existing v2 entries
        config.set_cfg(v2, "caps", {"claude-sub": {"max_5h_pct": 80.0}})
        config.set_cfg(v2, "usage_rates", {"custom-api": {"input": 9.9, "output": 9.9}})

        dry = import_v1.import_v1_db(v1_path, v2, dry_run=True)
        assert dry["caps_imported"] == 1
        assert dry["usage_rates_imported"] == 1
        assert config.get_cfg(v2, "caps") == {"claude-sub": {"max_5h_pct": 80.0}}

        res = import_v1.import_v1_db(v1_path, v2, dry_run=False)
        assert res["caps_imported"] == 1
        assert res["usage_rates_imported"] == 1
        assert config.get_cfg(v2, "caps") == {
            "claude-sub": {"max_5h_pct": 80.0},
            "openai-codex": {"pace_lead_h": 6.0},
        }
        assert config.get_cfg(v2, "usage_rates") == {
            "custom-api": {"input": 9.9, "output": 9.9},
            "hermes-opencode-go": {"input": 0.15, "output": 0.6},
        }
    finally:
        v2.close()
