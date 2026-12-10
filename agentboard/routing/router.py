"""Adaptive cost/quality router, rolling route stats, circuit breaker, and escalation."""
from __future__ import annotations

import json
import sqlite3
from statistics import median
from typing import Any, Sequence

from agentboard.core.config import get_cfg
from agentboard.core.db import emit_event, get_project, get_route, list_routes, now as db_now, parse_dur, tx, update_route_health
from agentboard.core.models import COST_MODES, TIER_HINTS, Project, Route, Task
from agentboard.routing import quota
from agentboard.routing.outcomes import classify_runs

BASE_QUALITY_FLOORS: dict[str, float] = {
    "eco": 0.70,
    "balanced": 0.85,
    "quality": 0.92,
}
INFRA_STALL_OUTCOMES = frozenset(
    {"gateway_down", "gateway_lost", "interrupted", "unavailable", "infra", "killed", "idle", "expired"}
)
CIRCUIT_BREAKER_WINDOW = 10
CIRCUIT_BREAKER_MIN_RUNS = 5
CIRCUIT_BREAKER_THRESHOLD = 0.40
CIRCUIT_BREAKER_COOLDOWN_S = 1800.0
MIN_STATS_RUNS = 5
TYPE_DEMOTE_MIN_RUNS = 4
TYPE_DEMOTE_ACC_FLOOR = 0.20
TYPE_DEMOTE_REPROBE_S = 86400.0

_FAMILY_ALIASES = {
    "anthropic": "claude",
    "claude": "claude",
    "openai": "openai",
    "gpt": "openai",
    "codex": "openai",
    "google": "gemini",
    "gemini": "gemini",
}


def quality_floor(cost_mode: str, task_type: str = "code", complexity: str = "standard") -> float:
    """Compute required acceptance-rate floor for `(cost_mode, task_type, complexity)`."""
    mode = cost_mode if cost_mode in COST_MODES else "balanced"
    base = BASE_QUALITY_FLOORS[mode]
    boost = 0.0
    if task_type in ("plan", "review", "release"):
        boost += 0.05
    if complexity == "hard":
        boost += 0.04
    elif complexity == "critical":
        boost += 0.07
    return min(0.95, round(base + boost, 4))


def route_family(route_or_key: Route | str) -> str:
    """Infer normalized model family for cross-family review guards."""
    if isinstance(route_or_key, Route):
        model = (route_or_key.model or "").lower()
        harness = (route_or_key.harness or "").lower()
        rk = (route_or_key.route_key or "").lower()
    else:
        raw = str(route_or_key or "").lower()
        harness = raw.split(":", 1)[0].split("/", 1)[0].split("@", 1)[0]
        model = raw.split(":", 1)[1] if ":" in raw else raw
        rk = raw
    hay = f"{model} {rk} {harness}"
    if any(tok in hay for tok in ("claude", "opus", "sonnet", "haiku", "anthropic")):
        return "claude"
    if any(tok in hay for tok in ("gpt", "codex", "openai", "o1-", "o3-", "o4-")):
        return "openai"
    if any(tok in hay for tok in ("gemini", "google")):
        return "gemini"
    for fam in ("qwen", "deepseek", "kimi", "moonshot", "glm", "llama", "mistral", "grok"):
        if fam in hay:
            return fam
    return _FAMILY_ALIASES.get(harness, harness or "unknown")


def _normalize_family(name: str) -> str:
    low = (name or "").strip().lower()
    return _FAMILY_ALIASES.get(low, low)


def _tier_index(tier_hint: str | None) -> int:
    if tier_hint in TIER_HINTS:
        return TIER_HINTS.index(tier_hint)
    return 1


def _route_matches_allowed(route: Route, allowed: Sequence[str]) -> bool:
    for entry in allowed:
        e = str(entry).strip()
        if not e:
            continue
        if route.route_key == e:
            return True
        if ":" not in e and "@" not in e and "/" not in e and route.harness == e:
            return True
    return False


def _project_spend_usd(conn: sqlite3.Connection, project_name: str) -> float:
    r_usd = conn.execute(
        "SELECT COALESCE(SUM(r.cost_usd), 0.0) FROM runs r JOIN tasks t ON t.id=r.task_id WHERE t.project=?",
        (project_name,),
    ).fetchone()[0]
    u_usd = conn.execute(
        "SELECT COALESCE(SUM(u.cost_usd), 0.0) FROM usage u JOIN tasks t ON t.id=u.task_id WHERE t.project=?",
        (project_name,),
    ).fetchone()[0]
    return max(float(r_usd or 0.0), float(u_usd or 0.0))


