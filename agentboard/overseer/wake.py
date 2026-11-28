"""Zero-token Overseer wake classifier and cursor state management."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from agentboard.core import config, db

WAKE_KV_KEY = "_overseer_wake"
ROUTINE_COOLDOWN_S = 300.0

_IGNORE_EVENT_KINDS = frozenset(
    {
        "overseer_journal",
        "overseer_turn",
        "overseer_wake",
        "started",
        "task_started",
        "note",
        "heartbeat",
        "task_created",
        "claimed",
        "task_claimed",
        "released",
        "parked",
        "quota_harvest",
        "route_health",
        "proposal_created",
        "proposal_approved",
        "proposal_declined",
        "edit_proposed",
        "edit_approved",
        "edit_declined",
        "approval_grant_added",
        "approval_grant_revoked",
        "watch_unchanged",
        "recurred",
        "recur_ended",
    }
)


def _load_json(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not raw:
        return default() if callable(default) else default
    try:
        val = json.loads(raw)
        return val if val is not None else (default() if callable(default) else default)
    except (TypeError, ValueError):
        return default() if callable(default) else default


def _max_ids(conn: sqlite3.Connection) -> tuple[int, int]:
    ev_row = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM events").fetchone()
    msg_row = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM messages").fetchone()
    return int(ev_row["m"] or 0), int(msg_row["m"] or 0)


def _today_spend_usd(conn: sqlite3.Connection, now_ts: float) -> float:
    day_start = (
        datetime.fromtimestamp(now_ts)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .timestamp()
    )
    usage_tot = float((db.sum_usage(conn, since_ts=day_start) or {}).get("cost_usd") or 0.0)
    if usage_tot > 0.0:
        return usage_tot
    row = conn.execute(
        "SELECT COALESCE(SUM(cost_usd), 0.0) AS s FROM runs WHERE started_at >= ? AND cost_usd IS NOT NULL",
        (day_start,),
    ).fetchone()
    return float(row["s"] or 0.0) if row is not None else 0.0


def _project_spend_map(conn: sqlite3.Connection) -> dict[str, float]:
    rows = conn.execute(
        "SELECT t.project AS project, COALESCE(SUM(u.cost_usd), 0.0) AS spend "
        "FROM usage u JOIN tasks t ON t.id = u.task_id "
        "WHERE u.cost_usd IS NOT NULL GROUP BY t.project"
    ).fetchall()
    spend = {r["project"]: float(r["spend"] or 0.0) for r in rows}
    run_rows = conn.execute(
        "SELECT t.project AS project, COALESCE(SUM(r.cost_usd), 0.0) AS spend "
        "FROM runs r JOIN tasks t ON t.id = r.task_id "
        "WHERE r.cost_usd IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM usage u WHERE u.task_id = r.task_id) "
        "GROUP BY t.project"
    ).fetchall()
    for r in run_rows:
        spend[r["project"]] = spend.get(r["project"], 0.0) + float(r["spend"] or 0.0)
    return spend


def advance_wake(conn: sqlite3.Connection, *, now_ts: float | None = None) -> None:
    """Update `kv._overseer_wake` cursor (`last_event_id`, `last_msg_id`, `last_wake`)."""
    t_now = db.now() if now_ts is None else float(now_ts)
    max_ev, max_msg = _max_ids(conn)
    db.kv_set(
        conn,
        WAKE_KV_KEY,
        {
            "last_event_id": max_ev,
            "last_msg_id": max_msg,
            "last_wake": t_now,
        },
    )


def _advance_cursors_only(conn: sqlite3.Connection, state: dict[str, Any], max_ev: int, max_msg: int) -> None:
    db.kv_set(
        conn,
        WAKE_KV_KEY,
        {
            "last_event_id": max_ev,
            "last_msg_id": max_msg,
            "last_wake": float(state.get("last_wake") or 0.0),
        },
    )


def _add_reason(reasons: list[str], reason: str) -> None:
    if reason not in reasons:
        reasons.append(reason)


def evaluate_wake(
    conn: sqlite3.Connection,
    *,
    commit: bool = False,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Classify pending events, messages, and board state without invoking an LLM."""
    t_now = db.now() if now_ts is None else float(now_ts)
    raw_state = db.kv_get(conn, WAKE_KV_KEY)
    state = dict(raw_state) if isinstance(raw_state, dict) else {}
    last_ev_id = int(state.get("last_event_id") or 0)
    last_msg_id = int(state.get("last_msg_id") or 0)
    last_wake = float(state.get("last_wake") or 0.0)

    strong_reasons: list[str] = []
    routine_reasons: list[str] = []
    projects_seen: set[str] = set()
    goals_seen: set[str] = set()
    user_scopes: list[str] = []

    def _note_target(proj: str | None, gid: str | None) -> None:
        if proj:
            projects_seen.add(proj)
        if gid:
            goals_seen.add(gid)
            if not proj:
                g = db.get_goal(conn, gid)
                if g is not None:
                    projects_seen.add(g.project)

    # 1. New user messages in overseer / project:* / goal:* scopes -> immediate strong wake
    msg_rows = conn.execute(
        "SELECT id, scope, role FROM messages WHERE id > ? ORDER BY id ASC",
        (last_msg_id,),
    ).fetchall()
    for row in msg_rows:
        if row["role"] != "user":
            continue
        scope = str(row["scope"] or "")
        if scope == "overseer" or scope.startswith("project:") or scope.startswith("goal:"):
            _add_reason(strong_reasons, f"user_message:{scope}")
            user_scopes.append(scope)
            if scope.startswith("project:"):
                _note_target(scope[8:], None)
            elif scope.startswith("goal:"):
                _note_target(None, scope[5:])

    # 2. New events since cursor
    ev_rows = conn.execute(
        "SELECT id, project, goal_id, task_id, actor, kind, payload FROM events WHERE id > ? ORDER BY id ASC",
        (last_ev_id,),
    ).fetchall()
    for ev in ev_rows:
        actor = str(ev["actor"] or "")
        kind = str(ev["kind"] or "")
        if actor == "overseer" or kind in _IGNORE_EVENT_KINDS:
            continue
        payload = _load_json(ev["payload"], dict)
        proj = ev["project"]
        gid = ev["goal_id"]
        tid = ev["task_id"]

        if kind == "user_message":
            msg_scope = str(payload.get("scope") or "overseer")
            _add_reason(strong_reasons, f"user_message:{msg_scope}")
            user_scopes.append(msg_scope)
            _note_target(proj, gid)
            continue

        if kind == "goal_created":
            _add_reason(strong_reasons, f"goal_created:{gid}" if gid else "goal_created")
            _note_target(proj, gid)
            continue

        if kind in ("dead", "task_dead"):
            tag = payload.get("outcome_tag")
            t_obj = db.get_task(conn, tid) if tid else None
            if tag is None and t_obj is not None:
                tag = t_obj.outcome_tag
            if tag != "negative":
                _add_reason(strong_reasons, f"task_dead:{tid}" if tid else "task_dead")
                _note_target(proj or (t_obj.project if t_obj else None), gid or (t_obj.goal_id if t_obj else None))
            continue

        if kind in ("dep_cycle", "cycle_detected", "task_stuck", "stuck"):
            _add_reason(strong_reasons, f"{kind}:{tid}" if tid else kind)
            _note_target(proj, gid)
            continue

        if kind in ("budget_cap", "budget_exceeded", "budget_hit"):
            _add_reason(strong_reasons, "budget_cap")
            _note_target(proj, gid)
            continue

        if kind in ("review_fail", "review_weaker", "review"):
            verdict = str(payload.get("verdict") or "").upper()
            if kind == "review_fail" or verdict == "FAIL":
                _add_reason(strong_reasons, f"review_fail:{tid}" if tid else "review_fail")
                _note_target(proj, gid)
            elif kind == "review_weaker" or verdict == "WEAKER":
                _add_reason(routine_reasons, f"review_weaker:{tid}" if tid else "review_weaker")
                _note_target(proj, gid)
            continue

        if kind in ("done", "task_done"):
            t_obj = db.get_task(conn, tid) if tid else None
            if t_obj is not None and t_obj.type == "review":
                tag = str(payload.get("outcome_tag") or t_obj.outcome_tag or "").upper()
                res_head = (t_obj.result or "").strip().upper()
                if tag in ("FAIL", "REVIEW_FAIL") or res_head.startswith("FAIL"):
                    _add_reason(strong_reasons, f"review_fail:{tid}")
                    _note_target(t_obj.project, t_obj.goal_id)
                elif tag in ("WEAKER", "REVIEW_WEAKER") or res_head.startswith("WEAKER"):
                    _add_reason(routine_reasons, f"review_weaker:{tid}")
                    _note_target(t_obj.project, t_obj.goal_id)
            continue

        if kind == "verify_failed":
            _add_reason(routine_reasons, f"verify_failed:{tid}" if tid else "verify_failed")
            _note_target(proj, gid)
            continue

        if kind in ("task_failed", "failed"):
            if payload.get("status") == "dead" and payload.get("outcome_tag") != "negative":
                _add_reason(strong_reasons, f"task_dead:{tid}" if tid else "task_dead")
                _note_target(proj, gid)
            elif payload.get("reason") == "verify_failed" or payload.get("class") == "verify_failed":
                _add_reason(routine_reasons, f"verify_failed:{tid}" if tid else "verify_failed")
                _note_target(proj, gid)
            continue

        if kind in ("task_held", "held"):
            reason_txt = str(payload.get("hold_reason") or payload.get("reason") or "")
            if reason_txt in ("awaiting_approval", "awaiting_edit_approval"):
                continue
            if reason_txt.startswith("dep_cycle"):
                _add_reason(strong_reasons, f"dep_cycle:{tid}" if tid else "dep_cycle")
            elif reason_txt in ("stalled", "budget") or "stalled" in reason_txt or "budget" in reason_txt or not reason_txt:
                _add_reason(routine_reasons, f"task_held:{reason_txt or 'held'}")
            _note_target(proj, gid)
            continue

        if kind in ("watch_check_failed", "recur_repeat_paused", "quota_recovered", "recurring_prior"):
            _add_reason(routine_reasons, f"{kind}:{tid}" if tid else kind)
            _note_target(proj, gid)
            continue

    # 3. Structural / state checks (cycles, expired leases, budget caps, goal completion / idle goals)
    cycles = db.find_cycles(conn)
    if cycles:
        _add_reason(strong_reasons, "dep_cycle")
        for cyc in cycles:
            for tid in cyc:
                t_obj = db.get_task(conn, tid)
                if t_obj is not None:
                    _note_target(t_obj.project, t_obj.goal_id)

    stuck_rows = conn.execute(
        "SELECT id, project, goal_id FROM tasks WHERE status='claimed' AND lease_until IS NOT NULL AND lease_until < ?",
        (t_now,),
    ).fetchall()
    for sr in stuck_rows:
        _add_reason(strong_reasons, f"stuck_task:{sr['id']}")
        _note_target(sr["project"], sr["goal_id"])

    # Check dead tasks not yet marked negative that have no open/claimed peers (if state-only test)
    # Note: dead tasks emitted via events are caught above; we also check active goals below.

    daily_cap = float(config.get_cfg(conn, "budget_daily_usd") or 0.0)
    if daily_cap > 0.0 and _today_spend_usd(conn, t_now) >= daily_cap:
        _add_reason(strong_reasons, "budget_cap:daily")

    proj_spend = _project_spend_map(conn)
    for p in db.list_projects(conn, include_paused=False):
        if p.budget_usd is not None and p.budget_usd > 0.0:
            if proj_spend.get(p.name, 0.0) >= float(p.budget_usd):
                _add_reason(strong_reasons, f"budget_cap:{p.name}")
                _note_target(p.name, None)

    active_goals = db.list_goals(conn, status="active", limit=200)
    for g in active_goals:
        counts = {"open": 0, "claimed": 0, "done": 0, "dead": 0, "cancelled": 0}
        for r in conn.execute("SELECT status, COUNT(*) AS n FROM tasks WHERE goal_id=? GROUP BY status", (g.id,)):
            counts[r["status"]] = int(r["n"] or 0)
        total = sum(counts.values())
        if total > 0 and counts["open"] == 0 and counts["claimed"] == 0 and counts["dead"] == 0 and counts["done"] > 0:
            _add_reason(strong_reasons, f"goal_complete:{g.id}")
            _note_target(g.project, g.id)
        elif counts["open"] == 0 and counts["claimed"] == 0 and f"goal_created:{g.id}" not in strong_reasons:
            _add_reason(routine_reasons, f"idle_goal:{g.id}")
            _note_target(g.project, g.id)

    # 4. Combine & apply cooldown rules
    max_ev, max_msg = _max_ids(conn)
    in_cooldown = last_wake > 0.0 and (t_now - last_wake) < ROUTINE_COOLDOWN_S

    if strong_reasons:
        level: str | None = "strong"
        reasons = strong_reasons + routine_reasons
        wake = True
        held_by_cooldown = False
    elif routine_reasons:
        level = "routine"
        reasons = routine_reasons
        if in_cooldown:
            wake = False
            held_by_cooldown = True
        else:
            wake = True
            held_by_cooldown = False
    else:
        level = None
        reasons = []
        wake = False
        held_by_cooldown = False

    # Resolve target project/goal_id/scope
    goal_id = next(iter(goals_seen)) if len(goals_seen) == 1 else None
    project = next(iter(projects_seen)) if len(projects_seen) == 1 else None
    if user_scopes and len(set(user_scopes)) == 1 and user_scopes[0] == "overseer":
        scope = "overseer"
    elif goal_id is not None:
        scope = f"goal:{goal_id}"
    elif project is not None:
        scope = f"project:{project}"
    else:
        scope = "overseer"

    if commit:
        if wake:
            advance_wake(conn, now_ts=t_now)
        elif not reasons:
            _advance_cursors_only(conn, state, max_ev, max_msg)

    return {
        "wake": wake,
        "level": level,
        "reasons": reasons,
        "project": project,
        "goal_id": goal_id,
        "scope": scope,
        "held_by_cooldown": held_by_cooldown,
    }
