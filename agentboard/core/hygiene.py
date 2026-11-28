"""Input hygiene: invisible/bidi Unicode stripping, worker env sanitization, shell quoting."""
from __future__ import annotations

import os
import re
import shlex
from typing import Iterable, Mapping

# Zero-width, soft-hyphen, bidi controls, and Unicode tag characters that hide instructions from humans.
# ZWJ (\u200d) and ZWNJ (\u200c) are intentionally preserved for emoji sequences and scripts.
INVISIBLE_RE = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180e\u200b\u200e\u200f\u202a-\u202e"
    "\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0\U000e0000-\U000e0fff]"
)

STRIP_WORKER_ENV: tuple[str, ...] = (
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SSE_PORT",
    "AI_AGENT",
    "HERMES_AGENT",
    "HERMES_KANBAN_TASK",
    "HERMES_KANBAN_DB",
    "HERMES_KANBAN_BOARD",
    "HERMES_SESSION_ID",
    "AB_TASK",
    "AB_ACTOR",
    "AB_RUN",
    "AB_RUN_HOME",
    "AB_JSON",
    "AB_BOARD",
    "AB_PROJECT",
    "AB_GOAL",
    "BASH_ENV",
)


def strip_text(text: str | None, *, enabled: bool = True) -> tuple[str | None, int]:
    """Strip invisible/bidi/tag Unicode characters from one string; return (cleaned, count_removed)."""
    if not enabled or not text:
        return text, 0
    cleaned = INVISIBLE_RE.sub("", text)
    return cleaned, len(text) - len(cleaned)


def strip_invisible(*texts: str | None, enabled: bool = True) -> tuple[list[str | None], int]:
    """Strip invisible/bidi/tag Unicode characters from each text; return (cleaned_list, total_removed)."""
    out: list[str | None] = []
    total = 0
    for text in texts:
        cleaned, count = strip_text(text, enabled=enabled)
        out.append(cleaned)
        total += count
    return out, total


def sanitize_env(
    base_env: Mapping[str, str] | None = None,
    *,
    extra_strip: Iterable[str] = (),
    overrides: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return a clean worker environment dictionary with parent-agent/AB_* vars stripped and overrides applied."""
    src = os.environ if base_env is None else base_env
    blocked = set(STRIP_WORKER_ENV) | set(extra_strip)
    env = {k: str(v) for k, v in src.items() if k not in blocked}
    if overrides:
        for k, v in overrides.items():
            env[str(k)] = str(v)
    return env


def shell_quote(arg: str) -> str:
    """Safely quote a single shell argument."""
    return shlex.quote(str(arg))


def shell_join(args: Iterable[str]) -> str:
    """Safely join argv tokens into a POSIX shell command string."""
    return shlex.join(str(a) for a in args)


def env_export_line(env: Mapping[str, str]) -> str:
    """Format a POSIX `export K=V ...` snippet with safe shell quoting."""
    if not env:
        return ""
    pairs = [f"{k}={shlex.quote(str(v))}" for k, v in sorted(env.items())]
    return "export " + " ".join(pairs)