def _daily_spend_usd(conn: sqlite3.Connection, now_ts: float) -> float:
    since = now_ts - 86400.0
    u_usd = conn.execute("SELECT COALESCE(SUM(cost_usd), 0.0) FROM usage WHERE ts>=?", (since,)).fetchone()[0]
    r_usd = conn.execute("SELECT COALESCE(SUM(cost_usd), 0.0) FROM runs WHERE started_at>=?", (since,)).fetchone()[0]
    return max(float(u_usd or 0.0), float(r_usd or 0.0))


def _budget_block(conn: sqlite3.Connection, project: Project | None, now_ts: float) -> str | None:
    daily_cap = float(get_cfg(conn, "budget_daily_usd") or 0.0)
    if daily_cap > 0.0:
        spent = _daily_spend_usd(conn, now_ts)
        if spent >= daily_cap:
            return f"budget: daily spend ${spent:.2f} >= ${daily_cap:.2f}"
    if project is not None and project.budget_usd is not None:
        pspent = _project_spend_usd(conn, project.name)
        if pspent >= float(project.budget_usd):
            return f"budget: project {project.name} spend ${pspent:.2f} >= ${float(project.budget_usd):.2f}"
    return None


def _route_stats_for(route: Route, task_type: str) -> tuple[int, float | None, float | None, float | None]:
    """Return `(runs, accepted_rate, cost_per_accepted, avg_cost_usd)` preferring per-type when n>=4."""
    st = route.stats_json or {}
    by_type = st.get("by_type") or {}
    t_st = by_type.get(task_type) if isinstance(by_type, dict) else None
    if isinstance(t_st, dict) and int(t_st.get("runs") or 0) >= TYPE_DEMOTE_MIN_RUNS:
        return (
            int(t_st["runs"]),
            t_st.get("accepted_rate"),
            t_st.get("cost_per_accepted"),
            t_st.get("avg_cost_usd"),
        )
    if task_type == "overseer" and isinstance(t_st, dict) and int(t_st.get("runs") or 0) > 0:
        return (
            int(t_st["runs"]),
            t_st.get("accepted_rate"),
            t_st.get("cost_per_accepted"),
            t_st.get("avg_cost_usd"),
        )
    return (
        int(st.get("runs") or 0),
        st.get("accepted_rate"),
        st.get("cost_per_accepted"),
        st.get("avg_cost_usd"),
    )


def _is_type_demoted(route: Route, task_type: str, now_ts: float) -> bool:
    """True when `route` has a proven failure record on `task_type` inside the reprobe window."""
    st = route.stats_json or {}
    demoted = st.get("demoted_types")
    if not isinstance(demoted, dict) or task_type not in demoted:
        return False
    try:
        demoted_at = float(demoted[task_type])
    except (TypeError, ValueError):
        return True
    return (now_ts - demoted_at) < TYPE_DEMOTE_REPROBE_S


def _bucket_headroom_penalty(conn: sqlite3.Connection, bucket: str | None, now_ts: float) -> float:
    """Soft penalty [0.0..1.0] when a bucket's subscription quota utilization is high (>65%)."""
    if not bucket:
        return 0.0
    try:
        caps = get_cfg(conn, "caps") or {}
        cap = caps.get(bucket) if isinstance(caps, dict) else None
        windows = quota.provider_windows(conn, bucket, cap, now=now_ts)
        if not windows:
            return 0.0
        max_util = max((float(w.get("util") or 0.0) for w in windows if isinstance(w, dict)), default=0.0)
        if max_util <= 0.65:
            return 0.0
        return min(1.0, round((max_util - 0.65) / 0.35, 4))
    except Exception:
        return 0.0


def recover_expired_routes(conn: sqlite3.Connection, *, now_ts: float | None = None) -> list[str]:
    """Immediately recover any degraded/cooldown routes whose cooldown expired (zero-token fast tick)."""
    now = db_now() if now_ts is None else float(now_ts)
    recovered: list[str] = []
    routes = list_routes(conn, enabled_only=True)
    for r in routes:
        if r.health_state in ("degraded", "cooldown") and r.cooldown_until is not None and float(r.cooldown_until) <= now:
            stats = dict(r.stats_json or {})
            stats["recovered_at"] = now
            update_route_health(
                conn,
                r.route_key,
                health_state="healthy",
                cooldown_until=None,
                cooldown_reason=None,
                stats_json=stats,
            )
            emit_event(
                conn,
                "router",
                "route_recovered",
                {"route_key": r.route_key, "was": r.health_state},
                ts=now,
            )
            recovered.append(r.route_key)
    return recovered


