"""Fast unit and integration tests for AgentBoard v2 Overseer package (zero real LLM calls)."""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from agentboard.core import config, db
from agentboard.core.models import Route
from agentboard.overseer import digest, engine, journal, wake


@pytest.fixture()
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "ab_home"
    monkeypatch.setenv("AB_HOME", str(home))
    c = db.connect()
    try:
        yield c
    finally:
        c.close()


def test_journal_ring_buffer_and_filtering(conn) -> None:
    for i in range(210):
        proj = "alpha" if i % 2 == 0 else "beta"
        journal.append_entry(
            conn,
            project=proj,
            goal_id=f"g_{i:04d}",
            summary=f"entry {i}",
            decisions=[f"dec {i}"] if i % 10 == 0 else (),
            actions=[f"act {i}"],
            ts=1000.0 + i,
        )

    raw = db.kv_get(conn, journal.JOURNAL_KV_KEY)
    assert isinstance(raw, list)
    assert len(raw) == journal.MAX_JOURNAL_ENTRIES
    assert raw[0]["summary"] == "entry 10"
    assert raw[-1]["summary"] == "entry 209"

    alpha = journal.recent_entries(conn, project="alpha", limit=5)
    assert len(alpha) == 5
    assert [e["summary"] for e in alpha] == [
        "entry 200",
        "entry 202",
        "entry 204",
        "entry 206",
        "entry 208",
    ]
    assert journal.recent_entries(conn, limit=0) == []

    events = db.list_events(conn, limit=10)
    assert events[-1]["kind"] == "overseer_journal"
    assert events[-1]["actor"] == "overseer"
    formatted = journal.format_entry(alpha[0])
    assert "alpha/g_0200" in formatted
    assert "dec 200" in formatted


def test_compute_waves_critical_path_and_resource_bounds(conn) -> None:
    db.create_project(conn, "p1")
    config.set_cfg(conn, "resources", {"gpu": 1})

    # Seed a completed task with a 120s run for group median estimation
    done_t = db.create_task(conn, "p1", "finished step", labels={"step": "A1"})
    r = db.create_run(conn, task_id=done_t.id, harness="codex", started_at=100.0)
    db.finish_run(conn, r.id, exit_code=0, outcome="done", ended_at=220.0)
    db.update_task(conn, done_t.id, status="done")

    t1 = db.create_task(conn, "p1", "wave0-a", resources=["gpu"], labels={"est_s": 100})
    t2 = db.create_task(conn, "p1", "wave0-b", resources=["gpu"], labels={"step": "A2"})
    t3 = db.create_task(
        conn,
        "p1",
        "wave1-join",
        deps=[t1.id, t2.id],
        labels={"est_s": 50},
    )

    w = digest.compute_waves(conn, project="p1")
    assert w["tasks"] == 3
    assert w["cards"] == 3
    assert len(w["waves"]) == 2
    assert w["waves"][0]["width"] == 2
    assert w["waves"][1]["width"] == 1
    assert w["waves"][1]["tasks"][0]["id"] == t3.id
    # t2 got 120s from group A median, so critical path is t2 (120) -> t3 (50) = 170s
    assert w["critical_path_s"] == 170
    assert w["total_work_s"] == 270
    # gpu pool has t1 (100) + t2 (120) = 220s on 1 gpu -> bottlenecks wall lower bound!
    assert w["resource_bound_s"] == {"gpu": 220}
    assert w["wall_lower_bound_s"] == 220
    assert w["limited_by"] == "gpu"

    rendered = digest.render_waves(w)
    assert "3 unfinished tasks, 2 waves" in rendered
    assert "resource bounds: gpu" in rendered


