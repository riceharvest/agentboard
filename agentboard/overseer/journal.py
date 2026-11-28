"""Structured persistent Overseer journal stored as a capped ring buffer in `kv`."""
from __future__ import annotations

import sqlite3
from typing import Any, Mapping, Sequence

from agentboard.core import db

JOURNAL_KV_KEY = "_overseer_journal"
MAX_JOURNAL_ENTRIES = 200


def _clean_items(items: Sequence[str] | None) -> list[str]:
    if not items:
        return []
    out: list[str] = []
    for item in items:
        text = str(item or "").strip()
        if text:
            out.append(text)
    return out


def append_entry(
    conn: sqlite3.Connection,
    *,
    project: str | None = None,
    goal_id: str | None = None,
    summary: str = "",
    decisions: Sequence[str] = (),
    actions: Sequence[str] = (),
    ts: float | None = None,
) -> dict[str, Any]:
    """Append a structured Overseer journal entry to `kv._overseer_journal` and emit an event."""
    t = db.now() if ts is None else float(ts)
    entry: dict[str, Any] = {
        "ts": t,
        "project": project,
        "goal_id": goal_id,
        "summary": str(summary or "").strip(),
        "decisions": _clean_items(decisions),
        "actions": _clean_items(actions),
    }
    with db.tx(conn):
        existing = db.kv_get(conn, JOURNAL_KV_KEY, [])
        entries = list(existing) if isinstance(existing, list) else []
        entries.append(entry)
        if len(entries) > MAX_JOURNAL_ENTRIES:
            entries = entries[-MAX_JOURNAL_ENTRIES:]
        db.kv_set(conn, JOURNAL_KV_KEY, entries)
        db.emit_event(
            conn,
            "overseer",
            "overseer_journal",
            entry,
            project=project,
            goal_id=goal_id,
            ts=t,
        )
    return entry


def recent_entries(
    conn: sqlite3.Connection,
    *,
    project: str | None = None,
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Return up to `limit` recent Overseer journal entries (oldest-to-newest of the slice)."""
    if limit <= 0:
        return []
    raw = db.kv_get(conn, JOURNAL_KV_KEY, [])
    if not isinstance(raw, list):
        return []
    entries = [e for e in raw if isinstance(e, dict)]
    if project is not None:
        entries = [e for e in entries if e.get("project") == project]
    return entries[-int(limit):]


def format_entry(entry: Mapping[str, Any]) -> str:
    """Format one journal dict into a compact single-line string for prompt context."""
    stamp = db.fmt_ts(entry.get("ts"))
    scope_parts = [p for p in (entry.get("project"), entry.get("goal_id")) if p]
    scope_tag = f" [{'/'.join(str(p) for p in scope_parts)}]" if scope_parts else ""
    parts: list[str] = []
    summary = str(entry.get("summary") or "").strip()
    if summary:
        parts.append(summary)
    decisions = entry.get("decisions") or []
    if decisions:
        parts.append("decisions: " + "; ".join(str(d) for d in decisions))
    actions = entry.get("actions") or []
    if actions:
        parts.append("actions: " + "; ".join(str(a) for a in actions))
    body = " | ".join(parts) if parts else "(empty entry)"
    return f"{stamp}{scope_tag} {body}"
