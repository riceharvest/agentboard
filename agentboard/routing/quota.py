"""Quota harvesting, provider plan guards, AIMD/pace launch budgeting, and usage summaries."""
from __future__ import annotations

import glob
import json
import os
import shutil
import sqlite3
import subprocess
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from agentboard.core.config import DEFAULTS, get_cfg
from agentboard.core.db import kv_get, kv_set, parse_dur, fmt_dur, tx

BACKFILL_S = 8 * 86400
PLAN_TTL_S = 120.0
PLAN_STALE_S = 1800.0
PRIOR_RUN_COST = 25000.0
BASE_RUNS_PER_H = 18.0
DEFAULT_PACE_INTERVAL = "10m"
RUN_PROFILE_PREFIX = "ab-run-"
PACE_KEYS = ("pace_lead_h", "pace_7d_lead_h")
FIELDS = ("input", "output", "cache_read", "cache_write", "reasoning")
GO_WINDOWS = (("rolling", "5h", 5 * 3600.0), ("weekly", "7d", 7 * 86400.0), ("monthly", "30d", 30 * 86400.0))
AGY_BUCKETS = ("agy-gemini", "agy-claude-gpt")

_PLAN: dict[str, Any] = {
    "ts": 0.0,
    "data": None,
    "fetched": 0.0,
    "persisted": 0.0,
    "tried": 0.0,
    "persisted_data": None,
}
_AGY: dict[str, Any] = {
    "ts": 0.0,
    "data": None,
    "fetched": 0.0,
    "persisted": 0.0,
    "tried": 0.0,
    "persisted_data": None,
}
_GO: dict[str, Any] = {"data": None, "ts": 0.0, "tried": 0.0}
_CODEX: dict[str, Any] = {"ts": 0.0, "data": None}
_LIVE = object()


def _home() -> Path:
    return Path(os.environ.get("HOME") or Path.home()).expanduser()


def _hermes_home() -> Path:
    env = os.environ.get("HERMES_HOME")
    return Path(env).expanduser() if env else _home() / ".hermes"


def _iso(ts: Any) -> float | None:
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return None


def _parse_reset_ts(val: Any, default: float) -> float:
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return float(val)
    return _iso(val) or default


def _load_cursors(conn: sqlite3.Connection, source: str) -> dict[str, Any]:
    val = kv_get(conn, f"_cursors:{source}")
    return val if isinstance(val, dict) else {}


def _save_cursors(conn: sqlite3.Connection, source: str, cursors: dict[str, Any]) -> None:
    kv_set(conn, f"_cursors:{source}", cursors)


def _priced(conn: sqlite3.Connection, bucket: str, ts: float, u: dict[str, Any]) -> float | None:
    if u.get("cost_usd"):
        return float(u["cost_usd"])
    rates = get_cfg(conn, "usage_rates") or {}
    r = rates.get(bucket)
    if not r:
        return u.get("cost_usd")
    c = sum(float(u.get(f) or 0) * float(r.get(f) or 0) for f in ("input", "output", "cache_read", "cache_write")) / 1e6
    pk = r.get("peak_utc")
    if pk:
        t = datetime.fromtimestamp(ts, timezone.utc)
        days = pk.get("days", range(7))
        hours = pk.get("hours", [])
        if t.weekday() in days and any(a <= t.hour + t.minute / 60 < b for a, b in hours):
            c *= float(pk.get("factor") or 1)
    return c * float(r.get("scale") or 1)


def _put(
    conn: sqlite3.Connection,
    source: str,
    key: str,
    ts: float,
    harness: str,
    bucket: str,
    model: str,
    u: dict[str, Any],
    *,
    task_id: str | None = None,
    replace: bool = False,
) -> bool:
    cost = _priced(conn, bucket, ts, u)
    verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
    cur = conn.execute(
        f"{verb} INTO usage(source, key, ts, harness, bucket, model, task_id, "
        "input, output, cache_read, cache_write, reasoning, cost_usd) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            source,
            key,
            float(ts),
            harness or "",
            bucket or "",
            model or "",
            task_id,
            int(u.get("input") or 0),
            int(u.get("output") or 0),
            int(u.get("cache_read") or 0),
            int(u.get("cache_write") or 0),
            int(u.get("reasoning") or 0),
            cost,
        ),
    )
    return cur.rowcount > 0


def _opencode_bucket(model: str) -> str:
    m = model or ""
    if m.startswith("ab-"):
        return "local"
    if m.endswith("-free") or m.endswith(":free"):
        return "opencode-free"
    return "opencode-" + (m.split("/")[0] if "/" in m else "default")


def _hermes_bucket(provider: str | None) -> str:
    p = (provider or "").lower()
    if p.startswith("claude-subscription") or p == "anthropic-oauth":
        return "claude-sub"
    if p in ("custom", "local", "", "none", "unknown") or "local" in p:
        return "local"
    if p == "openai-codex":
        return "openai-codex"
    return f"hermes-{p}"


def _hermes_dbs(home: Path | None = None) -> list[tuple[str, Path]]:
    base = home if home is not None else _hermes_home()
    dbs: list[tuple[str, Path]] = [("default", base / "state.db")]
    prof_dir = base / "profiles"
    if prof_dir.is_dir():
        for p in sorted(prof_dir.glob("*/state.db")):
            dbs.append((p.parent.name, p))
    return [(n, p) for n, p in dbs if p.exists()]


# ---------------------------------------------------------------- per-source harvesters
def harvest_jsonl(
    conn: sqlite3.Connection,
    source: str,
    pattern: str,
    handle_line: Any,
    cutoff: float,
) -> int:
    """Incremental reader for append-only JSONL logs. Cursor = byte offset per file."""
    cursors = _load_cursors(conn, source)
    changed = False
    n = 0
    for path in sorted(glob.glob(pattern, recursive=True)):
        try:
            st = os.stat(path)
        except OSError:
            continue
        cur = cursors.get(path) or {}
        off = int(cur.get("off", 0) or 0)
        if cur.get("ino") not in (None, st.st_ino) or st.st_size < off:
            off = 0
        if st.st_size == off:
            continue
        if not cur and st.st_mtime < cutoff:
            cursors[path] = {"off": st.st_size, "ino": st.st_ino}
            changed = True
            continue
        try:
            with open(path, "rb") as f:
                f.seek(off)
                data = f.read()
        except OSError:
            continue
        end = data.rfind(b"\n")
        if end < 0:
            continue
        pos = off
        for raw in data[: end + 1].split(b"\n"):
            line_off = pos
            pos += len(raw) + 1
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            n += int(handle_line(path, line_off, obj) or 0)
        new_cur: dict[str, Any] = {"off": off + end + 1, "ino": st.st_ino}
        if isinstance(cur, dict) and "model" in cur:
            new_cur["model"] = cur["model"]
        cursors[path] = new_cur
        changed = True
    if changed:
        _save_cursors(conn, source, cursors)
    return n


def harvest_claude(conn: sqlite3.Connection, cutoff: float) -> int:
    def line(path: str, off: int, o: dict[str, Any]) -> int:
        m = o.get("message") if isinstance(o.get("message"), dict) else None
        if o.get("type") != "assistant" or not m or not m.get("usage"):
            return 0
        u = m["usage"]
        key = str(m.get("id") or f"{path}:{off}")
        model = str(m.get("model") or "")
        if model == "<synthetic>":
            return 0
        bucket = "claude-sub" if model.startswith("claude") else "local"
        inserted = _put(
            conn,
            "claude",
            key,
            _iso(o.get("timestamp")) or time.time(),
            "claude",
            bucket,
            model,
            {
                "input": u.get("input_tokens"),
                "output": u.get("output_tokens"),
                "cache_read": u.get("cache_read_input_tokens"),
                "cache_write": u.get("cache_creation_input_tokens"),
                "reasoning": (u.get("output_tokens_details") or {}).get("thinking_tokens"),
            },
        )
        return 1 if inserted else 0

    return harvest_jsonl(conn, "claude", str(_home() / ".claude/projects/**/*.jsonl"), line, cutoff)


