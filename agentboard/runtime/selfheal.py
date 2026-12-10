"""Zero-token self-management tick: lease reaping, cycle detection, lock reaping, home trash, periodic refresh."""
from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from agentboard.core import config, db
from agentboard.packs import loader as pack_loader
from agentboard.runtime import resources, worktree

PERIODIC_INTERVAL_S = 15 * 60
HOME_TRASH_RETRY_S = 300
HOME_TRASH_MAX_TRIES = 3


def home_trash_add(conn: sqlite3.Connection, path: str | Path, delay_s: float) -> None:
    """Queue a finished ephemeral harness home for delayed deletion in `kv._home_trash`."""
    queue = db.kv_get(conn, "_home_trash", []) or []
    queue.append([str(path), db.now() + float(delay_s), 0])
    db.kv_set(conn, "_home_trash", queue)


def home_in_use(path: str | Path) -> bool:
    """True when a live process references `path` in cmdline or cwd (excluding LSP servers)."""
    target = os.path.realpath(str(path)).rstrip("/")
    lsp_prefix = target + "/lsp/"
    me = os.getpid()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return False
    for entry in entries:
        if not entry.isdigit() or int(entry) == me:
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as fh:
                cmd = fh.read().decode("utf-8", "replace").replace(lsp_prefix, "")
            if target in cmd:
                return True
            cwd = os.path.realpath(os.readlink(f"/proc/{entry}/cwd"))
            if cwd.startswith(target + "/") and not (cwd + "/").startswith(lsp_prefix):
                return True
        except OSError:
            continue
    return False


