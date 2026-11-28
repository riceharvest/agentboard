"""Compact prior mining over v2 runs, outcomes, reviews, and optional log tails."""
from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import Counter, defaultdict
from typing import Any

from agentboard.core.db import kv_get, kv_set, now as db_now
from agentboard.core.hygiene import strip_text
from agentboard.routing.outcomes import DONE_OUTCOMES, classify_runs

_ERR_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    ("venv_no_module", re.compile(r"No module named ['\"]?([A-Za-z0-9_.-]+)"), "Missing Python module `{arg}` — verify active virtualenv and PYTHONPATH before running."),
    ("gateway_down", re.compile(r"Gateway (?:connection timed out|starting: deadline|did not answer)"), "Local/harness gateway timed out starting — verify daemon health before retrying."),
    ("gateway_lost", re.compile(r"Gateway disconnected"), "Harness gateway disconnected mid-run — ensure clean session isolation and retry."),
    ("rate_limit", re.compile(r"(?:HTTP 429|usage limit|5-hour limit|quota reached|rate limit)", re.I), "Provider rate limit encountered — keep prompts lean and avoid tight retry loops."),
    ("credits_depleted", re.compile(r"(?:HTTP 402|CreditsDepleted)", re.I), "Provider credits depleted — route to an alternate bucket/provider."),
    ("resource_lock_busy", re.compile(r"(?:lock held|device.*busy|queued behind|waiting for .*lock)", re.I), "Resource contention observed — declare required `resources` on the task so the runner holds pre-launch."),
    ("oom", re.compile(r"(?:CUDA out of memory|OutOfMemoryError|\bOOM\b)", re.I), "Out-of-memory failure — reduce batch/concurrency or free host/accelerator memory first."),
    ("dirty_worktree", re.compile(r"(?:uncommitted edits|untracked or modified files|worktree.*dirty)", re.I), "Dirty git worktree blocked completion — commit or clean working tree changes before `ab task done`."),
    ("permission_or_auth", re.compile(r"(?:PermissionError|API key has expired|\bunauthorized\b|\b401\b)", re.I), "Authentication/permission failure — check credentials and file permissions."),
    ("timeout_or_stall", re.compile(r"(?:no sign of life|timed out|TimeoutError|deadline)", re.I), "Run stalled or timed out — break large tasks into smaller atomic steps."),
    ("file_not_found", re.compile(r"FileNotFoundError:", re.I), "Missing file path error — verify relative paths against task `workdir` before executing."),
    ("assertion_failed", re.compile(r"AssertionError", re.I), "Test/assertion failure — run the target test suite directly before completing."),
]
_LOCK_WORDS = ("lock", "busy", "gpu", "xpu", "held by", "queued behind", "slot", "resource")


def _review_verdict(result: str | None) -> str:
    u = (result or "").strip().upper()[:140]
    if not u:
        return "OTHER"
    if re.search(r"\bFAIL\b", u):
        return "FAIL"
    if re.search(r"\bWEAKER\b", u):
        return "WEAKER"
    if re.search(r"\bPASS\b", u):
        return "PASS"
    return "OTHER"


def _is_lock_park(detail: str | None, park_json: str | None) -> bool:
    txt = ((detail or "") + " " + (park_json or "")).lower()
    return any(w in txt for w in _LOCK_WORDS)


def _scan_tail(path: str | None, max_bytes: int = 24576) -> str:
    if not path or not os.path.isfile(path):
        return ""
    try:
        sz = os.path.getsize(path)
        with open(path, "rb") as f:
            if sz > max_bytes:
                f.seek(sz - max_bytes)
            return f.read(max_bytes).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _extract_errors(text: str) -> list[str]:
    hits: list[str] = []
    if not text:
        return hits
    for name, pat, _ in _ERR_PATTERNS:
        m = pat.search(text)
        if m:
            if name == "venv_no_module" and m.lastindex:
                hits.append(f"venv_no_module:{m.group(1)}")
            else:
                hits.append(name)
    return hits


def _format_error_pitfall(err_code: str, cnt: int) -> str:
    base, _, arg = err_code.partition(":")
    for name, _, template in _ERR_PATTERNS:
        if name == base:
            msg = template.format(arg=arg or "unknown")
            cleaned, _ = strip_text(f"{msg} ({cnt}x)")
            return cleaned or ""
    cleaned, _ = strip_text(f"Recurring error `{err_code}` ({cnt}x) — check preconditions before starting.")
    return cleaned or ""


