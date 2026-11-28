"""OpenAI Codex CLI adapter."""
from __future__ import annotations

import json
import re
from typing import Any

from .base import Adapter, Result, _finish, _int, _json_objects, _tail


class Codex(Adapter):
    """Codex CLI (`codex exec --json`)."""

    name = "codex"
    bin = "codex"
    default_bucket = "openai-codex"
    idle_signal = "out"

    def command(
        self,
        brief: str,
        model: str | None = None,
        effort: str | None = None,
        extra: tuple[str, ...] | list[str] = (),
    ) -> list[str]:
        cmd = ["codex", "exec", "--json", "--dangerously-bypass-approvals-and-sandbox", "--skip-git-repo-check"]
        if model:
            cmd += ["-m", model]
        if effort:
            cmd += ["-c", f'model_reasoning_effort="{effort}"']
        return cmd + list(extra) + [brief]

    def shell_env_args(self, abenv: dict[str, str]) -> list[str]:
        body = ", ".join(f"{k}={json.dumps(v)}" for k, v in abenv.items())
        return ["-c", f"shell_environment_policy.set={{{body}}}"]

    def endpoint_command(
        self,
        brief: str,
        model: str,
        effort: str | None,
        ep: Any,
        extra: tuple[str, ...] | list[str],
    ) -> tuple[list[str], dict[str, str]]:
        pid = "ab_" + re.sub(r"\W", "_", ep.name)
        ov = [
            "-c",
            f'model_provider="{pid}"',
            "-c",
            f'model_providers.{pid}.name="{ep.name}"',
            "-c",
            f'model_providers.{pid}.base_url="{ep.base_url}"',
            "-c",
            f'model_providers.{pid}.wire_api="responses"',
            "-c",
            f'model_providers.{pid}.env_key="AB_EP_KEY"',
        ]
        return self.command(brief, model, effort, list(ov) + list(extra)), {"AB_EP_KEY": ep.key}

    def parse(self, rc: int, out: str, err: str) -> Result:
        r = Result()
        texts: list[str] = []
        errors: list[str] = []
        saw = False
        for o in _json_objects(out):
            saw = True
            typ = o.get("type", "")
            if typ == "thread.started":
                r.session_id = o.get("thread_id")
            if typ in ("error", "turn.failed"):
                errors.append(str((o.get("error") or {}).get("message") or o.get("message") or o)[:800])
            item = o.get("item") or {}
            if typ == "item.completed" and item.get("type") in ("agent_message", "assistant_message"):
                texts.append(item.get("text") or "")
            if typ == "turn.completed":
                u = o.get("usage") or {}
                r.input += _int(u.get("input_tokens"))
                r.cache_read += _int(u.get("cached_input_tokens"))
                r.output += _int(u.get("output_tokens"))
                r.reasoning += _int(u.get("reasoning_output_tokens"))
        r.text = "\n".join(texts).strip()
        r.ok = rc == 0 and saw and not errors and bool(texts)
        if errors:
            r.error = " | ".join(errors)
        elif not saw:
            r.error = _tail(err) or _tail(out)
        return _finish(r, rc, out, err)
