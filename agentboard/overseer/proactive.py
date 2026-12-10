"""Proactive proposal gating, approval/deny lifecycle, edit diffs, and negative-preference memory."""
from __future__ import annotations

import hashlib
import sqlite3
from typing import Any, Mapping

from agentboard.core import config, db
from agentboard.core.models import Project, Task

PREFS_KV_KEY = "_overseer_prefs"
GRANTS_KV_KEY = "_approval_grants"
MAX_PREFS_ENTRIES = 100
ONESHOT_GRACE_S = 120.0

HOLD_AWAITING_APPROVAL = "awaiting_approval"
HOLD_AWAITING_EDIT = "awaiting_edit_approval"
HOLD_REPEAT_PAUSED = "repeat_output_paused"
APPROVAL_HOLDS = frozenset({HOLD_AWAITING_APPROVAL, HOLD_AWAITING_EDIT})

SUBSTANTIVE_EDIT_FIELDS = frozenset({
    "title",
    "body",
    "type",
    "cmd",
    "verify",
    "route_pin",
    "workdir",
    "recur_every",
    "not_before",
    "resources",
})
SUBSTANTIVE_LABEL_KEYS = frozenset({
    "watch_cmd",
    "watch_mode",
    "max_runs",
    "ends",
    "opportunistic",
})


def effective_proactive_mode(conn: sqlite3.Connection) -> str:
    mode = str(config.get_cfg(conn, "proactive") or "propose").strip().lower()
    return mode if mode in ("off", "propose", "auto") else "propose"


def has_project_grant(conn: sqlite3.Connection, project: str) -> bool:
    grants = db.kv_get(conn, GRANTS_KV_KEY, {}) or {}
    if not isinstance(grants, dict):
        return False
    return bool(grants.get(project))


def grant_project_auto(conn: sqlite3.Connection, project: str, *, actor: str = "user") -> dict[str, Any]:
    """Grant standing create-approval for proactive proposals in `project` (never covers edits)."""
    grants = db.kv_get(conn, GRANTS_KV_KEY, {}) or {}
    if not isinstance(grants, dict):
        grants = {}
    grants[project] = {"granted_by": actor, "granted_at": db.now()}
    db.kv_set(conn, GRANTS_KV_KEY, grants)
    db.emit_event(conn, actor, "approval_grant_added", {"project": project}, project=project)
    return grants[project]


def revoke_project_grant(conn: sqlite3.Connection, project: str, *, actor: str = "user") -> bool:
    grants = db.kv_get(conn, GRANTS_KV_KEY, {}) or {}
    if not isinstance(grants, dict) or project not in grants:
        return False
    grants.pop(project, None)
    db.kv_set(conn, GRANTS_KV_KEY, grants)
    db.emit_event(conn, actor, "approval_grant_revoked", {"project": project}, project=project)
    return True


def record_decline(
    conn: sqlite3.Connection,
    *,
    project: str | None,
    title: str,
    task_id: str | None = None,
    kind: str = "create",
    reason: str = "",
    ts: float | None = None,
) -> dict[str, Any]:
    """Persist a compact negative preference so the Overseer does not re-propose declined work."""
    t = db.now() if ts is None else float(ts)
    entry: dict[str, Any] = {
        "ts": t,
        "project": project,
        "task_id": task_id,
        "kind": kind,
        "title": str(title or "").strip()[:160],
        "reason": str(reason or "").strip()[:240],
    }
    with db.tx(conn):
        raw = db.kv_get(conn, PREFS_KV_KEY, [])
        entries = [e for e in raw if isinstance(e, dict)] if isinstance(raw, list) else []
        entries.append(entry)
        if len(entries) > MAX_PREFS_ENTRIES:
            entries = entries[-MAX_PREFS_ENTRIES:]
        db.kv_set(conn, PREFS_KV_KEY, entries)
    return entry


def recent_declines(
    conn: sqlite3.Connection,
    *,
    project: str | None = None,
    limit: int = 12,
) -> list[dict[str, Any]]:
    if limit <= 0:
        return []
    raw = db.kv_get(conn, PREFS_KV_KEY, [])
    if not isinstance(raw, list):
        return []
    entries = [e for e in raw if isinstance(e, dict)]
    if project is not None:
        entries = [e for e in entries if e.get("project") in (project, None)]
    return entries[-int(limit):]


