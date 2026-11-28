"""Harness registry, spec parser, endpoint resolution, extra-args merging, and route auto-discovery."""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import sqlite3
import subprocess
import urllib.request
from typing import Any

from agentboard.core.config import get_cfg
from agentboard.core.db import get_route, kv_get, upsert_route
from agentboard.core.models import Route

from .agy import Agy
from .base import Adapter, Candidate, Endpoint
from .claude import Claude, allowlist_args, config_arg_warnings, merge_settings_args, resolve_args
from .cline import Cline
from .codex import Codex
from .cursor import Cursor
from .deepseek import DeepSeek
from .gemini import Gemini
from .hermes import Hermes
from .kimi import Kimi
from .opencode import OpenCode
from .openhands import OpenHands
from .pi import Pi

ADAPTERS: dict[str, Adapter] = {
    a.name: a
    for a in (
        Claude(),
        Agy(),
        OpenCode(),
        Gemini(),
        Pi(),
        Hermes(),
        Codex(),
        Kimi(),
        Cursor(),
        Cline(),
        OpenHands(),
        DeepSeek(),
    )
}


def get_adapter(harness: str) -> Adapter | None:
    """Return the adapter instance for `harness`, or None if unknown."""
    return ADAPTERS.get(harness)


def parse_spec(spec: str) -> Candidate:
    """Parse a route/candidate spec:
    `harness`, `harness:model@effort`, `harness/provider:model@effort`, or `harness@endpoint:model`."""
    spec = spec.strip()
    head, _, rest = spec.partition(":")
    harness, _, endpoint = head.strip().partition("@")
    harness, _, provider = harness.partition("/")
    harness, endpoint, provider = harness.strip(), endpoint.strip() or None, provider.strip() or None
    model, effort = rest.strip() or None, None
    if model and "@" in model:
        model, effort = model.rsplit("@", 1)
        model, effort = model.strip() or None, effort.strip() or None
    if harness not in ADAPTERS:
        raise ValueError(f"unknown harness {harness!r} in {spec!r}; known: {', '.join(ADAPTERS)}")
    if endpoint and not model:
        raise ValueError(f"{spec!r}: a harness on an endpoint needs a model, e.g. {harness}@{endpoint}:MODEL")
    if provider:
        if not ADAPTERS[harness].provider_pin:
            pinned = [n for n, a in ADAPTERS.items() if a.provider_pin]
            raise ValueError(
                f"{spec!r}: {harness} has no provider pin (only {', '.join(pinned)}); "
                f"opencode and pi take the provider inside the model id: {harness}:PROVIDER/MODEL"
            )
        if not re.fullmatch(r"[A-Za-z0-9][\w.-]*", provider):
            raise ValueError(f"{spec!r}: bad provider name {provider!r}")
        if endpoint:
            raise ValueError(f"{spec!r}: a provider pin and an endpoint can't be combined (an endpoint is its own provider)")
    return Candidate(harness, model, effort, spec, endpoint, provider)


def get_endpoint(conn: sqlite3.Connection, name: str) -> Endpoint:
    """Resolve a configured endpoint by name from `cfg:endpoints`."""
    eps = get_cfg(conn, "endpoints") or {}
    if name not in eps:
        raise LookupError(f"no endpoint {name!r}; configure it under `endpoints`")
    e = eps[name]
    return Endpoint(
        name=name,
        base_url=e["base_url"],
        api_key_env=e.get("api_key_env"),
        context=int(e.get("context") or 65536),
        bucket=e.get("bucket"),
    )


def bucket_for(
    conn: sqlite3.Connection,
    harness: str,
    model: str = "",
    endpoint: str | None = None,
    provider: str | None = None,
) -> str:
    """Determine the quota/cost bucket for `(harness, model, endpoint, provider)`."""
    if endpoint:
        ep = (get_cfg(conn, "endpoints") or {}).get(endpoint) or {}
        return ep.get("bucket") or f"ep:{endpoint}"
    bmap = kv_get(conn, "cfg:bucket_map") or {}
    key = f"{harness}/{model or ''}"
    for pat, b in bmap.items():
        if fnmatch.fnmatch(key, pat) or fnmatch.fnmatch(harness, pat):
            return str(b)
    adapter = ADAPTERS.get(harness)
    if adapter is None:
        return harness
    if provider:
        return adapter.bucket(model, provider=provider)
    return adapter.bucket(model)