def test_digest_captures_anomalies_goals_budgets_routes_and_truncates(conn) -> None:
    db.create_project(conn, "proj", autonomy="autonomous", cost_mode="eco", budget_usd=10.0)
    config.set_cfg(conn, "budget_daily_usd", 20.0)
    db.upsert_route(
        conn,
        "codex:gpt-5-mini",
        "codex",
        model="gpt-5-mini",
        bucket="codex",
        tier_hint="eco",
        cost_rank=20,
        stats_json={"runs": 4, "accepted_rate": 1.0, "avg_cost_usd": 0.02},
    )

    g_done = db.create_goal(conn, "proj", "Finished Goal")
    t_done = db.create_task(conn, "proj", "completed work", goal_id=g_done.id)
    db.update_task(conn, t_done.id, status="done", result="all tests passed", outcome_tag="agent_done")

    g_live = db.create_goal(conn, "proj", "Active Goal")
    t_dead = db.create_task(conn, "proj", "broken step", goal_id=g_live.id)
    db.update_task(conn, t_dead.id, status="dead", attempts=3, result="failed verify")
    t_held = db.create_task(conn, "proj", "held step", goal_id=g_live.id, runnable=False, hold_reason="stalled")
    t_stuck = db.create_task(conn, "proj", "stuck step", goal_id=g_live.id)
    db.update_task(conn, t_stuck.id, status="claimed", owner="w1", lease_until=db.now() - 120.0)
    db.create_run(conn, task_id=t_stuck.id, harness="codex", model="gpt-5-mini", started_at=db.now() - 60.0)

    db.record_usage(conn, "run", "run:99", task_id=t_done.id, harness="codex", bucket="codex", cost_usd=2.5)
    db.post_message(conn, "overseer", "user", "user", "status please?")

    data = digest.build_digest_data(conn, project="proj")
    assert data["task_counts"]["done"] == 1
    assert data["task_counts"]["dead"] == 1
    assert len(data["anomalies"]["dead"]) == 1
    assert data["anomalies"]["held"][0]["id"] == t_held.id
    assert data["anomalies"]["stuck"][0]["id"] == t_stuck.id
    assert any(g["id"] == g_done.id and g["all_tasks_done"] for g in data["active_goals"])
    assert len(data["live_runs"]) == 1
    assert data["budget"]["daily_spent_usd"] == pytest.approx(2.5)
    assert data["budget"]["projects"][0]["pct"] == pytest.approx(25.0)
    assert len(data["pending_user_messages"]) == 1

    md = digest.build_digest(conn, project="proj")
    assert "Pending User Messages" in md
    assert "ALL TASKS DONE" in md
    assert "DEAD" in md
    assert "HELD" in md
    assert "STUCK" in md
    assert "codex:gpt-5-mini" in md

    short = digest.build_digest(conn, project="proj", max_chars=200)
    assert len(short) <= 200
    assert short.endswith("... [digest truncated]")


def test_wake_ignore_and_cursor_advance(conn) -> None:
    db.create_project(conn, "p")
    t = db.create_task(conn, "p", "routine task")
    db.emit_event(conn, "worker", "started", project="p", task_id=t.id)
    db.emit_event(conn, "worker", "note", {"note": "halfway"}, project="p", task_id=t.id)
    db.emit_event(conn, "worker", "heartbeat", project="p", task_id=t.id)
    db.emit_event(conn, "overseer", "overseer_journal", {"summary": "ignore me"})
    db.update_task(conn, t.id, status="done")
    db.emit_event(conn, "worker", "done", project="p", task_id=t.id)

    res = wake.evaluate_wake(conn, commit=True, now_ts=1000.0)
    assert res["wake"] is False
    assert res["level"] is None
    assert res["reasons"] == []
    assert res["held_by_cooldown"] is False

    state = db.kv_get(conn, wake.WAKE_KV_KEY)
    assert state["last_event_id"] > 0
    assert state["last_wake"] == 0.0  # ignored events do not update last_wake


def test_wake_routine_cooldown_and_coalescing(conn) -> None:
    db.create_project(conn, "p")
    g = db.create_goal(conn, "p", "Active goal with task")
    t = db.create_task(conn, "p", "code task", goal_id=g.id)
    # Mark goal creation + task creation as already seen at t=1000
    wake.advance_wake(conn, now_ts=1000.0)

    # Routine triggers inside 5m cooldown -> held_by_cooldown=True, wake=False
    db.emit_event(conn, "runner", "verify_failed", project="p", goal_id=g.id, task_id=t.id)
    db.emit_event(conn, "runner", "task_held", {"hold_reason": "stalled"}, project="p", goal_id=g.id, task_id=t.id)
    db.emit_event(conn, "reviewer", "review", {"verdict": "WEAKER"}, project="p", goal_id=g.id, task_id=t.id)

    held = wake.evaluate_wake(conn, commit=True, now_ts=1100.0)
    assert held["wake"] is False
    assert held["level"] == "routine"
    assert held["held_by_cooldown"] is True
    assert any(r.startswith("verify_failed") for r in held["reasons"])
    assert any(r.startswith("task_held") for r in held["reasons"])
    assert any(r.startswith("review_weaker") for r in held["reasons"])

    # Because it was held by cooldown, commit=True did NOT drop the events; after 5m it wakes!
    woke = wake.evaluate_wake(conn, commit=True, now_ts=1305.0)
    assert woke["wake"] is True
    assert woke["level"] == "routine"
    assert woke["held_by_cooldown"] is False
    assert woke["scope"] == f"goal:{g.id}"


