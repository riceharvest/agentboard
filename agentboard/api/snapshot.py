"""Fast read-only JSON snapshot builder for `ab sys snapshot`, Rust `ab-tui`, and `ab web`."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from agentboard.core import config, db


def _free_ram_gib() -> float | None:
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    kb = int(line.split()[1])
                    return round(kb / (1024 * 1024), 2)
    except OSError:
        return None
    return None


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def _load_json(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default() if callable(default) else default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        val = json.loads(raw)
        return val if val is not None else (default() if callable(default) else default)
    except (TypeError, ValueError):
        return default() if callable(default) else default


def _derive_task_state(
    row: sqlite3.Row,
    deps: list[str],
    dep_statuses: dict[str, str],
    now_ts: float,
) -> str:
    status = row["status"]
    if status in ("done", "dead", "cancelled"):
        return str(status)
    if status == "claimed":
        return "running"
    park = _load_json(row["park"], None)
    if isinstance(park, dict) and park.get("kind") in ("pid", "file"):
        return "running"
    if not row["runnable"]:
        return "waiting"
    if row["hold_reason"]:
        return "waiting"
    if row["not_before"] is not None and float(row["not_before"]) > now_ts:
        return "waiting"
    if park:
        return "waiting"
    for did in deps:
        st = dep_statuses.get(did)
        if st is None or st in ("dead", "cancelled"):
            return "waiting"
        if st != "done":
            return "waiting"
    return "ready"


def _tail_run_log(conn: sqlite3.Connection, run_id: int, tail_bytes: int) -> dict[str, Any]:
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


def _usage_report(conn: sqlite3.Connection, now_ts: float) -> dict[str, Any]:
    buckets: list[dict[str, Any]] = []
    try:
        from agentboard.routing import quota

        raw_buckets = quota.buckets_report(conn)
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
        for item in raw_buckets:
            row = dict(item)
            bname = str(row.get("bucket") or "")
            cap = row.get("cap")
            try:
                if bname == "claude-sub" and use_cached_plan:
                    wins = quota.provider_windows(conn, bname, cap=cap, plan=plan_data, now=now_ts)
                elif bname in quota.AGY_BUCKETS and use_cached_agy:
                    wins = quota.provider_windows(conn, bname, cap=cap, plan=agy_data, now=now_ts)
                else:
                    wins = quota.provider_windows(conn, bname, cap=cap, now=now_ts)
            except Exception:
                wins = []
            row["windows"] = wins
            buckets.append(row)
    except Exception:
        buckets = []

    windows = {}
    for label, secs in (("5h", 5 * 3600), ("24h", 24 * 3600), ("7d", 7 * 86400)):
        windows[label] = db.sum_usage(conn, since_ts=now_ts - secs)

    midnight = now_ts - (now_ts % 86400)
    today_usage = db.sum_usage(conn, since_ts=midnight)
    run_spend_row = conn.execute(
        "SELECT COALESCE(SUM(cost_usd), 0.0) AS cost FROM runs WHERE started_at >= ?",
        (midnight,),
    ).fetchone()
    run_today = float(run_spend_row["cost"] or 0.0) if run_spend_row is not None else 0.0
    today_usd = round(max(float(today_usage.get("cost_usd") or 0.0), run_today), 4)

    return {
        "buckets": buckets,
        "windows": windows,
        "today_usd": today_usd,
    }


def _resources_report(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    try:
        from agentboard.runtime import resources
        rep = resources.resources_report(conn)
        if isinstance(rep, list):
            out_list: list[dict[str, Any]] = []
            for item in rep:
                if isinstance(item, dict):
                    row = dict(item)
                    row.setdefault("status", "down" if row.get("down") else "ok")
                    out_list.append(row)
            return out_list
        return []
    except Exception:
        configured = config.get_cfg(conn, "resources") or {}
        locks = config.get_cfg(conn, "resource_locks") or {}
        out: list[dict[str, Any]] = []
        for name in sorted(set(configured) | set(locks)):
            cap = int(configured.get(name, 1))
            out.append({
                "name": name,
                "capacity": cap,
                "used": 0,
                "available": cap,
                "down": False,
                "status": "ok",
                "holders": [],
                "lock_path": locks.get(name),
                "lock_held": False,
                "lock_pid": None,
            })
        return out


def take_snapshot(
    conn: sqlite3.Connection,
    *,
    project: str | None = None,
    closed_limit: int = 40,
    events_after: int | None = None,
    events_limit: int = 200,
    tail_run: int | None = None,
    tail_bytes: int = 4000,
) -> dict[str, Any]:
    """Build a fast read-only v2 state snapshot for CLI, TUI, Web UI, and MCP."""
    now_ts = db.now()

    # 1. Projects + counts
    proj_rows = (
        conn.execute("SELECT * FROM projects WHERE name=? ORDER BY name", (project,)).fetchall()
        if project is not None
        else conn.execute("SELECT * FROM projects ORDER BY name").fetchall()
    )
    goal_counts: dict[str, int] = {}
    for r in conn.execute("SELECT project, COUNT(*) AS n FROM goals WHERE status='active' GROUP BY project"):
        goal_counts[r["project"]] = int(r["n"])

    task_counts: dict[str, dict[str, int]] = {}
    for r in conn.execute("SELECT project, status, COUNT(*) AS n FROM tasks GROUP BY project, status"):
        task_counts.setdefault(r["project"], {})[r["status"]] = int(r["n"])

    projects: list[dict[str, Any]] = []
    for p in proj_rows:
        pname = p["name"]
        tc = task_counts.get(pname, {})
        projects.append({
            "name": pname,
            "workdir": p["workdir"] or "",
            "description": p["description"] or "",
            "autonomy": p["autonomy"] or "autonomous",
            "cost_mode": p["cost_mode"] or "balanced",
            "budget_usd": p["budget_usd"],
            "max_slots": p["max_slots"],
            "paused": bool(p["paused"]),
            "goals_active": goal_counts.get(pname, 0),
            "tasks_open": tc.get("open", 0),
            "tasks_claimed": tc.get("claimed", 0),
            "tasks_done": tc.get("done", 0),
            "tasks_dead": tc.get("dead", 0),
        })

    # 2. Goals + task progress counts
    goal_sql = "SELECT * FROM goals WHERE project=? ORDER BY priority DESC, created_at ASC" if project is not None else "SELECT * FROM goals ORDER BY priority DESC, created_at ASC"
    goal_rows = conn.execute(goal_sql, (project,) if project is not None else ()).fetchall()
    gt_counts: dict[str, dict[str, int]] = {}
    for r in conn.execute("SELECT goal_id, status, COUNT(*) AS n FROM tasks WHERE goal_id IS NOT NULL GROUP BY goal_id, status"):
        gt_counts.setdefault(r["goal_id"], {})[r["status"]] = int(r["n"])

    goals: list[dict[str, Any]] = []
    for g in goal_rows:
        gid = g["id"]
        gc = gt_counts.get(gid, {})
        total = sum(gc.values())
        goals.append({
            "id": gid,
            "project": g["project"],
            "title": g["title"],
            "brief": g["brief"] or "",
            "status": g["status"],
            "priority": int(g["priority"] or 0),
            "summary": g["summary"] or "",
            "tasks_total": total,
            "tasks_done": gc.get("done", 0),
            "tasks_open": gc.get("open", 0),
            "tasks_claimed": gc.get("claimed", 0),
            "tasks_dead": gc.get("dead", 0),
            "created_at": float(g["created_at"] or 0.0),
            "updated_at": float(g["updated_at"] or 0.0),
        })

    # 3. Tasks (all open/claimed + latest `closed_limit` closed)
    dep_map: dict[str, list[str]] = {}
    for r in conn.execute("SELECT task_id, dep_id FROM deps ORDER BY dep_id"):
        dep_map.setdefault(r["task_id"], []).append(r["dep_id"])
    status_by_id: dict[str, str] = {
        r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM tasks")
    }
    runs_count_map: dict[str, int] = {
        r["task_id"]: int(r["n"])
        for r in conn.execute("SELECT task_id, COUNT(*) AS n FROM runs WHERE task_id IS NOT NULL GROUP BY task_id")
    }

    if project is not None:
        open_rows = conn.execute(
            "SELECT * FROM tasks WHERE project=? AND status IN ('open', 'claimed') ORDER BY priority DESC, created_at ASC",
            (project,),
        ).fetchall()
        closed_rows = conn.execute(
            "SELECT * FROM tasks WHERE project=? AND status NOT IN ('open', 'claimed') ORDER BY updated_at DESC LIMIT ?",
            (project, int(closed_limit)),
        ).fetchall()
    else:
        open_rows = conn.execute(
            "SELECT * FROM tasks WHERE status IN ('open', 'claimed') ORDER BY priority DESC, created_at ASC"
        ).fetchall()
        closed_rows = conn.execute(
            "SELECT * FROM tasks WHERE status NOT IN ('open', 'claimed') ORDER BY updated_at DESC LIMIT ?",
            (int(closed_limit),),
        ).fetchall()

    tasks: list[dict[str, Any]] = []
    parked_jobs: list[dict[str, Any]] = []
    for row in [*open_rows, *closed_rows]:
        tid = row["id"]
        t_deps = dep_map.get(tid, [])
        park_obj = _load_json(row["park"], None) if row["park"] else None
        state = _derive_task_state(row, t_deps, status_by_id, now_ts)
        if row["status"] == "open" and isinstance(park_obj, dict) and park_obj:
            parked_jobs.append({
                "task_id": tid,
                "project": row["project"],
                "title": row["title"],
                "park": park_obj,
            })
        tasks.append({
            "id": tid,
            "project": row["project"],
            "goal_id": row["goal_id"],
            "key": row["key"],
            "kind": row["kind"],
            "type": row["type"],
            "complexity": row["complexity"],
            "title": row["title"],
            "body": row["body"] or "",
            "status": row["status"],
            "state": state,
            "runnable": bool(row["runnable"]),
            "hold_reason": row["hold_reason"],
            "priority": int(row["priority"] or 0),
            "route_pin": row["route_pin"],
            "workdir": row["workdir"],
            "worktree_branch": row["worktree_branch"],
            "cmd": row["cmd"],
            "verify": row["verify"],
            "resources": _load_json(row["resources"], list),
            "recur_every": row["recur_every"],
            "attempts": int(row["attempts"] or 0),
            "max_attempts": int(row["max_attempts"] if row["max_attempts"] is not None else 3),
            "owner": row["owner"],
            "not_before": row["not_before"],
            "park": park_obj,
            "deps": t_deps,
            "result": row["result"],
            "outcome_tag": row["outcome_tag"],
            "labels": _load_json(row["labels"], dict),
            "runs_count": runs_count_map.get(tid, 0),
            "created_at": float(row["created_at"] or 0.0),
            "updated_at": float(row["updated_at"] or 0.0),
        })

    # 4. Runner status + live children
    runner_kv = db.kv_get(conn, "_runner", {})
    if not isinstance(runner_kv, dict):
        runner_kv = {}
    runner_pid = runner_kv.get("pid")
    hb = runner_kv.get("heartbeat")
    hb_age = round(max(0.0, now_ts - float(hb)), 2) if hb else None
    running = bool(runner_pid and _pid_alive(int(runner_pid)))
    if not running and hb_age is not None and hb_age < 20.0 and runner_kv.get("state") not in ("stopped", None):
        running = True
    stale = bool(running and hb_age is not None and hb_age > 60.0)

    live_run_rows = conn.execute(
        "SELECT r.*, t.project AS task_project, t.title AS task_title "
        "FROM runs r LEFT JOIN tasks t ON t.id=r.task_id "
        "WHERE r.ended_at IS NULL ORDER BY r.started_at ASC"
    ).fetchall()
    children: list[dict[str, Any]] = []
    for r in live_run_rows:
        proj_name = r["task_project"]
        if project is not None and proj_name is not None and proj_name != project:
            continue
        started = float(r["started_at"] or now_ts)
        children.append({
            "run_id": int(r["id"]),
            "task_id": r["task_id"],
            "project": proj_name,
            "scope": r["scope"] or "worker",
            "title": r["task_title"] or (f"Overseer ({r['scope']})" if r["scope"] != "worker" else ""),
            "harness": r["harness"] or "",
            "model": r["model"],
            "bucket": r["bucket"],
            "pid": r["pid"],
            "started_at": started,
            "elapsed_s": round(max(0.0, now_ts - started), 1),
            "stall": None,
        })

    runner = {
        "running": running,
        "state": str(runner_kv.get("state") or ("running" if running else "stopped")),
        "pid": runner_pid,
        "slots": int(config.get_cfg(conn, "slots")),
        "active": len(children),
        "paused": bool(config.get_cfg(conn, "paused")),
        "draining": bool(config.get_cfg(conn, "draining")),
        "free_gib": _free_ram_gib(),
        "heartbeat_age_s": hb_age,
        "stale": stale,
        "children": children,
        "jobs": parked_jobs,
    }

    # 5. Messages (last 100, excluding task:* worker chatter)
    if project is not None:
        proj_scopes = ["overseer", f"project:{project}"] + [f"goal:{g['id']}" for g in goals]
        placeholders = ",".join("?" for _ in proj_scopes)
        msg_rows = conn.execute(
            f"SELECT * FROM messages WHERE scope IN ({placeholders}) ORDER BY id DESC LIMIT 100",
            proj_scopes,
        ).fetchall()
    else:
        msg_rows = conn.execute(
            "SELECT * FROM messages WHERE scope='overseer' OR scope LIKE 'project:%' OR scope LIKE 'goal:%' ORDER BY id DESC LIMIT 100"
        ).fetchall()
    messages = [
        {
            "id": int(m["id"]),
            "scope": m["scope"],
            "role": m["role"],
            "author": m["author"],
            "body": m["body"],
            "ts": float(m["ts"] or 0.0),
        }
        for m in reversed(msg_rows)
    ]

    # 6. Routes
    routes = [
        {
            "route_key": rt.route_key,
            "harness": rt.harness,
            "model": rt.model,
            "bucket": rt.bucket,
            "tier_hint": rt.tier_hint,
            "cost_rank": rt.cost_rank,
            "enabled": rt.enabled,
            "health_state": rt.health_state,
            "cooldown_until": rt.cooldown_until,
            "cooldown_reason": rt.cooldown_reason,
            "stats": rt.stats_json,
        }
        for rt in db.list_routes(conn)
    ]

    # 7. Events cursor + stream
    max_ev_row = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM events").fetchone()
    events_cursor = int(max_ev_row["m"] or 0) if max_ev_row is not None else 0
    if events_after is not None:
        ev_clauses = ["id>?"]
        ev_params: list[Any] = [int(events_after)]
        if project is not None:
            ev_clauses.append("(project=? OR project IS NULL)")
            ev_params.append(project)
        ev_rows = conn.execute(
            f"SELECT * FROM events WHERE {' AND '.join(ev_clauses)} ORDER BY id ASC LIMIT ?",
            [*ev_params, int(events_limit)],
        ).fetchall()
    else:
        ev_rows = list(
            reversed(
                conn.execute(
                    "SELECT * FROM events ORDER BY id DESC LIMIT ?",
                    (min(int(events_limit), 50),),
                ).fetchall()
            )
        )
    events = [
        {
            "id": int(e["id"]),
            "ts": float(e["ts"] or 0.0),
            "project": e["project"],
            "goal_id": e["goal_id"],
            "task_id": e["task_id"],
            "actor": e["actor"],
            "kind": e["kind"],
            "payload": _load_json(e["payload"], dict),
        }
        for e in ev_rows
    ]

    tail = _tail_run_log(conn, tail_run, tail_bytes) if tail_run is not None else None
    try:
        from agentboard.overseer import proactive as _proactive
        inbox = _proactive.build_inbox(conn, project=project)
    except Exception:
        inbox = []

    return {
        "schema_version": 2,
        "ts": now_ts,
        "runner": runner,
        "projects": projects,
        "goals": goals,
        "tasks": tasks,
        "messages": messages,
        "routes": routes,
        "usage": _usage_report(conn, now_ts),
        "resources": _resources_report(conn),
        "inbox": inbox,
        "events": events,
        "events_cursor": events_cursor,
        "tail": tail,
    }
