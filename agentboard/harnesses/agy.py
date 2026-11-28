"""Antigravity CLI (agy) adapter."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Iterable

from .base import Adapter, Candidate, Endpoint, Result, _finish, _int, _json_objects, _tail

ALLOW_CUSTOM_AGENT_ENV = "AB_AGY_ALLOW_CUSTOM_AGENT"
DEFAULT_AGENT_GUARD = (
    "Note: stay on the default built-in agent; never define or invoke custom agents "
    "(.agents/agents/* or define_subagent) as they incur 4x quota burn."
)


def strip_custom_agent_args(extra: Iterable[str]) -> list[str]:
    """Strip `--agent` flags (and `"agent"` inside inline `--settings` JSON) to avoid 4x custom-agent quota burn."""
    args = list(extra)
    out: list[str] = []
    i = 0
    while i < len(args):
        a = str(args[i])
        if a in ("--agent", "-agent"):
            i += 2
            continue
        if a.startswith(("--agent=", "-agent=")):
            i += 1
            continue
        if a in ("--settings", "-settings") and i + 1 < len(args):
            raw = str(args[i + 1])
            cleaned = _strip_settings_agent_key(raw)
            out.extend([a, cleaned])
            i += 2
            continue
        if a.startswith(("--settings=", "-settings=")):
            flag, _, raw = a.partition("=")
            out.append(f"{flag}={_strip_settings_agent_key(raw)}")
            i += 1
            continue
        out.append(a)
        i += 1
    return out


def _strip_settings_agent_key(raw: str) -> str:
    s = raw.strip()
    if not (s.startswith("{") and s.endswith("}")):
        return raw
    try:
        obj = json.loads(s)
    except ValueError:
        return raw
    if isinstance(obj, dict) and "agent" in obj:
        obj = {k: v for k, v in obj.items() if k != "agent"}
        return json.dumps(obj, separators=(",", ":"))
    return raw


class Agy(Adapter):
    """Antigravity CLI (`agy -p ... --output-format json`)."""

    name = "agy"
    bin = "agy"

    def command(
        self,
        brief: str,
        model: str | None = None,
        effort: str | None = None,
        extra: tuple[str, ...] | list[str] = (),
    ) -> list[str]:
        allow_custom = os.environ.get(ALLOW_CUSTOM_AGENT_ENV) == "1"
        extra_list = list(extra) if allow_custom else strip_custom_agent_args(extra)
        prompt = brief
        if not allow_custom and DEFAULT_AGENT_GUARD not in prompt:
            prompt = f"{DEFAULT_AGENT_GUARD}\n\n{prompt}"
        cmd = ["agy", "-p", prompt, "--output-format", "json", "--dangerously-skip-permissions"]
        if model:
            cmd += ["--model", model]
        if effort and not any(
            a in ("--effort", "-effort") or a.startswith(("--effort=", "-effort=")) for a in extra_list
        ):
            cmd += ["--effort", effort]
        return cmd + extra_list

    def build(
        self,
        brief: str,
        cand: Candidate,
        ep: Endpoint | None = None,
        extra: tuple[str, ...] | list[str] = (),
    ) -> tuple[list[str], dict[str, str]]:
        cmd, env = super().build(brief, cand, ep=ep, extra=extra)
        out_env = dict(env)
        out_env.setdefault("AGY_CLI_DISABLE_AUTO_UPDATE", "1")
        return cmd, out_env

    def parse(self, rc: int, out: str, err: str) -> Result:
        r = Result()
        doc = None
        for o in _json_objects(out):
            if "status" in o or "response" in o:
                doc = o
        if doc is None:
            r.error = _tail(out) or _tail(err)
            return _finish(r, rc, out, err)
        u = doc.get("usage") or {}
        r.input, r.output = _int(u.get("input_tokens")), _int(u.get("output_tokens"))
        r.reasoning, r.cache_read = _int(u.get("thinking_tokens")), _int(u.get("cache_read_tokens"))
        r.session_id = doc.get("conversation_id")
        r.text = doc.get("response") or ""
        r.ok = rc == 0 and str(doc.get("status", "")).upper() == "SUCCESS"
        if not r.ok:
            e = doc.get("error")
            r.error = (e if isinstance(e, str) else json.dumps(e)) if e else (r.text or str(doc.get("status")))
        return _finish(r, rc, out, err)

    def bucket(self, model: str | None = None, **kwargs: Any) -> str:
        m = (model or self.configured_model() or "").lower()
        if any(k in m for k in ("claude", "gpt", "opus", "sonnet")):
            return "agy-claude-gpt"
        return "agy-gemini"

    def configured_model(self) -> str | None:
        try:
            return json.loads((Path.home() / ".gemini/antigravity-cli/settings.json").read_text()).get("model")
        except (OSError, ValueError):
            return None

    def list_models(self) -> list[tuple[str, str]]:
        env = {**os.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "1"}
        p = subprocess.run(["agy", "models"], capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL, env=env)
        out: list[tuple[str, str]] = []
        for line in p.stdout.splitlines():
            if "\t" in line:
                mid, label = line.split("\t", 1)
                out.append((label.strip(), mid.strip()))
        return out
