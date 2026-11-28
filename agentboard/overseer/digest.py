"""Dependency wave analysis and compact live digest builder for the Overseer."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from statistics import median
from typing import Any

from agentboard.core import config, db

DEFAULT_TASK_EST_S = 300.0
OPEN_STATUSES = ("open", "claimed")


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


def _done_run_seconds(conn: sqlite3.Connection, project: str) -> list[tuple[str, dict[str, Any], float]]:
    rows = conn.execute(
        "SELECT t.id, t.labels, SUM(r.ended_at - r.started_at) AS s "
        "FROM tasks t JOIN runs r ON r.task_id = t.id "
        "WHERE t.project=? AND t.status='done' AND r.ended_at IS NOT NULL "
        "GROUP BY t.id",
        (project,),
    ).fetchall()
    return [(r["id"], _load_json(r["labels"], dict), max(0.0, float(r["s"] or 0.0))) for r in rows]


def _estimate_durations(
    conn: sqlite3.Connection,
    project: str,
    tasks: list[dict[str, Any]],
) -> dict[str, tuple[float, str]]:
    done = _done_run_seconds(conn, project)
    by_step: dict[str, list[float]] = {}
    for _tid, labels, secs in done:
        step = str(labels.get("step") or "")
        if step:
            by_step.setdefault(step[:1], []).append(secs)
    proj_med = median([s for _, _, s in done]) if done else DEFAULT_TASK_EST_S

    out: dict[str, tuple[float, str]] = {}
    for task in tasks:
        labels = task["labels"]
        est: float | None = None
        src = "default"
        if "est_s" in labels:
            try:
                est = max(1.0, float(labels["est_s"]))
                src = "est_s"
            except (TypeError, ValueError):
                est = None
        if est is None:
            grp = by_step.get(str(labels.get("step") or "")[:1])
            if grp:
                est = max(1.0, float(median(grp)))
                src = "group median"
            elif done:
                est = max(1.0, float(proj_med))
                src = "project median"
            else:
                est = DEFAULT_TASK_EST_S
                src = "default"
        out[task["id"]] = (est, src)
    return out


def compute_waves(
    conn: sqlite3.Connection,
    *,
    project: str | None = None,
    goal_id: str | None = None,
) -> dict[str, Any]:
    """Compute dependency waves, critical path, parallelism, and resource-pool wall lower bound."""
    clauses = ["status IN ('open', 'claimed')"]
    params: list[Any] = []
    if project is not None:
        clauses.append("project=?")
        params.append(project)
    if goal_id is not None:
        clauses.append("goal_id=?")
        params.append(goal_id)

    rows = conn.execute(
        f"SELECT id, title, status, project, goal_id, resources, labels FROM tasks WHERE {' AND '.join(clauses)} "
        "ORDER BY priority DESC, created_at ASC",
        params,
    ).fetchall()

    tasks_by_id: dict[str, dict[str, Any]] = {
        r["id"]: {
            "id": r["id"],
            "title": r["title"],
            "status": r["status"],
            "project": r["project"],
            "goal_id": r["goal_id"],
            "resources": [str(x) for x in _load_json(r["resources"], list)],
            "labels": dict(_load_json(r["labels"], dict)),
        }
        for r in rows
    }

    deps: dict[str, list[str]] = {tid: [] for tid in tasks_by_id}
    for r in conn.execute("SELECT task_id, dep_id FROM deps"):
        if r["task_id"] in tasks_by_id and r["dep_id"] in tasks_by_id:
            deps[r["task_id"]].append(r["dep_id"])

    est: dict[str, tuple[float, str]] = {}
    for proj_name in sorted({t["project"] for t in tasks_by_id.values()}):
        est.update(
            _estimate_durations(
                conn,
                proj_name,
                [t for t in tasks_by_id.values() if t["project"] == proj_name],
            )
        )

    level: dict[str, int] = {}
    finish: dict[str, float] = {}
    pred: dict[str, str | None] = {}

    def walk(tid: str, seen: tuple[str, ...] = ()) -> None:
        if tid in finish or tid in seen:
            return
        valid_deps = [d for d in deps[tid] if d not in seen]
        for dep_id in valid_deps:
            walk(dep_id, seen + (tid,))
        level[tid] = 1 + max((level[d] for d in valid_deps if d in level), default=-1)
        best = max(valid_deps, key=lambda d: finish.get(d, 0.0), default=None)
        pred[tid] = best
        finish[tid] = est[tid][0] + (finish.get(best, 0.0) if best else 0.0)

    for tid in tasks_by_id:
        walk(tid)

    waves_map: dict[int, list[str]] = {}
    for tid, lv in level.items():
        waves_map.setdefault(lv, []).append(tid)

    end_tid = max(finish, key=lambda tid: finish[tid], default=None)
    crit_path: list[str] = []
    cur = end_tid
    while cur:
        crit_path.append(cur)
        cur = pred.get(cur)
    crit_path.reverse()

    total_work = sum(e for e, _ in est.values())
    crit_s = finish.get(end_tid, 0.0) if end_tid else 0.0

    caps = config.get_cfg(conn, "resources") or {}
    pools: dict[str, float] = {}
    for tid, tdata in tasks_by_id.items():
        for res_name in tdata["resources"]:
            if res_name and res_name != "cpu":
                pools[res_name] = pools.get(res_name, 0.0) + est[tid][0]
    bound = {name: secs / max(1, int(caps.get(name, 1))) for name, secs in pools.items()}
    wall = max([crit_s] + list(bound.values())) if tasks_by_id else 0.0

    wave_list: list[dict[str, Any]] = []
    for k, tids in sorted(waves_map.items()):
        items = [
            {
                "id": tid,
                "title": tasks_by_id[tid]["title"],
                "status": tasks_by_id[tid]["status"],
                "project": tasks_by_id[tid]["project"],
                "est_s": round(est[tid][0]),
                "est_from": est[tid][1],
            }
            for tid in tids
        ]
        wave_list.append({"wave": k, "width": len(tids), "tasks": items, "cards": items})

    return {
        "tasks": len(tasks_by_id),
        "cards": len(tasks_by_id),
        "waves": wave_list,
        "critical_path": [
            {"id": tid, "title": tasks_by_id[tid]["title"], "est_s": round(est[tid][0])}
            for tid in crit_path
        ],
        "critical_path_s": round(crit_s),
        "total_work_s": round(total_work),
        "parallelism": round(total_work / crit_s, 2) if crit_s > 0 else None,
        "resource_bound_s": {n: round(s) for n, s in bound.items()},
        "wall_lower_bound_s": round(wall),
        "limited_by": (
            ("critical path" if wall == crit_s else max(bound, key=lambda n: bound[n]))
            if tasks_by_id
            else None
        ),
    }


def render_waves(waves_data: dict[str, Any]) -> str:
    """Render `compute_waves` output into a compact human-readable summary."""
    count = int(waves_data.get("tasks") or waves_data.get("cards") or 0)
    if not count:
        return "no unfinished tasks"
    lines = [
        f"{count} unfinished tasks, {len(waves_data['waves'])} waves; "
        f"total work {db.fmt_dur(waves_data['total_work_s'])}, "
        f"critical path {db.fmt_dur(waves_data['critical_path_s'])}, "
        f"parallelism {waves_data['parallelism']}x; "
        f"wall lower bound {db.fmt_dur(waves_data['wall_lower_bound_s'])} "
        f"(limited by {waves_data['limited_by']})"
    ]
    if waves_data.get("resource_bound_s"):
        lines.append(
            "resource bounds: "
            + ", ".join(f"{n} {db.fmt_dur(s)}" for n, s in waves_data["resource_bound_s"].items())
        )
    for w in waves_data["waves"]:
        items = w.get("tasks") or w.get("cards") or []
        summary = "; ".join(f"{c['title'][:42]} [{db.fmt_dur(c['est_s'])}]" for c in items[:6])
        if len(items) > 6:
            summary += f"; +{len(items) - 6} more"
        lines.append(f"wave {w['wave']} (width {w['width']}): {summary}")
    if waves_data.get("critical_path"):
        lines.append(
            "critical path: "
            + " > ".join(c["title"][:30] for c in waves_data["critical_path"])
        )
    return "\n".join(lines)


def _fmt_tok(val: Any) -> str:
    n = int(val or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _quotas_report_safe(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    try:
        from agentboard.routing import quota
    except Exception:
        return []
    try:
        raw_buckets = quota.buckets_report(conn)
    except Exception:
        return []

    plan_data, plan_age = quota.stored_plan(conn)
    use_cached_plan = (
        plan_data is not None
        and (plan_age is None or plan_age <= quota.PLAN_TTL_S)
        and quota.claude_plan_pct is quota._DEFAULT_CLAUDE_PLAN_PCT
    )
    agy_data, agy_age = quota.stored_agy_plan(conn)
    use_cached_agy = (
        agy_data is not None
        and (agy_age is None or agy_age <= quota.PLAN_TTL_S)
        and quota.agy_plan_pct is quota._DEFAULT_AGY_PLAN_PCT
    )
    out: list[dict[str, Any]] = []
    for item in raw_buckets:
        bucket = str(item.get("bucket") or "")
        if not bucket:
            continue
        cap = item.get("cap")
        try:
            if bucket == "claude-sub" and use_cached_plan:
                raw_wins = quota.provider_windows(conn, bucket, cap=cap, plan=plan_data)
            elif bucket in quota.AGY_BUCKETS and use_cached_agy:
                raw_wins = quota.provider_windows(conn, bucket, cap=cap, plan=agy_data)
            else:
                raw_wins = quota.provider_windows(conn, bucket, cap=cap)
        except Exception:
            raw_wins = []
        windows: list[dict[str, Any]] = []
        for w in raw_wins:
            resets_at = w.get("resets_at")
            resets_iso = (
                datetime.fromtimestamp(float(resets_at)).isoformat(timespec="minutes")
                if resets_at is not None
                else None
            )
            windows.append(
                {
                    "name": str(w.get("name") or ""),
                    "used_pct": round(float(w.get("used") or 0.0), 1),
                    "max_pct": round(float(w.get("max_pct") or 100.0), 1),
                    "window_s": float(w.get("window_s") or 0.0),
                    "lead_h": float(w.get("lead_h") or 0.0),
                    "hard_pace": bool(w.get("hard_pace")),
                    "resets_at": float(resets_at) if resets_at is not None else None,
                    "resets_iso": resets_iso,
                }
            )
        out.append(
            {
                "bucket": bucket,
                "5h": dict(item.get("5h") or {}),
                "24h": dict(item.get("24h") or {}),
                "7d": dict(item.get("7d") or {}),
                "windows": windows,
                "cap": dict(cap) if isinstance(cap, dict) else cap,
                "cap_hit": item.get("cap_hit"),
                "limit": dict(item["limit"]) if isinstance(item.get("limit"), dict) else None,
                "launch_budget": int(item.get("launch_budget") or 0),
                "budget_why": str(item.get("budget_why") or ""),
                "pacer": dict(item.get("pacer") or {}),
            }
        )
    return out


def _fmt_cap_summary(cap: dict[str, Any]) -> str:
    parts: list[str] = []
    for k, v in cap.items():
        if isinstance(v, dict):
            inner = ",".join(f"{ik}:{iv}" for ik, iv in v.items())
            parts.append(f"{k}={{{inner}}}")
        else:
            parts.append(f"{k}={v}")
    return " ".join(parts)


def _route_scoreboard_safe(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    try:
        from agentboard.routing import router

        return list(router.route_scoreboard(conn))
    except Exception:
        routes = db.list_routes(conn)
        out: list[dict[str, Any]] = []
        for r in routes:
            stats = dict(r.stats_json or {})
            out.append(
                {
                    "route_key": r.route_key,
                    "harness": r.harness,
                    "model": r.model,
                    "bucket": r.bucket,
                    "tier_hint": r.tier_hint,
                    "cost_rank": r.cost_rank,
                    "enabled": r.enabled,
                    "health_state": r.health_state,
                    "cooldown_until": r.cooldown_until,
                    "cooldown_reason": r.cooldown_reason,
                    "runs": stats.get("runs", 0),
                    "accepted_rate": stats.get("accepted_rate"),
                    "avg_cost_usd": stats.get("avg_cost_usd"),
                }
            )
        return out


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


def build_digest_data(
    conn: sqlite3.Connection,
    *,
    project: str | None = None,
    goal_id: str | None = None,
) -> dict[str, Any]:
    """Build a read-only structured operational snapshot for the Overseer."""
    t_now = db.now()
    wake_state = db.kv_get(conn, "_overseer_wake") or {}
    last_wake_ts = float(wake_state.get("last_wake") or 0.0)

    projects_list = (
        [p for p in [db.get_project(conn, project)] if p is not None]
        if project is not None
        else db.list_projects(conn, include_paused=True)
    )
    all_goals = db.list_goals(conn, project=project, limit=200)
    if goal_id is not None:
        all_goals = [g for g in all_goals if g.id == goal_id]

    all_tasks = db.list_tasks(conn, project=project, goal_id=goal_id, limit=500)

    task_counts: dict[str, int] = {
        "open": 0,
        "claimed": 0,
        "done": 0,
        "dead": 0,
        "cancelled": 0,
    }
    by_project: dict[str, dict[str, int]] = {}
    by_goal: dict[str, dict[str, int]] = {}
    for t in all_tasks:
        task_counts[t.status] = task_counts.get(t.status, 0) + 1
        p_counts = by_project.setdefault(
            t.project, {"open": 0, "claimed": 0, "done": 0, "dead": 0, "cancelled": 0}
        )
        p_counts[t.status] = p_counts.get(t.status, 0) + 1
        if t.goal_id:
            g_counts = by_goal.setdefault(
                t.goal_id,
                {"total": 0, "open": 0, "claimed": 0, "done": 0, "dead": 0, "cancelled": 0},
            )
            g_counts["total"] += 1
            g_counts[t.status] = g_counts.get(t.status, 0) + 1

    active_goal_counts_by_proj: dict[str, int] = {}
    active_goals: list[dict[str, Any]] = []
    for g in all_goals:
        if g.status in ("active", "blocked"):
            active_goal_counts_by_proj[g.project] = active_goal_counts_by_proj.get(g.project, 0) + 1
            gc = by_goal.get(
                g.id,
                {"total": 0, "open": 0, "claimed": 0, "done": 0, "dead": 0, "cancelled": 0},
            )
            all_done = gc["total"] > 0 and gc["open"] == 0 and gc["claimed"] == 0 and gc["dead"] == 0
            active_goals.append(
                {
                    "id": g.id,
                    "project": g.project,
                    "title": g.title,
                    "status": g.status,
                    "priority": g.priority,
                    "tasks_total": gc["total"],
                    "tasks_open": gc["open"],
                    "tasks_claimed": gc["claimed"],
                    "tasks_done": gc["done"],
                    "tasks_dead": gc["dead"],
                    "all_tasks_done": all_done,
                }
            )

    proj_spend = _project_spend_map(conn)
    projects_summary: list[dict[str, Any]] = []
    budget_projects: list[dict[str, Any]] = []
    for p in projects_list:
        pc = by_project.get(p.name, {"open": 0, "claimed": 0, "done": 0, "dead": 0, "cancelled": 0})
        spent = round(proj_spend.get(p.name, 0.0), 4)
        projects_summary.append(
            {
                "name": p.name,
                "workdir": p.workdir,
                "autonomy": p.autonomy,
                "cost_mode": p.cost_mode,
                "budget_usd": p.budget_usd,
                "spent_usd": spent,
                "max_slots": p.max_slots,
                "paused": p.paused,
                "goals_active": active_goal_counts_by_proj.get(p.name, 0),
                "tasks": pc,
            }
        )
        if p.budget_usd is not None and p.budget_usd > 0:
            budget_projects.append(
                {
                    "project": p.name,
                    "spent_usd": spent,
                    "budget_usd": float(p.budget_usd),
                    "pct": round(100.0 * spent / float(p.budget_usd), 1),
                }
            )

    dead_tasks: list[dict[str, Any]] = []
    held_tasks: list[dict[str, Any]] = []
    stuck_tasks: list[dict[str, Any]] = []
    recent_completed: list[dict[str, Any]] = []
    scheduled_tasks: list[dict[str, Any]] = []
    pending_approvals: list[dict[str, Any]] = []
    unmerged_branches: list[dict[str, Any]] = []

    for t in all_tasks:
        t_labels = t.labels or {}
        if t.status in ("open", "claimed") and (
            t.recur_every
            or (t.not_before is not None and t.not_before > t_now)
            or t_labels.get("watch_cmd")
        ):
            scheduled_tasks.append(
                {
                    "id": t.id,
                    "project": t.project,
                    "title": t.title,
                    "status": t.status,
                    "recur_every": t.recur_every,
                    "not_before": t.not_before,
                    "max_runs": t_labels.get("max_runs"),
                    "ends": t_labels.get("ends"),
                    "watch_cmd": t_labels.get("watch_cmd"),
                    "hold_reason": t.hold_reason,
                }
            )
        if t.status == "open" and t.hold_reason in ("awaiting_approval", "awaiting_edit_approval"):
            pending_approvals.append(
                {
                    "id": t.id,
                    "project": t.project,
                    "goal_id": t.goal_id,
                    "title": t.title,
                    "hold_reason": t.hold_reason,
                    "recur_every": t.recur_every,
                    "watch_cmd": t_labels.get("watch_cmd"),
                }
            )
        if t.status == "done" and t.worktree_branch and not t_labels.get("merged"):
            unmerged_branches.append(
                {
                    "id": t.id,
                    "project": t.project,
                    "goal_id": t.goal_id,
                    "title": t.title,
                    "branch": t.worktree_branch,
                }
            )
        if t.status == "dead":
            dead_tasks.append(
                {
                    "id": t.id,
                    "project": t.project,
                    "goal_id": t.goal_id,
                    "title": t.title,
                    "attempts": t.attempts,
                    "max_attempts": t.max_attempts,
                    "outcome_tag": t.outcome_tag,
                    "result": (t.result or "")[:240],
                }
            )
        elif t.status == "open" and (not t.runnable or t.hold_reason):
            held_tasks.append(
                {
                    "id": t.id,
                    "project": t.project,
                    "goal_id": t.goal_id,
                    "title": t.title,
                    "hold_reason": t.hold_reason or "not_runnable",
                }
            )
        elif t.status == "claimed" and t.lease_until is not None and t.lease_until < t_now:
            stuck_tasks.append(
                {
                    "id": t.id,
                    "project": t.project,
                    "goal_id": t.goal_id,
                    "title": t.title,
                    "owner": t.owner,
                    "lease_expired_s": round(t_now - t.lease_until),
                }
            )
        if t.status == "done" and (last_wake_ts <= 0.0 or t.updated_at >= last_wake_ts):
            recent_completed.append(
                {
                    "id": t.id,
                    "project": t.project,
                    "goal_id": t.goal_id,
                    "title": t.title,
                    "type": t.type,
                    "outcome_tag": t.outcome_tag,
                    "result": (t.result or "")[:200],
                    "updated_at": t.updated_at,
                }
            )

    recent_completed.sort(key=lambda item: float(item["updated_at"]), reverse=True)
    recent_completed = recent_completed[:20]

    task_lookup = {t.id: t for t in all_tasks}
    all_cycles = db.find_cycles(conn)
    if project is not None or goal_id is not None:
        scoped_cycles = [c for c in all_cycles if any(nid in task_lookup for nid in c)]
    else:
        scoped_cycles = all_cycles

    open_runs = db.list_runs(conn, open_only=True, limit=50)
    live_runs: list[dict[str, Any]] = []
    for r in open_runs:
        t_obj = db.get_task(conn, r.task_id) if r.task_id else None
        if project is not None and t_obj is not None and t_obj.project != project:
            continue
        if goal_id is not None and t_obj is not None and t_obj.goal_id != goal_id:
            continue
        live_runs.append(
            {
                "run_id": r.id,
                "task_id": r.task_id,
                "scope": r.scope,
                "project": t_obj.project if t_obj else None,
                "goal_id": t_obj.goal_id if t_obj else None,
                "title": t_obj.title if t_obj else None,
                "harness": r.harness,
                "model": r.model,
                "bucket": r.bucket,
                "route_key": r.route_key,
                "pid": r.pid,
                "elapsed_s": round(max(0.0, t_now - r.started_at)),
            }
        )

    last_msg_id = int(wake_state.get("last_msg_id") or 0)
    msg_rows = conn.execute(
        "SELECT * FROM messages WHERE role='user' AND id > ? ORDER BY id ASC LIMIT 50",
        (last_msg_id,),
    ).fetchall()
    pending_messages: list[dict[str, Any]] = []
    for row in msg_rows:
        scope_val = row["scope"]
        if goal_id is not None and scope_val != f"goal:{goal_id}" and scope_val != "overseer":
            continue
        if project is not None:
            if scope_val.startswith("project:") and scope_val != f"project:{project}":
                continue
            if scope_val.startswith("goal:"):
                g_msg = db.get_goal(conn, scope_val[5:])
                if g_msg is not None and g_msg.project != project:
                    continue
        pending_messages.append(
            {
                "id": row["id"],
                "scope": scope_val,
                "author": row["author"],
                "body": (row["body"] or "")[:300],
                "ts": float(row["ts"] or 0.0),
            }
        )

    daily_limit = float(config.get_cfg(conn, "budget_daily_usd") or 0.0)
    daily_spent = round(_today_spend_usd(conn, t_now), 4)
    waves_data = compute_waves(conn, project=project, goal_id=goal_id)

    return {
        "ts": t_now,
        "scope_filter": {"project": project, "goal_id": goal_id},
        "last_wake_ts": last_wake_ts,
        "projects": projects_summary,
        "active_goals": active_goals,
        "task_counts": task_counts,
        "anomalies": {
            "dead": dead_tasks,
            "held": held_tasks,
            "stuck": stuck_tasks,
            "dep_cycles": scoped_cycles,
        },
        "live_runs": live_runs,
        "recent_completed": recent_completed,
        "scheduled_tasks": scheduled_tasks,
        "pending_approvals": pending_approvals,
        "unmerged_branches": unmerged_branches,
        "waves": waves_data,
        "routes": _route_scoreboard_safe(conn),
        "quotas": _quotas_report_safe(conn),
        "budget": {
            "daily_spent_usd": daily_spent,
            "daily_limit_usd": daily_limit,
            "daily_pct": round(100.0 * daily_spent / daily_limit, 1) if daily_limit > 0 else None,
            "projects": budget_projects,
        },
        "pending_user_messages": pending_messages,
    }


def build_digest(
    conn: sqlite3.Connection,
    *,
    project: str | None = None,
    goal_id: str | None = None,
    max_chars: int = 12000,
) -> str:
    """Render `build_digest_data` into compact, token-efficient markdown."""
    data = build_digest_data(conn, project=project, goal_id=goal_id)
    tc = data["task_counts"]
    budget = data["budget"]
    daily_str = f"${budget['daily_spent_usd']:.2f}"
    if budget["daily_limit_usd"] > 0:
        daily_str += f"/${budget['daily_limit_usd']:.2f} ({budget['daily_pct']}%)"

    sections: list[str] = []
    sections.append(
        "### Overview\n"
        f"- Projects: {len(data['projects'])} | Active goals: {len(data['active_goals'])} | "
        f"Tasks: open={tc['open']} claimed={tc['claimed']} done={tc['done']} dead={tc['dead']} cancelled={tc['cancelled']}\n"
        f"- Live runs: {len(data['live_runs'])} | Today spend: {daily_str}"
    )

    if data["pending_user_messages"]:
        lines = ["### Pending User Messages"]
        for m in data["pending_user_messages"][:10]:
            lines.append(f"- [{m['scope']}] {m['author']} ({db.fmt_ts(m['ts'])}): {m['body']}")
        sections.append("\n".join(lines))

    if data["projects"]:
        lines = ["### Projects"]
        for p in data["projects"][:12]:
            pt = p["tasks"]
            flags = []
            if p["paused"]:
                flags.append("PAUSED")
            if p["max_slots"]:
                flags.append(f"slots={p['max_slots']}")
            flag_s = f" [{', '.join(flags)}]" if flags else ""
            lines.append(
                f"- **{p['name']}** ({p['autonomy']}/{p['cost_mode']}{flag_s}): "
                f"goals={p['goals_active']} open={pt['open']} claimed={pt['claimed']} done={pt['done']} dead={pt['dead']}"
            )
        sections.append("\n".join(lines))

    if data["active_goals"]:
        lines = ["### Active Goals"]
        for g in data["active_goals"][:15]:
            ready_flag = " [ALL TASKS DONE - READY TO VERIFY/MERGE/REPORT]" if g["all_tasks_done"] else ""
            lines.append(
                f"- **{g['id']}** ({g['project']}, {g['status']}): {g['title']} "
                f"[total={g['tasks_total']} open={g['tasks_open']} claimed={g['tasks_claimed']} "
                f"done={g['tasks_done']} dead={g['tasks_dead']}]{ready_flag}"
            )
        sections.append("\n".join(lines))

    anom = data["anomalies"]
    anom_lines: list[str] = []
    for d in anom["dead"][:10]:
        tag = f" tag={d['outcome_tag']}" if d["outcome_tag"] else ""
        res = f" — {d['result'][:100]}" if d["result"] else ""
        anom_lines.append(f"- DEAD `{d['id']}` ({d['project']}): {d['title']} ({d['attempts']}/{d['max_attempts']}{tag}){res}")
    for h in anom["held"][:10]:
        anom_lines.append(f"- HELD `{h['id']}` ({h['project']}): {h['title']} [{h['hold_reason']}]")
    for s in anom["stuck"][:10]:
        anom_lines.append(
            f"- STUCK `{s['id']}` ({s['project']}): {s['title']} (owner={s['owner']}, expired {db.fmt_dur(s['lease_expired_s'])})"
        )
    for cyc in anom["dep_cycles"][:5]:
        anom_lines.append(f"- CYCLE: {' -> '.join(cyc)}")
    if anom_lines:
        sections.append("### Anomalies\n" + "\n".join(anom_lines))

    if data["live_runs"]:
        lines = ["### Live Runs"]
        for r in data["live_runs"][:15]:
            target = f"{r['task_id']} {r['title']}" if r["task_id"] else f"scope={r['scope']}"
            lines.append(
                f"- run #{r['run_id']} [{r['harness']}/{r['model'] or '?'}] {target} ({db.fmt_dur(r['elapsed_s'])})"
            )
        sections.append("\n".join(lines))

    if data["recent_completed"]:
        lines = ["### Recent Completions"]
        for c in data["recent_completed"][:10]:
            tag = f" [{c['outcome_tag']}]" if c["outcome_tag"] else ""
            res = f": {c['result'][:120]}" if c["result"] else ""
            lines.append(f"- `{c['id']}` ({c['project']}/{c['type']}{tag}) {c['title']}{res}")
        sections.append("\n".join(lines))

    if data.get("pending_approvals"):
        lines = ["### Pending Approvals"]
        for p in data["pending_approvals"][:10]:
            kind_s = "EDIT" if p["hold_reason"] == "awaiting_edit_approval" else "NEW"
            sched = f" recur={p['recur_every']}" if p.get("recur_every") else ""
            lines.append(f"- [{kind_s}] `{p['id']}` ({p['project']}): {p['title']}{sched}")
        sections.append("\n".join(lines))

    if data.get("scheduled_tasks"):
        lines = ["### Scheduled & Recurring Tasks"]
        for s in data["scheduled_tasks"][:15]:
            bits: list[str] = []
            if s.get("recur_every"):
                bits.append(f"every={s['recur_every']}")
            if s.get("max_runs"):
                bits.append(f"max={s['max_runs']}")
            if s.get("not_before"):
                bits.append(f"next={db.fmt_ts(s['not_before'])}")
            if s.get("watch_cmd"):
                bits.append(f"watch=`{str(s['watch_cmd'])[:40]}`")
            if s.get("hold_reason"):
                bits.append(f"held={s['hold_reason']}")
            meta = f" ({', '.join(bits)})" if bits else ""
            lines.append(f"- `{s['id']}` ({s['project']}): {s['title']}{meta}")
        sections.append("\n".join(lines))

    if data.get("unmerged_branches"):
        lines = ["### Unmerged Branches"]
        for u in data["unmerged_branches"][:8]:
            lines.append(f"- `{u['id']}` ({u['project']}): `{u['branch']}` — {u['title']}")
        sections.append("\n".join(lines))

    waves = data["waves"]
    if (waves.get("tasks") or 0) > 0:
        sections.append("### Waves & Critical Path\n" + render_waves(waves))

    if data["routes"]:
        lines = ["### Routes"]
        for r in data["routes"][:15]:
            state = r.get("health_state", "healthy")
            if not r.get("enabled", True):
                state = "disabled"
            rate = r.get("accepted_rate")
            rate_s = f" acc={round(rate * 100)}%" if rate is not None else ""
            cost = r.get("avg_cost_usd")
            cost_s = f" avg=${cost:.3f}" if cost is not None else ""
            lines.append(
                f"- `{r['route_key']}` ({r.get('tier_hint', '?')}, rank={r.get('cost_rank', '?')}, {state}{rate_s}{cost_s})"
            )
        sections.append("\n".join(lines))

    if budget["projects"]:
        lines = ["### Project Budgets"]
        for bp in budget["projects"]:
            lines.append(f"- {bp['project']}: ${bp['spent_usd']:.2f} / ${bp['budget_usd']:.2f} ({bp['pct']}%)")
        sections.append("\n".join(lines))

    if data.get("quotas"):
        q_sorted = sorted(
            data["quotas"],
            key=lambda q: (
                not bool(q.get("cap_hit")),
                not bool(q.get("limit")),
                not bool(q.get("windows")),
                not bool(q.get("cap")),
                -(int((q.get("7d") or {}).get("runs") or 0) + int((q.get("7d") or {}).get("calls") or 0)),
                q["bucket"],
            ),
        )
        lines = ["## Subscription Quotas & Pacing"]
        for q in q_sorted[:20]:
            segs: list[str] = []
            win_stats = []
            for lbl in ("5h", "24h", "7d"):
                wt = q.get(lbl) or {}
                win_stats.append(
                    f"{lbl}={int(wt.get('runs') or 0)}r/{_fmt_tok(wt.get('output'))}/${float(wt.get('cost_usd') or 0.0):.2f}"
                )
            segs.append(" ".join(win_stats))
            if q.get("windows"):
                pw_s = ", ".join(
                    f"{w['name']}={w['used_pct']:.0f}%/{w['max_pct']:.0f}%"
                    + (
                        f" rst {datetime.fromtimestamp(w['resets_at']).strftime('%m-%d %H:%M')}"
                        if w.get("resets_at") is not None
                        else ""
                    )
                    for w in q["windows"]
                )
                segs.append(f"win: {pw_s}")
            pacer = q.get("pacer") or {}
            used_iv = int(pacer.get("used_in_interval") or 0)
            iv = pacer.get("interval") or "10m"
            segs.append(f"budget={used_iv}/{q['launch_budget']}/{iv} ({q['budget_why'] or 'aimd'})")
            if isinstance(q.get("cap"), dict) and q["cap"]:
                segs.append(f"cap: {_fmt_cap_summary(q['cap'])}")
            if q.get("cap_hit"):
                segs.append(f"CAP_HIT: {q['cap_hit']}")
            if isinstance(q.get("limit"), dict):
                lim = q["limit"]
                segs.append(f"LIMIT({lim.get('kind', 'cooldown')}): {lim.get('reason') or ''}")
            lines.append(f"- **{q['bucket']}**: " + " | ".join(segs))
        sections.append("\n".join(lines))

    text = "\n\n".join(sections)
    if max_chars > 0 and len(text) > max_chars:
        suffix = "\n... [digest truncated]"
        cut = max(0, max_chars - len(suffix))
        text = text[:cut].rstrip() + suffix
    return text