def _active_probes_count(conn: sqlite3.Connection, route_key: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) FROM runs WHERE route_key=? AND ended_at IS NULL",
        (route_key,),
    ).fetchone()
    return int(row[0]) if row else 0


def _compute_group_stats(entries: list[tuple[Any, bool]]) -> dict[str, Any]:
    n = len(entries)
    acc = sum(1 for _, is_acc in entries if is_acc)
    costs = [float(r["cost_usd"]) for r, _ in entries if r["cost_usd"] is not None]
    durs = [
        max(0.0, float(r["ended_at"]) - float(r["started_at"]))
        for r, _ in entries
        if r["ended_at"] is not None and r["started_at"] is not None
    ]
    tot_cost = sum(costs) if costs else None
    return {
        "runs": n,
        "accepted": acc,
        "accepted_rate": round(acc / n, 4) if n else None,
        "avg_cost_usd": round(tot_cost / len(costs), 4) if tot_cost is not None and costs else None,
        "cost_per_accepted": round(tot_cost / acc, 4) if tot_cost is not None and acc > 0 else None,
        "median_s": round(float(median(durs)), 2) if durs else None,
    }


def refresh_route_stats(conn: sqlite3.Connection, *, window_s: float = 14 * 86400.0, now_ts: float | None = None) -> dict[str, dict[str, Any]]:
    """Compute rolling per-route and per-(type, route) stats, persist `stats_json`, and run circuit breaker."""
    now = db_now() if now_ts is None else float(now_ts)
    cutoff = now - float(window_s)
    runs, accepted_map = classify_runs(conn)

    by_route: dict[str, list[tuple[Any, bool]]] = {}
    for r in runs:
        rk = r["route_key"]
        if not rk:
            continue
        if r["ended_at"] is None and r["outcome"] is None:
            continue
        if r["started_at"] is not None and float(r["started_at"]) < cutoff:
            continue
        by_route.setdefault(rk, []).append((r, bool(accepted_map.get(int(r["id"])))))

    all_routes = list_routes(conn, enabled_only=False)
    out: dict[str, dict[str, Any]] = {}
    with tx(conn):
        for route in all_routes:
            rk = route.route_key
            prev_stats = dict(route.stats_json or {})
            recovered_at = float(prev_stats.get("recovered_at") or 0.0)
            last_breaker_ts = float(prev_stats.get("last_breaker_ts") or 0.0)

            entries = by_route.get(rk, [])
            worker_entries = [(r, is_acc) for r, is_acc in entries if r["task_id"] is not None]
            # Keep aggregate route stats focused on worker task runs so Overseer turns never
            # masquerade as worker coding reliability.
            stats = _compute_group_stats(worker_entries if worker_entries else entries)

            by_type: dict[str, list[tuple[Any, bool]]] = {}
            for r, is_acc in entries:
                tp = "overseer" if r["task_id"] is None else (r["ttype"] or "code")
                by_type.setdefault(tp, []).append((r, is_acc))
            stats["by_type"] = {tp: _compute_group_stats(grp) for tp, grp in sorted(by_type.items())}

            # Per-type demotion guard: demote a route on task types where it repeatedly fails
            # across multiple distinct tasks (never demote a strong route over one stuck card).
            demoted_types: dict[str, float] = {}
            for tp, grp in by_type.items():
                if tp == "overseer":
                    continue
                recent_tp = grp[-CIRCUIT_BREAKER_WINDOW:]
                if len(recent_tp) >= TYPE_DEMOTE_MIN_RUNS:
                    all_acc = sum(1 for _, ok in grp if ok) / len(grp)
                    recent_acc = sum(1 for _, ok in recent_tp if ok) / len(recent_tp)
                    distinct_tasks = {r["task_id"] for r, _ in recent_tp if r["task_id"]}
                    if recent_acc < TYPE_DEMOTE_ACC_FLOOR and all_acc < 0.25 and len(distinct_tasks) >= 2:
                        last_ts = max((float(r["started_at"] or 0.0) for r, _ in recent_tp), default=now)
                        demoted_types[tp] = last_ts
            if demoted_types:
                stats["demoted_types"] = demoted_types

            recent_all = entries[-CIRCUIT_BREAKER_WINDOW:]
            infra_fails_all = sum(1 for r, _ in recent_all if r["outcome"] in INFRA_STALL_OUTCOMES)
            infra_rate = round(infra_fails_all / len(recent_all), 4) if recent_all else 0.0
            stats["infra_fail_rate"] = infra_rate
            stats["recent_runs"] = len(recent_all)
            if recovered_at:
                stats["recovered_at"] = recovered_at
            if last_breaker_ts:
                stats["last_breaker_ts"] = last_breaker_ts

            # Evaluate circuit breaker using runs after the last trip/recovery so expired cooldowns can recover cleanly.
            eval_since = max(recovered_at, last_breaker_ts)
            eval_entries = [
                (r, acc) for r, acc in entries if float(r["started_at"] or 0.0) > eval_since
            ][-CIRCUIT_BREAKER_WINDOW:]
            eval_infra = sum(1 for r, _ in eval_entries if r["outcome"] in INFRA_STALL_OUTCOMES)
            eval_rate = (eval_infra / len(eval_entries)) if eval_entries else 0.0
            newest_ts = max((float(r["started_at"] or 0.0) for r, _ in eval_entries), default=0.0)

            new_health = route.health_state
            new_until = route.cooldown_until
            new_reason = route.cooldown_reason

            if len(eval_entries) >= CIRCUIT_BREAKER_MIN_RUNS and eval_rate > CIRCUIT_BREAKER_THRESHOLD:
                if route.health_state != "degraded" or route.cooldown_until is None or newest_ts > last_breaker_ts:
                    new_health = "degraded"
                    new_until = now + CIRCUIT_BREAKER_COOLDOWN_S
                    new_reason = (
                        f"circuit breaker: {eval_infra}/{len(eval_entries)} ({eval_rate:.0%}) infra/stall failures"
                    )
                    stats["last_breaker_ts"] = newest_ts or now
                    if route.health_state != "degraded":
                        emit_event(
                            conn,
                            "router",
                            "route_degraded",
                            {"route_key": rk, "infra_fail_rate": round(eval_rate, 4), "recent_runs": len(eval_entries)},
                            ts=now,
                        )
            elif route.health_state in ("degraded", "cooldown") and route.cooldown_until is not None and route.cooldown_until <= now:
                new_health = "healthy"
                new_until = None
                new_reason = None
                stats["recovered_at"] = now

            update_route_health(
                conn,
                rk,
                health_state=new_health,
                cooldown_until=new_until,
                cooldown_reason=new_reason,
                stats_json=stats,
            )
            out[rk] = stats
    return out


