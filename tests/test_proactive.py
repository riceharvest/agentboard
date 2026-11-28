"""Tests for AgentBoard proactivity: proposal cards, edit diffs, decline memory, watch gates, repeat auto-pause, sensors, and web API."""
from __future__ import annotations

import json
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from agentboard.api import commands, snapshot
from agentboard.core import config, db
from agentboard.overseer import digest, engine, notify, proactive, wake
from agentboard.packs import loader as pack_loader
from agentboard.prompts import composer
from agentboard.runtime import runner as rt_runner
from agentboard.runtime import selfheal
from agentboard.web import server as web_server


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "ab_home"
    monkeypatch.setenv("AB_HOME", str(home))
    conn = db.connect()
    try:
        yield conn, home, tmp_path
    finally:
        conn.close()


def test_proposal_gating_approve_always_and_staleness(env) -> None:
    conn, home, _ = env
    db.create_project(conn, "app", autonomy="supervised")

    # Overseer creating a task on a supervised project is held behind an approval card.
    res = commands.dispatch_command(
        "task.add",
        {
            "project": "app",
            "title": "Run post-deploy smoke test",
            "not_before": "+30m",
            "reason": "Verify release health 30m after deploy",
        },
        conn=conn,
        home=home,
        actor="overseer",
    )
    assert res["awaiting_approval"] is True
    assert res["runnable"] is False
    assert res["hold_reason"] == proactive.HOLD_AWAITING_APPROVAL
    assert db.ready_tasks(conn, project="app") == []

    # Proposal creation must NOT wake the Overseer in a loop.
    w = wake.evaluate_wake(conn, commit=True)
    assert w["wake"] is False

    # Stale one-shot approval check: if approved after target instant + grace, refuse unless --force.
    tid = res["id"]
    stale_out = proactive.approve_task(conn, tid, now_ts=float(res["not_before"]) + proactive.ONESHOT_GRACE_S + 30.0)
    assert stale_out["ok"] is False
    assert stale_out["stale"] is True
    assert db.get_task(conn, tid).runnable is False

    # Approve with --always + --force unlocks task and grants standing project create-approval.
    ok_out = commands.dispatch_command(
        "task.approve",
        {"task_id": tid, "always": True, "force": True},
        conn=conn,
        home=home,
        actor="user",
    )
    assert ok_out["ok"] is True
    assert ok_out["granted_always"] is True
    assert db.get_task(conn, tid).runnable is True
    assert db.get_task(conn, tid).hold_reason is None

    # Subsequent non-explicit overseer creation in the same project skips create approval.
    res2 = commands.dispatch_command(
        "task.add",
        {"project": "app", "title": "Follow-up lint"},
        conn=conn,
        home=home,
        actor="overseer",
    )
    assert res2.get("awaiting_approval") is None
    assert res2["runnable"] is True


def test_edit_approval_diff_and_standing_grant_never_covers_edits(env) -> None:
    conn, home, _ = env
    db.create_project(conn, "app", autonomy="autonomous")
    proactive.grant_project_auto(conn, "app", actor="user")

    created = commands.dispatch_command(
        "task.add",
        {
            "project": "app",
            "title": "Check staging health",
            "cmd": "curl -fsS http://staging/health",
            "recur_every": "1h",
            "max_runs": 4,
        },
        conn=conn,
        home=home,
        actor="user",
    )
    tid = created["id"]

    # Overseer attempts a substantive edit on a recurring task -> staged as edit approval even with grant!
    staged = commands.dispatch_command(
        "task.edit",
        {"task_id": tid, "cmd": "curl -fsS http://prod/health", "recur_every": "15m"},
        conn=conn,
        home=home,
        actor="overseer",
    )
    assert staged["awaiting_edit_approval"] is True
    assert staged["hold_reason"] == proactive.HOLD_AWAITING_EDIT
    assert "cmd" in staged["changes"]
    assert staged["changes"]["cmd"]["old"] == "curl -fsS http://staging/health"
    assert staged["changes"]["cmd"]["new"] == "curl -fsS http://prod/health"
    # Live field untouched until user approves!
    assert db.get_task(conn, tid).cmd == "curl -fsS http://staging/health"

    # Deny leaves original task intact and records preference.
    denied = commands.dispatch_command(
        "task.deny",
        {"task_id": tid, "why": "keep staging only"},
        conn=conn,
        home=home,
        actor="user",
    )
    assert denied["declined"] is True
    assert denied["kind"] == "edit"
    t_after_deny = db.get_task(conn, tid)
    assert t_after_deny.cmd == "curl -fsS http://staging/health"
    assert t_after_deny.hold_reason is None
    assert t_after_deny.runnable is True
    assert any("keep staging only" in proactive.format_decline(d) for d in proactive.recent_declines(conn, project="app"))

    # Stage edit again and approve -> changes apply atomically, always-grant never flips for edits.
    commands.dispatch_command(
        "task.edit",
        {"task_id": tid, "recur_every": "30m"},
        conn=conn,
        home=home,
        actor="overseer",
    )
    approved = commands.dispatch_command(
        "task.approve",
        {"task_id": tid, "always": True},
        conn=conn,
        home=home,
        actor="user",
    )
    assert approved["ok"] is True
    assert approved["kind"] == "edit"
    assert approved["granted_always"] is False
    t_final = db.get_task(conn, tid)
    assert t_final.recur_every == "30m"
    assert t_final.hold_reason is None
    assert t_final.runnable is True


