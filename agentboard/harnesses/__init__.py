"""Harness adapters, endpoint overlays, managed local servers, and route discovery."""
from __future__ import annotations

from .agy import DEFAULT_AGENT_GUARD, Agy, strip_custom_agent_args
from .base import (
    AUTH_RE,
    GATEWAY_UP_RE,
    LIMIT_RE,
    STOP_BANNER_RE,
    UNAVAIL_RE,
    Adapter,
    Candidate,
    Endpoint,
    EndpointUnsupported,
    Result,
    classify,
    parse_reset,
    stop_banner,
)
from .claude import Claude, allowlist_args, config_arg_warnings, merge_settings_args, probe_claude_transcript, resolve_args
from .cline import Cline
from .codex import Codex
from .cursor import Cursor
from .deepseek import DeepSeek
from .gemini import Gemini
from .hermes import (
    HERMES_HOME,
    Hermes,
    export_hermes_session,
    hermes_bucket,
    hermes_dbs,
    hermes_default_provider,
    hermes_run_home,
    hermes_run_session_id,
    hermes_session,
    hermes_session_id_from_log,
    interrupt_hermes_session,
    keep_hermes_agent_log,
    prepare_hermes_home,
    probe_hermes_log,
    read_hermes_gateway_pid,
    stop_hermes_gateway,
)
from .kimi import Kimi
from .managed import Lifecycle, is_managed, probe, yield_active
from .opencode import OpenCode
from .openhands import OpenHands
from .pi import Pi
from .registry import (
    ADAPTERS,
    bucket_for,
    check_harnesses,
    discover_routes,
    extra_args_for,
    extra_args_resolved,
    get_adapter,
    get_endpoint,
    parse_spec,
)

__all__ = [
    "ADAPTERS",
    "AUTH_RE",
    "Adapter",
    "Agy",
    "Candidate",
    "Claude",
    "Cline",
    "Codex",
    "Cursor",
    "DEFAULT_AGENT_GUARD",
    "DeepSeek",
    "Endpoint",
    "EndpointUnsupported",
    "GATEWAY_UP_RE",
    "Gemini",
    "HERMES_HOME",
    "Hermes",
    "Kimi",
    "LIMIT_RE",
    "Lifecycle",
    "OpenCode",
    "OpenHands",
    "Pi",
    "Result",
    "STOP_BANNER_RE",
    "UNAVAIL_RE",
    "allowlist_args",
    "bucket_for",
    "check_harnesses",
    "classify",
    "config_arg_warnings",
    "discover_routes",
    "export_hermes_session",
    "extra_args_for",
    "extra_args_resolved",
    "get_adapter",
    "get_endpoint",
    "hermes_bucket",
    "hermes_dbs",
    "hermes_default_provider",
    "hermes_run_home",
    "hermes_run_session_id",
    "hermes_session",
    "hermes_session_id_from_log",
    "interrupt_hermes_session",
    "is_managed",
    "keep_hermes_agent_log",
    "merge_settings_args",
    "parse_reset",
    "parse_spec",
    "prepare_hermes_home",
    "probe",
    "probe_claude_transcript",
    "probe_hermes_log",
    "read_hermes_gateway_pid",
    "resolve_args",
    "stop_banner",
    "stop_hermes_gateway",
    "strip_custom_agent_args",
    "yield_active",
]