def format_decline(entry: Mapping[str, Any]) -> str:
    proj = entry.get("project") or "global"
    kind = entry.get("kind") or "create"
    title = str(entry.get("title") or "").strip()
    reason = str(entry.get("reason") or "").strip()
    base = f"[{proj}/{kind}] {title}"
    return f"{base} — {reason}" if reason else base


def needs_create_approval(
    conn: sqlite3.Connection,
    project: Project | None,
    *,
    actor: str,
    propose: bool = False,
    goal_id: str | None = None,
    task_type: str = "code",
    recur_every: str | None = None,
    not_before: float | None = None,
    watch_cmd: str | None = None,
) -> tuple[bool, str]:
    """Determine whether a newly created task must wait on a user approval card before running."""
    if propose:
        return True, "explicit_proposal"
    if actor != "overseer":
        return False, ""

    proj_name = project.name if project is not None else "default"
    autonomy = project.autonomy if project is not None else str(config.get_cfg(conn, "autonomy") or "autonomous")
    proactive = effective_proactive_mode(conn)

    if autonomy == "supervised":
        if has_project_grant(conn, proj_name):
            return False, ""
        return True, "supervised_autonomy"

    is_scheduled_or_proactive = bool(recur_every or not_before or watch_cmd or goal_id is None)
    is_high_impact = task_type == "release"

    if autonomy == "balanced" and (is_scheduled_or_proactive or is_high_impact):
        if has_project_grant(conn, proj_name) and not is_high_impact:
            return False, ""
        return True, "balanced_autonomy"

    if proactive == "propose" and is_scheduled_or_proactive:
        if has_project_grant(conn, proj_name):
            return False, ""
        return True, "proactive_propose"

    return False, ""