def extra_args_resolved(conn: sqlite3.Connection, cand_or_harness: str | Candidate) -> tuple[list[str], list[str]]:
    """Return `(argv, warnings)` for a harness name or `Candidate`."""
    if isinstance(cand_or_harness, Candidate):
        harness = cand_or_harness.harness
        tier = cand_or_harness.tier
    else:
        harness = str(cand_or_harness)
        tier = None
    base = list((get_cfg(conn, "extra_args") or {}).get(harness) or [])
    tier_args: list[str] = []
    if tier:
        tier_cfg = kv_get(conn, "cfg:extra_args_tier") or {}
        tier_args = list((tier_cfg.get(tier) or {}).get(harness) or [])
    out, warns = resolve_args(harness, tier, base, tier_args)
    if harness == "claude":
        out = merge_settings_args(out)
    return out, warns


def extra_args_for(conn: sqlite3.Connection, harness: str | Candidate) -> list[str]:
    """Return resolved extra CLI arguments for `harness` (or `Candidate`)."""
    return extra_args_resolved(conn, harness)[0]


def _supports_endpoints(adapter: Adapter) -> bool:
    return type(adapter).endpoint_command is not Adapter.endpoint_command


def check_harnesses(conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    """Return availability, binary path, and capability summary for all 12 adapters."""
    rows: list[dict[str, Any]] = []
    for name, adapter in ADAPTERS.items():
        bin_path = shutil.which(adapter.bin) if adapter.bin else None
        rows.append(
            {
                "harness": name,
                "bin": adapter.bin,
                "installed": bool(bin_path),
                "bin_path": bin_path,
                "endpoint_support": _supports_endpoints(adapter),
                "provider_pin": adapter.provider_pin,
                "harvested": adapter.harvested,
                "idle_signal": adapter.idle_signal,
                "default_bucket": bucket_for(conn, name) if conn is not None else adapter.bucket(""),
            }
        )
    return rows


def _classify_model(harness: str, model: str = "", *, is_local: bool = False) -> tuple[str, int]:
    """Infer `(tier_hint, cost_rank)` from harness/model using the v2 rank scale (10/30/50/80/95)."""
    m = f"{harness} {model}".lower()
    if is_local or ":free" in m or "-free" in m or "local" in m or "ollama" in m:
        if any(k in m for k in ("70b", "72b", "120b", "235b", "405b", "coder-next", "qwen3-coder")):
            return "standard", 10
        return "eco", 10
    if any(k in m for k in ("opus", "ultra", "frontier", "o3-pro", "gpt-5-pro")):
        return "frontier", 95
    if any(k in m for k in ("codex", "o1", "o3", "o4", "thinking", "heavy", "max", "gpt-5")):
        return "strong", 80
    if any(k in m for k in ("haiku", "flash", "mini", "nano", "lite", "micro", "spark", "deepseek", "small", "fast")):
        return "eco", 30
    if harness == "deepseek":
        return "eco", 30
    if harness == "codex":
        return "strong", 80
    return "standard", 50


def _probe_endpoint_models(ep_cfg: dict[str, Any], timeout: float = 2.0) -> list[str]:
    base_url = str(ep_cfg.get("base_url") or "").rstrip("/")
    if not base_url:
        return []
    url = f"{base_url}/models"
    key_env = ep_cfg.get("api_key_env")
    key = (os.environ.get(key_env) if key_env else None) or "local"
    try:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            doc = json.loads(resp.read(1 << 20).decode("utf-8", "replace"))
        if isinstance(doc, dict) and isinstance(doc.get("data"), list):
            return [str(item["id"]) for item in doc["data"] if isinstance(item, dict) and item.get("id")]
    except Exception:
        return []
    return []


def _upsert_discovered(
    conn: sqlite3.Connection,
    route_key: str,
    harness: str,
    *,
    model: str,
    bucket: str,
    tier_hint: str,
    cost_rank: int,
) -> Route:
    existing = get_route(conn, route_key)
    if existing is not None and not existing.auto_discovered:
        return existing
    if existing is not None:
        return upsert_route(
            conn,
            route_key,
            harness,
            model=model,
            bucket=bucket,
            tier_hint=tier_hint,
            cost_rank=cost_rank,
            enabled=existing.enabled,
            auto_discovered=True,
            health_state=existing.health_state,
            cooldown_until=existing.cooldown_until,
            cooldown_reason=existing.cooldown_reason,
            stats_json=existing.stats_json,
        )
    return upsert_route(
        conn,
        route_key,
        harness,
        model=model,
        bucket=bucket,
        tier_hint=tier_hint,
        cost_rank=cost_rank,
        enabled=True,
        auto_discovered=True,
        health_state="healthy",
    )


def discover_routes(conn: sqlite3.Connection, *, probe_models: bool = False) -> list[Route]:
    """Auto-discover installed CLIs and configured endpoints, upserting sensible routes into SQLite."""
    discovered: list[Route] = []
    installed_adapters: dict[str, Adapter] = {}

    for name, adapter in ADAPTERS.items():
        if not adapter.available():
            continue
        installed_adapters[name] = adapter

        probed: list[tuple[str, str]] = []
        if probe_models:
            try:
                probed = adapter.list_models()
            except (OSError, subprocess.SubprocessError, TimeoutError):
                probed = []

        if probed:
            for model_id, _desc in probed:
                m = str(model_id).strip()
                if not m:
                    continue
                bucket = bucket_for(conn, name, m)
                tier_hint, cost_rank = _classify_model(name, m, is_local=(bucket == "local"))
                discovered.append(
                    _upsert_discovered(
                        conn,
                        f"{name}:{m}",
                        name,
                        model=m,
                        bucket=bucket,
                        tier_hint=tier_hint,
                        cost_rank=cost_rank,
                    )
                )
            continue

        if name == "claude":
            for alias, tier_hint, cost_rank in (
                ("haiku", "eco", 30),
                ("sonnet", "standard", 50),
                ("opus", "frontier", 95),
            ):
                discovered.append(
                    _upsert_discovered(
                        conn,
                        f"claude:{alias}",
                        "claude",
                        model=alias,
                        bucket=bucket_for(conn, "claude", alias),
                        tier_hint=tier_hint,
                        cost_rank=cost_rank,
                    )
                )
        elif name == "agy":
            configured = getattr(adapter, "configured_model", lambda: None)()
            model = str(configured).strip() if configured else ""
            route_key = f"agy:{model}" if model else "agy"
            tier_hint, cost_rank = _classify_model("agy", model)
            discovered.append(
                _upsert_discovered(
                    conn,
                    route_key,
                    "agy",
                    model=model,
                    bucket=bucket_for(conn, "agy", model),
                    tier_hint=tier_hint,
                    cost_rank=cost_rank,
                )
            )
        else:
            bucket = bucket_for(conn, name, "")
            tier_hint, cost_rank = _classify_model(name, "", is_local=(bucket == "local"))
            discovered.append(
                _upsert_discovered(
                    conn,
                    name,
                    name,
                    model="",
                    bucket=bucket,
                    tier_hint=tier_hint,
                    cost_rank=cost_rank,
                )
            )

    endpoints = get_cfg(conn, "endpoints") or {}
    for ep_name, ep_cfg in sorted(endpoints.items()):
        if not isinstance(ep_cfg, dict):
            continue
        models: list[str] = []
        raw_models = ep_cfg.get("models")
        if isinstance(raw_models, (list, tuple)):
            models.extend(str(m).strip() for m in raw_models if str(m).strip())
        if ep_cfg.get("model"):
            m = str(ep_cfg["model"]).strip()
            if m and m not in models:
                models.append(m)
        if not models and probe_models:
            models = _probe_endpoint_models(ep_cfg)
        if not models:
            continue

        target_harnesses = ep_cfg.get("harnesses") or (
            [ep_cfg["harness"]] if ep_cfg.get("harness") else list(installed_adapters)
        )
        ep_bucket = ep_cfg.get("bucket") or f"ep:{ep_name}"
        for hname in target_harnesses:
            adapter = installed_adapters.get(str(hname))
            if adapter is None or not _supports_endpoints(adapter):
                continue
            for model in models:
                tier_hint, default_rank = _classify_model(adapter.name, model, is_local=True)
                cost_rank = int(ep_cfg.get("cost_rank")) if ep_cfg.get("cost_rank") is not None else default_rank
                discovered.append(
                    _upsert_discovered(
                        conn,
                        f"{adapter.name}@{ep_name}:{model}",
                        adapter.name,
                        model=model,
                        bucket=ep_bucket,
                        tier_hint=tier_hint,
                        cost_rank=cost_rank,
                    )
                )

    return discovered


__all__ = [
    "ADAPTERS",
    "allowlist_args",
    "bucket_for",
    "check_harnesses",
    "config_arg_warnings",
    "discover_routes",
    "extra_args_for",
    "extra_args_resolved",
    "get_adapter",
    "get_endpoint",
    "merge_settings_args",
    "parse_spec",
    "resolve_args",
]
