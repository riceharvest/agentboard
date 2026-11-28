"""Pi coding agent CLI adapter."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from .base import Adapter, Result, _cache_dir, _finish, _int, _json_objects, _tail


class Pi(Adapter):
    """Pi CLI (`pi -p --mode json --no-session`)."""

    name = "pi"
    bin = "pi"

    def command(
        self,
        brief: str,
        model: str | None = None,
        effort: str | None = None,
        extra: tuple[str, ...] | list[str] = (),
    ) -> list[str]:
        cmd = ["pi", "-p", "--mode", "json", "--no-session"]
        if model:
            cmd += ["--model", model + (f":{effort}" if effort else "")]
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
        (d / "models.json").write_text(
            json.dumps(
                {
                    "providers": {
                        pid: {
                            "name": f"agentboard {ep.name}",
                            "baseUrl": ep.base_url,
                            "api": "openai-completions",
                            "apiKey": ep.key,
                            "models": [{"id": model, "name": model, "contextWindow": ep.context}],
                        }
                    }
                },
                indent=1,
            )
        )
        (d / "settings.json").write_text(
            json.dumps({"defaultProvider": pid, "defaultModel": model, "defaultThinkingLevel": effort or "off"})
        )
        return self.command(brief, f"{pid}/{model}", effort, extra), {"PI_CODING_AGENT_DIR": str(d)}

    def parse(self, rc: int, out: str, err: str) -> Result:
        r = Result()
        last_err: str | None = None
        final_text = ""
        saw = False
        for o in _json_objects(out):
            saw = True
            if o.get("type") == "message_end":
                m = o.get("message") or {}
                if m.get("role") != "assistant":
                    continue
                u = m.get("usage") or {}
                r.input += _int(u.get("input"))
                r.output += _int(u.get("output"))
                r.cache_read += _int(u.get("cacheRead"))
                r.cache_write += _int(u.get("cacheWrite"))
                cost = (u.get("cost") or {}).get("total")
                if cost:
                    r.cost_usd = (r.cost_usd or 0.0) + float(cost)
                r.model = f"{m.get('provider')}/{m.get('model')}" if m.get("provider") else m.get("model")
                if m.get("stopReason") == "error":
                    last_err = m.get("errorMessage") or "error"
                else:
                    last_err = None
                    txt = "".join(
                        c.get("text", "") for c in (m.get("content") or []) if isinstance(c, dict) and c.get("type") == "text"
                    )
                    if txt.strip():
                        final_text = txt
            if o.get("type") == "auto_retry_end" and not o.get("success"):
                last_err = o.get("finalError") or last_err
        r.text = final_text
        r.ok = rc == 0 and saw and not last_err
        if last_err:
            r.error = last_err
        elif not saw:
            r.error = _tail(out) or _tail(err)
        return _finish(r, rc, out, err)

    def bucket(self, model: str | None = None, **kwargs: Any) -> str:
        prov = (model or "").split("/")[0] if model and "/" in model else self.default_provider()
        return "local" if prov in ("vllm-local", "llama-local", "local", "ollama") else f"pi-{prov or 'default'}"

    def default_provider(self) -> str | None:
        try:
            return json.loads((Path.home() / ".pi/agent/settings.json").read_text()).get("defaultProvider")
        except (OSError, ValueError):
            return None

    def list_models(self) -> list[tuple[str, str]]:
        p = subprocess.run(["pi", "--list-models"], capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        out: list[tuple[str, str]] = []
        for line in p.stdout.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2:
                out.append((f"{parts[0]}/{parts[1]}", ""))
        return out
