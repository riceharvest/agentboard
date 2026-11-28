"""Deterministic done-gate verification and leading verdict token checks."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Sequence

VERIFY_TAIL_LINES = 40
_VERDICT_STRIP = " \t\r\n#>`*_"


def run_verify(
    cmd: str,
    workdir: str | Path | None,
    timeout_s: float = 600,
) -> tuple[bool, str]:
    """Run a task's `--verify` shell command in `workdir`; return `(ok, last_40_lines)`."""
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=str(workdir) if workdir else None,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout_s or None,
            stdin=subprocess.DEVNULL,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        ok = proc.returncode == 0
        head = f"exit {proc.returncode}"
    except subprocess.TimeoutExpired as exc:
        raw_out = exc.stdout or b""
        raw_err = exc.stderr or b""
        s_out = raw_out.decode("utf-8", "replace") if isinstance(raw_out, bytes) else str(raw_out)
        s_err = raw_err.decode("utf-8", "replace") if isinstance(raw_err, bytes) else str(raw_err)
        out = s_out + s_err
        ok = False
        head = f"timed out after {timeout_s}s"
    except OSError as exc:
        out = str(exc)
        ok = False
        head = "could not run"

    lines = out.rstrip().splitlines()
    tail_lines = lines[-VERIFY_TAIL_LINES:] if ok else lines[-(VERIFY_TAIL_LINES - 1):]
    tail = "\n".join(tail_lines)[-6000:]
    if ok:
        return True, tail
    return False, (f"{head}\n{tail}".strip() if tail else head)


def check_verdict(
    result: str | None,
    allowed_tokens: Sequence[str] | str | None,
) -> tuple[bool, str]:
    """Verify `result` starts with one of `allowed_tokens` (case-insensitive); return `(ok, token_or_reason)`."""
    if not allowed_tokens:
        return True, ""
    if isinstance(allowed_tokens, str):
        tokens = [t.strip().upper() for t in allowed_tokens.split(",") if t.strip()]
    else:
        tokens = [str(t).strip().upper() for t in allowed_tokens if str(t).strip()]
    if not tokens:
        return True, ""

    cleaned = (result or "").lstrip(_VERDICT_STRIP)
    match = re.match(r"[^\s:|]+", cleaned)
    raw_tok = match.group(0) if match else ""
    tok = raw_tok.rstrip("*`_.,;!:)").upper()
    if tok in tokens:
        return True, tok
    return False, f"expected leading verdict in {tokens}, got {tok!r}"