def test_wake_strong_rules_skip_cooldown(conn) -> None:
    db.create_project(conn, "p")
    wake.advance_wake(conn, now_ts=1000.0)

    # 1. User message skips cooldown immediately
    db.post_message(conn, "project:p", "user", "user", "hey overseer")
    r1 = wake.evaluate_wake(conn, commit=True, now_ts=1010.0)
    assert r1["wake"] is True
    assert r1["level"] == "strong"
    assert r1["held_by_cooldown"] is False
    assert r1["scope"] == "project:p"

    # 2. Negative dead task is ignored, regular dead task triggers strong wake
    t_neg = db.create_task(conn, "p", "neg")
    db.update_task(conn, t_neg.id, status="dead", outcome_tag="negative")
    db.emit_event(conn, "runner", "dead", {"outcome_tag": "negative"}, project="p", task_id=t_neg.id)
    assert wake.evaluate_wake(conn, commit=True, now_ts=1020.0)["wake"] is False

    t_dead = db.create_task(conn, "p", "real failure")
    db.update_task(conn, t_dead.id, status="dead")
    db.emit_event(conn, "runner", "dead", {}, project="p", task_id=t_dead.id)
    r2 = wake.evaluate_wake(conn, commit=True, now_ts=1025.0)
    assert r2["wake"] is True and r2["level"] == "strong"
    assert f"task_dead:{t_dead.id}" in r2["reasons"]

    # 3. Review FAIL triggers strong wake
    t_rev = db.create_task(conn, "p", "review patch", type="review")
    db.update_task(conn, t_rev.id, status="done", result="FAIL: missing test")
    db.emit_event(conn, "worker", "done", project="p", task_id=t_rev.id)
    r3 = wake.evaluate_wake(conn, commit=True, now_ts=1030.0)
    assert r3["wake"] is True and r3["level"] == "strong"
    assert f"review_fail:{t_rev.id}" in r3["reasons"]

    # 4. Dependency cycle triggers strong wake
    a = db.create_task(conn, "p", "a")
    b = db.create_task(conn, "p", "b")
    with db.tx(conn):
        conn.execute("INSERT INTO deps(task_id, dep_id) VALUES(?, ?), (?, ?)", (a.id, b.id, b.id, a.id))
    r4 = wake.evaluate_wake(conn, commit=False, now_ts=1035.0)
    assert r4["wake"] is True and "dep_cycle" in r4["reasons"]
    with db.tx(conn):
        conn.execute("DELETE FROM deps")
    db.update_task(conn, a.id, status="cancelled")
    db.update_task(conn, b.id, status="cancelled")
    wake.advance_wake(conn, now_ts=1036.0)

    # 5. Goal completion triggers strong wake
    g = db.create_goal(conn, "p", "Ship feature")
    wake.advance_wake(conn, now_ts=1040.0)
    tg = db.create_task(conn, "p", "impl", goal_id=g.id)
    db.update_task(conn, tg.id, status="done")
    r5 = wake.evaluate_wake(conn, commit=True, now_ts=1045.0)
    assert r5["wake"] is True and r5["level"] == "strong"
    assert f"goal_complete:{g.id}" in r5["reasons"]
    assert r5["goal_id"] == g.id

    # 6. Budget cap triggers strong wake
    db.update_goal(conn, g.id, status="done")
    config.set_cfg(conn, "budget_daily_usd", 5.0)
    db.record_usage(conn, "run", "r_cap", ts=1050.0, cost_usd=5.5)
    r6 = wake.evaluate_wake(conn, commit=False, now_ts=1050.0)
    assert r6["wake"] is True and "budget_cap:daily" in r6["reasons"]