def mine(
    conn: sqlite3.Connection,
    *,
    since_s: float | None = None,
    project: str | None = None,
    scan_logs: bool = True,
    max_logs: int = 100,
    t: float | None = None,
) -> dict[str, Any]:
    """Mine runs, tasks, reviews, and optional log tails into structured stats and compact priors."""
    ref_t = db_now() if t is None else float(t)
    cutoff = ref_t - float(since_s) if since_s else 0.0
    runs, accepted_map = classify_runs(conn, project=project)

    # Review verdicts linked back to target tasks (structured counts only; no raw prose bleed).
    reviews_by_target: dict[str, str] = {}
    review_counts: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    task_meta: dict[str, tuple[str, str]] = {}
    t_sql = "SELECT id, project, type, status, labels, result FROM tasks"
    t_args: list[Any] = []
    if project is not None:
        t_sql += " WHERE project=?"
        t_args.append(project)
    for k in conn.execute(t_sql, t_args):
        task_meta[k["id"]] = (k["project"] or "default", k["type"] or "code")

    verdict_totals: Counter[str] = Counter()
    for k in conn.execute(t_sql, t_args):
        if k["status"] != "done":
            continue
        try:
            lb = json.loads(k["labels"] or "{}")
            if not isinstance(lb, dict):
                lb = {}
        except (TypeError, ValueError):
            lb = {}
        if k["type"] == "review" or "reviews" in lb:
            v = _review_verdict(k["result"])
            verdict_totals[v] += 1
            tgt = lb.get("reviews")
            if tgt:
                reviews_by_target[str(tgt)] = v
                proj, ttp = task_meta.get(str(tgt), (k["project"] or "default", "code"))
                if v in ("WEAKER", "FAIL"):
                    review_counts[(proj, ttp)][v] += 1

    pt_stats: dict[tuple[str, str], dict[str, Any]] = defaultdict(
        lambda: {
            "runs": 0,
            "accepted": 0,
            "abandoned": 0,
            "parked_lock": 0,
            "parked_job": 0,
            "failed": 0,
            "verify_failed": 0,
            "infra": 0,
            "killed": 0,
            "limit": 0,
            "release_loop": 0,
            "agent_s": 0.0,
            "usd": 0.0,
            "waste_usd": 0.0,
            "output": 0,
            "cache_read": 0,
            "reviews": Counter(),
            "errors": Counter(),
            "routes": defaultdict(lambda: [0, 0, 0.0]),
        }
    )
    totals = {
        "runs": 0,
        "accepted": 0,
        "abandoned": 0,
        "parked": 0,
        "parked_lock": 0,
        "failed": 0,
        "verify_failed": 0,
        "infra": 0,
        "usd": 0.0,
        "waste_usd": 0.0,
        "agent_s": 0.0,
    }

    logs_scanned = 0
    for r in runs:
        if r["started_at"] is not None and float(r["started_at"]) < cutoff:
            continue
        proj = r["project"] or "default"
        tp = r["ttype"] or "code"
        oc = r["outcome"]
        dur = max(0.0, float(r["ended_at"] or ref_t) - float(r["started_at"] or ref_t))
        usd = float(r["cost_usd"] or 0.0)
        is_acc = bool(accepted_map.get(int(r["id"])))

        s = pt_stats[(proj, tp)]
        s["runs"] += 1
        s["agent_s"] += dur
        s["usd"] += usd
        s["output"] += int(r["output"] or 0)
        s["cache_read"] += int(r["cache_read"] or 0)

        totals["runs"] += 1
        totals["agent_s"] += dur
        totals["usd"] += usd

        if is_acc:
            s["accepted"] += 1
            totals["accepted"] += 1
            rv = reviews_by_target.get(str(r["task_id"] or ""))
            if rv:
                s["reviews"][rv] += 1
        elif oc in DONE_OUTCOMES:
            s["waste_usd"] += usd
            totals["waste_usd"] += usd
        else:
            s["waste_usd"] += usd
            totals["waste_usd"] += usd
            if oc in ("agent_open", "agent_claimed"):
                s["abandoned"] += 1
                totals["abandoned"] += 1
            elif oc == "parked":
                totals["parked"] += 1
                if _is_lock_park(r["detail"], r["park"]):
                    s["parked_lock"] += 1
                    totals["parked_lock"] += 1
                else:
                    s["parked_job"] += 1
            elif oc == "verify_failed":
                s["verify_failed"] += 1
                totals["verify_failed"] += 1
            elif oc in ("failed", "agent_dead", "auth"):
                s["failed"] += 1
                totals["failed"] += 1
            elif oc in ("gateway_lost", "gateway_down", "interrupted", "unavailable", "infra"):
                s["infra"] += 1
                totals["infra"] += 1
            elif oc in ("killed", "idle", "expired"):
                s["killed"] += 1
            elif oc == "limit":
                s["limit"] += 1
            elif oc == "release_loop":
                s["release_loop"] += 1

        rk = r["route_key"] or f"{r['harness'] or '-'}:{r['model'] or '-'}"
        if not (oc == "parked" and _is_lock_park(r["detail"], r["park"])):
            s["routes"][rk][0] += 1
            if is_acc:
                s["routes"][rk][1] += 1
            s["routes"][rk][2] += usd

        if not is_acc and oc is not None:
            errs = _extract_errors(r["detail"] or "")
            if (
                scan_logs
                and not errs
                and logs_scanned < max_logs
                and oc in ("failed", "verify_failed", "gateway_down", "gateway_lost", "agent_open", "unavailable")
            ):
                tail = _scan_tail(r["err_path"]) + "\n" + _scan_tail(r["out_path"])
                errs = _extract_errors(tail)
                logs_scanned += 1
            for e in errs:
                s["errors"][e] += 1

    by_pt: list[dict[str, Any]] = []
    priors: dict[str, dict[str, Any]] = {}
    for (proj, tp), s in sorted(pt_stats.items(), key=lambda x: (-x[1]["runs"], x[0])):
        eff_runs = max(0, s["runs"] - s["parked_lock"])
        acc_rate = round(s["accepted"] / eff_runs, 3) if eff_runs else 0.0
        cr_ratio = round(s["cache_read"] / s["output"], 1) if s["output"] else 0.0

        best_route = None
        cand = [(k, v[0], v[1] / v[0], v[2]) for k, v in s["routes"].items() if v[0] >= 5]
        if cand:
            cand.sort(key=lambda x: (-x[2], -x[1], x[0]))
            best_route = {"route": cand[0][0], "runs": cand[0][1], "rate": round(cand[0][2], 3)}

        row = {
            "project": proj,
            "type": tp,
            "runs": s["runs"],
            "eff_runs": eff_runs,
            "accepted": s["accepted"],
            "acc_rate": acc_rate,
            "abandoned": s["abandoned"],
            "parked_lock": s["parked_lock"],
            "parked_job": s["parked_job"],
            "failed": s["failed"],
            "verify_failed": s["verify_failed"],
            "infra": s["infra"],
            "killed": s["killed"],
            "limit": s["limit"],
            "release_loop": s["release_loop"],
            "agent_h": round(s["agent_s"] / 3600.0, 2),
            "usd": round(s["usd"], 2),
            "waste_usd": round(s["waste_usd"], 2),
            "cache_to_out": cr_ratio,
            "reviews": dict(s["reviews"]),
            "top_errors": s["errors"].most_common(5),
            "best_route": best_route,
        }
        by_pt.append(row)

        pitfalls: list[str] = []
        if s["parked_lock"] >= 3:
            pitfalls.append(
                f"Resource contention caused {s['parked_lock']} lock parks; declare required `resources` on tasks instead of polling."
            )
        if s["abandoned"] >= 3:
            pitfalls.append(
                f"{s['abandoned']} runs exited without closing; always finish with `ab task done`, `ab task park`, or `ab task fail`."
            )
        if s["verify_failed"] >= 2:
            pitfalls.append(
                f"{s['verify_failed']} runs failed `--verify`; run the exact verification command locally before calling `ab task done`."
            )
        for err, cnt in s["errors"].most_common(3):
            if cnt >= 2 and err != "resource_lock_busy":
                pitfalls.append(_format_error_pitfall(err, cnt))

        rc = review_counts.get((proj, tp))
        if rc:
            w_cnt = int(rc.get("WEAKER", 0))
            f_cnt = int(rc.get("FAIL", 0))
            if w_cnt + f_cnt >= 2:
                pitfalls.append(
                    f"Prior reviews on {proj}/{tp} recorded {w_cnt} WEAKER and {f_cnt} FAIL verdicts; "
                    "verify exact scope and cite only directly observed outputs."
                )

        if pitfalls:
            priors[f"{proj}/{tp}"] = {
                "project": proj,
                "type": tp,
                "runs": s["runs"],
                "acc_rate": acc_rate,
                "pitfalls": [p[:220] for p in pitfalls[:5]],
                "best_route": best_route,
            }

    summary = {
        **totals,
        "usd": round(totals["usd"], 2),
        "waste_usd": round(totals["waste_usd"], 2),
        "agent_h": round(totals["agent_s"] / 3600.0, 2),
        "review_verdicts": dict(verdict_totals),
        "logs_scanned": logs_scanned,
        "priors_count": len(priors),
    }
    return {
        "generated_at": ref_t,
        "since_s": since_s,
        "project": project,
        "summary": summary,
        "by_project_type": by_pt,
        "priors": priors,
    }


def refresh_priors(conn: sqlite3.Connection, *, since_s: float = 14 * 86400) -> int:
    """Mine compact high-signal priors and persist them in `kv` under `_priors`."""
    rep = mine(conn, since_s=since_s)
    payload = {
        "generated_at": rep["generated_at"],
        "since_s": since_s,
        "priors": rep["priors"],
    }
    kv_set(conn, "_priors", payload)
    return len(rep["priors"])


def get_priors_for(conn: sqlite3.Connection, project: str, task_type: str) -> list[str]:
    """Return compact pitfall bullets for `(project, task_type)` ready for `prompts.composer`."""
    raw = kv_get(conn, "_priors")
    if not isinstance(raw, dict):
        return []
    priors = raw.get("priors")
    if not isinstance(priors, dict):
        return []
    entry = priors.get(f"{project}/{task_type}")
    if not isinstance(entry, dict):
        return []
    bullets = entry.get("pitfalls") or []
    return [str(b).strip() for b in bullets if str(b).strip()][:5]