def harvest_codex(conn: sqlite3.Connection, cutoff: float) -> int:
    """Harvest token usage from Codex CLI session JSONL files."""
    model_by_path: dict[str, str] = {}
    existing = _load_cursors(conn, "codex")
    for p, meta in existing.items():
        if isinstance(meta, dict) and meta.get("model"):
            model_by_path[p] = str(meta["model"])

    def line(path: str, off: int, o: dict[str, Any]) -> int:
        typ = o.get("type")
        payload = o.get("payload") if isinstance(o.get("payload"), dict) else {}
        if typ == "turn_context" and payload.get("model"):
            model_by_path[path] = str(payload["model"])
            return 0
        if typ == "session_meta" and payload.get("model"):
            model_by_path.setdefault(path, str(payload["model"]))
            return 0
        if typ != "event_msg" or payload.get("type") != "token_count":
            return 0
        info = payload.get("info")
        if not isinstance(info, dict):
            return 0
        last_u = info.get("last_token_usage")
        total_u = info.get("total_token_usage")
        if isinstance(last_u, dict) and (last_u.get("input_tokens") or last_u.get("output_tokens")):
            u = last_u
            key = f"{path}:{off}"
            replace = False
        elif isinstance(total_u, dict) and (total_u.get("input_tokens") or total_u.get("output_tokens")):
            u = total_u
            key = path
            replace = True
        else:
            return 0
        ts = _iso(o.get("timestamp")) or time.time()
        model = model_by_path.get(path) or str(o.get("model") or "codex")
        stored = _put(
            conn,
            "codex",
            key,
            ts,
            "codex",
            "openai-codex",
            model,
            {
                "input": u.get("input_tokens"),
                "output": u.get("output_tokens"),
                "cache_read": u.get("cached_input_tokens"),
                "cache_write": u.get("cache_write_input_tokens"),
                "reasoning": u.get("reasoning_output_tokens"),
            },
            replace=replace,
        )
        return 1 if stored else 0

    n = harvest_jsonl(conn, "codex", str(_home() / ".codex/sessions/**/*.jsonl"), line, cutoff)
    if model_by_path:
        cursors = _load_cursors(conn, "codex")
        updated = False
        for p, m in model_by_path.items():
            if p in cursors and cursors[p].get("model") != m:
                cursors[p]["model"] = m
                updated = True
        if updated:
            _save_cursors(conn, "codex", cursors)
    return n


def harvest_pi(conn: sqlite3.Connection, cutoff: float) -> int:
    def line(path: str, off: int, o: dict[str, Any]) -> int:
        m = o.get("message") if isinstance(o.get("message"), dict) else None
        if not m or m.get("role") != "assistant" or not m.get("usage"):
            return 0
        u = m["usage"]
        if not (u.get("input") or u.get("output")):
            return 0
        prov = str(m.get("provider") or "")
        bucket = "local" if prov in ("vllm-local", "llama-local", "local", "ollama") else f"pi-{prov or 'default'}"
        ts = (m.get("timestamp") or 0) / 1000.0 or _iso(o.get("timestamp")) or time.time()
        inserted = _put(
            conn,
            "pi",
            f"{path}:{off}",
            ts,
            "pi",
            bucket,
            f"{prov}/{m.get('model')}",
            {
                "input": u.get("input"),
                "output": u.get("output"),
                "cache_read": u.get("cacheRead"),
                "cache_write": u.get("cacheWrite"),
                "cost_usd": (u.get("cost") or {}).get("total"),
            },
        )
        return 1 if inserted else 0

    return harvest_jsonl(conn, "pi", str(_home() / ".pi/agent/sessions/**/*.jsonl"), line, cutoff)


def harvest_opencode(conn: sqlite3.Connection, cutoff: float) -> int:
    p = _home() / ".local/share/opencode/opencode.db"
    if not p.exists():
        return 0
    cursors = _load_cursors(conn, "opencode")
    since = int(cursors.get("updated") or int(cutoff * 1000))
    try:
        oc = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5)
        rows = oc.execute(
            "SELECT id, time_created, time_updated, data FROM message WHERE time_updated > ? ORDER BY time_updated",
            (since,),
        ).fetchall()
        oc.close()
    except sqlite3.Error:
        return 0
    n, top = 0, since
    for mid, created, updated, data in rows:
        top = max(top, int(updated or 0))
        try:
            d = json.loads(data)
        except (TypeError, ValueError):
            continue
        tk = d.get("tokens") or {}
        if d.get("role") != "assistant" or not (tk.get("input") or tk.get("output")):
            continue
        model = f"{d.get('providerID')}/{d.get('modelID')}"
        bucket = _opencode_bucket(model)
        c = tk.get("cache") or {}
        _put(
            conn,
            "opencode",
            str(mid),
            float(created) / 1000.0,
            "opencode",
            bucket,
            model,
            {
                "input": tk.get("input"),
                "output": tk.get("output"),
                "reasoning": tk.get("reasoning"),
                "cache_read": c.get("read"),
                "cache_write": c.get("write"),
                "cost_usd": d.get("cost"),
            },
            replace=True,
        )
        n += 1
    if top != since:
        cursors["updated"] = top
        _save_cursors(conn, "opencode", cursors)
    return n


def harvest_hermes(conn: sqlite3.Connection, cutoff: float) -> int:
    """Re-read Hermes sessions active in the window and replace running totals."""
    n = 0
    for prof, p in _hermes_dbs():
        if prof.startswith(RUN_PROFILE_PREFIX):
            continue
        try:
            hc = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5)
            hc.row_factory = sqlite3.Row
            cols = {r[1] for r in hc.execute("PRAGMA table_info(sessions)")}
            if "ended_at" in cols:
                rows = hc.execute(
                    "SELECT * FROM sessions WHERE COALESCE(ended_at, started_at) > ? OR ended_at IS NULL",
                    (cutoff,),
                ).fetchall()
            else:
                rows = hc.execute("SELECT * FROM sessions WHERE started_at > ?", (cutoff,)).fetchall()
            hc.close()
        except sqlite3.Error:
            continue
        for r in rows:
            rd = dict(r)
            if not ((rd.get("input_tokens") or 0) or (rd.get("output_tokens") or 0)):
                continue
            if (rd.get("started_at") or 0) < cutoff - 86400:
                continue
            bucket = _hermes_bucket(rd.get("billing_provider"))
            _put(
                conn,
                "hermes",
                f"{prof}:{rd['id']}",
                float(rd.get("started_at") or time.time()),
                "hermes",
                bucket,
                str(rd.get("model") or ""),
                {
                    "input": rd.get("input_tokens"),
                    "output": rd.get("output_tokens"),
                    "cache_read": rd.get("cache_read_tokens"),
                    "cache_write": rd.get("cache_write_tokens"),
                    "reasoning": rd.get("reasoning_tokens"),
                    "cost_usd": rd.get("actual_cost_usd") or rd.get("estimated_cost_usd"),
                },
                replace=True,
            )
            n += 1
    return n