def test_create_user_goal_send_message_and_sync_overseer_turn(conn, tmp_path: Path) -> None:
    repo = tmp_path / "my-app"
    (repo / ".ab").mkdir(parents=True)
    (repo / ".ab" / "pack.toml").write_text(
        '[pack]\nname = "app-pack"\nrules = ["Keep tests fast"]\n',
        encoding="utf-8",
    )
    (repo / "AGENTS.md").write_text("Always run pytest before merge.", encoding="utf-8")

    seen: dict[str, Any] = {}

    def fake_runner(prompt: str, route: Route | None, workdir: str) -> dict[str, Any]:
        seen["prompt"] = prompt
        seen["route"] = route
        seen["workdir"] = workdir
        return {
            "ok": True,
            "text": "Planned 2 tasks for the authentication goal.",
            "summary": "Decomposed auth goal into code + review DAG",
            "decisions": ["Use isolated worktrees"],
            "actions": ["Created code and review tasks"],
            "input": 1200,
            "output": 250,
            "cost_usd": 0.015,
        }

    created = engine.create_user_goal(
        conn,
        "Add auth endpoint",
        brief="Implement JWT verification middleware.",
        workdir=str(repo),
        run_sync=True,
        runner_fn=fake_runner,
    )
    assert created["project"]["name"] == "my-app"
    gid = created["goal"]["id"]
    assert created["message"]["scope"] == f"goal:{gid}"
    assert created["turn"]["ok"] is True
    assert created["turn"]["scope"] == f"goal:{gid}"
    assert seen["workdir"] == str(repo)
    assert "Keep tests fast" in seen["prompt"]
    assert "Always run pytest before merge." in seen["prompt"]
    assert "Implement JWT verification middleware." in seen["prompt"]
    assert "goal_created" in seen["prompt"]

    msgs = db.list_messages(conn, scope=f"goal:{gid}")
    assert [m.role for m in msgs] == ["user", "overseer"]
    assert "Planned 2 tasks" in msgs[1].body

    entries = journal.recent_entries(conn, project="my-app")
    assert len(entries) == 1
    assert entries[0]["decisions"] == ["Use isolated worktrees"]

    usage = db.sum_usage(conn)
    assert usage["input"] == 1200 and usage["output"] == 250
    assert usage["cost_usd"] == pytest.approx(0.015)

    # Follow-up user message via send_user_message
    follow = engine.send_user_message(
        conn,
        "Also cover expired tokens.",
        goal_id=gid,
        run_sync=True,
        runner_fn=lambda p, r, w: "Added expired-token check to plan.",
    )
    assert follow["message"]["scope"] == f"goal:{gid}"
    assert follow["turn"]["reply"] == "Added expired-token check to plan."
    assert len(db.list_messages(conn, scope=f"goal:{gid}")) == 4

    # Default project fallback when neither project nor workdir is provided
    default_goal = engine.create_user_goal(conn, "Global housekeeping")
    assert default_goal["project"]["name"] == "default"
    assert default_goal["turn"] is None


