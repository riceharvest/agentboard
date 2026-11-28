"""Lightweight, quiet-hours-aware notification dispatch for high-signal AgentBoard events."""
from __future__ import annotations

import shlex
import shutil
import sqlite3
import subprocess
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
})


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


def send_notification(
    conn: sqlite3.Connection,
    title: str,
    body: str,
    *,
    level: str = "normal",
    now_dt: datetime | None = None,
) -> bool:
    """Send a notification via `cfg:notify_cmd` ('desktop' or shell template), respecting quiet hours."""
    cmd_spec = str(config.get_cfg(conn, "notify_cmd") or "").strip()
    if not cmd_spec:
        return False
    quiet = str(config.get_cfg(conn, "quiet_hours") or "").strip()
    if level != "critical" and in_quiet_hours(quiet, now_dt=now_dt):
        return False

    clean_title = str(title or "AgentBoard").strip()[:120]
    clean_body = str(body or "").strip()[:400]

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

        rendered = (
            cmd_spec
            .replace("{title}", shlex.quote(clean_title))
            .replace("{body}", shlex.quote(clean_body))
            .replace("{level}", shlex.quote(level))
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
) -> bool:
    if kind not in HIGH_SIGNAL_KINDS:
        return False
    return send_notification(conn, title, body, level=level)
