"""Comprehensive tests for AgentBoard v2 routing, quota harvesting/pacing, outcome ledger, and prior mining."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from agentboard.core import (
    connect,
    create_project,
    create_run,
    create_task,
    emit_event,
    finish_run,
    get_route,
    kv_get,
    set_cfg,
    update_project,
    update_route_health,
    update_task,
    upsert_route,
)
from agentboard.prompts.composer import compose_worker_prompt
from agentboard.routing import outcomes, priors, quota, router


@pytest.fixture()
def conn(tmp_path: Path):
    c = connect(tmp_path / "test.sqlite")
    yield c
    c.close()


def _seed_runs(
    conn: sqlite3.Connection,
    *,
    project: str,
    route_key: str,
    harness: str,
    model: str,
    bucket: str,
    total: int,
    accepted: int,
    infra_fails: int = 0,
    cost_usd: float | None = 0.10,
    task_type: str = "code",
    started_base: float | None = None,
) -> list[str]:
    base = started_base if started_base is not None else (time.time() - 3600.0)
    tids: list[str] = []
    for i in range(total):
        t = create_task(conn, project, f"{route_key}-{i}", type=task_type)
        tids.append(t.id)
        r = create_run(
            conn,
            task_id=t.id,
            harness=harness,
            model=model,
            bucket=bucket,
            route_key=route_key,
            started_at=base + i * 10,
        )
        if i < accepted:
            finish_run(
                conn,
                r.id,
                exit_code=0,
                outcome="agent_done",
                input=500,
                output=200,
                cost_usd=cost_usd,
                ended_at=base + i * 10 + 5,
            )
            update_task(conn, t.id, status="done", result=f"completed {i}")
        elif i < accepted + infra_fails:
            finish_run(
                conn,
                r.id,
                exit_code=1,
                outcome="gateway_down",
                cost_usd=cost_usd,
                ended_at=base + i * 10 + 2,
                detail="Gateway connection timed out",
            )
        else:
            finish_run(
                conn,
                r.id,
                exit_code=1,
                outcome="failed",
                cost_usd=cost_usd,
                ended_at=base + i * 10 + 4,
                detail="AssertionError: expected 1",
            )
    return tids


# ---------------------------------------------------------------- adaptive routing
def test_quality_floors_and_eco_balanced_quality_selection(conn: sqlite3.Connection) -> None:
    proj = create_project(conn, "app", cost_mode="eco")
    upsert_route(conn, "local:qwen", "opencode", model="qwen-32b", bucket="local", tier_hint="eco", cost_rank=10)
    upsert_route(conn, "codex:gpt-5", "codex", model="gpt-5", bucket="openai-codex", tier_hint="standard", cost_rank=50)
    upsert_route(conn, "claude:opus", "claude", model="claude-opus-4-6", bucket="claude-sub", tier_hint="frontier", cost_rank=95)

    # Acceptance rates: local=0.75, codex=0.88, claude=0.95
    _seed_runs(conn, project="app", route_key="local:qwen", harness="opencode", model="qwen-32b", bucket="local", total=8, accepted=6, cost_usd=0.01)
    _seed_runs(conn, project="app", route_key="codex:gpt-5", harness="codex", model="gpt-5", bucket="openai-codex", total=8, accepted=7, cost_usd=0.20)
    _seed_runs(conn, project="app", route_key="claude:opus", harness="claude", model="claude-opus-4-6", bucket="claude-sub", total=20, accepted=19, cost_usd=1.00)
    router.refresh_route_stats(conn)

    task = create_task(conn, "app", "implement parser", type="code", complexity="standard")

    # eco (floor 0.70): picks cheapest meeting >= 0.70 -> local:qwen
    r_eco, err = router.select_route(conn, task, proj)
    assert err is None and r_eco is not None
    assert r_eco.route_key == "local:qwen"

    # balanced (floor 0.85): local:qwen (0.75) rejected -> codex:gpt-5 (0.875)
    proj_bal = update_project(conn, "app", cost_mode="balanced")
    r_bal, err = router.select_route(conn, task, proj_bal)
    assert err is None and r_bal is not None
    assert r_bal.route_key == "codex:gpt-5"

    # quality (floor 0.92): codex:gpt-5 (0.875) rejected -> claude:opus (0.95)
    proj_qual = update_project(conn, "app", cost_mode="quality")
    r_qual, err = router.select_route(conn, task, proj_qual)
    assert err is None and r_qual is not None
    assert r_qual.route_key == "claude:opus"

    # Boosted floor on balanced + critical review (0.85 + 0.05 + 0.07 = 0.95): codex (0.875) fails floor, claude (0.95) passes
    crit_rev = create_task(conn, "app", "review release", type="review", complexity="critical")
    assert router.quality_floor("balanced", "review", "critical") == 0.95
    r_crit, err = router.select_route(conn, crit_rev, proj_bal)
    assert err is None and r_crit is not None
    assert r_crit.route_key == "claude:opus"


def test_cheapest_cost_per_accepted_wins_and_bounded_exploration(conn: sqlite3.Connection) -> None:
    proj = create_project(conn, "app", cost_mode="balanced")
    upsert_route(conn, "r1", "codex", model="m1", bucket="b1", tier_hint="standard", cost_rank=50)
    upsert_route(conn, "r2", "codex", model="m2", bucket="b2", tier_hint="standard", cost_rank=50)
    upsert_route(conn, "probe", "pi", model="m-new", bucket="b3", tier_hint="eco", cost_rank=15)

    # r1: 5/5 accepted at $0.40/run => $0.40/accepted
    # r2: 6/6 accepted at $0.10/run => $0.10/accepted
    _seed_runs(conn, project="app", route_key="r1", harness="codex", model="m1", bucket="b1", total=5, accepted=5, cost_usd=0.40)
    _seed_runs(conn, project="app", route_key="r2", harness="codex", model="m2", bucket="b2", total=6, accepted=6, cost_usd=0.10)
    # probe has only 2 runs (n < 5) -> eligible for 1 bounded exploration probe
    _seed_runs(conn, project="app", route_key="probe", harness="pi", model="m-new", bucket="b3", total=2, accepted=2, cost_usd=0.02)
    router.refresh_route_stats(conn)

    task1 = create_task(conn, "app", "task 1")
    picked1, err = router.select_route(conn, task1, proj)
    assert err is None and picked1 is not None
    assert picked1.route_key == "probe"

    # Start an active probe run on `probe`: second concurrent selection must NOT launch a 2nd probe!
    create_run(conn, task_id=task1.id, harness="pi", model="m-new", bucket="b3", route_key="probe")
    task2 = create_task(conn, "app", "task 2")
    picked2, err = router.select_route(conn, task2, proj)
    assert err is None and picked2 is not None
    assert picked2.route_key == "r2"  # cheapest cost_per_accepted among proven routes


def test_retry_escalation_and_escalate_route_for(conn: sqlite3.Connection) -> None:
    proj = create_project(conn, "app", cost_mode="eco")
    upsert_route(conn, "eco:m", "opencode", model="qwen", bucket="local", tier_hint="eco", cost_rank=10)
    upsert_route(conn, "std:m", "codex", model="gpt-5", bucket="openai-codex", tier_hint="standard", cost_rank=50)
    upsert_route(conn, "strong:m", "claude", model="claude-sonnet-4-6", bucket="claude-sub", tier_hint="strong", cost_rank=80)

    t = create_task(conn, "app", "flaky task")
    r0, _ = router.select_route(conn, t, proj)
    assert r0 is not None and r0.route_key == "eco:m"

    # Simulate failed run on eco:m and attempt=1
    run1 = create_run(conn, task_id=t.id, harness="opencode", model="qwen", bucket="local", route_key="eco:m")
    finish_run(conn, run1.id, exit_code=1, outcome="failed", detail="failed")
    t_retry1 = update_task(conn, t.id, attempts=1)

    r1, err = router.select_route(conn, t_retry1, proj)
    assert err is None and r1 is not None
    assert r1.route_key == "std:m"

    # Direct escalate_route_for from std:m -> strong:m
    r2 = router.escalate_route_for(conn, t_retry1, "std:m")
    assert r2 is not None and r2.route_key == "strong:m"

    # Escalation via attempt_override even with no prior run rows
    t_fresh = create_task(conn, "app", "fresh task")
    r_ovr, _ = router.select_route(conn, t_fresh, proj, attempt_override=2)
    assert r_ovr is not None and r_ovr.route_key == "strong:m"


def test_circuit_breaker_degrades_and_recovers(conn: sqlite3.Connection) -> None:
    proj = create_project(conn, "app", cost_mode="eco")
    upsert_route(conn, "flaky:gw", "hermes", model="m-flaky", bucket="local", tier_hint="eco", cost_rank=10)
    upsert_route(conn, "steady:ok", "codex", model="gpt-5", bucket="openai-codex", tier_hint="standard", cost_rank=50)

    now_t = time.time()
    # 3 out of 5 infra failures = 60% > 40%
    _seed_runs(
        conn,
        project="app",
        route_key="flaky:gw",
        harness="hermes",
        model="m-flaky",
        bucket="local",
        total=5,
        accepted=2,
        infra_fails=3,
        started_base=now_t - 600,
    )
    stats = router.refresh_route_stats(conn, now_ts=now_t)
    assert stats["flaky:gw"]["infra_fail_rate"] == 0.6

    degraded = get_route(conn, "flaky:gw")
    assert degraded is not None
    assert degraded.health_state == "degraded"
    assert degraded.cooldown_until is not None and degraded.cooldown_until > now_t

    task = create_task(conn, "app", "route around broken gw")
    picked, err = router.select_route(conn, task, proj)
    assert err is None and picked is not None
    assert picked.route_key == "steady:ok"

    # After 31m cooldown expires, refresh_route_stats recovers it to healthy
    router.refresh_route_stats(conn, now_ts=now_t + 1900)
    recovered = get_route(conn, "flaky:gw")
    assert recovered is not None
    assert recovered.health_state == "healthy"
    assert recovered.cooldown_until is None

    # record_outcome limit_hit / auth_fail / accepted recovery
    router.record_outcome(conn, "steady:ok", limit_hit=True, reason="429")
    lim_r = get_route(conn, "steady:ok")
    assert lim_r is not None and lim_r.health_state == "cooldown"

    update_route_health(conn, "steady:ok", health_state="cooldown", cooldown_until=time.time() - 5, cooldown_reason="expired")
    router.record_outcome(conn, "steady:ok", accepted=True)
    ok_r = get_route(conn, "steady:ok")
    assert ok_r is not None and ok_r.health_state == "healthy"


def test_cross_family_allowed_routes_pin_and_budget_caps(conn: sqlite3.Connection) -> None:
    proj = create_project(
        conn,
        "sec",
        cost_mode="balanced",
        budget_usd=5.0,
        allowed_routes=["claude:sonnet", "codex:gpt-5", "agy:claude-opus"],
    )
    upsert_route(conn, "claude:sonnet", "claude", model="claude-sonnet-4-6", bucket="claude-sub", tier_hint="strong", cost_rank=60)
    upsert_route(conn, "agy:claude-opus", "agy", model="claude-opus-4-6", bucket="agy-claude", tier_hint="frontier", cost_rank=90)
    upsert_route(conn, "codex:gpt-5", "codex", model="gpt-5", bucket="openai-codex", tier_hint="standard", cost_rank=50)
    upsert_route(conn, "gemini:pro", "gemini", model="gemini-2.5-pro", bucket="gemini-cli", tier_hint="standard", cost_rank=30)

    rev_task = create_task(conn, "sec", "cross-family review", type="review")
    # gemini:pro is cheapest (rank 30) but NOT in allowed_routes; codex:gpt-5 is next (rank 50)
    picked, err = router.select_route(conn, rev_task, proj, exclude_families=("claude",))
    assert err is None and picked is not None
    assert picked.route_key == "codex:gpt-5"

    # Excluding openai too leaves zero allowed routes (both claude:sonnet and agy:claude-opus are family 'claude')
    picked_none, err_none = router.select_route(conn, rev_task, proj, exclude_families=("anthropic", "openai"))
    assert picked_none is None and err_none is not None

    # route_pin bypasses quality/tier ranking while still respecting allowed_routes & health
    pinned_task = create_task(conn, "sec", "pinned", route_pin="agy:claude-opus")
    p_route, err = router.select_route(conn, pinned_task, proj)
    assert err is None and p_route is not None and p_route.route_key == "agy:claude-opus"

    # Project budget cap blocks all routes when reached
    r = create_run(conn, task_id=rev_task.id, harness="codex", route_key="codex:gpt-5", started_at=time.time())
    finish_run(conn, r.id, exit_code=0, outcome="agent_done", cost_usd=5.50, ended_at=time.time())
    b_route, b_err = router.select_route(conn, rev_task, proj)
    assert b_route is None and b_err is not None and "budget" in b_err

    # Global budget_daily_usd blocks another project too
    proj2 = create_project(conn, "other", allowed_routes=["gemini:pro"])
    set_cfg(conn, "budget_daily_usd", 4.0)
    t2 = create_task(conn, "other", "blocked by daily cap")
    d_route, d_err = router.select_route(conn, t2, proj2)
    assert d_route is None and d_err is not None and "daily" in d_err


def test_overseer_route_and_scoreboard(conn: sqlite3.Connection) -> None:
    upsert_route(conn, "std:r", "codex", model="gpt-5-mini", bucket="openai-codex", tier_hint="standard", cost_rank=40)
    upsert_route(conn, "strong:r", "claude", model="claude-opus-4-6", bucket="claude-sub", tier_hint="strong", cost_rank=85)

    r_routine, err = router.select_overseer_route(conn, level="routine")
    assert err is None and r_routine is not None and r_routine.route_key == "std:r"

    r_strong, err = router.select_overseer_route(conn, level="strong")
    assert err is None and r_strong is not None and r_strong.route_key == "strong:r"

    set_cfg(conn, "overseer_routine_model", "strong:r")
    r_pin, err = router.select_overseer_route(conn, level="routine")
    assert err is None and r_pin is not None and r_pin.route_key == "strong:r"

    board = router.route_scoreboard(conn)
    assert len(board) == 2
    assert {b["route_key"] for b in board} == {"std:r", "strong:r"}


# ---------------------------------------------------------------- outcomes ledger
def test_outcome_ledger_and_render(conn: sqlite3.Connection) -> None:
    create_project(conn, "alpha")
    upsert_route(conn, "codex:gpt-5", "codex", model="gpt-5", bucket="openai-codex", tier_hint="standard")

    # Accepted task
    t1 = create_task(conn, "alpha", "ok task", type="code")
    r1 = create_run(conn, task_id=t1.id, harness="codex", model="gpt-5", bucket="openai-codex", route_key="codex:gpt-5", started_at=100.0)
    finish_run(conn, r1.id, exit_code=0, outcome="agent_done", input=1000, output=500, cost_usd=0.30, ended_at=160.0)
    update_task(conn, t1.id, status="done", result="all green")

    # Verify failed + review fail + infra + limit + stall_killed + parked + abandoned + release_loop
    t2 = create_task(conn, "alpha", "reviewed bad", type="code")
    r2 = create_run(conn, task_id=t2.id, harness="codex", model="gpt-5", bucket="openai-codex", route_key="codex:gpt-5", started_at=200.0)
    finish_run(conn, r2.id, exit_code=0, outcome="done", input=500, output=100, cost_usd=0.20, ended_at=240.0)
    update_task(conn, t2.id, status="done", result="implemented")
    rev = create_task(conn, "alpha", "review t2", type="review", labels={"reviews": t2.id})
    update_task(conn, rev.id, status="done", result="FAIL: missing edge case")

    for oc in ("verify_failed", "gateway_down", "limit", "killed", "parked", "agent_open", "failed", "release_loop"):
        tx_t = create_task(conn, "alpha", f"fail-{oc}", type="code")
        rx = create_run(conn, task_id=tx_t.id, harness="codex", model="gpt-5", bucket="openai-codex", route_key="codex:gpt-5", started_at=300.0)
        finish_run(conn, rx.id, exit_code=1, outcome=oc, input=200, output=50, cost_usd=0.05, ended_at=310.0)

    rep = outcomes.ledger(conn, by="type,harness,route", project="alpha", t=400.0)
    assert rep["totals"]["runs"] == 10
    assert rep["totals"]["accepted"] == 1
    assert rep["totals"]["accepted_rate"] == 0.1
    assert rep["totals"]["usd_per_accepted"] == 0.90
    f = rep["totals"]["failures"]
    for cls in ("review_fail", "verify_failed", "infra", "limit", "stall_killed", "parked", "abandoned", "failed", "release_loop"):
        assert f.get(cls) == 1

    txt = outcomes.render(rep)
    assert "codex:gpt-5" in txt
    assert "TOTAL" in txt


# ---------------------------------------------------------------- prior mining
def test_prior_mining_compact_without_raw_prose_bleed(conn: sqlite3.Connection, tmp_path: Path) -> None:
    create_project(conn, "projx")
    err_log = tmp_path / "run.err"
    err_log.write_text("Traceback...\nModuleNotFoundError: No module named 'foo_bar_pkg'\n", encoding="utf-8")

    now_t = time.time()
    # 2 verify failures + 2 log-scanned missing module errors + 2 WEAKER/FAIL reviews with noisy prose
    for i in range(2):
        t = create_task(conn, "projx", f"code-{i}", type="code")
        r = create_run(conn, task_id=t.id, harness="codex", route_key="codex:gpt-5", started_at=now_t - 60 + i, err_path=str(err_log))
        finish_run(conn, r.id, exit_code=1, outcome="verify_failed", ended_at=now_t - 50 + i, detail="")
        rev = create_task(conn, "projx", f"rev-{i}", type="review", labels={"reviews": t.id})
        update_task(
            conn,
            rev.id,
            status="done",
            result=f"WEAKER: SECRET_RAW_PROSE_MARKER_{i} rambling complaint about variable naming",
        )

    n = priors.refresh_priors(conn)
    assert n == 1
    stored = kv_get(conn, "_priors")
    assert isinstance(stored, dict) and "projx/code" in stored["priors"]
    assert all(isinstance(p, str) for p in stored["priors"]["projx/code"]["pitfalls"])

    bullets = priors.get_priors_for(conn, "projx", "code")
    assert len(bullets) >= 3
    assert all(isinstance(b, str) and not b.startswith("(") for b in bullets)
    joined = "\n".join(bullets)
    assert "--verify" in joined
    assert "foo_bar_pkg" in joined
    assert "WEAKER" in joined
    assert "SECRET_RAW_PROSE_MARKER" not in joined

    # Integrates cleanly into prompts.composer
    task = create_task(conn, "projx", "new code task", type="code")
    prompt = compose_worker_prompt(task, priors=bullets)
    assert "## Verified Priors" in prompt
    assert "foo_bar_pkg" in prompt


# ---------------------------------------------------------------- quota harvesting, plan guards & AIMD pacer
def test_quota_harvest_claude_codex_pi_opencode_hermes(conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # Claude JSONL
    claude_dir = tmp_path / ".claude/projects/p1"
    claude_dir.mkdir(parents=True)
    (claude_dir / "sess.jsonl").write_text(
        json.dumps({
            "type": "assistant",
            "timestamp": now_iso,
            "message": {
                "id": "msg_1",
                "model": "claude-sonnet-4-6",
                "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 200, "cache_creation_input_tokens": 20},
            },
        })
        + "\n",
        encoding="utf-8",
    )

    # Codex JSONL
    codex_dir = tmp_path / ".codex/sessions/2026/11/28"
    codex_dir.mkdir(parents=True)
    (codex_dir / "rollout.jsonl").write_text(
        "\n".join([
            json.dumps({"type": "turn_context", "payload": {"model": "gpt-5.4"}}),
            json.dumps({
                "type": "event_msg",
                "timestamp": now_iso,
                "payload": {
                    "type": "token_count",
                    "info": {"last_token_usage": {"input_tokens": 300, "cached_input_tokens": 100, "output_tokens": 80, "reasoning_output_tokens": 10}},
                    "rate_limits": {"primary": {"used_percent": 15, "window_minutes": 300, "resets_at": time.time() + 3600}},
                },
            }),
        ])
        + "\n",
        encoding="utf-8",
    )

    # Pi JSONL
    pi_dir = tmp_path / ".pi/agent/sessions/s1"
    pi_dir.mkdir(parents=True)
    (pi_dir / "pi.jsonl").write_text(
        json.dumps({
            "timestamp": now_iso,
            "message": {
                "role": "assistant",
                "provider": "openrouter",
                "model": "qwen-3",
                "usage": {"input": 40, "output": 20, "cost": {"total": 0.01}},
            },
        })
        + "\n",
        encoding="utf-8",
    )

    # OpenCode SQLite
    oc_dir = tmp_path / ".local/share/opencode"
    oc_dir.mkdir(parents=True)
    oc = sqlite3.connect(oc_dir / "opencode.db")
    oc.execute("CREATE TABLE message(id TEXT PRIMARY KEY, time_created INT, time_updated INT, data TEXT)")
    now_ms = int(time.time() * 1000)
    oc.execute(
        "INSERT INTO message VALUES(?, ?, ?, ?)",
        (
            "oc1",
            now_ms,
            now_ms,
            json.dumps({"role": "assistant", "providerID": "opencode", "modelID": "big-pickle-free", "tokens": {"input": 70, "output": 30}}),
        ),
    )
    oc.commit()
    oc.close()

    # Hermes SQLite (default + ab-run-99 ignored)
    hm_dir = tmp_path / ".hermes"
    hm_dir.mkdir(parents=True)
    hc = sqlite3.connect(hm_dir / "state.db")
    hc.execute("CREATE TABLE sessions(id TEXT PRIMARY KEY, started_at REAL, ended_at REAL, billing_provider TEXT, model TEXT, input_tokens INT, output_tokens INT, cache_read_tokens INT, cache_write_tokens INT, reasoning_tokens INT, actual_cost_usd REAL, estimated_cost_usd REAL)")
    hc.execute("INSERT INTO sessions VALUES('h1', ?, NULL, 'anthropic-oauth', 'claude-sonnet', 90, 45, 0, 0, 0, 0.05, NULL)", (time.time(),))
    hc.commit()
    hc.close()

    prof_run = hm_dir / "profiles/ab-run-99"
    prof_run.mkdir(parents=True)
    hcr = sqlite3.connect(prof_run / "state.db")
    hcr.execute("CREATE TABLE sessions(id TEXT PRIMARY KEY, started_at REAL, ended_at REAL, billing_provider TEXT, model TEXT, input_tokens INT, output_tokens INT, cache_read_tokens INT, cache_write_tokens INT, reasoning_tokens INT, actual_cost_usd REAL, estimated_cost_usd REAL)")
    hcr.execute("INSERT INTO sessions VALUES('hrun', ?, NULL, 'local', 'm', 999, 999, 0, 0, 0, 0.0, NULL)", (time.time(),))
    hcr.commit()
    hcr.close()

    count = quota.harvest(conn)
    assert count == 5
    # Re-running with no new lines harvests 0 incremental JSONL lines + 1 hermes replace
    count2 = quota.harvest(conn, only=("claude", "codex", "pi", "opencode"))
    assert count2 == 0

    summary = quota.usage_summary(conn, by="harness")
    harnesses = {r["harness"]: r for r in summary}
    assert set(harnesses) == {"claude", "codex", "pi", "opencode", "hermes"}
    assert harnesses["codex"]["output"] == 80

    # record_run_usage works for codex/agy and skips disk-harvested claude unless force=True
    quota.record_run_usage(conn, 101, "claude", "claude-sub", "sonnet", "t_1", {"input": 10, "output": 10})
    assert conn.execute("SELECT 1 FROM usage WHERE source='run' AND key='101'").fetchone() is None
    quota.record_run_usage(conn, 102, "codex", "openai-codex", "gpt-5", "t_2", {"input": 10, "output": 25})
    assert conn.execute("SELECT output FROM usage WHERE source='run' AND key='102'").fetchone()[0] == 25


def test_plan_guards_caps_and_aimd_pacer(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    set_cfg(conn, "caps", {
        "claude-sub": {"max_5h_pct": 80, "max_7d_pct": 90},
        "api-bucket": {"window": "1h", "max_cost": 1.0},
    })
    monkeypatch.setattr(
        quota,
        "claude_plan_pct",
        lambda: {"five_hour": 85.0, "seven_day": 40.0, "five_hour_resets": "2099-01-01T00:00:00Z", "seven_day_resets": "2099-01-05T00:00:00Z"},
    )
    quota.refresh_plan(conn)
    plan_data, age = quota.stored_plan(conn)
    assert plan_data is not None and plan_data["five_hour"] == 85.0
    assert age is not None and age < 10.0

    reason = quota.cap_status(conn, "claude-sub")
    assert reason is not None and "5h usage 85% >= 80%" in reason

    # Soft cost cap
    quota.record_run_usage(conn, 201, "agy", "api-bucket", "m", None, {"input": 100, "output": 100, "cost_usd": 1.25}, force=True)
    assert "max_cost=1.0" in (quota.cap_status(conn, "api-bucket") or "")

    # AIMD pacer lifecycle: spawn (budget 1 -> used 1 -> paced) -> interval advance (+1) -> limit (halves)
    t0 = 10_000.0
    conn.execute("INSERT INTO kv(key, value) VALUES('pace_interval', '\"60s\"')")
    quota.pacer_on_spawn(conn, "aimd-b", now=t0)
    create_run(conn, harness="gemini", bucket="aimd-b", started_at=t0 + 1)
    assert quota.pacer_status(conn, "aimd-b", now=t0 + 10) is not None

    # After 60s interval with clean activity, pacer_tick increments budget 1 -> 2
    quota.pacer_tick(conn, now=t0 + 70)
    assert quota.pacer_status(conn, "aimd-b", now=t0 + 70) is None

    # On limit hit, budget halves (2 -> 1)
    new_b = quota.pacer_on_limit(conn, "aimd-b", now=t0 + 80)
    assert new_b == 1

    rep = quota.buckets_report(conn)
    assert any(r["bucket"] == "aimd-b" for r in rep)


def test_agy_usage_parsing_windows_and_caps(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    sample_usage = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "window": "weekly",
                                "remaining_fraction": 0.15,
                                "reset_time": "2099-01-08T00:00:00Z",
                            },
                            {
                                "id": "gemini-5h",
                                "window": "5h",
                                "remaining_fraction": 0.20,
                                "reset_time": "2099-01-01T05:00:00Z",
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "window": "weekly",
                                "remaining_fraction": 1.0,
                                "reset_time": "2099-01-07T06:00:00Z",
                            },
                            {
                                "id": "3p-5h",
                                "window": "5h",
                                "remaining_fraction": 1.0,
                                "reset_time": "1970-01-01T00:00:00Z",
                            },
                        ],
                    },
                ]
            },
        },
    }

    parsed = quota.parse_agy_usage(json.dumps(sample_usage))
    assert parsed is not None
    assert parsed["agy-gemini"]["five_hour"] == 80.0
    assert parsed["agy-gemini"]["seven_day"] == 85.0
    assert parsed["agy-gemini"]["five_hour_resets"] == "2099-01-01T05:00:00Z"
    assert parsed["agy-claude-gpt"]["five_hour"] == 0.0
    assert parsed["agy-claude-gpt"]["five_hour_resets"] is None
    assert parsed["agy-claude-gpt"]["seven_day"] == 0.0
    assert parsed["agy-claude-gpt"]["seven_day_resets"] == "2099-01-07T06:00:00Z"

    # Subprocess path sets AGY_CLI_DISABLE_AUTO_UPDATE=1 and caches cleanly
    quota._AGY.update(ts=0.0, data=None, fetched=0.0, persisted=0.0, tried=0.0, persisted_data=None)
    calls: list[dict[str, object]] = []

    def fake_run(cmd, **kw):
        calls.append({"cmd": cmd, "env": kw.get("env")})
        return type("P", (), {"returncode": 0, "stdout": json.dumps(sample_usage), "stderr": ""})()

    monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/agy" if b == "agy" else None)
    monkeypatch.setattr("subprocess.run", fake_run)
    live = quota.agy_plan_pct()
    assert live == parsed
    assert len(calls) == 1
    assert calls[0]["cmd"] == ["agy", "-p", "/usage", "--output-format", "json"]
    assert calls[0]["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"] == "1"
    # Cached hit does not spawn again
    assert quota.agy_plan_pct() == parsed
    assert len(calls) == 1

    # Wire caps on agy-gemini and verify refresh_plan, provider_windows, cap_status, and buckets_report
    set_cfg(
        conn,
        "caps",
        {
            "agy-gemini": {"max_5h_pct": 75, "max_7d_pct": 90},
            "agy-claude-gpt": {"max_5h_pct": 80, "max_7d_pct": 90},
        },
    )
    monkeypatch.setattr(quota, "agy_plan_pct", lambda: parsed)
    monkeypatch.setattr(quota, "claude_plan_pct", lambda: {"five_hour": 5.0, "seven_day": 5.0})

    quota.refresh_plan(conn)
    stored, age = quota.stored_agy_plan(conn)
    assert stored == parsed and age is not None and age < 10.0

    # agy-gemini hits its 5h cap (80% >= 75%), while agy-claude-gpt is well under (0% < 80%)
    g_reason = quota.cap_status(conn, "agy-gemini")
    assert g_reason is not None and "5h usage 80% >= 75%" in g_reason
    assert quota.cap_status(conn, "agy-claude-gpt") is None

    # Weekly cap check on agy-gemini
    set_cfg(conn, "caps", {"agy-gemini": {"max_5h_pct": 95, "max_7d_pct": 80}})
    w_reason = quota.cap_status(conn, "agy-gemini")
    assert w_reason is not None and "weekly usage 85% >= 80%" in w_reason

    wins = quota.provider_windows(conn, "agy-gemini")
    assert [w["name"] for w in wins] == ["5h", "7d"]
    assert wins[0]["used"] == 80.0 and wins[1]["used"] == 85.0

    rep_buckets = {r["bucket"]: r for r in quota.buckets_report(conn)}
    assert "agy-gemini" in rep_buckets and "agy-claude-gpt" in rep_buckets
    assert rep_buckets["agy-gemini"]["cap_hit"] is not None
    assert rep_buckets["agy-claude-gpt"]["cap_hit"] is None