def test_decline_memory_in_prompt_digest_and_hardened_silent(env) -> None:
    conn, home, _ = env
    db.create_project(conn, "repo", autonomy="balanced")

    prop = commands.dispatch_command(
        "task.add",
        {
            "project": "repo",
            "title": "Nightly formatting sweep",
            "recur_every": "24h",
            "propose": True,
            "reason": "Keep code formatted",
        },
        conn=conn,
        home=home,
        actor="overseer",
    )
    commands.dispatch_command(
        "task.deny",
        {"task_id": prop["id"], "why": "don't run auto formatters"},
        conn=conn,
        home=home,
        actor="user",
    )
    # Declining must not trigger a wake loop.
    assert wake.evaluate_wake(conn, commit=True)["wake"] is False

    # Also add an active scheduled task + unmerged done branch to verify digest visibility.
    sched = commands.dispatch_command(
        "task.add",
        {
            "project": "repo",
            "title": "Watch CI status",
            "recur_every": "15m",
            "max_runs": 5,
            "watch_cmd": "echo ok",
        },
        conn=conn,
        home=home,
        actor="user",
    )
    done_t = db.create_task(conn, "repo", "Shipped patch", worktree_branch="ab/t_shipped")
    db.update_task(conn, done_t.id, status="done", result="all green")

    md = digest.build_digest(conn, project="repo")
    assert "### Scheduled & Recurring Tasks" in md
    assert sched["id"] in md
    assert "### Unmerged Branches" in md
    assert "ab/t_shipped" in md

    captured: list[str] = []
    engine.run_overseer_turn(
        conn,
        scope="project:repo",
        project="repo",
        wake_reason="user_message:project:repo",
        runner_fn=lambda prompt, _route, _wd: (captured.append(prompt) or "Done."),
    )
    assert "Declined Proposals (Do Not Re-Propose)" in captured[0]
    assert "Nightly formatting sweep" in captured[0]
    assert "Proactivity Policy" in captured[0]

    # When proactive == 'off', proactivity guidance is withheld.
    config.set_cfg(conn, "proactive", "off")
    captured.clear()
    engine.run_overseer_turn(
        conn,
        scope="project:repo",
        project="repo",
        wake_reason="user_message:project:repo",
        runner_fn=lambda prompt, _route, _wd: (captured.append(prompt) or "Done."),
    )
    assert "Proactivity Policy" not in captured[0]

    # Hardened [SILENT] filter catches typos & truncated markers on background wakes.
    assert engine.parse_overseer_reply("[SLENT] checked", is_background=True)[0] is None
    assert engine.parse_overseer_reply("[ SILENT", is_background=True)[0] is None
    assert engine.parse_overseer_reply("[", is_background=True)[0] is None


