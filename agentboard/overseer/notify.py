"""Lightweight, quiet-hours-aware notification dispatch for high-signal AgentBoard events."""
from __future__ import annotations

import json
import shlex
import shutil
import sqlite3
import subprocess
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any

from agentboard.core import config, db

HIGH_SIGNAL_KINDS = frozenset({
    "proposal_created",
    "edit_proposed",
    "goal_complete",
    "dead",
    "task_dead",
    "budget_cap",
    "watch_check_failed",
    "recur_repeat_paused",
    "overseer_reply",
    "board_stalled",
})

NOTIFY_STATE_KV_KEY = "_notify_state"
DEDUPE_WINDOW_S = 120.0
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def in_quiet_hours(window: str, now_dt: datetime | None = None) -> bool:
    """Return True if `now_dt` falls within `HH:MM-HH:MM` quiet hours (handles midnight wrap)."""
    raw = str(window or "").strip()
    if not raw or "-" not in raw:
        return False
    parts = raw.split("-", 1)
    try:
        sh, sm = (int(x) for x in parts[0].strip().split(":", 1))
        eh, em = (int(x) for x in parts[1].strip().split(":", 1))
    except (TypeError, ValueError):
        return False
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
        return False
    ref = now_dt or datetime.now()
    cur = ref.hour * 60 + ref.minute
    start = sh * 60 + sm
    end = eh * 60 + em
    if start == end:
        return False
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end


def _allow_and_record(
    conn: sqlite3.Connection,
    *,
    dedupe_key: str,
    level: str,
    now_dt: datetime,
) -> bool:
    """Enforce burst dedupe and optional daily notification cap."""
    now_ts = now_dt.timestamp()
    day_key = now_dt.strftime("%Y-%m-%d")
    raw = db.kv_get(conn, NOTIFY_STATE_KV_KEY, {})
    state = dict(raw) if isinstance(raw, dict) else {}

    if state.get("day") != day_key:
        state["day"] = day_key
        state["count"] = 0

    recent_raw = state.get("recent")
    recent: dict[str, float] = {}
    if isinstance(recent_raw, dict):
        for k, v in recent_raw.items():
            try:
                ts = float(v)
            except (TypeError, ValueError):
                continue
            if now_ts - ts < DEDUPE_WINDOW_S:
                recent[str(k)] = ts

    if dedupe_key and dedupe_key in recent:
        return False

    cap = int(config.get_cfg(conn, "notify_daily_cap") or 0)
    if level != "critical" and cap > 0 and int(state.get("count") or 0) >= cap:
        return False

    if dedupe_key:
        recent[dedupe_key] = now_ts
        if len(recent) > 100:
            recent = dict(sorted(recent.items(), key=lambda kv: kv[1])[-100:])
    state["recent"] = recent
    if level != "critical":
        state["count"] = int(state.get("count") or 0) + 1
    try:
        db.kv_set(conn, NOTIFY_STATE_KV_KEY, state)
    except sqlite3.Error:
        pass
    return True


def _post_webhook(url: str, payload: dict[str, Any]) -> bool:
    data = json.dumps(payload, default=str).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": "agentboard-notify"},
        method="POST",
    )
    is_local = any(host in url for host in ("127.0.0.1", "localhost", "[::1]"))
    try:
        opener = _LOCAL_OPENER if is_local else urllib.request.build_opener()
        with opener.open(req, timeout=5) as resp:
            return 200 <= int(getattr(resp, "status", 200)) < 300
    except (OSError, urllib.error.URLError, ValueError):
        return False


def send_notification(
    conn: sqlite3.Connection,
    title: str,
    body: str,
    *,
    level: str = "normal",
    kind: str = "",
    project: str | None = None,
    task_id: str | None = None,
    goal_id: str | None = None,
    payload: dict[str, Any] | None = None,
    now_dt: datetime | None = None,
) -> bool:
    """Send a notification via `cfg:notify_cmd` ('desktop', http(s):// webhook, or shell template)."""
    cmd_spec = str(config.get_cfg(conn, "notify_cmd") or "").strip()
    if not cmd_spec:
        return False
    ref = now_dt or datetime.now()
    quiet = str(config.get_cfg(conn, "quiet_hours") or "").strip()
    if level != "critical" and in_quiet_hours(quiet, now_dt=ref):
        return False

    clean_title = str(title or "AgentBoard").strip()[:120]
    clean_body = str(body or "").strip()[:500]
    dedupe_key = f"{kind}:{task_id or goal_id or project or ''}:{clean_title}" if kind else ""
    if dedupe_key and not _allow_and_record(conn, dedupe_key=dedupe_key, level=level, now_dt=ref):
        return False

    try:
        if cmd_spec.lower() == "desktop":
            notify_bin = shutil.which("notify-send")
            if not notify_bin:
                return False
            urgency = "critical" if level == "critical" else "normal"
            subprocess.run(
                [notify_bin, "-u", urgency, clean_title, clean_body],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
            return True

        if cmd_spec.startswith("http://") or cmd_spec.startswith("https://"):
            return _post_webhook(
                cmd_spec,
                {
                    "source": "agentboard",
                    "kind": kind or "notice",
                    "level": level,
                    "title": clean_title,
                    "body": clean_body,
                    "project": project,
                    "task_id": task_id,
                    "goal_id": goal_id,
                    "ts": ref.timestamp(),
                    "payload": payload or {},
                },
            )

        rendered = (
            cmd_spec
            .replace("{title}", shlex.quote(clean_title))
            .replace("{body}", shlex.quote(clean_body))
            .replace("{level}", shlex.quote(level))
            .replace("{kind}", shlex.quote(kind or ""))
            .replace("{project}", shlex.quote(project or ""))
            .replace("{task_id}", shlex.quote(task_id or ""))
            .replace("{goal_id}", shlex.quote(goal_id or ""))
        )
        subprocess.run(
            rendered,
            shell=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def notify_if_configured(
    conn: sqlite3.Connection,
    kind: str,
    title: str,
    body: str,
    *,
    level: str = "normal",
    project: str | None = None,
    task_id: str | None = None,
    goal_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> bool:
    if kind not in HIGH_SIGNAL_KINDS:
        return False
    return send_notification(
        conn,
        title,
        body,
        level=level,
        kind=kind,
        project=project,
        task_id=task_id,
        goal_id=goal_id,
        payload=payload,
    )
