"""Cursor CLI (cursor-agent) adapter."""
from __future__ import annotations

import subprocess

from .base import Adapter, Result, _finish, _int, _json_objects, _tail


class Cursor(Adapter):
    """Cursor CLI (`cursor-agent -p --output-format json`)."""

    name = "cursor"
    bin = "cursor-agent"
    default_bucket = "cursor"

    def command(
        self,
        brief: str,
        model: str | None = None,
        effort: str | None = None,
        extra: tuple[str, ...] | list[str] = (),
    ) -> list[str]:
        cmd = ["cursor-agent", "-p", "--output-format", "json", "--force", "--trust"]
        if model:
            cmd += ["--model", model]
        return cmd + list(extra) + [brief]

    def parse(self, rc: int, out: str, err: str) -> Result:
        r = Result()
        doc = None
        for o in _json_objects(out):
            if o.get("type") == "result" or "result" in o:
                doc = o
        if doc is None:
            r.error = _tail(err) or _tail(out)
            return _finish(r, rc, out, err)
        u = doc.get("usage") or {}
        r.input = _int(u.get("inputTokens") or u.get("input_tokens"))
        r.output = _int(u.get("outputTokens") or u.get("output_tokens"))
        r.cache_read = _int(u.get("cacheReadTokens") or u.get("cache_read_input_tokens"))
        r.cache_write = _int(u.get("cacheWriteTokens") or u.get("cache_creation_input_tokens"))
        r.session_id = doc.get("session_id") or doc.get("sessionId")
        r.text = doc.get("result") or ""
        r.ok = rc == 0 and not doc.get("is_error") and doc.get("subtype", "success") == "success"
        if not r.ok:
            r.error = r.text or str(doc.get("subtype") or "")
        return _finish(r, rc, out, err)

    def list_models(self) -> list[tuple[str, str]]:
        p = subprocess.run(["cursor-agent", "--list-models"], capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        return [
            (l.split()[0], " ".join(l.split()[1:]))
            for l in p.stdout.splitlines()
            if l.strip() and not l.startswith(("Available", "-"))
        ]