def _route_sort_key(
    route: Route,
    task_type: str,
    all_have_usd: bool,
    headroom_penalties: dict[str, float] | None = None,
) -> tuple[Any, ...]:
    _, acc_rate, cpa, _ = _route_stats_for(route, task_type)
    st = route.stats_json or {}
    infra_rate = float(st.get("infra_fail_rate") or 0.0)
    hp = (headroom_penalties or {}).get(route.bucket or "", 0.0)
    # Soft bucket-headroom band: routes under 80% quota utilization stay in band 0,
    # routes nearing exhaustion shift to band 1 so load spreads cleanly before hitting 429s.
    quota_band = 1 if hp >= 0.45 else 0
    if all_have_usd and cpa is not None:
        return (quota_band, round(float(cpa), 6), int(route.cost_rank), round(infra_rate, 3), -(acc_rate or 0.0), route.route_key)
    eff_cpa = 0.0 if (route.bucket == "local" or route.cost_rank <= 10) else (float(cpa) if cpa is not None else 9999.0)
    return (quota_band, int(route.cost_rank), round(eff_cpa, 6), round(infra_rate, 3), -(acc_rate or 0.0), route.route_key)


def _pick_cheapest(
    candidates: list[Route],
    task_type: str,
    headroom_penalties: dict[str, float] | None = None,
) -> Route:
    cpas = [_route_stats_for(r, task_type)[2] for r in candidates]
    all_have_usd = bool(candidates) and all(c is not None for c in cpas)
    return min(candidates, key=lambda r: _route_sort_key(r, task_type, all_have_usd, headroom_penalties))


