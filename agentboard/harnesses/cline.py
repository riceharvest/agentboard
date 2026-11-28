"""Cline CLI adapter."""
from __future__ import annotations

import subprocess
from typing import Any

from .base import Adapter, Result, _cache_dir, _finish, _int, _json_objects, _tail


class Cline(Adapter):
    """Cline CLI (`cline --json`)."""

    name = "cline"
    bin = "cline"
    default_bucket = "cline"

    def command(
        self,
        brief: str,
        model: str | None = None,
        effort: str | None = None,
        extra: tuple[str, ...] | list[str] = (),
    ) -> list[str]:
        cmd = ["cline", "--json"]
        if model:
            cmd += ["-m", model]
        if effort:
            cmd += ["--thinking", effort]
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
        if not (d / ".ab-configured").exists():
            p = subprocess.run(
                ["cline", "auth", "--config", str(d), "-p", "openai", "-k", ep.key, "-m", model, "-b", ep.base_url],
                capture_output=True,
                text=True,
                timeout=60,
                stdin=subprocess.DEVNULL,
            )
            if p.returncode != 0:
                raise RuntimeError(f"cline auth for endpoint failed: {(p.stderr or p.stdout).strip()[:300]}")
            (d / ".ab-configured").write_text("ok")
        return self.command(brief, None, effort, ["--config", str(d)] + list(extra)), {}

    def parse(self, rc: int, out: str, err: str) -> Result:
        r = Result()
        res = None
        errors: list[str] = []
        for o in _json_objects(out):
            if o.get("type") == "run_result":
                res = o
            if o.get("type") == "error":
                errors.append(str(o.get("message"))[:800])
            if o.get("sessionId") and not r.session_id:
                r.session_id = o["sessionId"]
        for o in _json_objects(err):
            if o.get("type") == "error":
                errors.append(str(o.get("message"))[:800])
        if res:
            u = res.get("aggregateUsage") or res.get("usage") or {}
            r.input, r.output = _int(u.get("inputTokens")), _int(u.get("outputTokens"))
            r.cache_read, r.cache_write = _int(u.get("cacheReadTokens")), _int(u.get("cacheWriteTokens"))
            r.cost_usd = u.get("totalCost") or None
            r.text = res.get("text") or ""
            r.model = (res.get("model") or {}).get("id")
        r.ok = rc == 0 and res is not None and res.get("finishReason") == "completed"
        if not r.ok:
            r.error = " | ".join(errors) or (f"finished: {res.get('finishReason')}" if res else "") or _tail(err) or _tail(out)
        return _finish(r, rc, out, err)
