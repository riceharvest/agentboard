"""DeepSeek Harness (dsh) CLI adapter."""
from __future__ import annotations

import json
import re
from typing import Any

from .base import Adapter, Candidate, Endpoint, Result, _cache_dir, _finish, _int, _json_objects, _tail


class DeepSeek(Adapter):
    """DeepSeek Harness (`dsh --profile headless --json`)."""

    name = "deepseek"
    bin = "dsh"
    default_bucket = "deepseek-api"

    def command(
        self,
        brief: str,
        model: str | None = None,
        effort: str | None = None,
        extra: tuple[str, ...] | list[str] = (),
        pre: tuple[str, ...] | list[str] = (),
    ) -> list[str]:
        return ["dsh"] + list(pre) + ["--profile", "headless", "--json"] + list(extra) + [brief]

    def build(
        self,
        brief: str,
        cand: Candidate,
        ep: Endpoint | None = None,
        extra: tuple[str, ...] | list[str] = (),
    ) -> tuple[list[str], dict[str, str]]:
        cmd, env = super().build(brief, cand, ep, extra)
        env.setdefault("DSH_PERMISSION_MODE", "danger-full-access")
        return cmd, env

    def endpoint_command(
        self,
        brief: str,
        model: str,
        effort: str | None,
        ep: Any,
        extra: tuple[str, ...] | list[str],
    ) -> tuple[list[str], dict[str, str]]:
        d = _cache_dir(ep, self.name, model)
        pid = f"ab-{re.sub(r'[^a-z0-9-]', '-', ep.name.lower())}"
        (d / "patch.yml").write_text(
            "- id: llm-pi-ai\n  config:\n    providers:\n"
            f"      {pid}:\n        apiKeyEnv: AB_EP_KEY\n        api: openai-completions\n        baseURL: {json.dumps(ep.base_url)}\n"
            "        compat:\n          supportsDeveloperRole: false\n          maxTokensField: max_tokens\n"
            f"        models:\n          - id: {json.dumps(model)}\n            contextWindow: {ep.context}\n            maxTokens: 8192\n"
            f"- id: agent-default-model\n  config:\n    provider: {pid}\n    model: {json.dumps(model)}\n"
        )
        return self.command(brief, None, effort, extra, pre=["--patch", str(d / "patch.yml")]), {"AB_EP_KEY": ep.key}

    def parse(self, rc: int, out: str, err: str) -> Result:
        r = Result()
        final: str | None = None
        errors: list[str] = []
        for o in _json_objects(out):
            typ = o.get("type")
            if not r.session_id:
                r.session_id = o.get("sessionId") or o.get("session_id")
            if typ == "final":
                final = o.get("text") or ""
            if typ == "status" and o.get("phase") == "step_end":
                u = o.get("usage") or {}
                r.input += _int(u.get("inputTokens"))
                r.output += _int(u.get("outputTokens"))
                r.cache_read += _int(u.get("cacheReadTokens"))
            if typ == "status" and o.get("phase") == "turn_end":
                reason = o.get("reason") or {}
                if reason.get("kind") == "error":
                    e = reason.get("error") or {}
                    errors.append(f"{e.get('code', '')}: {e.get('message', '')}"[:800])
        r.text = (final or "").strip()
        r.ok = rc == 0 and not errors and bool(r.text)
        if not r.ok:
            r.error = " | ".join(errors) or _tail(err) or _tail(out)
        return _finish(r, rc, out, err)