def compute_edit_changes(
    task: Task,
    updates: Mapping[str, Any],
    *,
    label_updates: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute `{field: {'old': ..., 'new': ...}}` for substantive changes only."""
    changes: dict[str, dict[str, Any]] = {}
    for k, new_val in updates.items():
        if k not in SUBSTANTIVE_EDIT_FIELDS:
            continue
        old_val = getattr(task, k, None)
        if old_val != new_val:
            changes[k] = {"old": old_val, "new": new_val}
    if label_updates:
        cur_labels = dict(task.labels or {})
        for lk, new_val in label_updates.items():
            if lk not in SUBSTANTIVE_LABEL_KEYS:
                continue
            old_val = cur_labels.get(lk)
            if old_val != new_val:
                changes[f"label:{lk}"] = {"old": old_val, "new": new_val}
    return changes


def needs_edit_approval(
    conn: sqlite3.Connection,
    task: Task,
    changes: Mapping[str, dict[str, Any]],
    *,
    actor: str,
) -> bool:
    """Model-initiated substantive edits to approved or scheduled/recurring tasks require explicit edit approval.

    Standing project grants never cover edits (edits always ask with an old -> new diff).
    """
    if actor != "overseer" or not changes:
        return False
    if task.hold_reason == HOLD_AWAITING_APPROVAL:
        # Refining an unapproved proposal before user approval stays on the create card.
        return False
    labels = task.labels or {}
    was_approved = bool(labels.get("approved_at") or labels.get("proposal"))
    is_scheduled = bool(task.recur_every or task.not_before or labels.get("watch_cmd"))
    proj = db.get_project(conn, task.project)
    autonomy = proj.autonomy if proj is not None else str(config.get_cfg(conn, "autonomy") or "autonomous")
    return bool(was_approved or is_scheduled or autonomy in ("supervised", "balanced"))


def stage_edit_proposal(
    conn: sqlite3.Connection,
    task: Task,
    updates: Mapping[str, Any],
    changes: Mapping[str, dict[str, Any]],
    *,
    label_updates: Mapping[str, Any] | None = None,
    actor: str = "overseer",
) -> Task:
    """Hold a task with a structured `pending_edit` payload instead of mutating live fields silently."""
    labels = dict(task.labels or {})
    labels["pending_edit"] = {
        "proposed_by": actor,
        "proposed_at": db.now(),
        "updates": dict(updates),
        "label_updates": dict(label_updates or {}),
        "changes": dict(changes),
        "prev_runnable": bool(task.runnable),
        "prev_hold_reason": task.hold_reason,
    }
    updated = db.update_task(
        conn,
        task.id,
        runnable=False,
        hold_reason=HOLD_AWAITING_EDIT,
        labels=labels,
    )
    db.emit_event(
        conn,
        actor,
        "edit_proposed",
        {"changes": dict(changes), "title": task.title},
        project=task.project,
        goal_id=task.goal_id,
        task_id=task.id,
    )
    return updated


def build_proposal_metadata(
    *,
    actor: str,
    gate_reason: str,
    reason: str = "",
    recur_every: str | None = None,
    not_before: float | None = None,
    watch_cmd: str | None = None,
    max_runs: int | None = None,
    ends: str | None = None,
) -> dict[str, Any]:
    return {
        "kind": "create",
        "proposed_by": actor,
        "proposed_at": db.now(),
        "gate_reason": gate_reason,
        "reason": str(reason or "").strip()[:300],
        "recur_every": recur_every,
        "not_before": not_before,
        "watch_cmd": watch_cmd,
        "max_runs": max_runs,
        "ends": ends,
    }


def approve_task(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    actor: str = "user",
    always: bool = False,
    force: bool = False,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Approve a pending creation or edit proposal with staleness re-checking."""
    t_now = db.now() if now_ts is None else float(now_ts)
    task = db.get_task(conn, task_id)
    if task is None:
        raise KeyError(f"task not found: {task_id!r}")

    labels = dict(task.labels or {})

    # Case 1: Edit approval
    if task.hold_reason == HOLD_AWAITING_EDIT and isinstance(labels.get("pending_edit"), dict):
        pending = dict(labels.pop("pending_edit"))
        updates = dict(pending.get("updates") or {})
        label_updates = dict(pending.get("label_updates") or {})
        changes = dict(pending.get("changes") or {})

        # Staleness check for one-shot schedule edits whose target instant already passed.
        new_nb = updates.get("not_before")
        new_recur = updates.get("recur_every", task.recur_every)
        if new_nb is not None and not new_recur and not force:
            if float(new_nb) < t_now - ONESHOT_GRACE_S:
                return {
                    "ok": False,
                    "stale": True,
                    "kind": "edit",
                    "task_id": task.id,
                    "message": "Proposed one-shot schedule already passed; edit --after or re-approve with --force.",
                }

        for lk, lv in label_updates.items():
            if lv is None:
                labels.pop(lk, None)
            else:
                labels[lk] = lv
        labels["approved_by"] = actor
        labels["approved_at"] = t_now

        prev_runnable = bool(pending.get("prev_runnable", True))
        prev_hold = pending.get("prev_hold_reason")
        if prev_hold in APPROVAL_HOLDS:
            prev_hold = None
            prev_runnable = True

        updates["labels"] = labels
        updates.setdefault("runnable", prev_runnable)
        updates.setdefault("hold_reason", prev_hold)
        updated = db.update_task(conn, task.id, **updates)
        db.emit_event(
            conn,
            actor,
            "edit_approved",
            {"changes": changes, "title": updated.title},
            project=updated.project,
            goal_id=updated.goal_id,
            task_id=updated.id,
            ts=t_now,
        )
        return {
            "ok": True,
            "kind": "edit",
            "applied_changes": changes,
            "granted_always": False,  # Always-allow grants never apply to edits.
            "task": updated.to_dict(),
        }

    # Case 2: Creation approval (or resuming repeat-paused / manual hold)
    if task.status != "open":
        raise ValueError(f"cannot approve task {task.id} in status {task.status!r}")

    if task.not_before is not None and not task.recur_every and not force:
        if float(task.not_before) < t_now - ONESHOT_GRACE_S:
            return {
                "ok": False,
                "stale": True,
                "kind": "create",
                "task_id": task.id,
                "message": "Proposed run time already passed; edit --after or re-approve with --force.",
            }

    labels["approved_by"] = actor
    labels["approved_at"] = t_now
    labels.pop("repeat_result_streak", None)
    updated = db.update_task(
        conn,
        task.id,
        runnable=True,
        hold_reason=None,
        labels=labels,
    )
    granted_always = False
    if always:
        grant_project_auto(conn, updated.project, actor=actor)
        granted_always = True
    db.emit_event(
        conn,
        actor,
        "proposal_approved",
        {"title": updated.title, "always": granted_always},
        project=updated.project,
        goal_id=updated.goal_id,
        task_id=updated.id,
        ts=t_now,
    )
    return {
        "ok": True,
        "kind": "create",
        "granted_always": granted_always,
        "task": updated.to_dict(),
    }


def deny_task(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    actor: str = "user",
    reason: str = "",
    remember: bool = True,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Decline a pending creation or edit proposal cleanly (never treated as a failure)."""
    t_now = db.now() if now_ts is None else float(now_ts)
    task = db.get_task(conn, task_id)
    if task is None:
        raise KeyError(f"task not found: {task_id!r}")

    clean_reason = str(reason or "").strip() or "declined by user"
    labels = dict(task.labels or {})

    if task.hold_reason == HOLD_AWAITING_EDIT and isinstance(labels.get("pending_edit"), dict):
        pending = dict(labels.pop("pending_edit"))
        prev_runnable = bool(pending.get("prev_runnable", True))
        prev_hold = pending.get("prev_hold_reason")
        if prev_hold in APPROVAL_HOLDS:
            prev_hold = None
            prev_runnable = True
        updated = db.update_task(
            conn,
            task.id,
            runnable=prev_runnable,
            hold_reason=prev_hold,
            labels=labels,
        )
        pref = None
        if remember:
            pref = record_decline(
                conn,
                project=updated.project,
                title=updated.title,
                task_id=updated.id,
                kind="edit",
                reason=clean_reason,
                ts=t_now,
            )
        db.emit_event(
            conn,
            actor,
            "edit_declined",
            {"title": updated.title, "reason": clean_reason},
            project=updated.project,
            goal_id=updated.goal_id,
            task_id=updated.id,
            ts=t_now,
        )
        return {
            "ok": True,
            "declined": True,
            "kind": "edit",
            "remembered": bool(pref),
            "task": updated.to_dict(),
        }

    updated = db.update_task(
        conn,
        task.id,
        status="cancelled",
        runnable=False,
        hold_reason=None,
        owner=None,
        lease_until=None,
        park=None,
        result=clean_reason,
        outcome_tag="declined",
    )
    pref = None
    if remember:
        pref = record_decline(
            conn,
            project=updated.project,
            title=updated.title,
            task_id=updated.id,
            kind="create",
            reason=clean_reason,
            ts=t_now,
        )
    db.emit_event(
        conn,
        actor,
        "proposal_declined",
        {"title": updated.title, "reason": clean_reason, "declined": True},
        project=updated.project,
        goal_id=updated.goal_id,
        task_id=updated.id,
        ts=t_now,
    )
    return {
        "ok": True,
        "declined": True,
        "kind": "create",
        "remembered": bool(pref),
        "task": updated.to_dict(),
    }


def text_fingerprint(text: str) -> str:
    """Stable normalized SHA-256 digest for repeat-output and watch change detection."""
    normalized = " ".join(str(text or "").split())
    return hashlib.sha256(normalized.encode("utf-8", errors="replace")).hexdigest()[:16]


def build_inbox(conn: sqlite3.Connection, *, project: str | None = None) -> list[dict[str, Any]]:
    """Build unified actionable items for CLI `ab status`, Web UI, and Rust TUI."""
    items: list[dict[str, Any]] = []
    tasks = db.list_tasks(conn, project=project, limit=400)
    for t in tasks:
        labels = t.labels or {}
        if t.status == "open" and t.hold_reason == HOLD_AWAITING_APPROVAL:
            prop = labels.get("proposal") if isinstance(labels.get("proposal"), dict) else {}
            items.append({
                "kind": "approval",
                "id": t.id,
                "project": t.project,
                "goal_id": t.goal_id,
                "title": t.title,
                "detail": str(prop.get("reason") or t.body[:180] or "Awaiting approval"),
                "recur_every": t.recur_every,
                "not_before": t.not_before,
                "watch_cmd": labels.get("watch_cmd"),
                "max_runs": labels.get("max_runs"),
                "type": t.type,
                "complexity": t.complexity,
                "ts": float(prop.get("proposed_at") or t.updated_at or t.created_at),
            })
        elif t.status == "open" and t.hold_reason == HOLD_AWAITING_EDIT:
            pending = labels.get("pending_edit") if isinstance(labels.get("pending_edit"), dict) else {}
            changes = pending.get("changes") if isinstance(pending.get("changes"), dict) else {}
            summary = ", ".join(f"{k}: {v.get('old')!r} -> {v.get('new')!r}" for k, v in list(changes.items())[:4])
            items.append({
                "kind": "edit_approval",
                "id": t.id,
                "project": t.project,
                "goal_id": t.goal_id,
                "title": t.title,
                "detail": summary or "Pending edit approval",
                "changes": changes,
                "ts": float(pending.get("proposed_at") or t.updated_at or t.created_at),
            })
        elif t.status == "open" and t.hold_reason == HOLD_REPEAT_PAUSED:
            streak = int(labels.get("repeat_result_streak") or 0)
            items.append({
                "kind": "repeat_paused",
                "id": t.id,
                "project": t.project,
                "goal_id": t.goal_id,
                "title": t.title,
                "detail": f"Paused after {streak} identical recurring runs",
                "recur_every": t.recur_every,
                "ts": float(t.updated_at or t.created_at),
            })
        elif t.status == "dead" and t.outcome_tag != "negative":
            items.append({
                "kind": "dead_task",
                "id": t.id,
                "project": t.project,
                "goal_id": t.goal_id,
                "title": t.title,
                "detail": (t.result or "Task failed")[:180],
                "ts": float(t.updated_at or t.created_at),
            })
        elif t.status == "done" and t.worktree_branch and not labels.get("merged_at") and not labels.get("no_merge"):
            items.append({
                "kind": "worktree_ready",
                "id": t.id,
                "project": t.project,
                "goal_id": t.goal_id,
                "title": t.title,
                "detail": f"Unmerged branch {t.worktree_branch}",
                "branch": t.worktree_branch,
                "ts": float(t.updated_at or t.created_at),
            })

    goals = db.list_goals(conn, project=project, status="active", limit=100)
    for g in goals:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM tasks WHERE goal_id=? GROUP BY status",
            (g.id,),
        ).fetchall()
        counts = {r["status"]: int(r["n"]) for r in rows}
        total = sum(counts.values())
        if total > 0 and counts.get("open", 0) == 0 and counts.get("claimed", 0) == 0 and counts.get("dead", 0) == 0 and counts.get("done", 0) > 0:
            items.append({
                "kind": "goal_ready",
                "id": g.id,
                "project": g.project,
                "goal_id": g.id,
                "title": g.title,
                "detail": f"All {counts.get('done', 0)} tasks completed — ready to merge/review",
                "ts": float(g.updated_at or g.created_at),
            })

    order = {"approval": 0, "edit_approval": 1, "repeat_paused": 2, "goal_ready": 3, "dead_task": 4, "worktree_ready": 5}
    items.sort(key=lambda it: (order.get(str(it.get("kind")), 9), -float(it.get("ts") or 0.0)))
    return items


UNSEEN_CURSORS_KV_KEY = "_unseen_cursors"


def build_unseen_digest(
    conn: sqlite3.Connection,
    *,
    since_ts: float | None = None,
    project: str | None = None,
    consumer: str | None = None,
    mark_seen: bool = False,
    limit: int = 20,
) -> dict[str, Any]:
    """Return a compact, zero-token digest of board updates since `since_ts` (or a named consumer cursor)."""
    now_ts = db.now()
    cursors = db.kv_get(conn, UNSEEN_CURSORS_KV_KEY, {}) or {}
    if not isinstance(cursors, dict):
        cursors = {}

    effective_since = float(since_ts) if since_ts is not None else float(cursors.get(consumer or "") or 0.0)
    proj_filter = (project or "").strip() or None
    lim = max(1, min(int(limit or 20), 50))

    # 1. Recently completed tasks
    if proj_filter:
        done_rows = conn.execute(
            "SELECT id, project, goal_id, title, result, updated_at FROM tasks "
            "WHERE status='done' AND project=? AND updated_at > ? ORDER BY updated_at DESC LIMIT ?",
            (proj_filter, effective_since, lim),
        ).fetchall()
    else:
        done_rows = conn.execute(
            "SELECT id, project, goal_id, title, result, updated_at FROM tasks "
            "WHERE status='done' AND updated_at > ? ORDER BY updated_at DESC LIMIT ?",
            (effective_since, lim),
        ).fetchall()
    completed_tasks = [
        {
            "id": r["id"],
            "project": r["project"],
            "goal_id": r["goal_id"],
            "title": r["title"],
            "result": str(r["result"] or "").strip()[:200],
            "ts": float(r["updated_at"] or 0.0),
        }
        for r in done_rows
    ]

    # 2. Recently dead tasks (non-negative)
    if proj_filter:
        dead_rows = conn.execute(
            "SELECT id, project, goal_id, title, result, updated_at FROM tasks "
            "WHERE status='dead' AND COALESCE(outcome_tag, '') != 'negative' AND project=? AND updated_at > ? "
            "ORDER BY updated_at DESC LIMIT ?",
            (proj_filter, effective_since, lim),
        ).fetchall()
    else:
        dead_rows = conn.execute(
            "SELECT id, project, goal_id, title, result, updated_at FROM tasks "
            "WHERE status='dead' AND COALESCE(outcome_tag, '') != 'negative' AND updated_at > ? "
            "ORDER BY updated_at DESC LIMIT ?",
            (effective_since, lim),
        ).fetchall()
    dead_tasks = [
        {
            "id": r["id"],
            "project": r["project"],
            "goal_id": r["goal_id"],
            "title": r["title"],
            "result": str(r["result"] or "").strip()[:200],
            "ts": float(r["updated_at"] or 0.0),
        }
        for r in dead_rows
    ]

    # 3. Recent Overseer messages
    if proj_filter:
        msg_rows = conn.execute(
            "SELECT id, scope, body, ts FROM messages "
            "WHERE role='overseer' AND ts > ? AND (scope=? OR scope='overseer' OR scope LIKE 'goal:%') "
            "ORDER BY id DESC LIMIT ?",
            (effective_since, f"project:{proj_filter}", lim),
        ).fetchall()
    else:
        msg_rows = conn.execute(
            "SELECT id, scope, body, ts FROM messages "
            "WHERE role='overseer' AND ts > ? ORDER BY id DESC LIMIT ?",
            (effective_since, lim),
        ).fetchall()
    overseer_messages = [
        {
            "id": int(r["id"]),
            "scope": r["scope"],
            "body": str(r["body"] or "").strip()[:300],
            "ts": float(r["ts"] or 0.0),
        }
        for r in reversed(msg_rows)
    ]

    # 4. Actionable inbox items (always current; flag which are newer than effective_since)
    inbox_all = build_inbox(conn, project=proj_filter)
    new_inbox = [it for it in inbox_all if float(it.get("ts") or 0.0) > effective_since]

    has_updates = bool(completed_tasks or dead_tasks or overseer_messages or new_inbox)

    if mark_seen and consumer:
        cursors[str(consumer)] = now_ts
        db.kv_set(conn, UNSEEN_CURSORS_KV_KEY, cursors)

    return {
        "since_ts": effective_since,
        "now_ts": now_ts,
        "project": proj_filter,
        "has_updates": has_updates,
        "completed_tasks": completed_tasks,
        "dead_tasks": dead_tasks,
        "overseer_messages": overseer_messages,
        "new_inbox": new_inbox,
        "inbox_total": len(inbox_all),
    }