HARVESTERS = {
    "claude": harvest_claude,
    "codex": harvest_codex,
    "hermes": harvest_hermes,
    "opencode": harvest_opencode,
    "pi": harvest_pi,
}


def harvest(conn: sqlite3.Connection, only: str | Iterable[str] | None = None) -> int:
    """Harvest local session logs into `usage`. Returns total records written/updated."""
    cutoff = time.time() - BACKFILL_S
    if isinstance(only, str):
        only_set = {only}
    elif only is not None:
        only_set = set(only)
    else:
        only_set = None

    total = 0
    breakdown: dict[str, int | str] = {}
    for name, fn in HARVESTERS.items():
        if only_set is not None and name not in only_set:
            continue
        try:
            with tx(conn):
                cnt = int(fn(conn, cutoff) or 0)
            breakdown[name] = cnt
            total += cnt
        except Exception as exc:  # one broken source must not stop the rest
            breakdown[name] = f"error: {exc}"
    kv_set(conn, "_last_harvest", {"ts": time.time(), "total": total, "sources": breakdown})
    return total


def _is_disk_harvested(harness: str) -> bool:
    try:
        from agentboard.harnesses.registry import get_adapter
        adapter = get_adapter(harness)
        if adapter is not None:
            return bool(getattr(adapter, "harvested", False))
    except Exception:
        pass
    return harness in ("claude", "opencode", "hermes")


def _extract_usage_dict(res: Any) -> dict[str, Any]:
    if isinstance(res, dict):
        return res
    if hasattr(res, "usage") and callable(res.usage):
        return dict(res.usage() or {})
    return {
        "input": getattr(res, "input", 0) or 0,
        "output": getattr(res, "output", 0) or 0,
        "cache_read": getattr(res, "cache_read", 0) or 0,
        "cache_write": getattr(res, "cache_write", 0) or 0,
        "reasoning": getattr(res, "reasoning", 0) or 0,
        "cost_usd": getattr(res, "cost_usd", None),
    }


def record_run_usage(
    conn: sqlite3.Connection,
    run_id: int | str,
    harness: str,
    bucket: str | None,
    model: str | None,
    task_id: str | None,
    res: Any,
    force: bool = False,
) -> None:
    """Record usage directly from a completed run result when not already disk-harvested."""
    if not force and _is_disk_harvested(harness) and harness != "pi":
        return
    u = _extract_usage_dict(res)
    if not any((u.get("input"), u.get("output"), u.get("cache_read"), u.get("cache_write"))):
        return
    with tx(conn):
        _put(
            conn,
            "run",
            str(run_id),
            time.time(),
            harness or "",
            bucket or "",
            model or "",
            u,
            task_id=task_id,
            replace=True,
        )


# ---------------------------------------------------------------- provider plan guards
def claude_plan_pct() -> dict[str, Any] | None:
    """Claude subscription utilization: {'five_hour', 'seven_day', 'five_hour_resets', 'seven_day_resets'} or None."""
    now = time.time()
    if _PLAN["data"] is not None and now - _PLAN["ts"] < PLAN_TTL_S:
        return _PLAN["data"]
    cred_path = _home() / ".claude" / ".credentials.json"
    if not cred_path.exists() or (_PLAN["data"] is None and now - _PLAN.get("tried", 0.0) < 30.0):
        return _PLAN["data"]
    _PLAN["tried"] = now
    try:
        cred = json.loads(cred_path.read_text(encoding="utf-8"))
        tok = cred["claudeAiOauth"]["accessToken"]
        req = urllib.request.Request(
            "https://api.anthropic.com/api/oauth/usage",
            headers={
                "Authorization": "Bearer " + tok,
                "anthropic-beta": "oauth-2025-04-20",
                "User-Agent": "agentboard",
            },
        )
        j = json.loads(urllib.request.urlopen(req, timeout=15).read().decode("utf-8"))
        _PLAN["data"] = {
            "five_hour": float(j["five_hour"]["utilization"]),
            "seven_day": float(j["seven_day"]["utilization"]),
            "five_hour_resets": j["five_hour"].get("resets_at"),
            "seven_day_resets": j["seven_day"].get("resets_at"),
        }
        _PLAN["ts"] = _PLAN["fetched"] = now
    except Exception:
        if _PLAN["data"] is not None and now - _PLAN["ts"] > PLAN_STALE_S:
            _PLAN["data"] = None
        elif _PLAN["data"] is not None:
            _PLAN["ts"] = now - PLAN_TTL_S + 30.0
    return _PLAN["data"]


_DEFAULT_CLAUDE_PLAN_PCT = claude_plan_pct


def parse_agy_usage(raw: str | dict[str, Any]) -> dict[str, dict[str, Any]] | None:
    """Parse `agy -p /usage --output-format json` into `{'agy-gemini': ..., 'agy-claude-gpt': ...}`."""
    doc: dict[str, Any] | None = None
    if isinstance(raw, dict):
        doc = raw
    elif isinstance(raw, str):
        s = raw.strip()
        if s:
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    doc = parsed
            except ValueError:
                for line in s.splitlines():
                    line = line.strip()
                    if line.startswith("{"):
                        try:
                            parsed = json.loads(line)
                            if isinstance(parsed, dict) and ("command" in parsed or "groups" in parsed):
                                doc = parsed
                        except ValueError:
                            continue
    if not isinstance(doc, dict):
        return None
    cmd = doc.get("command")
    data = cmd.get("data") if isinstance(cmd, dict) else doc.get("data")
    groups = data.get("groups") if isinstance(data, dict) else doc.get("groups")
    if not isinstance(groups, list):
        return None

    out: dict[str, dict[str, Any]] = {}
    for grp in groups:
        if not isinstance(grp, dict):
            continue
        gname = str(grp.get("name") or "").lower()
        buckets = grp.get("buckets")
        if not isinstance(buckets, list):
            continue
        if any(k in gname for k in ("claude", "gpt", "3p")):
            bkey = "agy-claude-gpt"
        elif "gemini" in gname:
            bkey = "agy-gemini"
        else:
            ids = " ".join(str(b.get("id") or "").lower() for b in buckets if isinstance(b, dict))
            if "3p-" in ids:
                bkey = "agy-claude-gpt"
            elif "gemini-" in ids:
                bkey = "agy-gemini"
            else:
                continue

        entry: dict[str, Any] = {}
        for b in buckets:
            if not isinstance(b, dict):
                continue
            rem_raw = b.get("remaining_fraction")
            if rem_raw is None:
                continue
            try:
                rem = max(0.0, min(1.0, float(rem_raw)))
            except (TypeError, ValueError):
                continue
            used_pct = round((1.0 - rem) * 100.0, 2)
            reset_raw = b.get("reset_time")
            reset_ts = _iso(reset_raw)
            reset_val = str(reset_raw) if (reset_raw and reset_ts is not None and reset_ts > 86400.0) else None
            win = str(b.get("window") or "").lower()
            bid = str(b.get("id") or "").lower()
            if win == "5h" or bid.endswith("-5h"):
                entry["five_hour"] = used_pct
                entry["five_hour_resets"] = reset_val
            elif win in ("weekly", "7d") or bid.endswith("-weekly"):
                entry["seven_day"] = used_pct
                entry["seven_day_resets"] = reset_val
        if entry:
            out[bkey] = entry
    return out or None


