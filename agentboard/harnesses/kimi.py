"""Kimi Code CLI adapter."""
from __future__ import annotations

import json
from typing import Any

from .base import Adapter, Result, _cache_dir, _finish, _int, _json_objects, _tail


class Kimi(Adapter):
    """Kimi Code CLI (`kimi -p ... --output-format stream-json`)."""

    name = "kimi"
    bin = "kimi"
    default_bucket = "kimi-code"

    def command(
        self,
        brief: str,
        model: str | None = None,
        effort: str | None = None,
        extra: tuple[str, ...] | list[str] = (),
    ) -> list[str]:
        cmd = ["kimi", "-p", brief, "--output-format", "stream-json"]
        if model:
            cmd += ["-m", model]
        return cmd + list(extra)

    def endpoint_command(
        self,
        brief: str,
        model: str,
        effort: str | None,
        ep: Any,
        extra: tuple[str, ...] | list[str],
    ) -> tuple[list[str], dict[str, str]]:
        d = _cache_dir(ep, self.name, model)
        (d / "config.toml").write_text(
            'default_model = "ab"\n\n[models.ab]\nprovider = "ab"\n'
            f'model = {json.dumps(model)}\nmax_context_size = {ep.context}\n\n'
            f'[providers.ab]\ntype = "openai"\nbase_url = {json.dumps(ep.base_url)}\napi_key = {json.dumps(ep.key)}\n'
        )
        return self.command(brief, None, effort, extra), {"KIMI_CODE_HOME": str(d)}

    def parse(self, rc: int, out: str, err: str) -> Result:
        r = Result()
        texts: list[str] = []
        errors: list[str] = []
        for o in _json_objects(out):
            if o.get("role") == "assistant":
                c = o.get("content")
                if isinstance(c, list):
                    c = "".join(x.get("text", "") for x in c if isinstance(x, dict))
                if c:
                    texts.append(c)
            if o.get("type") in ("error", "system.error") or (o.get("role") == "meta" and "error" in str(o.get("type"))):
                errors.append(str(o.get("content") or o.get("message") or o)[:800])
            if o.get("session_id"):
                r.session_id = o["session_id"]
            u = o.get("usage")
            if isinstance(u, dict):
                r.input += _int(u.get("input_tokens") or u.get("prompt_tokens"))
                r.output += _int(u.get("output_tokens") or u.get("completion_tokens"))
        r.text = (texts[-1] if texts else "").strip()
        r.ok = rc == 0 and not errors and bool(texts)
        if not r.ok:
            r.error = " | ".join(errors) or _tail(err) or _tail(out)
        return _finish(r, rc, out, err)
