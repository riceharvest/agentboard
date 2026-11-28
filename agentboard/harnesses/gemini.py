"""Google Gemini CLI adapter."""
from __future__ import annotations

from .base import Adapter, Result, _finish, _int, _json_objects, _tail


class Gemini(Adapter):
    """Gemini CLI (`gemini -o json --approval-mode yolo`)."""

    name = "gemini"
    bin = "gemini"
    default_bucket = "gemini-cli"

    def command(
        self,
        brief: str,
        model: str | None = None,
        effort: str | None = None,
        extra: tuple[str, ...] | list[str] = (),
    ) -> list[str]:
        cmd = ["gemini", "-o", "json", "--approval-mode", "yolo"]
        if model:
            cmd += ["-m", model]
        return cmd + list(extra) + [brief]

    def parse(self, rc: int, out: str, err: str) -> Result:
        r = Result()
        doc = None
        for o in _json_objects(out):
            doc = o
        if doc is None:
            r.error = _tail(err) or _tail(out)
            return _finish(r, rc, out, err)
        for name, m in ((doc.get("stats") or {}).get("models") or {}).items():
            tk = (m or {}).get("tokens") or {}
            r.input += _int(tk.get("prompt") or tk.get("input"))
            r.output += _int(tk.get("candidates") or tk.get("output"))
            r.cache_read += _int(tk.get("cached"))
            r.reasoning += _int(tk.get("thoughts"))
            r.model = name
        r.text = doc.get("response") or ""
        if doc.get("error"):
            e = doc["error"]
            r.error = e.get("message") if isinstance(e, dict) else str(e)
        r.ok = rc == 0 and not doc.get("error")
        return _finish(r, rc, out, err)