def _filter_candidates(
    conn: sqlite3.Connection,
    routes: list[Route],
    project: Project | None,
    exclude_families: Sequence[str],
    now_ts: float,
    *,
    limits_only: bool = False,
) -> tuple[list[Route], dict[str, str]]:
    excl = {_normalize_family(f) for f in (exclude_families or ()) if f}
    allowed = list(project.allowed_routes) if (project is not None and project.allowed_routes) else []

    eligible: list[Route] = []
    reasons: dict[str, str] = {}
    for r in routes:
        if not r.enabled or r.health_state == "disabled":
            reasons[r.route_key] = "disabled"
            continue
        if allowed and not _route_matches_allowed(r, allowed):
            reasons[r.route_key] = "not in project.allowed_routes"
            continue
        if excl and (_normalize_family(route_family(r)) in excl or _normalize_family(r.harness) in excl):
            reasons[r.route_key] = f"excluded family ({route_family(r)})"
            continue
        if r.cooldown_until is not None and float(r.cooldown_until) > now_ts:
            reasons[r.route_key] = r.cooldown_reason or f"{r.health_state} active"
            continue
        if r.health_state in ("degraded", "cooldown") and r.cooldown_until is None:
            reasons[r.route_key] = r.cooldown_reason or r.health_state
            continue
        if r.bucket:
            cap_msg = quota.cap_status(conn, r.bucket)
            if cap_msg:
                reasons[r.route_key] = cap_msg
                continue
            if not limits_only:
                pace_msg = quota.pacer_status(conn, r.bucket, now=now_ts)
                if pace_msg:
                    reasons[r.route_key] = pace_msg
                    continue
        eligible.append(r)
    return eligible, reasons