def agy_plan_pct() -> dict[str, dict[str, Any]] | None:
    """Antigravity CLI quota utilization per bucket via `agy -p /usage --output-format json` (0 tokens)."""
    now = time.time()
    if _AGY["data"] is not None and now - _AGY["ts"] < PLAN_TTL_S:
        return _AGY["data"]
    if not shutil.which("agy") or (_AGY["data"] is None and now - _AGY.get("tried", 0.0) < 30.0):
        return _AGY["data"]
    _AGY["tried"] = now
    try:
        env = {**os.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "1"}
        proc = subprocess.run(
            ["agy", "-p", "/usage", "--output-format", "json"],
            capture_output=True,
            text=True,
            timeout=15,
            stdin=subprocess.DEVNULL,
            env=env,
        )
        parsed = parse_agy_usage(proc.stdout) if proc.returncode == 0 else None
        if parsed is None:
            raise ValueError("empty or unparseable agy /usage output")
        _AGY["data"] = parsed
        _AGY["ts"] = _AGY["fetched"] = now
    except Exception:
        if _AGY["data"] is not None and now - _AGY["ts"] > PLAN_STALE_S:
            _AGY["data"] = None
        elif _AGY["data"] is not None:
            _AGY["ts"] = now - PLAN_TTL_S + 30.0
    return _AGY["data"]


_DEFAULT_AGY_PLAN_PCT = agy_plan_pct


def opencode_go_usage() -> dict[str, Any] | None:
    """OpenCode Go allowance: {'rolling'|'weekly'|'monthly': {'percent', 'limited', 'resets_at'}} or None."""
    now = time.time()
    if _GO["data"] is not None and now - _GO["ts"] < PLAN_TTL_S:
        return _GO["data"]
    if _GO["data"] is None and now - _GO["tried"] < 30.0:
        return None
    _GO["tried"] = now
    try:
        cp = Path(os.environ.get("AB_OPENCODE_CRED") or _home() / ".local/share/opencode-console/credential.json")
        cred = json.loads(cp.read_text(encoding="utf-8"))
        base = cred.get("server") or "https://opencode.ai/console"
        origin = "/".join(base.split("/")[:3])
        req = urllib.request.Request(
            origin + "/zen/go/v1/usage",
            headers={
                "Authorization": "Bearer " + cred["access"],
                "x-opencode-org-id": cred["orgID"],
                "User-Agent": "agentboard/2.0",
            },
        )
        j = json.loads(urllib.request.urlopen(req, timeout=15).read().decode("utf-8"))["usage"]
        _GO["data"] = {
            k: {
                "percent": float(j[k]["percent"]),
                "limited": j[k].get("status") == "rate-limited",
                "resets_at": _parse_reset_ts(j[k].get("resetsAt"), now),
            }
            for k, _, _ in GO_WINDOWS
        }
        _GO["ts"] = now
    except Exception:
        if _GO["data"] is not None and now - _GO["ts"] > PLAN_STALE_S:
            _GO["data"] = None
        elif _GO["data"] is not None:
            _GO["ts"] = now - PLAN_TTL_S + 30.0
    return _GO["data"]


def go_windows(cap: dict[str, Any], now: float | None = None) -> list[dict[str, Any]]:
    d = opencode_go_usage()
    if not d:
        return []
    now = now if now is not None else time.time()
    mp = cap.get("max_pct") or {}
    return [
        {
            "name": nm,
            "used": d[k]["percent"],
            "window_s": w_s,
            "resets_at": d[k]["resets_at"],
            "max_pct": float(mp.get(nm, 100.0)),
            "lead_h": float(cap.get("pace_lead_h") or 0.0),
            "hard_pace": cap.get("pace_lead_h") is not None,
        }
        for k, nm, w_s in GO_WINDOWS
    ]


def go_reason(cap: dict[str, Any]) -> str | None:
    d = opencode_go_usage()
    if not d:
        return None
    mp = cap.get("max_pct") or {}
    for k, nm, _ in GO_WINDOWS:
        lim = float(mp.get(nm, 100.0))
        if d[k]["limited"] or d[k]["percent"] >= lim:
            reset_str = time.strftime("%m-%d %H:%M", time.localtime(d[k]["resets_at"]))
            return f"provider guard: opencode-go {nm} usage {d[k]['percent']:.0f}% >= {lim:.0f}% (resets {reset_str})"
    return None


def codex_rate_limits() -> list[dict[str, Any]] | None:
    """Newest `rate_limits` event in ~/.codex/sessions -> [{'name', 'used', 'window_s', 'resets_at'}] or None."""
    now = time.time()
    if _CODEX["data"] is not None and now - _CODEX["ts"] < 60.0:
        return _CODEX["data"]
    out = None
    files = sorted(glob.glob(str(_home() / ".codex" / "sessions" / "*" / "*" / "*" / "*.jsonl")), key=os.path.getmtime, reverse=True)
    for f in files[:5]:
        try:
            lines = Path(f).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if '"rate_limits"' not in line:
                continue
            try:
                j = json.loads(line)
            except ValueError:
                continue
            rl = (j.get("payload") or {}).get("rate_limits") or j.get("rate_limits")
            if not isinstance(rl, dict):
                continue
            out = [
                {
                    "name": k,
                    "used": float(w["used_percent"]),
                    "window_s": float(w["window_minutes"]) * 60.0,
                    "resets_at": float(w["resets_at"]),
                }
                for k in ("primary", "secondary")
                if isinstance(w := rl.get(k), dict) and w.get("resets_at")
            ]
            break
        if out:
            break
    _CODEX.update(ts=now, data=out)
    return out


_DEFAULT_CODEX_RATE_LIMITS = codex_rate_limits


def skip_7d(cap: dict[str, Any], now: float | None = None) -> bool:
    u = cap.get("ignore_7d_until")
    return u is not None and (now if now is not None else time.time()) < float(u)


def _quota_gating(conn: sqlite3.Connection) -> bool:
    return kv_get(conn, "cfg:gating") == "quota"


def effective_cap(conn: sqlite3.Connection, cap: dict[str, Any] | None) -> dict[str, Any] | None:
    if cap and _quota_gating(conn):
        return {k: v for k, v in cap.items() if k not in PACE_KEYS}
    return cap


def uses_plan(cap: dict[str, Any] | None) -> bool:
    if not cap:
        return False
    return any(cap.get(k) is not None for k in ("max_5h_pct", "max_7d_pct", "pace_7d_lead_h", "pace_lead_h"))


def persist_plan(conn: sqlite3.Connection, p: dict[str, Any] | None = None) -> None:
    data = p if p is not None else _PLAN["data"]
    if data is None:
        return
    t = _PLAN["fetched"] or time.time()
    if data == _PLAN.get("persisted_data") and t - _PLAN["persisted"] < PLAN_TTL_S:
        return
    kv_set(conn, "_plan", {"data": data, "ts": t})
    _PLAN["persisted"] = t
    _PLAN["persisted_data"] = dict(data)


def persist_agy_plan(conn: sqlite3.Connection, p: dict[str, dict[str, Any]] | None = None) -> None:
    data = p if p is not None else _AGY["data"]
    if data is None:
        return
    t = _AGY["fetched"] or time.time()
    if data == _AGY.get("persisted_data") and t - _AGY["persisted"] < PLAN_TTL_S:
        return
    kv_set(conn, "_agy_plan", {"data": data, "ts": t})
    _AGY["persisted"] = t
    _AGY["persisted_data"] = {k: dict(v) for k, v in data.items()}


