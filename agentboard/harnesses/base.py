"""Base classes, result/endpoint/candidate models, failure classification, and shared helpers for harness adapters."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from agentboard.core.db import ab_home, parse_dur

# ---------------------------------------------------------------- failure classification
# Order matters: auth beats limit beats unavailable. These run on harness error text only,
# never on a successful result, so a task *about* rate limiting doesn't trip them.
AUTH_RE = re.compile(
    r"api[ _-]?key (?:has )?expired|invalid[ _-]api[ _-]key|authentication_?error|unauthori[sz]ed|\b401\b|"
    r"not (?:logged|signed) in|please (?:log ?in|login|sign in|run .{0,30}login)|GOOGLE_CLOUD_PROJECT|"
    r"oauth token (?:has )?expired|invalid_grant|credentials? (?:missing|not found|expired)|api_key_expired|"
    r"MISSING_CREDENTIAL|no API key for provider|authentication required|requires re-?authentication|"
    r"api_key client option must be set|no model configured|use /login|run [`'\"]?\w*\s*login|"
    r"no (?:access )?token found|re-?authenticate",
    re.I,
)
LIMIT_RE = re.compile(
    r"usage limit|rate[ _-]?limit|quota|RESOURCE_EXHAUSTED|\b429\b|limit reached|hit your (?:usage )?limit|"
    r"too many requests|insufficient_quota|credits? (?:exhausted|depleted|balance)|out of credits|"
    r"weekly limit|5[- ]hour limit|session limit",
    re.I,
)
UNAVAIL_RE = re.compile(
    r"\b50[234]\b|\b529\b|overloaded|service unavailable|ECONNREFUSED|connection refused|in use by another job|"
    r"server_error|bad gateway|gateway timeout|ETIMEDOUT|ENOTFOUND|network error|socket hang up|APIConnectionError|"
    r"connection error|TRANSPORT:|ECONNRESET|fetch failed",
    re.I,
)
# A gateway that is not up when the harness starts: `hermes chat` exits 1 with this line on stdout and no turn ran.
GATEWAY_UP_RE = re.compile(
    r"couldn't start the model connection|could not start the model connection|gateway did not answer|"
    r"gateway connection (?:failed|timed out)",
    re.I,
)
# The harness' own stop banner on stdout: the only place the client records WHY it exited without a turn when a
# provider/agent loop stopped it (e.g. "Response Stopped — Repetition Detected"). Never an agent-written line.
STOP_BANNER_RE = re.compile(r"\b(?:response|turn|run|generation) stopped\b", re.I)

RL_RE = re.compile(r"\b429\b|RateLimit|rate[ _-]?limit|too many requests|upstream capacity", re.I)

_BOXED = re.compile(r"^\s*(?:[│┃┆║|╭╰┌└├]|[+\-<>]\s|\d+[:\t ]|@@|diff |index |---|\+\+\+)")
HARNESS_OUT_LINE = re.compile(
    r"^\W*(?:error|api call failed|retrying api call|non-retryable|http \d{3}|\w*(?:error|exception):)",
    re.I,
)
_CODEISH = re.compile(
    r"\b(?:in|==|!=|>=|<=|=|:)\s*[(\[]?\s*(?:\d{3}\s*,\s*)*\d{3}\s*[)\],:]|"
    r"\b(?:if|elif|while|return|assert|case)\b.*\b\d{3}\b.*[:{;)]\s*$|\w\.(?:code|status|status_code)\b"
)


def classify(text: str | None) -> str | None:
    """Classify harness failure text into 'auth', 'limit', 'unavailable', or None."""
    if not text:
        return None
    if AUTH_RE.search(text):
        return "auth"
    if LIMIT_RE.search(text):
        return "limit"
    if UNAVAIL_RE.search(text):
        return "unavailable"
    return None


def parse_reset(text: str | None, base: float | None = None) -> float | None:
    """Best effort: find when a rate limit resets. Returns epoch seconds or None."""
    if not text:
        return None
    ref = time.time() if base is None else float(base)
    m = re.search(r"\|(\d{10})\b", text)  # "Claude AI usage limit reached|1700000000"
    if m:
        return float(m[1])
    m = re.search(
        r"reset\w*\W{1,4}(?:at\W+)?(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)",
        text,
        re.I,
    )
    if m:
        try:
            return datetime.fromisoformat(m[1].replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    m = re.search(
        r"(?:try again|retry|resets?|available again)\s+(?:in|after)\s+(?:about\s+)?((?:\d+\s*(?:d|h|m|s)\w*\s*)+)",
        text,
        re.I,
    )
    if m:
        try:
            dur = parse_dur(re.sub(r"(\d)\s*([a-z])\w*", r"\1\2", m[1].strip(), flags=re.I))
            if dur is not None:
                return ref + dur
        except ValueError:
            pass
    m = re.search(r"retry[-_ ]after\W{1,4}(\d+)", text, re.I)
    if m:
        return ref + int(m[1])
    m = re.search(
        r"resets?\s+(?:at\s+)?(?:(mon|tue|wed|thu|fri|sat|sun)\w*\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?",
        text,
        re.I,
    )
    if m and (m[3] or m[4]):
        h, mi = int(m[2]), int(m[3] or 0)
        if m[4]:
            h = h % 12 + (12 if m[4].lower() == "pm" else 0)
        b = datetime.fromtimestamp(ref)
        t = b.replace(hour=h % 24, minute=mi, second=0, microsecond=0)
        if m[1]:
            wd = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"].index(m[1][:3].lower())
            t += timedelta(days=(wd - t.weekday()) % 7)
        if t.timestamp() <= ref:
            t += timedelta(days=7 if m[1] else 1)
        return t.timestamp()
    return None


# ---------------------------------------------------------------- results & shared parsing helpers
@dataclass
class Result:
    """Normalized outcome, transcript, token usage, and failure classification from a harness run."""

    ok: bool = False
    text: str = ""
    session_id: str | None = None
    model: str | None = None
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    reasoning: int = 0
    cost_usd: float | None = None
    error_kind: str | None = None  # auth | limit | unavailable | failed | timeout | None
    error: str = ""
    reset_at: float | None = None

    def usage(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in ("input", "output", "cache_read", "cache_write", "reasoning", "cost_usd")}


def _json_objects(text: str | None) -> Iterator[dict[str, Any]]:
    """Yield JSON objects from a stream that may hold one document or JSON lines mixed with noise."""
    text = text or ""
    s = text.strip()
    if s.startswith("{") and s.endswith("}"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                yield obj
            return
        except ValueError:
            pass
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    yield obj
            except ValueError:
                continue


def _tail(s: str | None, n: int = 1500) -> str:
    return (s or "").strip()[-n:]


def _matched_lines(blob: str, kind: str) -> str | None:
    """Return the line(s) that triggered failure classification, rather than an unrelated stderr tail."""
    rx = {"auth": AUTH_RE, "limit": LIMIT_RE, "unavailable": UNAVAIL_RE}.get(kind)
    if not rx:
        return None
    lines = blob.splitlines()
    for i, line in enumerate(lines):
        if rx.search(line):
            return " ".join(l.strip() for l in lines[i : i + 2] if l.strip())[:600]
    return None


def _without_session_id(text: str | None) -> str:
    """Drop the client's `session_id: <id>` / `Session: <id>` line: bookkeeping, never a failure cause."""
    return "\n".join(
        l
        for l in (text or "").splitlines()
        if not re.match(r"(?i)^\s*(?:session[ _]?id|session)\s*:\s*\S+\s*$", l)
    )


