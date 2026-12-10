"""Typed v2 configuration over `kv`, cleanly split into essential and advanced keys."""
from __future__ import annotations

import copy
import json
import sqlite3
from dataclasses import dataclass
from typing import Any

from .db import kv_delete, kv_get, kv_set, parse_dur
from .models import AUTONOMY_MODES, COST_MODES, PROACTIVE_MODES

CFG_PREFIX = "cfg:"


@dataclass(frozen=True)
class ConfigSpec:
    type_name: str  # "int" | "float" | "bool" | "str" | "dur" | "dict"
    tier: str       # "essential" | "advanced"
    default: Any
    description: str
    choices: tuple[str, ...] = ()


KEY_SPECS: dict[str, ConfigSpec] = {
    # Essential user-facing settings (~13 keys)
    "slots": ConfigSpec("int", "essential", 2, "Maximum concurrent worker runs across projects."),
    "autonomy": ConfigSpec(
        "str", "essential", "autonomous",
        "Default Overseer autonomy level.",
        choices=AUTONOMY_MODES,
    ),
    "proactive": ConfigSpec(
        "str", "essential", "propose",
        "Overseer proactivity mode (off | propose | auto).",
        choices=PROACTIVE_MODES,
    ),
    "cost_mode": ConfigSpec(
        "str", "essential", "balanced",
        "Default adaptive routing cost/quality tradeoff.",
        choices=COST_MODES,
    ),
    "overseer_model": ConfigSpec("str", "essential", "", "Preferred route key for strong Overseer turns (empty = auto)."),
    "overseer_routine_model": ConfigSpec("str", "essential", "", "Preferred route key for routine Overseer wakes (empty = auto)."),
    "poll_s": ConfigSpec("float", "essential", 5.0, "Runner poll interval in seconds."),
    "min_free_gib": ConfigSpec("float", "essential", 6.0, "Minimum free system RAM (GiB) required before starting a worker."),
    "timeout": ConfigSpec("dur", "essential", "2h", "Default per-run wall-clock timeout."),
    "auto_worktree": ConfigSpec("bool", "essential", True, "Run tasks in isolated git worktrees when a project checkout is busy or configured."),
    "merge_push": ConfigSpec("bool", "essential", False, "Automatically push merged task branches to origin when autonomous."),
    "stall_retry_after": ConfigSpec("dur", "essential", "10m", "Cancel and cool down a run stuck retrying provider 429s this long."),
    "stall_idle_after": ConfigSpec("dur", "essential", "45m", "Kill and retry a run with no activity for this long."),
    "budget_daily_usd": ConfigSpec("float", "essential", 0.0, "Global daily spend limit in USD (0 = unlimited)."),
    # Advanced / operational overrides
    "home_cleanup_delay": ConfigSpec("dur", "advanced", "0s", "Delay before cleaning ephemeral isolated harness homes after exit."),
    "resources": ConfigSpec("dict", "advanced", {}, "Named resource pool capacities: {resource_name: capacity}."),
    "resource_locks": ConfigSpec("dict", "advanced", {}, "External flock file paths per resource: {resource_name: path}."),
    "endpoints": ConfigSpec("dict", "advanced", {}, "OpenAI-compatible endpoints: {name: {base_url, api_key_env, context, bucket}}."),
    "caps": ConfigSpec("dict", "advanced", {}, "Rolling quota/cost/run caps per bucket."),
    "usage_rates": ConfigSpec("dict", "advanced", {}, "Fallback token pricing ($ per million tokens) per bucket."),
    "extra_args": ConfigSpec("dict", "advanced", {}, "Extra CLI flags per harness: {harness: [args]}."),
    "strip_invisible": ConfigSpec("bool", "advanced", True, "Strip invisible/bidi/tag Unicode from ingested tasks and messages."),
    "lease": ConfigSpec("dur", "advanced", "30m", "Worker claim lease duration."),
    "backoff": ConfigSpec("dur", "advanced", "2m", "Base retry backoff multiplied by attempt number."),
    "verify_timeout": ConfigSpec("dur", "advanced", "10m", "Timeout for deterministic --verify commands."),
    "verify_rounds": ConfigSpec("int", "advanced", 2, "Maximum verification failure rounds before marking a task dead."),
    "repeat_pause_runs": ConfigSpec("int", "advanced", 3, "Auto-pause recurring tasks producing identical output this many consecutive runs (0 = off)."),
    "notify_cmd": ConfigSpec("str", "advanced", "", "Optional alert delivery: '' (off), 'desktop' (notify-send), http(s):// webhook URL, or shell command using {title}/{body}/{level}/{kind}/{project}/{task_id}/{goal_id}."),
    "notify_daily_cap": ConfigSpec("int", "advanced", 0, "Max non-critical notifications per day (0 = unlimited)."),
    "quiet_hours": ConfigSpec("str", "advanced", "", "Quiet hours window for notifications, e.g. '23:00-08:00'."),
    "wake_triage_url": ConfigSpec("str", "advanced", "", "Optional local OpenAI-compatible /v1/chat/completions URL to binary-filter routine Overseer wakes before invoking the main model (fails open)."),
    "wake_triage_model": ConfigSpec("str", "advanced", "", "Model name for `wake_triage_url` (e.g. 'lfm3-1.7b')."),
    "cooldown_limit": ConfigSpec("dur", "advanced", "30m", "Default route cooldown after rate-limit errors without a reset hint."),
    "cooldown_unavailable": ConfigSpec("dur", "advanced", "5m", "Default route cooldown when a harness/endpoint is unavailable."),
    "cooldown_auth": ConfigSpec("dur", "advanced", "6h", "Default route cooldown after authentication errors."),
    "cooldown_gateway": ConfigSpec("dur", "advanced", "2m", "Default cooldown after transient gateway startup failures."),
    "paused": ConfigSpec("bool", "advanced", False, "Pause launching new worker runs while keeping running tasks alive."),
    "draining": ConfigSpec("bool", "advanced", False, "Stop claiming new tasks and exit runner once active runs finish."),
    "stop": ConfigSpec("str", "advanced", "", "Runner stop signal: '', 'graceful', or 'now'.", choices=("", "graceful", "now")),
}

