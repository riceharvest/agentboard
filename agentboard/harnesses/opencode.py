"""OpenCode CLI adapter."""
from __future__ import annotations

import json
import subprocess
from typing import Any

from .base import Adapter, Result, _cache_dir, _finish, _int, _json_objects, _tail


class OpenCode(Adapter):
    """OpenCode CLI (`opencode run --format json`)."""

    name = "opencode"
    bin = "opencode"
    harvested = True

    def command(
        self,
        brief: str,
        model: str | None = None,
        effort: str | None = None,
        extra: tuple[str, ...] | list[str] = (),
    ) -> list[str]:
        cmd = ["opencode", "run", "--format", "json"]
        if model:
            cmd += ["-m", model]
        if effort:
            cmd += ["--variant", effort]
        return cmd + list(extra) + [brief]

    def endpoint_command(
        self,
        brief: str,
        model: str,
        effort: str | None,
        ep: Any,
        extra: tuple[str, ...] | list[str],
    ) -> tuple[list[str], dict[str, str]]:
        d = _cache_dir(ep, self.name, model)
        pid = f"ab-{ep.name}"
        cfg = {
            "$schema": "https://opencode.ai/config.json",
            "model": f"{pid}/{model}",
            "small_model": f"{pid}/{model}",
            "provider": {
                pid: {
                    "npm": "@ai-sdk/openai-compatible",
                    "name": f"agentboard {ep.name}",
                    "options": {"baseURL": ep.base_url, "apiKey": "{env:AB_EP_KEY}"},
                    "models": {model: {"name": model, "limit": {"context": ep.context, "output": 8192}}},
                }
            },
        }
        (d / "opencode").mkdir(exist_ok=True)
        (d / "opencode" / "opencode.json").write_text(json.dumps(cfg, indent=1))
        return self.command(brief, f"{pid}/{model}", effort, extra), {"XDG_CONFIG_HOME": str(d), "AB_EP_KEY": ep.key}

    def parse(self, rc: int, out: str, err: str) -> Result:
        r = Result()
        texts: list[str] = []
        errors: list[str] = []
        saw = False
        for o in _json_objects(out):
            saw = True
            typ = o.get("type")
            part = o.get("part") or {}
            r.session_id = r.session_id or o.get("sessionID") or part.get("sessionID")
            if typ == "error" or o.get("error"):
                e = o.get("error") or {}
                errors.append(((e.get("data") or {}).get("message") or e.get("name") or json.dumps(e))[:800])
            if typ == "text" and part.get("text"):
                texts.append(part["text"])
            if typ in ("step_finish", "step-finish") or part.get("type") == "step-finish":
                tk = part.get("tokens") or {}
                r.input += _int(tk.get("input"))
                r.output += _int(tk.get("output"))
                r.reasoning += _int(tk.get("reasoning"))
                c = tk.get("cache") or {}
                r.cache_read += _int(c.get("read"))
                r.cache_write += _int(c.get("write"))
                if part.get("cost") is not None:
                    r.cost_usd = (r.cost_usd or 0.0) + float(part["cost"])
        r.text = "\n".join(texts).strip()
        r.ok = rc == 0 and saw and not errors
        if errors:
            r.error = " | ".join(errors)
        elif not saw:
            r.error = _tail(out) or _tail(err)
        return _finish(r, rc, out, err)

    def bucket(self, model: str | None = None, **kwargs: Any) -> str:
        m = model or ""
        if m.startswith("ab-"):
            return "local"
        if m.endswith("-free") or m.endswith(":free"):
            return "opencode-free"
        return "opencode-" + (m.split("/")[0] if "/" in m else "default")

    def list_models(self) -> list[tuple[str, str]]:
        p = subprocess.run(["opencode", "models"], capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        return [(l.strip(), "") for l in p.stdout.splitlines() if "/" in l]