def remove_run_home(path: str | Path, timeout: float = 90) -> bool:
    """Delete a finished ephemeral Hermes run home, unserving via `hermes profile delete` if needed."""
    p = Path(path)
    if not p.exists():
        return True
    hermes = shutil.which("hermes")
    root = p.parent.parent
    if hermes and p.parent.name == "profiles" and (root / "gateway.sock").exists():
        env = dict(os.environ, HERMES_HOME=str(root))
        try:
            proc = subprocess.run(
                [hermes, "profile", "delete", "-y", p.name],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            combined = (proc.stdout or "") + (proc.stderr or "")
            if p.exists() and "No profile named" in combined:
                shutil.rmtree(p, ignore_errors=True)
        except (OSError, subprocess.SubprocessError):
            return not p.exists()
        return not p.exists()
    shutil.rmtree(p, ignore_errors=True)
    return not p.exists()


def home_trash_sweep(conn: sqlite3.Connection) -> int:
    """Delete queued ephemeral homes whose delay elapsed and no process still uses."""
    queue = db.kv_get(conn, "_home_trash", []) or []
    if not queue:
        return 0
    keep: list[Any] = []
    removed = 0
    changed = False
    now_ts = db.now()
    for item in queue:
        if not isinstance(item, list) or len(item) < 2:
            changed = True
            continue
        path, due = item[0], float(item[1])
        tries = int(item[2]) if len(item) > 2 else 0
        if due > now_ts or home_in_use(path):
            keep.append(item)
            continue
        changed = True
        if remove_run_home(path):
            removed += 1
        elif tries + 1 >= HOME_TRASH_MAX_TRIES:
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
        else:
            keep.append([path, now_ts + HOME_TRASH_RETRY_S, tries + 1])
    if changed:
        db.kv_set(conn, "_home_trash", keep)
    return removed


def _heal_timed_holds(conn: sqlite3.Connection, now_ts: float) -> int:
    rows = conn.execute(
        "SELECT id, hold_reason, labels FROM tasks "
        "WHERE status='open' AND runnable=0 AND (not_before IS NULL OR not_before <= ?)",
        (now_ts,),
    ).fetchall()
    healed = 0
    for row in rows:
        labels = db.models._load_json(row["labels"], dict) if hasattr(db, "models") else {}
        if not isinstance(labels, dict):
            import json
            try:
                labels = json.loads(row["labels"] or "{}")
            except ValueError:
                labels = {}
        hr = row["hold_reason"] or ""
        lbl_hold = str(labels.get("hold") or "")
        if hr in ("retry_backoff", "reopen") or lbl_hold in ("retry_backoff", "reopen"):
            labels.pop("hold", None)
            db.update_task(conn, row["id"], runnable=True, hold_reason=None, labels=labels)
            db.emit_event(conn, "selfheal", "hold_cleared", {"was": hr or lbl_hold}, task_id=row["id"], ts=now_ts)
            healed += 1
    return healed


def _reap_expired_leases(conn: sqlite3.Connection, now_ts: float) -> tuple[list[str], list[str]]:
    rows = conn.execute(
        "SELECT id FROM tasks WHERE status='claimed' AND lease_until IS NOT NULL AND lease_until < ?",
        (now_ts,),
    ).fetchall()
    if not rows:
        return [], []

    backoff_base = db.parse_dur(config.get_cfg(conn, "backoff") or "2m") or 0.0
    reaped: list[str] = []
    dead: list[str] = []
    for r in rows:
        with db.tx(conn):
            task = db.get_task(conn, r["id"])
            if task is None or task.status != "claimed" or task.lease_until is None or task.lease_until >= now_ts:
                continue
            attempts = task.attempts + 1
            why = f"lease expired (owner {task.owner or '?'})"
            if attempts >= task.max_attempts:
                db.update_task(
                    conn,
                    task.id,
                    status="dead",
                    attempts=attempts,
                    owner=None,
                    lease_until=None,
                    park=None,
                    hold_reason=None,
                    result=why,
                )
                db.emit_event(
                    conn,
                    "selfheal",
                    "dead",
                    {"why": why, "attempts": attempts, "after": "lease_expired"},
                    project=task.project,
                    goal_id=task.goal_id,
                    task_id=task.id,
                    ts=now_ts,
                )
                from agentboard.overseer import notify as _notify
                _notify.notify_if_configured(
                    conn,
                    "dead",
                    f"AgentBoard Task Dead ({task.project})",
                    f"{task.id}: {task.title} — {why}",
                    project=task.project,
                    goal_id=task.goal_id,
                    task_id=task.id,
                )
                dead.append(task.id)
            else:
                nb = now_ts + backoff_base * attempts
                hold = "retry_backoff" if backoff_base > 0 else None
                db.update_task(
                    conn,
                    task.id,
                    status="open",
                    attempts=attempts,
                    owner=None,
                    lease_until=None,
                    park=None,
                    not_before=nb if backoff_base > 0 else task.not_before,
                    runnable=False if hold else task.runnable,
                    hold_reason=hold,
                )
                db.emit_event(
                    conn,
                    "selfheal",
                    "lease_expired",
                    {"why": why, "attempts": attempts, "retry_at": nb},
                    project=task.project,
                    goal_id=task.goal_id,
                    task_id=task.id,
                    ts=now_ts,
                )
            reaped.append(task.id)
    return reaped, dead


def _detect_and_mark_cycles(conn: sqlite3.Connection, now_ts: float) -> list[list[str]]:
    cycles = db.find_cycles(conn)
    in_cycle: dict[str, str] = {}
    for cyc in cycles:
        desc = f"dep_cycle: {' -> '.join(cyc)}"
        for tid in cyc:
            in_cycle.setdefault(tid, desc)

    for tid, reason in in_cycle.items():
        task = db.get_task(conn, tid)
        if task is not None and task.status == "open" and (task.hold_reason != reason or task.runnable):
            db.update_task(conn, tid, runnable=False, hold_reason=reason)
            db.emit_event(
                conn,
                "selfheal",
                "dep_cycle",
                {"hold_reason": reason},
                project=task.project,
                goal_id=task.goal_id,
                task_id=tid,
                ts=now_ts,
            )

    # Clear stale dep_cycle holds once the dependency graph is acyclic again.
    stale_rows = conn.execute(
        "SELECT id FROM tasks WHERE status='open' AND hold_reason LIKE 'dep_cycle:%'"
    ).fetchall()
    for row in stale_rows:
        if row["id"] not in in_cycle:
            db.update_task(conn, row["id"], runnable=True, hold_reason=None)
            db.emit_event(conn, "selfheal", "hold_cleared", {"was": "dep_cycle"}, task_id=row["id"], ts=now_ts)

    return cycles


def _evaluate_pack_proactive(
    conn: sqlite3.Connection,
    now_ts: float,
    log: Callable[[str], None] | None = None,
) -> list[str]:
    """Evaluate zero-token `[[proactive]]` rules declared in project packs (`.ab/pack.toml`)."""
    from agentboard.overseer import notify, proactive

    global_mode = proactive.effective_proactive_mode(conn)
    if global_mode == "off":
        return []

    state = db.kv_get(conn, "_proactive_state", {}) or {}
    if not isinstance(state, dict):
        state = {}
    today_key = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d")
    created_ids: list[str] = []
    dirty = False

    for proj in db.list_projects(conn, include_paused=False):
        if not proj.workdir and not proj.pack_path:
            continue
        try:
            pack = pack_loader.load_pack(proj.pack_path or None, project_workdir=proj.workdir or None)
        except Exception as exc:
            if log is not None:
                log(f"proactive pack load error ({proj.name}): {exc!r}")
            continue
        if pack is None or not pack.proactive:
            continue

        wd = proj.workdir if proj.workdir and Path(proj.workdir).expanduser().is_dir() else str(db.ab_home())
        for idx, rule in enumerate(pack.proactive):
            rname = str(rule.get("name") or f"rule-{idx}").strip()
            if not rname:
                continue
            rkey = f"{proj.name}:{rname}"
            rstate = dict(state.get(rkey) or {})

            every_raw = rule.get("every") or "15m"
            try:
                every_s = db.parse_dur(every_raw) or 900.0
            except ValueError:
                every_s = 900.0
            if now_ts - float(rstate.get("last_checked") or 0.0) < every_s:
                continue

            if rstate.get("day") != today_key:
                rstate["day"] = today_key
                rstate["day_count"] = 0
            max_per_day = int(rule.get("max_runs_per_day") or 0)
            if max_per_day > 0 and int(rstate.get("day_count") or 0) >= max_per_day:
                rstate["last_checked"] = now_ts
                state[rkey] = rstate
                dirty = True
                continue

            rstate["last_checked"] = now_ts
            dirty = True

            watch_cmd = str(rule.get("watch_cmd") or "").strip()
            watch_mode = str(rule.get("watch_mode") or "change").strip().lower()
            trigger_out = ""
            trigger_hash = today_key
            triggered = True

            if watch_cmd:
                try:
                    proc = subprocess.run(
                        watch_cmd,
                        shell=True,
                        cwd=wd,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                    rc = int(proc.returncode)
                    out = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()[:4000]
                except (OSError, subprocess.SubprocessError) as exc:
                    rc = 127
                    out = str(exc)[:400]

                if watch_mode == "fail":
                    triggered = rc != 0
                    trigger_out = f"watch_cmd exited {rc}:\n{out}".strip()
                    trigger_hash = proactive.text_fingerprint(f"{rc}:{out}")
                    if not triggered:
                        rstate["fail_streak"] = 0
                        rstate["last_hash"] = None
                        state[rkey] = rstate
                        continue
                    if rstate.get("last_hash") == trigger_hash:
                        state[rkey] = rstate
                        continue
                    rstate["last_hash"] = trigger_hash
                else:
                    if rc != 0:
                        streak = int(rstate.get("fail_streak") or 0) + 1
                        rstate["fail_streak"] = streak
                        state[rkey] = rstate
                        if streak == 1 or streak % 3 == 0:
                            db.emit_event(
                                conn,
                                "selfheal",
                                "watch_check_failed",
                                {"rule": rname, "rc": rc, "streak": streak, "error": out[:300]},
                                project=proj.name,
                                ts=now_ts,
                            )
                        continue
                    rstate["fail_streak"] = 0
                    trigger_hash = proactive.text_fingerprint(f"{rc}:{out}")
                    if rstate.get("last_hash") == trigger_hash:
                        state[rkey] = rstate
                        continue
                    rstate["last_hash"] = trigger_hash
                    trigger_out = out

            dedup_key = f"proactive:{rname}:{trigger_hash[:10]}"
            existing = conn.execute(
                "SELECT id FROM tasks WHERE project=? AND key=? AND status IN ('open', 'claimed') LIMIT 1",
                (proj.name, dedup_key),
            ).fetchone()
            if existing is not None:
                state[rkey] = rstate
                continue

            rule_mode = str(rule.get("mode") or "propose").strip().lower()
            can_auto = (
                rule_mode == "auto"
                and global_mode == "auto"
                and proj.autonomy == "autonomous"
            )
            hold = None if can_auto else proactive.HOLD_AWAITING_APPROVAL
            labels: dict[str, Any] = {"proactive_rule": rname}
            if trigger_out:
                labels["watch_output"] = trigger_out[:2000]
            if not can_auto:
                labels["proposal"] = proactive.build_proposal_metadata(
                    actor="pack",
                    gate_reason=f"pack_proactive:{rname}",
                    reason=str(rule.get("reason") or f"Triggered by pack proactive rule '{rname}'"),
                    watch_cmd=watch_cmd or None,
                )

            task_type = str(rule.get("task_type") or rule.get("type") or "code")
            complexity = str(rule.get("complexity") or "standard")
            title = str(rule.get("title") or f"[{rname}] Proactive follow-up")
            body = str(rule.get("prompt") or rule.get("body") or title)
            created = db.create_task(
                conn,
                proj.name,
                title,
                key=dedup_key,
                type=task_type,
                complexity=complexity,
                body=body,
                runnable=can_auto,
                hold_reason=hold,
                verify=rule.get("verify"),
                cmd=rule.get("cmd"),
                labels=labels,
                created_by="overseer",
            )
            rstate["day_count"] = int(rstate.get("day_count") or 0) + 1
            state[rkey] = rstate
            created_ids.append(created.id)
            if not can_auto:
                db.emit_event(
                    conn,
                    "selfheal",
                    "proposal_created",
                    {"title": created.title, "rule": rname, "gate_reason": f"pack_proactive:{rname}"},
                    project=proj.name,
                    task_id=created.id,
                    ts=now_ts,
                )
                notify.notify_if_configured(
                    conn,
                    "proposal_created",
                    f"AgentBoard Proposal ({proj.name})",
                    f"{created.id}: {created.title}",
                    project=proj.name,
                    task_id=created.id,
                )

    if dirty:
        db.kv_set(conn, "_proactive_state", state)
    return created_ids


def _sensor_quota_recovery(conn: sqlite3.Connection, now_ts: float) -> list[str]:
    """Detect when previously rate-limited/cooled-down routes or buckets recover while tasks wait."""
    state = db.kv_get(conn, "_sensor_state", {}) or {}
    if not isinstance(state, dict):
        state = {}
    prev_blocked = set(state.get("blocked_routes") or [])
    cur_blocked: set[str] = set()
    for r in db.list_routes(conn, enabled_only=True):
        if r.health_state in ("cooldown", "degraded") or (r.cooldown_until is not None and r.cooldown_until > now_ts):
            cur_blocked.add(r.route_key)

    recovered = sorted(prev_blocked - cur_blocked)
    state["blocked_routes"] = sorted(cur_blocked)
    emitted: list[str] = []
    if recovered:
        waiting_row = conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE status='open' AND (hold_reason IS NOT NULL OR not_before IS NOT NULL)"
        ).fetchone()
        if waiting_row and int(waiting_row["n"] or 0) > 0:
            db.emit_event(
                conn,
                "selfheal",
                "quota_recovered",
                {"routes": recovered},
                ts=now_ts,
            )
            emitted = recovered
    db.kv_set(conn, "_sensor_state", state)
    return emitted


def _sensor_recurring_priors(conn: sqlite3.Connection, now_ts: float) -> list[str]:
    """Emit a one-time `recurring_prior` event when a mined pitfall recurs >= 3 times in a project."""
    import re as _re

    priors_blob = db.kv_get(conn, "_priors", {}) or {}
    if not isinstance(priors_blob, dict):
        return []
    state = db.kv_get(conn, "_sensor_state", {}) or {}
    if not isinstance(state, dict):
        state = {}
    seen = set(state.get("alerted_priors") or [])
    emitted: list[str] = []
    cnt_re = _re.compile(r"\((\d+)x\)\s*$")

    by_key = priors_blob.get("by_key") if isinstance(priors_blob.get("by_key"), dict) else priors_blob
    if isinstance(by_key, dict):
        for scope_key, items in by_key.items():
            if not isinstance(items, list):
                continue
            proj = str(scope_key).split(":", 1)[0] if ":" in str(scope_key) else None
            for pitfall in items:
                text = str(pitfall or "").strip()
                m = cnt_re.search(text)
                if not m or int(m.group(1)) < 3:
                    continue
                sig = f"{scope_key}:{cnt_re.sub('', text).strip()[:80]}"
                if sig in seen:
                    continue
                seen.add(sig)
                emitted.append(sig)
                db.emit_event(
                    conn,
                    "selfheal",
                    "recurring_prior",
                    {"scope": scope_key, "pitfall": text[:200], "count": int(m.group(1))},
                    project=proj,
                    ts=now_ts,
                )

    if emitted:
        state["alerted_priors"] = sorted(seen)[-200:]
        db.kv_set(conn, "_sensor_state", state)
    return emitted


def _sensor_stalled_boards(conn: sqlite3.Connection, now_ts: float) -> list[str]:
    """Detect active non-paused goals/projects with open tasks where nothing is running or runnable (max 1 alert/day)."""
    from agentboard.overseer import notify as _notify

    day_key = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d")
    state = db.kv_get(conn, "_sensor_state", {}) or {}
    if not isinstance(state, dict):
        state = {}
    stalled_alerted = dict(state.get("stalled_alerted") or {})
    emitted: list[str] = []

    projects = {p.name: p for p in db.list_projects(conn, include_paused=False)}
    for g in db.list_goals(conn, status="active", limit=100):
        if g.project not in projects:
            continue
        rows = conn.execute(
            "SELECT status, runnable, hold_reason, not_before FROM tasks WHERE goal_id=?",
            (g.id,),
        ).fetchall()
        if not rows:
            continue
        claimed = sum(1 for r in rows if r["status"] == "claimed")
        open_rows = [r for r in rows if r["status"] == "open"]
        if claimed > 0 or not open_rows:
            continue
        runnable_now = sum(
            1
            for r in open_rows
            if int(r["runnable"] or 0) == 1
            and not r["hold_reason"]
            and (r["not_before"] is None or float(r["not_before"]) <= now_ts)
        )
        if runnable_now > 0:
            continue
        # Only alert if there is at least one non-approval stall (deadlock/manual/budget/cycle) or long wait.
        key = f"goal:{g.id}"
        if stalled_alerted.get(key) == day_key:
            continue
        stalled_alerted[key] = day_key
        emitted.append(g.id)
        reasons = sorted({str(r["hold_reason"] or "blocked") for r in open_rows})
        db.emit_event(
            conn,
            "selfheal",
            "board_stalled",
            {"goal_id": g.id, "open_tasks": len(open_rows), "holds": reasons},
            project=g.project,
            goal_id=g.id,
            ts=now_ts,
        )
        _notify.notify_if_configured(
            conn,
            "board_stalled",
            f"AgentBoard Goal Stalled ({g.project})",
            f"{g.id}: {g.title} — {len(open_rows)} open task(s), none runnable ({', '.join(reasons[:3])})",
            project=g.project,
            goal_id=g.id,
        )

    if emitted:
        state["stalled_alerted"] = {k: v for k, v in stalled_alerted.items() if v == day_key}
        db.kv_set(conn, "_sensor_state", state)
    return emitted


def _sensor_quiet_claims(conn: sqlite3.Connection, now_ts: float) -> list[str]:
    """Warn once when a claimed task has had no events/notes past half of `stall_idle_after`."""
    idle_s = db.parse_dur(config.get_cfg(conn, "stall_idle_after") or "45m") or 2700.0
    warn_after = max(600.0, idle_s * 0.5)
    state = db.kv_get(conn, "_sensor_state", {}) or {}
    if not isinstance(state, dict):
        state = {}
    warned = dict(state.get("quiet_claims_warned") or {})
    emitted: list[str] = []

    rows = conn.execute(
        "SELECT id, project, goal_id, title, updated_at FROM tasks WHERE status='claimed'"
    ).fetchall()
    active_ids = {r["id"] for r in rows}
    for r in rows:
        tid = r["id"]
        ev_row = conn.execute(
            "SELECT COALESCE(MAX(ts), 0.0) AS last_ts FROM events WHERE task_id=?",
            (tid,),
        ).fetchone()
        last_activity = max(float(r["updated_at"] or 0.0), float(ev_row["last_ts"] or 0.0) if ev_row else 0.0)
        quiet_s = now_ts - last_activity
        if quiet_s < warn_after:
            continue
        if float(warned.get(tid) or 0.0) >= last_activity:
            continue
        warned[tid] = now_ts
        emitted.append(tid)
        db.emit_event(
            conn,
            "selfheal",
            "task_quiet_warning",
            {"title": r["title"], "quiet_s": int(quiet_s)},
            project=r["project"],
            goal_id=r["goal_id"],
            task_id=tid,
            ts=now_ts,
        )

    pruned = {k: v for k, v in warned.items() if k in active_ids}
    if emitted or len(pruned) != len(warned):
        state["quiet_claims_warned"] = pruned
        db.kv_set(conn, "_sensor_state", state)
    return emitted


def _fast_recover_routes_and_unblock(conn: sqlite3.Connection, now_ts: float) -> list[str]:
    """Recover routes whose cooldown expired on fast ticks and clear retry_backoff holds."""
    try:
        from agentboard.routing import router as _router
        recovered = _router.recover_expired_routes(conn, now_ts=now_ts)
    except Exception:
        return []
    if not recovered:
        return []
    rows = conn.execute(
        "SELECT id, labels FROM tasks WHERE status='open' AND hold_reason='retry_backoff'"
    ).fetchall()
    for row in rows:
        try:
            import json
            labels = json.loads(row["labels"] or "{}")
            if not isinstance(labels, dict):
                labels = {}
        except ValueError:
            labels = {}
        labels.pop("hold", None)
        db.update_task(conn, row["id"], runnable=True, hold_reason=None, not_before=None, labels=labels)
        db.emit_event(
            conn,
            "selfheal",
            "hold_cleared",
            {"was": "retry_backoff", "after": "route_recovered", "routes": recovered},
            task_id=row["id"],
            ts=now_ts,
        )
    return recovered


def selfheal_tick(
    conn: sqlite3.Connection,
    log: Callable[[str], None] | None = None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Run zero-token self-management: holds, expired leases, dep cycles, orphan locks, home trash, periodic maintenance."""
    now_ts = db.now()
    fast_recovered_routes = _fast_recover_routes_and_unblock(conn, now_ts)
    healed_holds = _heal_timed_holds(conn, now_ts)
    reaped_leases, dead_tasks = _reap_expired_leases(conn, now_ts)
    cycles = _detect_and_mark_cycles(conn, now_ts)
    orphan_locks = resources.reap_orphan_locks(conn, log=log)
    trash_swept = home_trash_sweep(conn)
    quiet_claims = _sensor_quiet_claims(conn, now_ts)

    state = db.kv_get(conn, "_selfheal", {}) or {}
    last_periodic = float(state.get("periodic_at") or 0.0)
    periodic_ran = False
    pruned_worktrees: list[dict[str, Any]] = []
    route_stats_refreshed = False
    priors_refreshed = False
    proactive_created: list[str] = []
    recovered_routes: list[str] = []
    recurring_priors: list[str] = []
    stalled_boards: list[str] = []

    if force or (now_ts - last_periodic >= PERIODIC_INTERVAL_S):
        periodic_ran = True
        try:
            from agentboard.routing import router as _router
            _router.refresh_route_stats(conn)
            route_stats_refreshed = True
        except Exception:
            pass
        try:
            from agentboard.routing import priors as _priors
            _priors.refresh_priors(conn)
            priors_refreshed = True
        except Exception:
            pass
        try:
            pruned_worktrees = worktree.prune_worktrees(conn, apply=True)
        except Exception as exc:
            if log is not None:
                log(f"selfheal worktree prune error: {exc!r}")
        try:
            proactive_created = _evaluate_pack_proactive(conn, now_ts, log=log)
        except Exception as exc:
            if log is not None:
                log(f"selfheal proactive error: {exc!r}")
        try:
            recovered_routes = _sensor_quota_recovery(conn, now_ts)
        except Exception:
            pass
        try:
            recurring_priors = _sensor_recurring_priors(conn, now_ts)
        except Exception:
            pass
        try:
            stalled_boards = _sensor_stalled_boards(conn, now_ts)
        except Exception:
            pass
        state["periodic_at"] = now_ts
        db.kv_set(conn, "_selfheal", state)

    return {
        "healed_holds": healed_holds,
        "reaped_leases": reaped_leases,
        "dead_tasks": dead_tasks,
        "cycles": cycles,
        "orphan_locks_reaped": orphan_locks,
        "trash_swept": trash_swept,
        "periodic_ran": periodic_ran,
        "pruned_worktrees": pruned_worktrees,
        "route_stats_refreshed": route_stats_refreshed,
        "priors_refreshed": priors_refreshed,
        "proactive_created": proactive_created,
        "recovered_routes": sorted(set(recovered_routes) | set(fast_recovered_routes)),
        "recurring_priors": recurring_priors,
        "stalled_boards": stalled_boards,
        "quiet_claims": quiet_claims,
    }