def _has_agy_route(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT 1 FROM routes WHERE harness='agy' AND enabled=1 LIMIT 1").fetchone()
    return row is not None


def refresh_plan(conn: sqlite3.Connection) -> None:
    """Read provider plan/rate-limit utilization when configured and persist in `kv`."""
    caps = get_cfg(conn, "caps") or {}
    if claude_plan_pct is not _DEFAULT_CLAUDE_PLAN_PCT or any(
        uses_plan(c) for b, c in caps.items() if b not in AGY_BUCKETS
    ):
        p = claude_plan_pct()
        if p is not None:
            persist_plan(conn, p)
    if (
        agy_plan_pct is not _DEFAULT_AGY_PLAN_PCT
        or any(uses_plan(caps.get(b)) for b in AGY_BUCKETS)
        or _has_agy_route(conn)
    ):
        ap = agy_plan_pct()
        if ap is not None:
            persist_agy_plan(conn, ap)
    if codex_rate_limits is not _DEFAULT_CODEX_RATE_LIMITS or any((c or {}).get("pace_lead_h") is not None for c in caps.values()):
        cw = codex_rate_limits()
        if cw is not None:
            kv_set(conn, "_codex", {"data": cw, "ts": time.time()})


def stored_plan(conn: sqlite3.Connection) -> tuple[dict[str, Any] | None, float | None]:
    """Return `(plan_dict, age_seconds)` from `kv._plan` without touching the network."""
    j = kv_get(conn, "_plan")
    if not isinstance(j, dict):
        return None, None
    return j.get("data"), max(0.0, time.time() - float(j.get("ts") or 0.0))


def stored_agy_plan(conn: sqlite3.Connection) -> tuple[dict[str, dict[str, Any]] | None, float | None]:
    """Return `(agy_plan_by_bucket, age_seconds)` from `kv._agy_plan` without invoking `agy`."""
    j = kv_get(conn, "_agy_plan")
    if not isinstance(j, dict):
        return None, None
    data = j.get("data")
    if not isinstance(data, dict):
        return None, None
    return data, max(0.0, time.time() - float(j.get("ts") or 0.0))


def stored_codex(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]] | None, float | None]:
    j = kv_get(conn, "_codex")
    if not isinstance(j, dict):
        return None, None
    return j.get("data"), max(0.0, time.time() - float(j.get("ts") or 0.0))


def weekly_pace_pct(cap: dict[str, Any], p: dict[str, Any], now: float | None = None) -> float | None:
    if cap.get("pace_7d_lead_h") is None or not p.get("seven_day_resets") or skip_7d(cap, now):
        return None
    reset = _iso(p["seven_day_resets"])
    if reset is None:
        return None
    span = max(1.0, 7 * 86400.0 - float(cap["pace_7d_lead_h"]) * 3600.0)
    elapsed = (now if now is not None else time.time()) - (reset - 7 * 86400.0)
    return max(0.0, min(100.0, 100.0 * elapsed / span))


def plan_reason(cap: dict[str, Any] | None, p: dict[str, Any] | None) -> str | None:
    if not uses_plan(cap) or not p:
        return None
    assert cap is not None
    for k, field, label in (("max_5h_pct", "five_hour", "5h"), ("max_7d_pct", "seven_day", "weekly")):
        if k == "max_7d_pct" and skip_7d(cap):
            continue
        if cap.get(k) is not None and p.get(field) is not None and float(p[field]) >= float(cap[k]):
            return f"plan guard: {label} usage {float(p[field]):.0f}% >= {float(cap[k]):.0f}% (resets {p.get(field + '_resets')})"
    allowed = weekly_pace_pct(cap, p)
    if allowed is not None and p.get("seven_day") is not None and float(p["seven_day"]) >= allowed:
        return f"plan guard: weekly usage {float(p['seven_day']):.0f}% >= today's pace {allowed:.0f}% (resets {p.get('seven_day_resets')})"
    return None


def plan_status(cap: dict[str, Any] | None) -> str | None:
    if not uses_plan(cap):
        return None
    return plan_reason(cap, claude_plan_pct())


def pace_reason(cap: dict[str, Any] | None, windows: list[dict[str, Any]] | None, now: float | None = None) -> str | None:
    if not cap or cap.get("pace_lead_h") is None or not windows:
        return None
    now = now if now is not None else time.time()
    for w in windows:
        span = max(1.0, float(w["window_s"]) - float(cap["pace_lead_h"]) * 3600.0)
        allowed = max(0.0, min(100.0, 100.0 * (now - (float(w["resets_at"]) - float(w["window_s"]))) / span))
        if float(w["used"]) >= allowed:
            reset_iso = datetime.fromtimestamp(float(w["resets_at"])).isoformat(timespec="minutes")
            return (
                f"pace guard: {w['name']} window ({float(w['window_s']) / 86400.0:.1f} d) "
                f"used {float(w['used']):.0f}% >= pace {allowed:.1f}% (resets {reset_iso})"
            )
    return None


# ---------------------------------------------------------------- launch pacer & window totals
def window_totals(conn: sqlite3.Connection, bucket: str, window_s: float, now: float | None = None) -> dict[str, Any]:
    ref = time.time() if now is None else float(now)
    since = ref - float(window_s)
    r = conn.execute(
        "SELECT COUNT(*) AS calls, COALESCE(SUM(output),0) AS output, "
        "COALESCE(SUM(input+cache_write),0) AS fresh_in, COALESCE(SUM(cost_usd),0.0) AS cost_usd "
        "FROM usage WHERE bucket=? AND ts>=?",
        (bucket, since),
    ).fetchone()
    runs = conn.execute("SELECT COUNT(*) FROM runs WHERE bucket=? AND started_at>=?", (bucket, since)).fetchone()[0]
    return dict(r) | {"runs": int(runs)}


def pace_interval(conn: sqlite3.Connection) -> tuple[str, float]:
    raw = kv_get(conn, "pace_interval")
    if raw is None:
        raw = kv_get(conn, "cfg:pace_interval")
    if raw is not None:
        s = max(0.5, float(parse_dur(raw) or 600.0))
        return (str(raw) if isinstance(raw, str) else fmt_dur(s)), s
    poll = float(get_cfg(conn, "poll_s") or 5.0)
    if poll < float(DEFAULTS["poll_s"]):
        s = max(1.0, poll * 3.0)
        return fmt_dur(s), s
    return DEFAULT_PACE_INTERVAL, float(parse_dur(DEFAULT_PACE_INTERVAL) or 600.0)


def recent_run_cost(conn: sqlite3.Connection, bucket: str, now: float | None = None) -> float:
    since = (now or time.time()) - 7 * 86400.0
    rows = conn.execute(
        "SELECT SUM(output) AS o, SUM(input + cache_write) AS f, SUM(cost_usd) AS c "
        "FROM usage WHERE bucket=? AND ts>=? AND (task_id IS NOT NULL OR source='run') "
        "GROUP BY COALESCE(task_id, key) ORDER BY MAX(ts) DESC LIMIT 20",
        (bucket, since),
    ).fetchall()
    if not rows:
        tot = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(output),0) AS o, "
            "COALESCE(SUM(input+cache_write),0) AS f, COALESCE(SUM(cost_usd),0.0) AS c "
            "FROM usage WHERE bucket=? AND ts>=?",
            (bucket, since),
        ).fetchone()
        if not tot or not tot["n"]:
            return PRIOR_RUN_COST
        n_runs = conn.execute(
            "SELECT COUNT(*) FROM runs WHERE bucket=? AND started_at>=? AND ended_at IS NOT NULL",
            (bucket, since),
        ).fetchone()[0]
        div = max(1, int(n_runs)) if n_runs > 0 else int(tot["n"])
        cost = max(float(tot["c"] or 0.0) * PRIOR_RUN_COST, float(tot["o"] or 0.0) + 0.1 * float(tot["f"] or 0.0)) / div
        return cost if cost > 0 else PRIOR_RUN_COST
    costs = [max(float(r["c"] or 0.0) * PRIOR_RUN_COST, float(r["o"] or 0.0) + 0.1 * float(r["f"] or 0.0)) for r in rows]
    pos = [c for c in costs if c > 0]
    return (sum(pos) / len(pos)) if pos else PRIOR_RUN_COST


