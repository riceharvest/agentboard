"""Claude Code CLI adapter, transcript probe, allowlist labels, and --settings deep merge helpers."""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .base import Adapter, RL_RE, Result, _finish, _int, _json_objects, _read_tail, _streak, _tail


def _claude_projects_dir(workdir: str) -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    return Path(base) / "projects" / re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(workdir))


def probe_claude_transcript(run: Any) -> dict[str, Any] | None:
    """Probe Claude Code's session transcript JSONL for 429 retry streaks and recent progress."""
    wd = getattr(run, "workdir", None)
    if not wd:
        return None
    cache = getattr(run, "cache", None)
    if cache is None:
        cache = {}
    path = cache.get("claude_path")
    started = getattr(run, "started", None) or getattr(run, "started_at", 0.0) or 0.0
    if path is None or not os.path.exists(path) or time.time() - cache.get("claude_at", 0) > 60:
        try:
            files = [f for f in _claude_projects_dir(wd).glob("*.jsonl") if f.stat().st_mtime >= started - 2]
        except OSError:
            return None
        if not files:
            return None
        path = str(max(files, key=lambda f: f.stat().st_mtime))
        cache["claude_path"], cache["claude_at"] = path, time.time()
    txt = _read_tail(path, 262144)
    if txt is None:
        return None
    events: list[tuple[str, float, str]] = []
    tail_err = False
    for line in txt.splitlines():
        if not line.startswith("{"):
            continue
        try:
            o = json.loads(line)
            ts = datetime.fromisoformat(str(o.get("timestamp", "")).replace("Z", "+00:00")).timestamp()
        except (ValueError, TypeError):
            continue
        if o.get("type") == "system" and o.get("subtype") == "api_error":
            tail_err = True
            e = o.get("error") or {}
            blob = f"{e.get('status', '')} {e.get('message', '')} {e.get('formatted', '')}"
            if e.get("status") == 429 or RL_RE.search(blob):
                events.append(("rl", ts, blob))
        elif o.get("type") in ("assistant", "user"):
            tail_err = False
            events.append(("ok", ts, ""))
    out = _streak(events)
    alive = out["last_progress_at"] or 0.0
    try:
        if not tail_err:
            alive = max(alive, os.stat(path).st_mtime)
        sdir = Path(path[: -len(".jsonl")])
        if sdir.is_dir():
            for f in sdir.rglob("*"):
                if f.is_file():
                    alive = max(alive, f.stat().st_mtime)
    except OSError:
        pass
    out["last_progress_at"] = alive or None
    return out


def allowlist_args(labels: dict[str, Any] | None, harness: str = "claude") -> list[str]:
    """Per-task opt-in trimming of built-in tools/skills/MCP from labels (`tools`, `skills=none`, `mcp=none`)."""
    if harness != "claude" or not labels:
        return []
    out: list[str] = []
    tools = [t for t in re.split(r"[,+\s]+", str(labels.get("tools") or "")) if t]
    if tools:
        out += ["--tools", ",".join(tools)]
    if str(labels.get("skills") or "").lower() == "none":
        out.append("--disable-slash-commands")
    if str(labels.get("mcp") or "").lower() == "none":
        out.append("--strict-mcp-config")
    return out


def _settings_obj(val: Any) -> dict[str, Any] | None:
    """Parse a `--settings` value (inline JSON or path to a JSON file) as a dict, or None."""
    try:
        o = json.loads(val)
    except (TypeError, ValueError):
        try:
            o = json.loads(Path(val).expanduser().read_text())
        except (OSError, ValueError, TypeError):
            return None
    return o if isinstance(o, dict) else None