ESSENTIAL_KEYS: tuple[str, ...] = tuple(k for k, s in KEY_SPECS.items() if s.tier == "essential")
ADVANCED_KEYS: tuple[str, ...] = tuple(k for k, s in KEY_SPECS.items() if s.tier == "advanced")
ALL_KEYS: tuple[str, ...] = ESSENTIAL_KEYS + ADVANCED_KEYS
DEFAULTS: dict[str, Any] = {k: copy.deepcopy(s.default) for k, s in KEY_SPECS.items()}


def is_essential(key: str) -> bool:
    return key in KEY_SPECS and KEY_SPECS[key].tier == "essential"


def is_advanced(key: str) -> bool:
    return key in KEY_SPECS and KEY_SPECS[key].tier == "advanced"


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"bad boolean value: {value!r}")


def _coerce_value(spec: ConfigSpec, value: Any) -> Any:
    t = spec.type_name
    if t == "bool":
        coerced: Any = _coerce_bool(value)
    elif t == "int":
        coerced = int(value)
    elif t == "float":
        coerced = float(value)
    elif t == "dur":
        if isinstance(value, (int, float)):
            coerced = f"{int(value)}s" if float(value).is_integer() else f"{float(value)}s"
        else:
            s = str(value).strip()
            parse_dur(s)  # validate syntax
            coerced = s
    elif t == "dict":
        if isinstance(value, str):
            parsed = json.loads(value)
        else:
            parsed = value
        if not isinstance(parsed, dict):
            raise ValueError(f"expected JSON object/dict, got {type(parsed).__name__}")
        coerced = parsed
    else:
        coerced = "" if value is None else str(value)

    if spec.choices and coerced not in spec.choices:
        raise ValueError(f"invalid value {coerced!r}; expected one of {spec.choices}")
    return coerced


def get_cfg(conn: sqlite3.Connection, key: str) -> Any:
    """Return the configured value for `key`, falling back to its typed default."""
    if key not in KEY_SPECS:
        raise KeyError(f"unknown config key: {key!r}")
    stored = kv_get(conn, f"{CFG_PREFIX}{key}")
    if stored is None:
        return copy.deepcopy(KEY_SPECS[key].default)
    return stored


def set_cfg(conn: sqlite3.Connection, key: str, value: Any) -> Any:
    """Validate, coerce, and persist `key` in `kv`."""
    if key not in KEY_SPECS:
        raise KeyError(f"unknown config key: {key!r}")
    coerced = _coerce_value(KEY_SPECS[key], value)
    kv_set(conn, f"{CFG_PREFIX}{key}", coerced)
    return coerced


def unset_cfg(conn: sqlite3.Connection, key: str) -> bool:
    """Reset `key` back to its default by deleting its override from `kv`."""
    if key not in KEY_SPECS:
        raise KeyError(f"unknown config key: {key!r}")
    return kv_delete(conn, f"{CFG_PREFIX}{key}")


def all_cfg(conn: sqlite3.Connection, *, include_advanced: bool = True) -> dict[str, Any]:
    """Return all config keys (or only essential keys when `include_advanced=False`)."""
    keys = ALL_KEYS if include_advanced else ESSENTIAL_KEYS
    return {k: get_cfg(conn, k) for k in keys}


def essential_cfg(conn: sqlite3.Connection) -> dict[str, Any]:
    return all_cfg(conn, include_advanced=False)


def advanced_cfg(conn: sqlite3.Connection) -> dict[str, Any]:
    return {k: get_cfg(conn, k) for k in ADVANCED_KEYS}