def _plan_to_windows(p: dict[str, Any], cap: dict[str, Any], now: float) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if p.get("five_hour") is not None:
        w_s = 5 * 3600.0
        out.append(
            {
                "name": "5h",
                "used": float(p["five_hour"]),
                "window_s": w_s,
                "resets_at": _parse_reset_ts(p.get("five_hour_resets"), now + w_s / 2.0),
                "max_pct": float(cap["max_5h_pct"]) if cap.get("max_5h_pct") is not None else 100.0,
                "lead_h": float(cap["pace_lead_h"]) if cap.get("pace_lead_h") is not None else 0.0,
                "hard_pace": cap.get("pace_lead_h") is not None,
            }
        )
    if p.get("seven_day") is not None and not skip_7d(cap, now):
        w_s = 7 * 86400.0
        lead_h = (
            float(cap["pace_7d_lead_h"])
            if cap.get("pace_7d_lead_h") is not None
            else float(cap["pace_lead_h"])
            if cap.get("pace_lead_h") is not None
            else 0.0
        )
        out.append(
            {
                "name": "7d",
                "used": float(p["seven_day"]),
                "window_s": w_s,
                "resets_at": _parse_reset_ts(p.get("seven_day_resets"), now + w_s / 2.0),
                "max_pct": float(cap["max_7d_pct"]) if cap.get("max_7d_pct") is not None else 100.0,
                "lead_h": lead_h,
                "hard_pace": cap.get("pace_7d_lead_h") is not None or cap.get("pace_lead_h") is not None,
            }
        )
    return out


def _resolve_agy_bucket_plan(
    conn: sqlite3.Connection,
    bucket: str,
    cap: dict[str, Any],
    plan: Any,
) -> dict[str, Any] | None:
    if plan is _LIVE:
        ap = None
        if agy_plan_pct is not _DEFAULT_AGY_PLAN_PCT or uses_plan(cap):
            ap = agy_plan_pct()
        if ap is None:
            raw, age = stored_agy_plan(conn)
            if raw and (age is None or age <= PLAN_STALE_S):
                ap = raw
        if isinstance(ap, dict):
            bp = ap.get(bucket)
            return bp if isinstance(bp, dict) else None
        return None
    if isinstance(plan, dict):
        if bucket in plan and isinstance(plan[bucket], dict):
            return plan[bucket]
        return plan
    return None


def provider_windows(
    conn: sqlite3.Connection,
    bucket: str,
    cap: dict[str, Any] | None = None,
    plan: Any = _LIVE,
    now: float | None = None,
) -> list[dict[str, Any]]:
    now = now if now is not None else time.time()
    cap = cap if cap is not None else ((get_cfg(conn, "caps") or {}).get(bucket) or {})
    if cap.get("provider") == "opencode-go":
        return go_windows(cap, now)
    if bucket == "claude-sub":
        p = None
        if plan is _LIVE:
            if claude_plan_pct is not _DEFAULT_CLAUDE_PLAN_PCT or uses_plan(cap):
                p = claude_plan_pct()
            if p is None:
                raw, age = stored_plan(conn)
                if raw and (age is None or age <= PLAN_STALE_S):
                    p = raw
        else:
            p = plan
        return _plan_to_windows(p, cap, now) if isinstance(p, dict) else []
    if bucket in AGY_BUCKETS:
        bp = _resolve_agy_bucket_plan(conn, bucket, cap, plan)
        return _plan_to_windows(bp, cap, now) if isinstance(bp, dict) else []
    if bucket == "openai-codex":
        wins = None
        if plan is _LIVE and (codex_rate_limits is not _DEFAULT_CODEX_RATE_LIMITS or cap.get("pace_lead_h") is not None):
            wins = codex_rate_limits()
        if wins is None:
            raw, age = stored_codex(conn)
            if raw and (age is None or age <= PLAN_STALE_S):
                wins = raw
        if not wins:
            return []
        lead_h = float(cap["pace_lead_h"]) if cap.get("pace_lead_h") is not None else 0.0
        return [
            {
                "name": w["name"],
                "used": float(w["used"]),
                "window_s": float(w["window_s"]),
                "resets_at": _parse_reset_ts(w.get("resets_at"), now + float(w["window_s"]) / 2.0),
                "max_pct": 100.0,
                "lead_h": lead_h,
                "hard_pace": cap.get("pace_lead_h") is not None,
            }
            for w in wins
        ]
    return []


def pace_budget_for_windows(
    conn: sqlite3.Connection,
    bucket: str,
    windows: list[dict[str, Any]],
    interval_s: float,
    now: float | None = None,
) -> tuple[int, str]:
    now = now if now is not None else time.time()
    run_cost = recent_run_cost(conn, bucket, now)
    cost_ratio = max(0.05, run_cost / PRIOR_RUN_COST)
    evals: list[dict[str, Any]] = []
    for w in windows:
        used = float(w["used"])
        window_s = max(1.0, float(w["window_s"]))
        max_pct = float(w.get("max_pct") or 100.0)
        lead_s = float(w.get("lead_h") or 0.0) * 3600.0
        span = max(1.0, window_s - lead_s)
        resets_at = float(w.get("resets_at") or (now + window_s / 2.0))
        start = resets_at - window_s
        end_at = start + span
        if resets_at <= now:
            elapsed, rem_time = span, max(60.0, float(interval_s))
        else:
            elapsed = max(0.0, min(span, now - start))
            rem_time = max(60.0, end_at - now)
        pace_now = max_pct * (elapsed / span)
        if used >= max_pct or (w.get("hard_pace") and used >= pace_now):
            det = f"pace {w['name']}: {used:.0f}% >= {pace_now:.0f}% pace" if used < max_pct else f"pace {w['name']}: {used:.0f}% >= {max_pct:.0f}%"
            return 0, det
        eff_int_s = max(float(interval_s), 600.0) if window_s >= 3600.0 else float(interval_s)
        target_dt = min(rem_time, max(eff_int_s, span / 14.0))
        pace_target = min(max_pct, pace_now + max_pct * (target_dt / span))
        rem_pct = pace_target - used
        if rem_pct > 0:
            pct_per_s = rem_pct / target_dt
        else:
            pct_per_s = (max(0.0, max_pct - used) / rem_time) * (pace_now / max(used, 1.0))
        allowed_pct = pct_per_s * eff_int_s
        window_std_runs = max(1.0, (window_s / 3600.0) * BASE_RUNS_PER_H)
        pct_per_run = (100.0 / window_std_runs) * cost_ratio
        raw_runs = allowed_pct / max(1e-6, pct_per_run)
        weight = 0.7 if window_s >= 7 * 86400 else 0.3
        evals.append(
            {
                "raw": raw_runs,
                "above": used > pace_now + 1e-6,
                "weight": weight,
                "det": f"pace {w['name']}: {used:.0f}% vs {pace_now:.0f}% pace",
            }
        )
    if not evals:
        return 1, "pace"
    if any(e["above"] for e in evals):
        chosen = min(evals, key=lambda e: e["raw"])
        return max(1, int(round(chosen["raw"]))), chosen["det"]
    tot_w = sum(e["weight"] for e in evals)
    combined = sum(e["raw"] * e["weight"] for e in evals) / (tot_w or 1.0)
    chosen = max(evals, key=lambda e: e["weight"])
    return max(1, int(round(combined))), chosen["det"]