def _merge_settings(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge settings dicts: dicts merge recursively, lists concatenate without duplicates, else b wins."""
    out = dict(a)
    for k, v in b.items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _merge_settings(out[k], v)
        elif k in out and isinstance(out[k], list) and isinstance(v, list):
            out[k] = out[k] + [x for x in v if x not in out[k]]
        else:
            out[k] = v
    return out


def merge_settings_args(args: list[str] | tuple[str, ...]) -> list[str]:
    """Merge repeated `--settings X` / `--settings=X` arguments into one `--settings JSON` at the first position."""
    rest: list[str] = []
    objs: list[dict[str, Any]] = []
    first: int | None = None
    i = 0
    while i < len(args):
        a = args[i]
        val: str | None = None
        if a == "--settings" and i + 1 < len(args):
            val, step = args[i + 1], 2
        elif isinstance(a, str) and a.startswith("--settings="):
            val, step = a[len("--settings=") :], 1
        else:
            rest.append(a)
            i += 1
            continue
        o = _settings_obj(val)
        if o is None:
            rest += list(args[i : i + step])
        else:
            if first is None:
                first = len(rest)
            objs.append(o)
        i += step
    if len(objs) < 2:
        return list(args)
    merged = objs[0]
    for o in objs[1:]:
        merged = _merge_settings(merged, o)
    assert first is not None
    return rest[:first] + ["--settings", json.dumps(merged, separators=(",", ":"))] + rest[first:]


def _flag_groups(args: list[str]) -> list[tuple[str | None, list[str], str | None]]:
    """Split argv fragment into `(flag, tokens, value)` groups."""
    groups: list[tuple[str | None, list[str], str | None]] = []
    i = 0
    while i < len(args):
        a = args[i]
        if isinstance(a, str) and a.startswith("--") and len(a) > 2:
            if "=" in a:
                f, v = a.split("=", 1)
                groups.append((f, [a], v))
                i += 1
            elif i + 1 < len(args) and not (isinstance(args[i + 1], str) and args[i + 1].startswith("-")):
                groups.append((a, [a, args[i + 1]], args[i + 1]))
                i += 2
            else:
                groups.append((a, [a], None))
                i += 1
        else:
            groups.append((None, [a], None))
            i += 1
    return groups


def resolve_args(
    harness: str,
    tier: str | None,
    base: list[str] | tuple[str, ...] | None,
    tier_args: list[str] | tuple[str, ...] | None,
) -> tuple[list[str], list[str]]:
    """Resolve base + tier args; `--settings` deep-merges, other colliding flags keep base and warn."""
    base_list, tier_list = list(base or []), list(tier_args or [])
    bg, tg = _flag_groups(base_list), _flag_groups(tier_list)
    bflags = {f: v for f, _, v in bg if f}
    warnings: list[str] = []
    keep: list[str] = []
    merged: dict[str, dict[str, Any]] = {}
    for f, toks, v in tg:
        if f and f in bflags:
            if f == "--settings":
                bo, to = _settings_obj(bflags[f]), _settings_obj(v)
                if bo is not None and to is not None:
                    merged[f] = _merge_settings(bo, to)
                    continue
            warnings.append(
                f"{harness} tier {tier}: flag {f} is set in both extra_args ({bflags[f]!r}) and "
                f"extra_args_tier ({v!r}); keeping the extra_args value, dropping the tier one"
            )
            continue
        keep += toks
    out: list[str] = []
    for f, toks, _ in bg:
        if f in merged:
            out += ["--settings", json.dumps(merged.pop(f), separators=(",", ":"))]
        else:
            out += toks
    return out + keep, warnings


def config_arg_warnings(
    extra_args: dict[str, Any] | None,
    extra_args_tier: dict[str, Any] | None,
) -> list[str]:
    """Return collision warning strings between `extra_args` and `extra_args_tier`."""
    out: list[str] = []
    for tier, per in sorted((extra_args_tier or {}).items()):
        for harness, targs in sorted((per or {}).items()):
            out += resolve_args(harness, tier, (extra_args or {}).get(harness), targs)[1]
    return out


class Claude(Adapter):
    """Claude Code CLI adapter."""

    name = "claude"
    bin = "claude"
    harvested = True
    idle_signal = "probe"

    def probe(self, run: Any) -> dict[str, Any] | None:
        return probe_claude_transcript(run)

    def command(
        self,
        brief: str,
        model: str | None = None,
        effort: str | None = None,
        extra: tuple[str, ...] | list[str] = (),
    ) -> list[str]:
        cmd = ["claude", "-p", brief, "--output-format", "json", "--dangerously-skip-permissions"]
        if model:
            cmd += ["--model", model]
        if effort:
            cmd += ["--effort", effort]
        return cmd + list(extra)

    def endpoint_command(
        self,
        brief: str,
        model: str,
        effort: str | None,
        ep: Any,
        extra: tuple[str, ...] | list[str],
    ) -> tuple[list[str], dict[str, str]]:
        env = {
            "ANTHROPIC_BASE_URL": ep.root,
            "ANTHROPIC_AUTH_TOKEN": ep.key,
            "ANTHROPIC_MODEL": model,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
            "ANTHROPIC_SMALL_FAST_MODEL": model,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
        return self.command(brief, model, None, extra), env

    def parse(self, rc: int, out: str, err: str) -> Result:
        r = Result()
        doc = None
        for o in _json_objects(out):
            if o.get("type") == "result" or "total_cost_usd" in o or "session_id" in o:
                doc = o
        if doc is None:
            r.error = _tail(out) or _tail(err)
            return _finish(r, rc, out, err)
        u = doc.get("usage") or {}
        r.input, r.output = _int(u.get("input_tokens")), _int(u.get("output_tokens"))
        r.cache_read = _int(u.get("cache_read_input_tokens"))
        r.cache_write = _int(u.get("cache_creation_input_tokens"))
        r.reasoning = _int((u.get("output_tokens_details") or {}).get("thinking_tokens"))
        r.cost_usd = doc.get("total_cost_usd")
        r.session_id = doc.get("session_id")
        mu = doc.get("modelUsage") or {}
        if mu:
            r.model = max(mu, key=lambda k: (mu[k] or {}).get("outputTokens") or 0)
        r.text = doc.get("result") or ""
        r.ok = rc == 0 and not doc.get("is_error") and doc.get("subtype", "success") == "success"
        if not r.ok:
            r.error = r.text or doc.get("subtype") or ""
        return _finish(r, rc, out, err)

    def bucket(self, model: str | None = None, **kwargs: Any) -> str:
        return "claude-sub"

    def list_models(self) -> list[tuple[str, str]]:
        return [
            ("opus", "newest Opus"),
            ("sonnet", "newest Sonnet"),
            ("haiku", "newest Haiku"),
            ("opusplan", "Opus plans, Sonnet executes"),
        ]
