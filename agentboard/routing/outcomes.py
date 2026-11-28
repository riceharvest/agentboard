"""Accepted-outcome ledger and failure classification over v2 `runs`, `tasks`, `routes`, and `events`."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from agentboard.core.db import now as db_now

DONE_OUTCOMES = ("agent_done", "done", "done_auto")
CLASSES = (
    "infra",
    "limit",
    "stall_killed",
    "verify_failed",
    "review_fail",
    "parked",
    "abandoned",
    "failed",
    "release_loop",
    "expired",
    "no_op_done",
    "reopened",
    "running",
    "other",
)
OUTCOME_CLASS = {
    "limit": "limit",
    "killed": "stall_killed",
    "idle": "stall_killed",
    "expired": "expired",
    "failed": "failed",
    "agent_dead": "failed",
    "auth": "failed",
    "verify_failed": "verify_failed",
    "release_loop": "release_loop",
    "parked": "parked",
    None: "running",
    "agent_open": "abandoned",
    "agent_claimed": "abandoned",
    "gateway_lost": "infra",
    "gateway_down": "infra",
    "interrupted": "infra",
    "unavailable": "infra",
    "infra": "infra",
}
DEFAULT_BY = "type,harness,route"
ALLOWED_KEYS = ("type", "complexity", "project", "harness", "model", "bucket", "route", "route_key", "tier", "tier_hint")


def _key(name: str, run: dict[str, Any], labels: dict[str, Any]) -> str:
    if name.startswith("label:"):
        return str(labels.get(name[6:]) or "-")
    if name == "type":
        return str(run.get("ttype") or labels.get("type") or "-")
    if name == "complexity":
        return str(run.get("complexity") or "-")
    if name in ("project", "board"):
        return str(run.get("project") or "-")
    if name in ("route", "route_key"):
        return str(run.get("route_key") or f"{run.get('harness') or '-'}:{run.get('model') or '-'}")
    if name in ("tier", "tier_hint"):
        return str(run.get("tier_hint") or "-")
    if name in ("harness", "model", "bucket"):
        return str(run.get(name) or "-")
    raise ValueError(f"bad --by key {name!r}: use one of {ALLOWED_KEYS} or label:NAME")


def _parse_fail_reviews(conn: sqlite3.Connection) -> set[str]:
    bad: set[str] = set()
    rows = conn.execute(
        "SELECT labels, result FROM tasks WHERE status='done' AND (type='review' OR labels LIKE '%\"reviews\"%')"
    ).fetchall()
    for row in rows:
        res = (row["result"] or "").strip().upper()
        if res.startswith("FAIL") or res.startswith("VERDICT: FAIL"):
            try:
                labels = json.loads(row["labels"] or "{}")
            except (TypeError, ValueError):
                labels = {}
            tgt = labels.get("reviews") if isinstance(labels, dict) else None
            if tgt:
                bad.add(str(tgt))
    return bad


def classify_runs(conn: sqlite3.Connection, *, project: str | None = None) -> tuple[list[sqlite3.Row], dict[int, bool]]:
    """Fetch runs joined with tasks/routes and identify which run IDs are accepted outcomes."""
    clauses: list[str] = []
    args: list[Any] = []
    if project is not None:
        clauses.append("k.project=?")
        args.append(project)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    runs = conn.execute(
        "SELECT r.id, r.task_id, r.harness, r.model, r.bucket, r.route_key, r.outcome, "
        "r.started_at, r.ended_at, r.input, r.output, r.cache_read, r.cache_write, r.reasoning, "
        "r.cost_usd, r.detail, r.out_path, r.err_path, "
        "k.project, k.type AS ttype, k.complexity, k.labels, k.status AS tstatus, k.result, k.park, k.title, "
        "rt.tier_hint "
        "FROM runs r "
        "LEFT JOIN tasks k ON k.id=r.task_id "
        "LEFT JOIN routes rt ON rt.route_key=r.route_key "
        f"{where} ORDER BY r.id",
        args,
    ).fetchall()

    last_done: dict[str, int] = {}
    for r in runs:
        if r["task_id"] and r["outcome"] in DONE_OUTCOMES:
            last_done[r["task_id"]] = int(r["id"])

    retries: dict[str, float] = {}
    for e in conn.execute("SELECT task_id, MAX(ts) AS ts FROM events WHERE kind='retry' AND task_id IS NOT NULL GROUP BY task_id"):
        retries[e["task_id"]] = float(e["ts"] or 0.0)

    bad_review = _parse_fail_reviews(conn)

    accepted_map: dict[int, bool] = {}
    for r in runs:
        rid = int(r["id"])
        oc = r["outcome"]
        if oc not in DONE_OUTCOMES:
            accepted_map[rid] = False
            continue
        tid = r["task_id"]
        if tid is None:
            accepted_map[rid] = True
            continue
        if last_done.get(tid) != rid or r["tstatus"] != "done":
            accepted_map[rid] = False
        elif not (r["result"] or "").strip():
            accepted_map[rid] = False
        elif retries.get(tid, 0.0) > (r["ended_at"] or 0.0):
            accepted_map[rid] = False
        elif tid in bad_review:
            accepted_map[rid] = False
        else:
            accepted_map[rid] = True
    return runs, accepted_map


def ledger(
    conn: sqlite3.Connection,
    *,
    since_s: float | None = None,
    by: str = DEFAULT_BY,
    project: str | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """Compute accepted-outcome rate, tokens/accepted, $/accepted, and failure counts per group."""
    ref_t = db_now() if t is None else float(t)
    keys = [k.strip() for k in (by or DEFAULT_BY).split(",") if k.strip()]
    for k in keys:
        if not (k.startswith("label:") or k in ALLOWED_KEYS or k == "board"):
            raise ValueError(f"bad --by key {k!r}: use one of {ALLOWED_KEYS} or label:NAME")

    cutoff = ref_t - float(since_s) if since_s else 0.0
    runs, _ = classify_runs(conn, project=project)

    last_done: dict[str, int] = {}
    for r in runs:
        if r["task_id"] and r["outcome"] in DONE_OUTCOMES:
            last_done[r["task_id"]] = int(r["id"])
    retries = {
        e["task_id"]: float(e["ts"] or 0.0)
        for e in conn.execute("SELECT task_id, MAX(ts) AS ts FROM events WHERE kind='retry' AND task_id IS NOT NULL GROUP BY task_id")
    }
    bad_review = _parse_fail_reviews(conn)

    groups: dict[tuple[str, ...], dict[str, Any]] = {}
    first_ts: float | None = None
    for r in runs:
        if r["started_at"] is not None and float(r["started_at"]) < cutoff:
            continue
        if r["started_at"] is not None:
            st = float(r["started_at"])
            if first_ts is None or st < first_ts:
                first_ts = st
        try:
            labels = json.loads(r["labels"] or "{}")
            if not isinstance(labels, dict):
                labels = {}
        except (TypeError, ValueError):
            labels = {}
        row = dict(r)
        g = tuple(_key(k, row, labels) for k in keys)
        s = groups.setdefault(
            g,
            {
                "runs": 0,
                "accepted": 0,
                "agent_s": 0.0,
                "input": 0,
                "output": 0,
                "cache_read": 0,
                "cache_write": 0,
                "usd": 0.0,
                "usd_known_runs": 0,
                "failures": {c: 0 for c in CLASSES},
            },
        )
        s["runs"] += 1
        s["agent_s"] += max(0.0, float(r["ended_at"] or ref_t) - float(r["started_at"] or ref_t))
        for f in ("input", "output", "cache_read", "cache_write"):
            s[f] += int(r[f] or 0)
        if r["cost_usd"] is not None:
            s["usd"] += float(r["cost_usd"])
            s["usd_known_runs"] += 1

        oc = r["outcome"]
        tid = r["task_id"]
        cls: str | None
        if oc in DONE_OUTCOMES:
            if tid is None:
                s["accepted"] += 1
                cls = None
            elif last_done.get(tid) != int(r["id"]) or r["tstatus"] != "done":
                cls = None
            elif not (r["result"] or "").strip():
                cls = "no_op_done"
            elif retries.get(tid, 0.0) > (r["ended_at"] or 0.0):
                cls = "reopened"
            elif tid in bad_review:
                cls = "review_fail"
            else:
                s["accepted"] += 1
                cls = None
        elif oc in OUTCOME_CLASS:
            cls = OUTCOME_CLASS[oc]
        else:
            cls = "other"
        if cls:
            s["failures"][cls] += 1

    rows: list[dict[str, Any]] = []
    tot: dict[str, Any] = {
        "runs": 0,
        "accepted": 0,
        "agent_h": 0.0,
        "output": 0,
        "tokens": 0,
        "usd": 0.0,
        "usd_known_runs": 0,
        "failures": {c: 0 for c in CLASSES},
    }
    for g, s in groups.items():
        tokens = s["input"] + s["output"] + s["cache_read"] + s["cache_write"]
        a = s["accepted"]
        n = s["runs"]
        rows.append(
            {
                "group": dict(zip(keys, g)),
                "runs": n,
                "accepted": a,
                "accepted_rate": round(a / n, 4) if n else 0.0,
                "agent_h": round(s["agent_s"] / 3600.0, 2),
                "input": s["input"],
                "output": s["output"],
                "cache_read": s["cache_read"],
                "cache_write": s["cache_write"],
                "tokens": tokens,
                "usd": round(s["usd"], 2) if s["usd_known_runs"] else None,
                "usd_known_runs": s["usd_known_runs"],
                "usd_per_accepted": round(s["usd"] / a, 2) if a and s["usd_known_runs"] else None,
                "output_per_accepted": round(s["output"] / a) if a else None,
                "tokens_per_accepted": round(tokens / a) if a else None,
                "failures": {c: cnt for c, cnt in s["failures"].items() if cnt},
            }
        )
        tot["runs"] += n
        tot["accepted"] += a
        tot["agent_h"] += s["agent_s"] / 3600.0
        tot["output"] += s["output"]
        tot["tokens"] += tokens
        tot["usd"] += s["usd"]
        tot["usd_known_runs"] += s["usd_known_runs"]
        for c, cnt in s["failures"].items():
            tot["failures"][c] += cnt

    rows.sort(key=lambda x: (-x["agent_h"], -x["runs"]))
    tot["agent_h"] = round(tot["agent_h"], 2)
    tot["usd"] = round(tot["usd"], 2)
    tot["accepted_rate"] = round(tot["accepted"] / tot["runs"], 4) if tot["runs"] else 0.0
    tot["usd_per_accepted"] = (
        round(tot["usd"] / tot["accepted"], 2) if tot["accepted"] and tot["usd_known_runs"] else None
    )
    tot["tokens_per_accepted"] = round(tot["tokens"] / tot["accepted"]) if tot["accepted"] else None
    tot["failures"] = {c: cnt for c, cnt in tot["failures"].items() if cnt}
    first_run = datetime.fromtimestamp(first_ts, timezone.utc).isoformat(timespec="seconds") if first_ts is not None else None
    tot["first_run"] = first_run
    tot["runs_in_scope"] = tot["runs"]
    return {
        "since_s": since_s,
        "by": keys,
        "project": project,
        "generated_at": ref_t,
        "first_run": first_run,
        "runs_in_scope": tot["runs"],
        "totals": tot,
        "groups": rows,
    }


def _fmt_n(n: float | int | None) -> str:
    if n is None:
        return "-"
    if n >= 1e6:
        return f"{n / 1e6:.2f}M"
    if n >= 1e3:
        return f"{n / 1e3:.1f}k"
    return str(int(n))


def render(rep: dict[str, Any]) -> str:
    """Render an outcome ledger dict into a compact fixed-width text table."""
    keys = rep["by"]
    head = [k.replace("label:", "") for k in keys] + [
        "runs",
        "acc",
        "acc%",
        "agent-h",
        "out",
        "tokens",
        "$",
        "$/acc",
        "tok/acc",
        "failures",
    ]
    lines: list[list[str]] = []
    for r in rep["groups"]:
        f = " ".join(f"{c}={n}" for c, n in r["failures"].items())
        lines.append(
            [str(r["group"].get(k, "-")) for k in keys]
            + [
                str(r["runs"]),
                str(r["accepted"]),
                f"{r.get('accepted_rate', 0.0):.0%}",
                f"{r['agent_h']:.1f}",
                _fmt_n(r["output"]),
                _fmt_n(r["tokens"]),
                "-" if r["usd"] is None else f"{r['usd']:.2f}",
                "-" if r["usd_per_accepted"] is None else f"{r['usd_per_accepted']:.2f}",
                _fmt_n(r["tokens_per_accepted"]),
                f,
            ]
        )
    t = rep["totals"]
    lines.append(
        ["TOTAL"]
        + [""] * (len(keys) - 1)
        + [
            str(t["runs"]),
            str(t["accepted"]),
            f"{t.get('accepted_rate', 0.0):.0%}",
            f"{t['agent_h']:.1f}",
            _fmt_n(t["output"]),
            _fmt_n(t["tokens"]),
            f"{t['usd']:.2f}",
            "-" if t.get("usd_per_accepted") is None else f"{t['usd_per_accepted']:.2f}",
            _fmt_n(t.get("tokens_per_accepted")),
            " ".join(f"{c}={n}" for c, n in t["failures"].items()),
        ]
    )
    widths = [max(len(str(row[i])) for row in lines + [head]) for i in range(len(head) - 1)]

    def fmt(row: list[str]) -> str:
        return "  ".join(str(v).ljust(widths[i]) for i, v in enumerate(row[:-1])) + "  " + row[-1]

    first = f"first run: {rep['first_run'] or '-'} ({rep['runs_in_scope']} runs in scope)"
    return "\n".join([fmt(head)] + [fmt(row) for row in lines] + [first])