def _last_task_route(conn: sqlite3.Connection, task_id: str | None) -> Route | None:
    if not task_id:
        return None
    row = conn.execute(
        "SELECT route_key FROM runs WHERE task_id=? AND route_key IS NOT NULL ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if not row or not row["route_key"]:
        return None
    return get_route(conn, row["route_key"])


def _select_from_pool(
    conn: sqlite3.Connection,
    eligible: list[Route],
    *,
    cost_mode: str,
    task_type: str,
    complexity: str,
    limits_only: bool,
    now_ts: float | None = None,
) -> tuple[Route | None, str | None]:
    if not eligible:
        return None, "no eligible routes"
    ref_now = db_now() if now_ts is None else float(now_ts)
    headroom = {
        r.bucket: _bucket_headroom_penalty(conn, r.bucket, ref_now)
        for r in eligible
        if r.bucket
    }
    if limits_only:
        return _pick_cheapest(eligible, task_type, headroom), None

    # Exclude routes proven failing on this exact task_type unless nothing else exists.
    non_demoted = [r for r in eligible if not _is_type_demoted(r, task_type, ref_now)]
    active_pool = non_demoted or eligible

    # Autonomous complexity-to-tier matching (soft preference, never deadlocks if tier absent).
    if complexity == "trivial" and cost_mode != "quality":
        light = [r for r in active_pool if r.tier_hint in ("eco", "standard")]
        if light:
            active_pool = light
    elif complexity == "critical":
        top = [r for r in active_pool if r.tier_hint in ("strong", "frontier")]
        if top:
            active_pool = top
    elif complexity == "hard" or task_type in ("review", "plan", "release"):
        capable = [r for r in active_pool if r.tier_hint in ("standard", "strong", "frontier")]
        if capable:
            active_pool = capable

    floor = quality_floor(cost_mode, task_type, complexity)
    proven_ok: list[Route] = []
    proven_below: list[Route] = []
    unrated_free: list[Route] = []
    probe_blocked = 0

    for r in active_pool:
        n, acc_rate, _, _ = _route_stats_for(r, task_type)
        # Recently recovered routes get single-probe isolation so a bad recovery can't saturate all slots.
        st = r.stats_json or {}
        rec_at = float(st.get("recovered_at") or 0.0)
        in_recovery_probe = rec_at > 0.0 and (ref_now - rec_at) < 900.0
        if in_recovery_probe and _active_probes_count(conn, r.route_key) >= 1:
            probe_blocked += 1
            continue
        if n >= MIN_STATS_RUNS:
            if acc_rate is not None and acc_rate >= floor:
                proven_ok.append(r)
            else:
                proven_below.append(r)
        else:
            if _active_probes_count(conn, r.route_key) >= 1:
                probe_blocked += 1
            else:
                unrated_free.append(r)

    if cost_mode == "quality" or complexity == "critical":
        if proven_ok:
            return _pick_cheapest(proven_ok, task_type, headroom), None
        if unrated_free:
            return _pick_cheapest(unrated_free, task_type, headroom), None
    else:
        pool = proven_ok + unrated_free
        if pool:
            return _pick_cheapest(pool, task_type, headroom), None

    if proven_below:
        best = max(
            proven_below,
            key=lambda r: (
                (_route_stats_for(r, task_type)[1] or 0.0) - 0.15 * headroom.get(r.bucket or "", 0.0),
                -int(r.cost_rank),
                r.route_key,
            ),
        )
        return best, None

    if probe_blocked:
        return None, "exploration probe already active for unrated routes"
    return None, f"no route meets quality floor {floor:.2f}"


def select_route(
    conn: sqlite3.Connection,
    task: Task,
    project: Project | None = None,
    *,
    exclude_families: Sequence[str] = (),
    attempt_override: int | None = None,
    limits_only: bool = False,
) -> tuple[Route | None, str | None]:
    """Select the cheapest healthy route meeting the quality floor, with bounded exploration and retry escalation."""
    now_ts = db_now()
    if project is None:
        project = get_project(conn, task.project)

    budget_err = _budget_block(conn, project, now_ts)
    if budget_err:
        return None, budget_err

    all_routes = list_routes(conn, enabled_only=False)
    if not all_routes:
        return None, "no routes configured"

    eligible, skip_reasons = _filter_candidates(
        conn,
        all_routes,
        project,
        exclude_families,
        now_ts,
        limits_only=limits_only,
    )

    # Honor explicit task route_pin first.
    if task.route_pin:
        pinned = get_route(conn, task.route_pin)
        if pinned is None:
            return None, f"pinned route not found: {task.route_pin}"
        if any(r.route_key == pinned.route_key for r in eligible):
            return pinned, None
        reason = skip_reasons.get(pinned.route_key, "unavailable")
        return None, f"pinned route {task.route_pin} blocked: {reason}"

    if not eligible and exclude_families:
        # Cross-family preference should never deadlock autonomous reviews when only one family is healthy.
        eligible, skip_reasons = _filter_candidates(
            conn,
            all_routes,
            project,
            (),
            now_ts,
            limits_only=limits_only,
        )

    if not eligible:
        summary = "; ".join(f"{k}: {v}" for k, v in list(skip_reasons.items())[:4])
        return None, f"no healthy routes ({summary})" if summary else "no healthy routes"

    cost_mode = project.cost_mode if project is not None else str(get_cfg(conn, "cost_mode") or "balanced")
    attempts = attempt_override if attempt_override is not None else int(task.attempts or 0)

    if attempts > 0 and not limits_only:
        last_r = _last_task_route(conn, task.id)
        if last_r is not None:
            base_idx = _tier_index(last_r.tier_hint)
            target_idx = min(len(TIER_HINTS) - 1, base_idx + 1)
            prev_rk = last_r.route_key
        else:
            baseline, _ = _select_from_pool(
                conn,
                eligible,
                cost_mode=cost_mode,
                task_type=task.type,
                complexity=task.complexity,
                limits_only=False,
            )
            base_idx = _tier_index(baseline.tier_hint) if baseline is not None else 0
            target_idx = min(len(TIER_HINTS) - 1, base_idx + attempts)
            prev_rk = baseline.route_key if baseline is not None else None

        escalated_pool = [
            r for r in eligible if _tier_index(r.tier_hint) >= target_idx and r.route_key != prev_rk
        ]
        if not escalated_pool:
            escalated_pool = [r for r in eligible if _tier_index(r.tier_hint) >= target_idx]
        if not escalated_pool and prev_rk:
            escalated_pool = [r for r in eligible if r.route_key != prev_rk]
        if escalated_pool:
            return _select_from_pool(
                conn,
                escalated_pool,
                cost_mode=cost_mode,
                task_type=task.type,
                complexity=task.complexity,
                limits_only=False,
            )

    return _select_from_pool(
        conn,
        eligible,
        cost_mode=cost_mode,
        task_type=task.type,
        complexity=task.complexity,
        limits_only=limits_only,
    )


def select_overseer_route(conn: sqlite3.Connection, *, level: str = "routine") -> tuple[Route | None, str | None]:
    """Select an Overseer route honoring `overseer_routine_model` / `overseer_model` pins."""
    now_ts = db_now()
    pin_key = "overseer_routine_model" if level == "routine" else "overseer_model"
    pin = str(get_cfg(conn, pin_key) or "").strip()

    all_routes = list_routes(conn, enabled_only=False)
    if not all_routes:
        return None, "no routes configured"

    eligible, skip_reasons = _filter_candidates(
        conn,
        all_routes,
        None,
        (),
        now_ts,
        limits_only=True,
    )

    if pin:
        pinned = get_route(conn, pin)
        if pinned is not None and any(r.route_key == pinned.route_key for r in eligible):
            return pinned, None
        # Autonomous failover: if pinned Overseer route is in cooldown/cap, fall back to a healthy
        # route instead of going blind, rather than failing when another route is ready.
        if not eligible:
            if pinned is None:
                return None, f"pinned overseer route not found: {pin}"
            return None, f"pinned overseer route {pin} blocked: {skip_reasons.get(pinned.route_key, 'unavailable')}"
        emit_event(
            conn,
            "router",
            "overseer_pin_fallback",
            {"pin": pin, "reason": skip_reasons.get(pin, "not_found"), "level": level},
            ts=now_ts,
        )

    if not eligible:
        summary = "; ".join(f"{k}: {v}" for k, v in list(skip_reasons.items())[:4])
        return None, f"no healthy overseer routes ({summary})" if summary else "no healthy overseer routes"

    headroom = {
        r.bucket: _bucket_headroom_penalty(conn, r.bucket, now_ts)
        for r in eligible
        if r.bucket
    }

    if level == "strong":
        strong_pool = [r for r in eligible if r.tier_hint in ("strong", "frontier")]
        pool = strong_pool or eligible
        def strong_key(r: Route) -> tuple[Any, ...]:
            n, acc_rate, _, _ = _route_stats_for(r, "overseer")
            reliable = 0 if (n < MIN_STATS_RUNS or (acc_rate or 0.0) >= 0.85) else 1
            quota_band = 1 if headroom.get(r.bucket or "", 0.0) >= 0.55 else 0
            return (reliable, quota_band, -_tier_index(r.tier_hint), -(acc_rate or 0.0), int(r.cost_rank), r.route_key)

        return min(pool, key=strong_key), None

    # Routine wake: cheapest reliable eco/standard route (avoid spending frontier tokens on routine checks).
    eco_std_pool = [r for r in eligible if r.tier_hint in ("eco", "standard")]
    pool = eco_std_pool or eligible

    def routine_key(r: Route) -> tuple[Any, ...]:
        n, acc_rate, cpa, _ = _route_stats_for(r, "overseer")
        reliable = 0 if (n < MIN_STATS_RUNS or (acc_rate or 0.0) >= 0.80) else 1
        quota_band = 1 if headroom.get(r.bucket or "", 0.0) >= 0.45 else 0
        eff_cost = float(cpa) if cpa is not None else float(r.cost_rank)
        return (reliable, quota_band, round(eff_cost, 4), int(r.cost_rank), -(acc_rate or 0.0), r.route_key)

    return min(pool, key=routine_key), None


def record_outcome(
    conn: sqlite3.Connection,
    route_key: str | None,
    *,
    accepted: bool = False,
    infra_fail: bool = False,
    limit_hit: bool = False,
    auth_fail: bool = False,
    reset_at: float | None = None,
    reason: str = "",
) -> None:
    """Update route cooldown/health after a run completes and refresh rolling stats."""
    if not route_key:
        return
    route = get_route(conn, route_key)
    if route is None:
        return
    now_ts = db_now()
    if auth_fail:
        dur = float(parse_dur(get_cfg(conn, "cooldown_auth")) or 21600.0)
        until = float(reset_at) if reset_at is not None else now_ts + dur
        update_route_health(
            conn,
            route_key,
            health_state="cooldown",
            cooldown_until=until,
            cooldown_reason=reason or "auth failure",
        )
        emit_event(conn, "router", "route_cooldown", {"route_key": route_key, "kind": "auth", "until": until, "reason": reason}, ts=now_ts)
    elif limit_hit:
        dur = float(parse_dur(get_cfg(conn, "cooldown_limit")) or 1800.0)
        until = float(reset_at) if reset_at is not None else now_ts + dur
        update_route_health(
            conn,
            route_key,
            health_state="cooldown",
            cooldown_until=until,
            cooldown_reason=reason or "rate limit",
        )
        emit_event(conn, "router", "route_cooldown", {"route_key": route_key, "kind": "limit", "until": until, "reason": reason}, ts=now_ts)
    elif infra_fail:
        if reset_at is not None:
            update_route_health(
                conn,
                route_key,
                health_state="cooldown",
                cooldown_until=float(reset_at),
                cooldown_reason=reason or "infra failure",
            )
    elif accepted and route.health_state in ("cooldown", "degraded"):
        if route.cooldown_until is None or float(route.cooldown_until) <= now_ts:
            stats = dict(route.stats_json or {})
            stats["recovered_at"] = now_ts
            update_route_health(
                conn,
                route_key,
                health_state="healthy",
                cooldown_until=None,
                cooldown_reason=None,
                stats_json=stats,
            )
    refresh_route_stats(conn, now_ts=now_ts)


def escalate_route_for(conn: sqlite3.Connection, task: Task, failed_route_key: str) -> Route | None:
    """Pick the next rung up healthy route for `task` after `failed_route_key` failed."""
    now_ts = db_now()
    project = get_project(conn, task.project)
    if _budget_block(conn, project, now_ts):
        return None
    all_routes = list_routes(conn, enabled_only=False)
    eligible, _ = _filter_candidates(conn, all_routes, project, (), now_ts, limits_only=False)
    candidates = [r for r in eligible if r.route_key != failed_route_key]
    if not candidates:
        return None

    failed = get_route(conn, failed_route_key)
    failed_idx = _tier_index(failed.tier_hint) if failed is not None else 0
    failed_rank = int(failed.cost_rank) if failed is not None else 0

    higher = [r for r in candidates if _tier_index(r.tier_hint) > failed_idx]
    if higher:
        higher.sort(key=lambda r: (_tier_index(r.tier_hint), int(r.cost_rank), r.route_key))
        return higher[0]

    pricier = [r for r in candidates if int(r.cost_rank) > failed_rank]
    if pricier:
        pricier.sort(key=lambda r: (int(r.cost_rank), r.route_key))
        return pricier[0]

    candidates.sort(key=lambda r: (-_tier_index(r.tier_hint), int(r.cost_rank), r.route_key))
    return candidates[0]


def route_scoreboard(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Return a concise per-route health, quota, and performance scoreboard."""
    now_ts = db_now()
    routes = list_routes(conn, enabled_only=False)
    cap_cache: dict[str, str | None] = {}
    pace_cache: dict[str, str | None] = {}
    out: list[dict[str, Any]] = []
    for r in routes:
        st = r.stats_json or {}
        if r.bucket and r.bucket not in cap_cache:
            cap_cache[r.bucket] = quota.cap_status(conn, r.bucket)
            pace_cache[r.bucket] = quota.pacer_status(conn, r.bucket, now=now_ts)
        cooldown_rem = (
            max(0, int(float(r.cooldown_until) - now_ts))
            if r.cooldown_until is not None and float(r.cooldown_until) > now_ts
            else 0
        )
        out.append(
            {
                "route_key": r.route_key,
                "harness": r.harness,
                "model": r.model,
                "bucket": r.bucket,
                "family": route_family(r),
                "tier_hint": r.tier_hint,
                "cost_rank": r.cost_rank,
                "enabled": r.enabled,
                "health_state": r.health_state,
                "cooldown_until": r.cooldown_until,
                "cooldown_remaining_s": cooldown_rem,
                "cooldown_reason": r.cooldown_reason,
                "cap_hit": cap_cache.get(r.bucket) if r.bucket else None,
                "pacer_hit": pace_cache.get(r.bucket) if r.bucket else None,
                "runs": int(st.get("runs") or 0),
                "accepted": int(st.get("accepted") or 0),
                "accepted_rate": st.get("accepted_rate"),
                "avg_cost_usd": st.get("avg_cost_usd"),
                "cost_per_accepted": st.get("cost_per_accepted"),
                "infra_fail_rate": st.get("infra_fail_rate"),
                "median_s": st.get("median_s"),
                "demoted_types": sorted((st.get("demoted_types") or {}).keys()) if isinstance(st.get("demoted_types"), dict) else [],
                "overseer_accepted_rate": ((st.get("by_type") or {}).get("overseer") or {}).get("accepted_rate"),
            }
        )
    return out