def stop_banner(out: str | None, rx: re.Pattern[str] | None = None, cap: int = 400) -> str | None:
    """Extract the harness' own stop banner plus explanation line from the tail of stdout."""
    rx = rx or STOP_BANNER_RE
    lines = [l.strip() for l in (out or "").splitlines()][-60:]
    for i in range(len(lines) - 1, -1, -1):
        if rx.search(lines[i]) and not _BOXED.match(lines[i]):
            nxt = next((l.lstrip("-> ").strip() for l in lines[i + 1 : i + 5] if l.strip()), "")
            return f"{lines[i]} {nxt}"[:cap].strip()
    return None


def _strip_agent_code(text: str | None) -> str:
    """Drop diff/boxed/code-shaped lines so agent-echoed code is never classified as a provider error."""
    return "\n".join(l for l in (text or "").splitlines() if not (_BOXED.match(l) or _CODEISH.search(l)))


def _finish(r: Result, rc: int, out: str, err: str, scan: str | None = None) -> Result:
    """Shared post-processing: classify failures and extract reset timestamps."""
    if not r.ok:
        blob = (
            scan
            if scan is not None
            else _strip_agent_code("\n".join(x for x in (r.error, r.text if not r.ok else "", _tail(err, 4000)) if x))
        )
        if not r.error_kind:
            r.error_kind = classify(blob) or "failed"
        if r.error_kind in ("auth", "limit", "unavailable"):
            hit = (
                (_matched_lines(blob, r.error_kind) or _matched_lines(r.error or "", r.error_kind))
                if scan is not None
                else (_matched_lines(r.error or "", r.error_kind) or _matched_lines(blob, r.error_kind))
            )
            r.error = hit or r.error
        if not r.error:
            r.error = _tail(blob, 1500) or f"exit code {rc} with no output"
        if r.error_kind == "limit":
            r.reset_at = parse_reset(blob)
    return r