def test_run_overseer_turn_headless_adapter_path(conn, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "svc"
    repo.mkdir()
    db.create_project(conn, "svc", workdir=str(repo))
    route = db.upsert_route(
        conn,
        "codex:gpt-5",
        "codex",
        model="gpt-5",
        bucket="codex",
        tier_hint="strong",
        cost_rank=80,
    )

    captured: dict[str, Any] = {}

    class FakeAdapter:
        def build(self, brief, cand, ep=None, extra=()):
            captured["brief"] = brief
            captured["cand"] = cand
            return ["fake-codex", "--prompt", brief], {"EXTRA_FLAG": "1"}

        def parse(self, rc, out, err):
            return types.SimpleNamespace(
                ok=(rc == 0),
                text="Overseer headless reply.",
                model="gpt-5",
                input=500,
                output=100,
                cache_read=0,
                cache_write=0,
                reasoning=0,
                cost_usd=0.01,
                error_kind=None,
                error="",
                reset_at=None,
            )

    fake_routing_pkg = types.ModuleType("agentboard.routing")
    fake_router_mod = types.ModuleType("agentboard.routing.router")
    fake_router_mod.select_overseer_route = lambda c, level="routine": (route, None)
    fake_router_mod.record_outcome = lambda *a, **kw: captured.setdefault("outcome_recorded", True)
    fake_router_mod.route_scoreboard = lambda c: []

    fake_harnesses_pkg = types.ModuleType("agentboard.harnesses")
    fake_reg_mod = types.ModuleType("agentboard.harnesses.registry")
    fake_reg_mod.get_adapter = lambda h: FakeAdapter() if h == "codex" else None
    fake_reg_mod.parse_spec = lambda s: types.SimpleNamespace(
        harness="codex", provider=None, model="gpt-5", effort=None, endpoint=None
    )
    fake_reg_mod.get_endpoint = lambda c, name: None
    fake_reg_mod.extra_args_for = lambda c, h: []
    fake_reg_mod.bucket_for = lambda c, h, **kw: "codex"

    monkeypatch.setitem(sys.modules, "agentboard.routing", fake_routing_pkg)
    monkeypatch.setitem(sys.modules, "agentboard.routing.router", fake_router_mod)
    monkeypatch.setitem(sys.modules, "agentboard.harnesses", fake_harnesses_pkg)
    monkeypatch.setitem(sys.modules, "agentboard.harnesses.registry", fake_reg_mod)

    def fake_subprocess_run(argv, **kwargs):
        captured["argv"] = argv
        captured["env"] = kwargs["env"]
        captured["cwd"] = kwargs["cwd"]
        return types.SimpleNamespace(returncode=0, stdout="{}", stderr="")

    monkeypatch.setattr(engine.subprocess, "run", fake_subprocess_run)

    res = engine.run_overseer_turn(
        conn,
        scope="project:svc",
        project="svc",
        wake_reason="user_message:project:svc",
        level="strong",
    )
    assert res["ok"] is True
    assert res["reply"] == "Overseer headless reply."
    assert res["route_key"] == "codex:gpt-5"
    assert captured["cwd"] == str(repo)
    assert captured["env"]["AB_ACTOR"] == "overseer"
    assert captured["env"]["AB_SCOPE"] == "project:svc"
    assert captured["env"]["AB_HOME"] == str(db.ab_home())
    assert captured["env"]["EXTRA_FLAG"] == "1"
    assert captured["outcome_recorded"] is True

    run = db.get_run(conn, res["run_id"])
    assert run is not None and run.outcome == "done" and run.output == 100


def test_digest_subscription_quotas_windows_and_cap_hits(conn, monkeypatch: pytest.MonkeyPatch) -> None:
    from agentboard.prompts import composer
    from agentboard.routing import quota

    config.set_cfg(
        conn,
        "caps",
        {
            "claude-sub": {"window": "5h", "max_5h_pct": 80.0, "max_7d_pct": 95.0, "pace_lead_h": 0.25, "pace_7d_lead_h": 1.0},
            "openai-codex": {"window": "5h", "pace_lead_h": 6.0},
            "hermes-opencode-go": {
                "provider": "opencode-go",
                "max_pct": {"5h": 90, "7d": 90, "30d": 90},
                "pace_lead_h": 1.0,
                "windows": {"7d": 40.0, "30d": 85.0},
            },
        },
    )
    db.upsert_route(
        conn,
        "codex:gpt-5",
        "codex",
        model="gpt-5",
        bucket="openai-codex",
        health_state="cooldown",
        cooldown_until=db.now() + 600.0,
        cooldown_reason="rate limit",
    )
    db.record_usage(conn, "claude", "c1", harness="claude", bucket="claude-sub", output=12500, cost_usd=0.0)
    db.record_usage(conn, "hermes", "h1", harness="hermes", bucket="hermes-opencode-go", output=4000, cost_usd=1.25)

    future_ts = db.now() + 7200.0
    monkeypatch.setattr(
        quota,
        "claude_plan_pct",
        lambda: {
            "five_hour": 84.0,
            "seven_day": 32.0,
            "five_hour_resets": "2099-01-01T12:00:00Z",
            "seven_day_resets": "2099-01-06T12:00:00Z",
        },
    )
    monkeypatch.setattr(
        quota,
        "codex_rate_limits",
        lambda: [{"name": "primary", "used": 22.0, "window_s": 5 * 3600.0, "resets_at": future_ts}],
    )
    monkeypatch.setattr(
        quota,
        "opencode_go_usage",
        lambda: {
            "rolling": {"percent": 15.0, "limited": False, "resets_at": future_ts},
            "weekly": {"percent": 45.0, "limited": False, "resets_at": future_ts + 86400.0},
            "monthly": {"percent": 60.0, "limited": False, "resets_at": future_ts + 7 * 86400.0},
        },
    )

    data = digest.build_digest_data(conn)
    by_b = {q["bucket"]: q for q in data["quotas"]}
    assert {"claude-sub", "openai-codex", "hermes-opencode-go"} <= set(by_b)
    c_sub = by_b["claude-sub"]
    assert c_sub["5h"]["output"] == 12500
    assert c_sub["cap_hit"] and "5h usage 84% >= 80%" in c_sub["cap_hit"]
    assert [w["name"] for w in c_sub["windows"]] == ["5h", "7d"]
    assert c_sub["windows"][0]["used_pct"] == 84.0
    assert c_sub["windows"][0]["resets_iso"] is not None

    go_b = by_b["hermes-opencode-go"]
    assert [w["name"] for w in go_b["windows"]] == ["5h", "7d", "30d"]
    assert go_b["24h"]["cost_usd"] == pytest.approx(1.25)

    cx_b = by_b["openai-codex"]
    assert cx_b["limit"] is not None and cx_b["limit"]["kind"] == "cooldown"
    assert cx_b["windows"][0]["used_pct"] == 22.0

    md = digest.build_digest(conn)
    assert "## Subscription Quotas & Pacing" in md
    assert "**claude-sub**" in md
    assert "CAP_HIT:" in md
    assert "5h=84%/80%" in md
    assert "LIMIT(cooldown):" in md
    assert "30d=60%/90%" in md

    overseer_md = composer.load_prompt_template("overseer")
    assert "## Subscription Quotas & Pacing" in overseer_md
    assert "## Response Style (Strict)" in overseer_md
    assert "[SILENT]" in overseer_md
    assert "ab route caps set" in overseer_md


def test_parse_overseer_reply_and_silent_suppression(conn) -> None:
    assert engine.parse_overseer_reply("") == (None, "")
    assert engine.parse_overseer_reply("   \n  ") == (None, "")
    assert engine.parse_overseer_reply("[SILENT] Retried t_1111 after transient stall.") == (
        None,
        "Retried t_1111 after transient stall.",
    )
    assert engine.parse_overseer_reply("silent: Routed next wave.") == (None, "Routed next wave.")
    assert engine.parse_overseer_reply("NO_REPLY") == (None, "")
    assert engine.parse_overseer_reply("heartbeat_ok - all steady") == (None, "all steady")
    assert engine.parse_overseer_reply(
        "<thinking>checked state</thinking>\n[tool] ab status\n[SILENT] Triaged t_2222.",
        is_background=True,
    ) == (None, "Triaged t_2222.")
    assert engine.parse_overseer_reply("[tool] ab status", is_background=True) == (None, "[tool] ab status")
    assert engine.parse_overseer_reply("  Shipped t_1.\nTests green.  ") == (
        "Shipped t_1.\nTests green.",
        "Shipped t_1.",
    )

    db.create_project(conn, "quiet")
    g = db.create_goal(conn, "quiet", "Keep running")
    t = db.create_task(conn, "quiet", "Step 1", goal_id=g.id)

    for reply_txt, expected_summary in (
        ("[SILENT] Retried t_step1 cleanly.", "Retried t_step1 cleanly."),
        ("NO_REPLY", "overseer turn (silent)"),
        ("HEARTBEAT_OK: all tasks healthy", "all tasks healthy"),
    ):
        res = engine.run_overseer_turn(
            conn,
            scope=f"goal:{g.id}",
            project="quiet",
            goal_id=g.id,
            wake_reason=f"verify_failed:{t.id}",
            level="routine",
            runner_fn=lambda p, r, w, txt=reply_txt: txt,
        )
        assert res["ok"] is True
        assert res["silent"] is True
        assert res["reply"] == ""
        assert res["message"] is None
        assert expected_summary in res["journal"]["summary"]

    # Zero overseer chat messages were leaked to the goal conversation
    assert db.list_messages(conn, scope=f"goal:{g.id}") == []
    entries = journal.recent_entries(conn, project="quiet", limit=10)
    assert len(entries) == 3
    assert entries[0]["summary"] == "Retried t_step1 cleanly."