def _load_pacer(conn: sqlite3.Connection) -> dict[str, Any]:
    val = kv_get(conn, "_pacer")
    return val if isinstance(val, dict) else {}


def _save_pacer(conn: sqlite3.Connection, state: dict[str, Any]) -> None:
    kv_set(conn, "_pacer", state)


def _bucket_in_limit(conn: sqlite3.Connection, bucket: str, now: float) -> bool:
    row = conn.execute(
        "SELECT 1 FROM routes WHERE bucket=? AND health_state IN ('cooldown', 'degraded') "
        "AND (cooldown_until IS NULL OR cooldown_until > ?) LIMIT 1",
        (bucket, now),
    ).fetchone()
    return row is not None


def pacer_tick(conn: sqlite3.Connection, now: float | None = None) -> None:
    """Advance completed AIMD intervals (+1 budget per clean interval with activity)."""
    now = now if now is not None else time.time()
    _, interval_s = pace_interval(conn)
    state = _load_pacer(conn)
    if not state:
        return
    caps = get_cfg(conn, "caps") or {}
    changed = False
    for bucket, st in list(state.items()):
        ws = float(st.get("window_start") or 0.0)
        if ws <= 0 or now - ws < interval_s:
            continue
        runs_in_win = conn.execute(
            "SELECT COUNT(*) FROM runs WHERE bucket=? AND started_at>=?",
            (bucket, ws),
        ).fetchone()[0]
        had_limit = float(st.get("halved_at") or 0.0) >= ws or _bucket_in_limit(conn, bucket, now)
        if runs_in_win > 0 and not had_limit:
            b = max(1, int(st.get("budget") or 1)) + 1
            max_r = (caps.get(bucket) or {}).get("max_runs")
            if max_r is not None:
                b = min(b, max(1, int(float(max_r))))
            st["budget"] = b
        st["window_start"] = now
        changed = True
    if changed:
        _save_pacer(conn, state)


def pacer_on_spawn(conn: sqlite3.Connection, bucket: str | None, now: float | None = None) -> None:
    """Record a launch on `bucket` in the AIMD pacer state."""
    if not bucket:
        return
    now = now if now is not None else time.time()
    state = _load_pacer(conn)
    st = state.setdefault(bucket, {"budget": 1, "window_start": now})
    if not st.get("window_start"):
        st["window_start"] = now
    _save_pacer(conn, state)