def _int(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _read_tail(path: Path | str, n: int = 524288) -> str | None:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - n))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return None


def _streak(events: list[tuple[str, float, str]]) -> dict[str, Any]:
    """Compute retry streak stats since the last successful model call."""
    last_ok: float | None = None
    count = 0
    since: float | None = None
    hint: float | None = None
    for kind, ts, text in events:
        if kind == "ok":
            last_ok, count, since, hint = ts, 0, None, None
        else:
            count += 1
            since = since or ts
            hint = parse_reset(text, base=ts) or hint
    return {"retry_count": count, "retry_since": since, "reset_at": hint, "last_progress_at": last_ok}


# ---------------------------------------------------------------- endpoints & candidates
@dataclass
class Endpoint:
    """An OpenAI-compatible server (llama.cpp, vLLM, gateway)."""

    name: str
    base_url: str
    api_key_env: str | None = None
    context: int = 65536
    bucket: str | None = None

    @property
    def key(self) -> str:
        return (os.environ.get(self.api_key_env) if self.api_key_env else None) or "local"

    @property
    def root(self) -> str:
        return re.sub(r"/v1/?$", "", self.base_url.rstrip("/"))


def _cache_dir(ep: Endpoint, harness: str, model: str | None) -> Path:
    h = hashlib.sha1(f"{ep.base_url}|{model or ''}|{ep.context}".encode()).hexdigest()[:10]
    d = ab_home() / "endpoints" / ep.name / harness / h
    d.mkdir(parents=True, exist_ok=True)
    return d


class EndpointUnsupported(ValueError):
    """Raised when a harness cannot target a custom OpenAI-compatible endpoint."""


@dataclass
class Candidate:
    """Parsed route/harness specification."""

    harness: str
    model: str | None = None
    effort: str | None = None
    spec: str = ""
    endpoint: str | None = None
    provider: str | None = None
    tier: str | None = None

    def label(self) -> str:
        if self.spec:
            return self.spec
        h = self.harness + (f"/{self.provider}" if self.provider else "") + (f"@{self.endpoint}" if self.endpoint else "")
        return f"{h}:{self.model or ''}{'@' + self.effort if self.effort else ''}"


# ---------------------------------------------------------------- base adapter
class Adapter:
    """Base headless CLI adapter contract."""

    name: str = "?"
    bin: str | None = None
    harvested: bool = False
    default_bucket: str | None = None
    provider_pin: bool = False
    idle_signal: str | None = None  # "out" | "probe" | None

    def available(self) -> bool:
        return bool(self.bin and shutil.which(self.bin))

    def command(self, brief: str, model: str | None = None, effort: str | None = None, extra: tuple[str, ...] | list[str] = ()) -> list[str]:
        raise NotImplementedError

    def build(
        self,
        brief: str,
        cand: Candidate,
        ep: Endpoint | None = None,
        extra: tuple[str, ...] | list[str] = (),
    ) -> tuple[list[str], dict[str, str]]:
        """Build `(argv, env_overrides)` without mutating user-global CLI config."""
        if ep is None:
            if cand.provider:
                return self.command(brief, cand.model, cand.effort, extra, provider=cand.provider), {}  # type: ignore[call-arg]
            return self.command(brief, cand.model, cand.effort, extra), {}
        return self.endpoint_command(brief, cand.model or "", cand.effort, ep, extra)

    def shell_env_args(self, abenv: dict[str, str]) -> list[str]:
        """Extra argv so the harness's shell tool preserves board env vars."""
        return []

    def endpoint_command(
        self,
        brief: str,
        model: str,
        effort: str | None,
        ep: Endpoint,
        extra: tuple[str, ...] | list[str],
    ) -> tuple[list[str], dict[str, str]]:
        raise EndpointUnsupported(f"{self.name} can't run on a custom endpoint")

    def parse(self, rc: int, out: str, err: str) -> Result:
        raise NotImplementedError

    def probe(self, run: Any) -> dict[str, Any] | None:
        """Read the live run's own logs (never stdout/tool output) and return progress/429-streak dict or None."""
        return None

    def bucket(self, model: str | None = None, **kwargs: Any) -> str:
        return self.default_bucket or self.name

    def list_models(self) -> list[tuple[str, str]]:
        return []