def test_watch_cmd_change_gate_fail_distinction_and_repeat_autopause(env) -> None:
    conn, home, tmp_path = env
    db.create_project(conn, "wproj", workdir=str(tmp_path))
    state_file = tmp_path / "val.txt"
    state_file.write_text("v1\n", encoding="utf-8")

    t = db.create_task(
        conn,
        "wproj",
        "Watch file change",
        type="cmd",
        cmd="echo ran",
        recur_every="10m",
        labels={"watch_cmd": f"cat {state_file}"},
    )
    r = rt_runner.Runner(conn)

    # First run: hash is new -> gate passes, stores last_watch_hash & watch_output.
    assert r._check_watch_gate(t, str(tmp_path)) is True
    t = db.get_task(conn, t.id)
    assert t.labels.get("last_watch_hash")
    assert "v1" in str(t.labels.get("watch_output"))

    # Worker prompt receives Watch Trigger Output layer.
    wp = composer.compose_worker_prompt(t)
    assert "Watch Trigger Output" in wp
    assert "v1" in wp

    # Second check with identical output -> skipped (0 tokens) and emits watch_unchanged.
    assert r._check_watch_gate(t, str(tmp_path)) is False
    evs = db.list_events(conn, task_id=t.id, limit=10)
    assert any(e["kind"] == "watch_unchanged" for e in evs)

    # Change output -> gate triggers again!
    state_file.write_text("v2\n", encoding="utf-8")
    t = db.get_task(conn, t.id)
    assert r._check_watch_gate(t, str(tmp_path)) is True

    # Failing watch_cmd in 'change' mode emits watch_check_failed (never silent).
    t_bad = db.create_task(
        conn,
        "wproj",
        "Broken watch",
        recur_every="10m",
        labels={"watch_cmd": "exit 2"},
    )
    assert r._check_watch_gate(t_bad, str(tmp_path)) is False
    bad_evs = db.list_events(conn, task_id=t_bad.id, limit=10)
    assert any(e["kind"] == "watch_check_failed" for e in bad_evs)

    # Repeat-output auto-pause circuit breaker after repeat_pause_runs=2 identical results.
    config.set_cfg(conn, "repeat_pause_runs", 2)
    t_rep = db.create_task(conn, "wproj", "Noisy recurring check", recur_every="5m")
    t_rep = db.update_task(conn, t_rep.id, status="done", result="everything looks fine")
    assert r._recur_task(conn, t_rep) is True  # streak=1
    t_rep = db.update_task(conn, t_rep.id, status="done", result="everything   looks fine")
    assert r._recur_task(conn, t_rep) is False  # streak=2 -> auto-paused!
    t_paused = db.get_task(conn, t_rep.id)
    assert t_paused.runnable is False
    assert t_paused.hold_reason == proactive.HOLD_REPEAT_PAUSED
    assert any(e["kind"] == "recur_repeat_paused" for e in db.list_events(conn, task_id=t_rep.id, limit=10))


def test_pack_proactive_rules_sensors_and_notify_quiet_hours(env) -> None:
    conn, home, tmp_path = env
    repo_dir = tmp_path / "myrepo"
    ab_dir = repo_dir / ".ab"
    ab_dir.mkdir(parents=True)
    (ab_dir / "pack.toml").write_text(
        """
[pack]
name = "demo-pack"
version = "1.0.0"

[[proactive]]
name = "ci-red"
watch_cmd = "exit 1"
watch_mode = "fail"
every = "1s"
mode = "propose"
max_runs_per_day = 2
task_type = "code"
title = "Triage red CI"
prompt = "Inspect failing CI output and prepare fix."
""".strip()
        + "\n",
        encoding="utf-8",
    )
    db.create_project(conn, "myrepo", workdir=str(repo_dir), autonomy="autonomous")
    pack = pack_loader.load_pack(project_workdir=repo_dir)
    assert pack is not None and len(pack.proactive) == 1

    # Selfheal periodic pass evaluates [[proactive]] and creates an awaiting_approval proposal.
    heal = selfheal.selfheal_tick(conn, force=True)
    assert len(heal["proactive_created"]) == 1
    created = db.get_task(conn, heal["proactive_created"][0])
    assert created is not None
    assert created.hold_reason == proactive.HOLD_AWAITING_APPROVAL
    assert "watch_cmd exited 1" in str(created.labels.get("watch_output"))

    # Quota recovery sensor emits quota_recovered when a cooled-down route becomes healthy while tasks wait.
    db.upsert_route(conn, "codex:mini", "codex", model="mini", health_state="cooldown", cooldown_until=db.now() + 600)
    selfheal._sensor_quota_recovery(conn, db.now())
    db.upsert_route(conn, "codex:mini", "codex", model="mini", health_state="healthy", cooldown_until=None)
    rec = selfheal._sensor_quota_recovery(conn, db.now() + 1)
    assert rec == ["codex:mini"]

    # Quiet hours window check (midnight wrap + daytime).
    assert notify.in_quiet_hours("23:00-08:00", now_dt=datetime(2026, 11, 28, 23, 30)) is True
    assert notify.in_quiet_hours("23:00-08:00", now_dt=datetime(2026, 11, 28, 3, 15)) is True
    assert notify.in_quiet_hours("23:00-08:00", now_dt=datetime(2026, 11, 28, 14, 0)) is False


def test_snapshot_inbox_and_web_approve_deny_endpoints(env) -> None:
    conn, home, _ = env
    db.create_project(conn, "webproj", autonomy="supervised")
    prop = commands.dispatch_command(
        "task.add",
        {"project": "webproj", "title": "Proposed check", "propose": True, "recur_every": "1h"},
        conn=conn,
        home=home,
        actor="overseer",
    )
    snap = snapshot.take_snapshot(conn)
    assert any(it["id"] == prop["id"] and it["kind"] == "approval" for it in snap["inbox"])

    srv = web_server.create_server("127.0.0.1", 0, home=home)
    port = srv.server_address[1]
    import threading
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/task",
            data=json.dumps({"action": "approve", "task_id": prop["id"]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        assert payload["ok"] is True
        assert db.get_task(conn, prop["id"]).runnable is True
    finally:
        srv.shutdown()
        srv.server_close()
