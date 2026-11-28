"""Zero-token self-management tick: lease reaping, cycle detection, lock reaping, home trash, periodic refresh."""
from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any, Callable

from agentboard.core import config, db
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


def selfheal_tick(
    conn: sqlite3.Connection,
    log: Callable[[str], None] | None = None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Run zero-token self-management: holds, expired leases, dep cycles, orphan locks, home trash, periodic maintenance."""
    now_ts = db.now()
    healed_holds = _heal_timed_holds(conn, now_ts)
    reaped_leases, dead_tasks = _reap_expired_leases(conn, now_ts)
    cycles = _detect_and_mark_cycles(conn, now_ts)
    orphan_locks = resources.reap_orphan_locks(conn, log=log)
    trash_swept = home_trash_sweep(conn)

    state = db.kv_get(conn, "_selfheal", {}) or {}
    last_periodic = float(state.get("periodic_at") or 0.0)
    periodic_ran = False
    pruned_worktrees: list[dict[str, Any]] = []
    route_stats_refreshed = False
    priors_refreshed = False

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
    }