def pacer_on_limit(conn: sqlite3.Connection, bucket: str | None, now: float | None = None) -> int:
    """Halve the AIMD launch budget for `bucket` on quota/rate-limit hit."""
    if not bucket:
        return 1
    now = now if now is not None else time.time()
    state = _load_pacer(conn)
    st = state.setdefault(bucket, {"budget": 1, "window_start": now})
    old = max(1, int(st.get("budget") or 1))
    st["budget"] = max(1, old // 2)
    st["window_start"] = now
    st["halved_at"] = now
    _save_pacer(conn, state)
    return int(st["budget"])


def launch_budget(
    conn: sqlite3.Connection,
    bucket: str,
    plan: Any = _LIVE,
    now: float | None = None,
    pacer_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = now if now is not None else time.time()
    interval_str, interval_s = pace_interval(conn)
    if _quota_gating(conn):
        return {
            "budget": 10**6,
            "why": "quota",
            "interval": interval_str,
            "interval_s": interval_s,
            "used_in_interval": 0,
            "remaining": 10**6,
            "detail": "quota gating: % caps and provider limits only",
        }
    cap = (get_cfg(conn, "caps") or {}).get(bucket) or {}
    pstate = pacer_state if pacer_state is not None else _load_pacer(conn)
    st = pstate.get(bucket) or {}
    windows = provider_windows(conn, bucket, cap, plan=plan, now=now)
    if windows:
        budget, detail = pace_budget_for_windows(conn, bucket, windows, interval_s, now=now)
        why = "pace"
    else:
        b = max(1, int(st.get("budget") or 1))
        ws = float(st.get("window_start") or 0.0)
        if ws > 0 and now - ws >= interval_s:
            runs_prev = conn.execute(
                "SELECT COUNT(*) FROM runs WHERE bucket=? AND started_at>=? AND started_at<?",
                (bucket, ws, ws + interval_s),
            ).fetchone()[0]
            had_limit = float(st.get("halved_at") or 0.0) >= ws
            if runs_prev > 0 and not had_limit:
                b += 1
        budget = b
        why = "aimd"
        detail = f"AIMD {budget}/{interval_str}"

    if cap.get("max_runs") is not None:
        max_r = max(0, int(float(cap["max_runs"])))
        cap_win_s = parse_dur(cap.get("window") or "5h") or 18000.0
        runs_cap = conn.execute(
            "SELECT COUNT(*) FROM runs WHERE bucket=? AND started_at>=?",
            (bucket, now - cap_win_s),
        ).fetchone()[0]
        if budget >= max_r or runs_cap >= max_r:
            budget = min(budget, max_r)
            why = "cap"
            detail = f"cap max_runs={max_r}/{cap.get('window', '5h')} ({runs_cap}/{max_r})"
    else:
        for k, field in (("max_output", "output"), ("max_cost", "cost_usd"), ("max_calls", "calls")):
            if cap.get(k) is not None:
                cap_win_s = parse_dur(cap.get("window") or "5h") or 18000.0
                t = window_totals(conn, bucket, cap_win_s, now=now)
                if t[field] >= float(cap[k]):
                    budget = 0
                    why = "cap"
                    detail = f"cap {k}={cap[k]} reached"
                    break

    ws = float(st.get("window_start") or 0.0)
    if ws <= 0:
        since_ts = now - interval_s
    elif now - ws < interval_s:
        since_ts = ws
    else:
        since_ts = ws + int((now - ws) // interval_s) * interval_s
    used_in_interval = conn.execute(
        "SELECT COUNT(*) FROM runs WHERE bucket=? AND started_at>=?",
        (bucket, since_ts),
    ).fetchone()[0]
    return {
        "budget": budget,
        "why": why,
        "interval": interval_str,
        "interval_s": interval_s,
        "used_in_interval": int(used_in_interval),
        "remaining": max(0, budget - int(used_in_interval)),
        "detail": detail,
    }


def cap_status(conn: sqlite3.Connection, bucket: str | None, plan: Any = _LIVE) -> str | None:
    """Return None if `bucket` is under its soft/provider cap, else a human-readable reason."""
    if not bucket:
        return None
    cap = effective_cap(conn, (get_cfg(conn, "caps") or {}).get(bucket))
    if not cap:
        return None
    if bucket in AGY_BUCKETS:
        bp = _resolve_agy_bucket_plan(conn, bucket, cap, plan)
        r = plan_reason(cap, bp)
        if r:
            return r
    else:
        r = plan_status(cap) if plan is _LIVE else plan_reason(cap, plan)
        if r:
            return r
    if cap.get("provider") == "opencode-go":
        r = go_reason(cap)
        if r:
            return r
    if bucket == "openai-codex" and cap.get("pace_lead_h") is not None:
        cw = codex_rate_limits() if plan is _LIVE else stored_codex(conn)[0]
        r = pace_reason(cap, cw)
        if r:
            return r
    w = parse_dur(cap.get("window") or "5h") or 18000.0
    t = window_totals(conn, bucket, w)
    for k, field in (("max_output", "output"), ("max_cost", "cost_usd"), ("max_runs", "runs"), ("max_calls", "calls")):
        if cap.get(k) is not None and t[field] >= float(cap[k]):
            return f"soft cap {k}={cap[k]} reached in the last {cap.get('window', '5h')} ({field}={t[field]:.0f})"
    for dur, lim in (cap.get("windows") or {}).items():
        dur_s = parse_dur(dur)
        if dur_s:
            spent = window_totals(conn, bucket, dur_s)["cost_usd"]
            if spent >= float(lim):
                return f"soft cap windows[{dur}]={lim} reached (cost_usd={spent:.4f})"
    return None


def pacer_status(conn: sqlite3.Connection, bucket: str | None, plan: Any = _LIVE, now: float | None = None) -> str | None:
    """Return None if `bucket` has remaining launch budget in the current interval, else a reason."""
    if not bucket or kv_get(conn, "cfg:pacer") is False or _quota_gating(conn):
        return None
    info = launch_budget(conn, bucket, plan=plan, now=now)
    if info["used_in_interval"] >= info["budget"]:
        return f"pacer: {info['used_in_interval']}/{info['budget']} runs in {info['interval']} ({info['why']})"
    return None


def buckets_report(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Per-bucket usage in 5h/24h/7d, cooldown/limit state, cap status, and launch budget."""
    now = time.time()
    caps = get_cfg(conn, "caps") or {}
    pstate = _load_pacer(conn)
    since = now - 7 * 86400.0
    names = {r[0] for r in conn.execute("SELECT DISTINCT bucket FROM usage WHERE ts >= ?", (since,))}
    names |= {r[0] for r in conn.execute("SELECT DISTINCT bucket FROM runs WHERE bucket IS NOT NULL AND started_at >= ?", (since,))}
    names |= {r[0] for r in conn.execute("SELECT DISTINCT bucket FROM routes WHERE bucket != ''")}
    names |= set(caps) | set(pstate)
    if claude_plan_pct is not _DEFAULT_CLAUDE_PLAN_PCT or stored_plan(conn)[0]:
        names.add("claude-sub")
    agy_stored = stored_agy_plan(conn)[0]
    if isinstance(agy_stored, dict):
        names |= {k for k in agy_stored if k in AGY_BUCKETS}
    elif agy_plan_pct is not _DEFAULT_AGY_PLAN_PCT:
        ap = agy_plan_pct()
        if isinstance(ap, dict):
            names |= {k for k in ap if k in AGY_BUCKETS}

    cooldowns: dict[str, dict[str, Any]] = {}
    for r in conn.execute(
        "SELECT bucket, health_state, cooldown_until, cooldown_reason FROM routes "
        "WHERE bucket != '' AND health_state IN ('cooldown', 'degraded') "
        "AND (cooldown_until IS NULL OR cooldown_until > ?)",
        (now,),
    ):
        cooldowns[r["bucket"]] = {
            "kind": r["health_state"],
            "until": r["cooldown_until"],
            "reason": r["cooldown_reason"],
        }

    out: list[dict[str, Any]] = []
    for b in sorted(n for n in names if n):
        row: dict[str, Any] = {"bucket": b}
        for label, w in (("5h", 5 * 3600.0), ("24h", 86400.0), ("7d", 7 * 86400.0)):
            row[label] = window_totals(conn, b, w, now=now)
        row["limit"] = cooldowns.get(b)
        row["cap"] = caps.get(b)
        row["cap_hit"] = cap_status(conn, b)
        pinfo = launch_budget(conn, b, pacer_state=pstate, now=now)
        row["launch_budget"] = pinfo["budget"]
        row["budget_why"] = pinfo["why"]
        row["pacer"] = pinfo
        out.append(row)
    return out


def usage_summary(
    conn: sqlite3.Connection,
    *,
    by: str = "bucket",
    since_s: float | None = None,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """Aggregate usage rows grouped by `bucket`, `harness`, `model`, `source`, or `task_id`."""
    allowed = {"bucket": "bucket", "harness": "harness", "model": "model", "source": "source", "task_id": "task_id"}
    if by not in allowed:
        raise ValueError(f"bad `by` key {by!r}; expected one of {tuple(allowed)}")
    col = allowed[by]
    clauses: list[str] = []
    args: list[Any] = []
    if since_s is not None:
        clauses.append("ts >= ?")
        args.append(time.time() - float(since_s))
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = (
        f"SELECT COALESCE(NULLIF({col}, ''), '-') AS key, COUNT(*) AS calls, "
        "COALESCE(SUM(input), 0) AS input, COALESCE(SUM(output), 0) AS output, "
        "COALESCE(SUM(cache_read), 0) AS cache_read, COALESCE(SUM(cache_write), 0) AS cache_write, "
        "COALESCE(SUM(reasoning), 0) AS reasoning, SUM(cost_usd) AS cost_usd "
        f"FROM usage {where} GROUP BY COALESCE(NULLIF({col}, ''), '-') "
        "ORDER BY COALESCE(SUM(output), 0) DESC, calls DESC LIMIT ?"
    )
    args.append(int(limit))
    rows = conn.execute(sql, args).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d[by] = d["key"]
        d["tokens"] = d["input"] + d["output"] + d["cache_read"] + d["cache_write"]
        out.append(d)
    return out


def all_window_totals(conn: sqlite3.Connection, now: float | None = None) -> dict[str, dict[str, Any]]:
    """Return `{bucket: {'5h'|'24h'|'7d': window_totals-shaped dict}}` in two queries."""
    now = now if now is not None else time.time()
    wins = (("5h", 5 * 3600.0), ("24h", 86400.0), ("7d", 7 * 86400.0))
    cols = ", ".join(
        f"SUM(ts>={now - w}) c{i}, COALESCE(SUM(CASE WHEN ts>={now - w} THEN output END),0) o{i}, "
        f"COALESCE(SUM(CASE WHEN ts>={now - w} THEN input+cache_write END),0) f{i}, "
        f"COALESCE(SUM(CASE WHEN ts>={now - w} THEN cost_usd END),0.0) d{i}"
        for i, (_, w) in enumerate(wins)
    )
    out: dict[str, dict[str, Any]] = {}
    for r in conn.execute(f"SELECT bucket, {cols} FROM usage WHERE ts>=? AND bucket!='' GROUP BY bucket", (now - 7 * 86400.0,)):
        out[r["bucket"]] = {
            lab: {"calls": r[f"c{i}"] or 0, "output": r[f"o{i}"], "fresh_in": r[f"f{i}"], "cost_usd": r[f"d{i}"], "runs": 0}
            for i, (lab, _) in enumerate(wins)
        }
    runs_cols = ", ".join(f"SUM(started_at>={now - w}) r{i}" for i, (_, w) in enumerate(wins))
    for r in conn.execute(
        f"SELECT bucket, {runs_cols} FROM runs WHERE started_at>=? AND bucket IS NOT NULL AND bucket!='' GROUP BY bucket",
        (now - 7 * 86400.0,),
    ):
        b = out.setdefault(
            r["bucket"],
            {lab: {"calls": 0, "output": 0, "fresh_in": 0, "cost_usd": 0.0, "runs": 0} for lab, _ in wins},
        )
        for i, (lab, _) in enumerate(wins):
            b[lab]["runs"] = r[f"r{i}"] or 0
    return out
