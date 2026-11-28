"""Antigravity CLI (agy) adapter."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from .base import Adapter, Result, _finish, _int, _json_objects, _tail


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
        cmd = ["agy", "-p", brief, "--output-format", "json", "--dangerously-skip-permissions"]
        if model:
            cmd += ["--model", model]
        return cmd + list(extra)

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
        if "argon" in m:
            return "agy-argon"
        return "agy-gemini"

    def configured_model(self) -> str | None:
        try:
            return json.loads((Path.home() / ".gemini/antigravity-cli/settings.json").read_text()).get("model")
        except (OSError, ValueError):
            return None

    def list_models(self) -> list[tuple[str, str]]:
        p = subprocess.run(["agy", "models"], capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        out: list[tuple[str, str]] = []
        for line in p.stdout.splitlines():
            if "\t" in line:
                mid, label = line.split("\t", 1)
                out.append((label.strip(), mid.strip()))
        return out
