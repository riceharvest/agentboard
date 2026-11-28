"""OpenHands CLI adapter."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .base import Adapter, Candidate, Endpoint, Result, _cache_dir, _finish, _tail


class OpenHands(Adapter):
    """OpenHands CLI (`openhands --headless --json`)."""

    name = "openhands"
    bin = "openhands"
    default_bucket = "openhands"

    def command(
        self,
        brief: str,
        model: str | None = None,
        effort: str | None = None,
        extra: tuple[str, ...] | list[str] = (),
    ) -> list[str]:
        return ["openhands", "--headless", "--json", "-t", brief] + list(extra)

    def build(
        self,
        brief: str,
        cand: Candidate,
        ep: Endpoint | None = None,
        extra: tuple[str, ...] | list[str] = (),
    ) -> tuple[list[str], dict[str, str]]:
        cmd, env = super().build(brief, cand, ep, extra)
        env.setdefault("COLUMNS", "100000")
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
        settings = d / ".openhands" / "agent_settings.json"
        if not settings.exists():
            settings.parent.mkdir(parents=True, exist_ok=True)
            which_oh = shutil.which("openhands")
            if not which_oh:
                raise RuntimeError("openhands binary not found for endpoint configuration")
            py = Path(os.path.realpath(which_oh)).read_text(errors="replace").splitlines()[0][2:].strip()
            code = (
                "import sys\nfrom openhands.sdk import LLM\nfrom openhands_cli.utils import get_default_cli_agent\n"
                f"a = get_default_cli_agent(LLM(model={json.dumps('openai/' + model)}, base_url={json.dumps(ep.base_url)}, "
                "api_key='x', usage_id='agent'))\nopen(sys.argv[1], 'w').write(a.model_dump_json())\n"
            )
            p = subprocess.run([py, "-c", code, str(settings)], capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
            if p.returncode != 0:
                raise RuntimeError(f"openhands settings for endpoint failed: {p.stderr.strip()[-300:]}")
        return self.command(brief, model, effort, extra), {"HOME": str(d), "OPENAI_API_KEY": ep.key}

    def parse(self, rc: int, out: str, err: str) -> Result:
        r = Result()
        t = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", out or "")
        t = re.sub(r"(?m)^.?\s*Agent is working\r?\n?", "", t)
        dec = json.JSONDecoder(strict=False)
        texts: list[str] = []
        errors: list[str] = []
        for blk in t.split("--JSON Event--")[1:]:
            s = blk.lstrip()
            try:
                o, _ = dec.raw_decode(s)
            except ValueError:
                continue
            kind = o.get("kind")
            if kind == "MessageEvent" and o.get("source") == "agent":
                txt = "".join(c.get("text", "") for c in ((o.get("llm_message") or {}).get("content") or []) if isinstance(c, dict))
                if txt.strip():
                    texts.append(txt)
            elif kind == "ActionEvent":
                a = o.get("action") or {}
                if a.get("kind") == "FinishAction" and a.get("message"):
                    texts.append(a["message"])
            elif kind in ("ConversationErrorEvent", "AgentErrorEvent"):
                errors.append(str(o.get("detail") or o.get("error") or o)[:800])
        m = re.search(r"Conversation ID:\s*(\S+)", t)
        r.session_id = m[1] if m else None
        r.text = (texts[-1] if texts else "").strip()
        r.ok = rc == 0 and not errors and bool(texts)
        if not r.ok:
            r.error = " | ".join(errors) or _tail(err) or "no agent message in the output"
        return _finish(r, rc, out, err)
