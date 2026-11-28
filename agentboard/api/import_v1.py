"""One-time importer from an AgentBoard v1 SQLite database into v2."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from agentboard.core import config, db
from agentboard.core.models import TASK_TYPES

_TIER_TO_COMPLEXITY = {
    "low": "trivial",
    "probe": "trivial",
    "medium": "standard",
    "high": "hard",
    "max": "critical",
}


def _load_json(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default() if callable(default) else default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        parsed = json.loads(raw)
        return parsed if parsed is not None else (default() if callable(default) else default)
    except (TypeError, ValueError):
        return default() if callable(default) else default


def _open_v1_ro(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise FileNotFoundError(f"v1 database not found: {path}")
    escaped = os.path.abspath(path).replace("%", "%25").replace("?", "%3f").replace("#", "%23")
    conn = sqlite3.connect(f"file:{escaped}?mode=ro", uri=True, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def _extract_resources(labels: dict[str, Any]) -> list[str]:
    res: list[str] = []
    needs = labels.get("needs")
    if isinstance(needs, str) and needs.strip():
        res.extend(x.strip() for x in needs.split(",") if x.strip())
    elif isinstance(needs, list):
        res.extend(str(x).strip() for x in needs if str(x).strip())
    if str(labels.get("gpu", "")).strip() in ("1", "true", "yes") and "gpu" not in res:
        res.append("gpu")
    if str(labels.get("cpu", "")).strip() in ("1", "true", "yes") and "cpu" not in res:
        res.append("cpu")
    return res


def import_v1_db(
    v1_db_path: Path | str,
    v2_conn: sqlite3.Connection,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Import active projects and open/claimed tasks & goals from a v1 database read-only."""
    src = _open_v1_ro(Path(v1_db_path).expanduser())
    try:
        tables = {
            r[0]
            for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "tasks" not in tables:
            raise ValueError(f"not a v1 agentboard database (missing tasks table): {v1_db_path}")

        boards_by_name: dict[str, dict[str, Any]] = {}
        if "boards" in tables:
            for r in src.execute("SELECT * FROM boards"):
                boards_by_name[r["name"]] = dict(r)

        open_tasks = [
            dict(r)
            for r in src.execute(
                "SELECT * FROM tasks WHERE status IN ('open', 'claimed') ORDER BY priority DESC, created_at ASC"
            ).fetchall()
        ]
        closed_count_row = src.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE status NOT IN ('open', 'claimed')"
        ).fetchone()
        skipped_closed = int(closed_count_row["n"] or 0) if closed_count_row is not None else 0

        dep_rows = (
            [dict(r) for r in src.execute("SELECT task_id, dep_id FROM deps").fetchall()]
            if "deps" in tables
            else []
        )

        v1_caps: dict[str, Any] = {}
        v1_usage_rates: dict[str, Any] = {}
        if "control" in tables:
            for r in src.execute("SELECT key, value FROM control WHERE key IN ('caps', 'usage_rates')"):
                parsed = _load_json(r["value"], dict)
                if isinstance(parsed, dict):
                    if r["key"] == "caps":
                        v1_caps = parsed
                    elif r["key"] == "usage_rates":
                        v1_usage_rates = parsed

        # Determine active boards (have open/claimed tasks or explicit workdir/description)
        active_board_names: set[str] = {str(t.get("board") or "main") for t in open_tasks}
        for bname, binfo in boards_by_name.items():
            if (binfo.get("default_workdir") or "").strip() or (binfo.get("description") or "").strip():
                active_board_names.add(bname)

        imported_projects: list[str] = []
        imported_goals: list[str] = []
        imported_tasks: list[str] = []
        imported_deps = 0
        skipped_deps = 0
        caps_imported = 0
        usage_rates_imported = 0

        goal_cards: dict[str, dict[str, Any]] = {}
        regular_tasks: list[dict[str, Any]] = []
        for t in open_tasks:
            labels = _load_json(t.get("labels"), dict)
            t["_labels"] = labels
            if str(labels.get("type", "")).lower() == "goal":
                goal_cards[t["id"]] = t
            else:
                regular_tasks.append(t)

        # Map v1 goal card id or key -> v2 goal id
        v1_goal_to_v2: dict[str, str] = {}
        task_deps_map: dict[str, list[str]] = {}
        for d in dep_rows:
            task_deps_map.setdefault(d["task_id"], []).append(d["dep_id"])

        def _apply() -> None:
            nonlocal imported_deps, skipped_deps, caps_imported, usage_rates_imported
            for bname in sorted(active_board_names):
                binfo = boards_by_name.get(bname, {})
                allowed = _load_json(binfo.get("routes"), list)
                if not isinstance(allowed, list):
                    allowed = []
                if db.get_project(v2_conn, bname) is None:
                    db.create_project(
                        v2_conn,
                        bname,
                        workdir=str(binfo.get("default_workdir") or ""),
                        description=str(binfo.get("description") or ""),
                        max_slots=binfo.get("max_slots"),
                        allowed_routes=[str(x) for x in allowed],
                        paused=bool(binfo.get("paused")),
                    )
                    imported_projects.append(bname)

            # Create goals from v1 type=goal cards
            for gid_v1, gc in goal_cards.items():
                bname = str(gc.get("board") or "main")
                gid_v2 = "g_" + gid_v1[2:] if gid_v1.startswith("t_") else db.new_goal_id(v2_conn)
                if db.get_goal(v2_conn, gid_v2) is None:
                    db.create_goal(
                        v2_conn,
                        bname,
                        gc["title"],
                        brief=str(gc.get("body") or ""),
                        status="active",
                        priority=int(gc.get("priority") or 0),
                        created_by=str(gc.get("created_by") or "import-v1"),
                        goal_id=gid_v2,
                    )
                    imported_goals.append(gid_v2)
                v1_goal_to_v2[gid_v1] = gid_v2
                if gc.get("key"):
                    v1_goal_to_v2[str(gc["key"])] = gid_v2

            # Also synthesize goals for labels.goal strings that have no explicit goal card
            for t in regular_tasks:
                bname = str(t.get("board") or "main")
                g_ref = str(t["_labels"].get("goal") or "").strip()
                if g_ref and g_ref not in v1_goal_to_v2:
                    g = db.create_goal(
                        v2_conn,
                        bname,
                        g_ref,
                        brief=f"Imported from v1 goal label '{g_ref}'.",
                        created_by="import-v1",
                    )
                    v1_goal_to_v2[g_ref] = g.id
                    imported_goals.append(g.id)

            # Insert regular tasks (reset claimed -> open so v2 runner owns fresh claims cleanly)
            open_regular_ids = {t["id"] for t in regular_tasks}
            for t in regular_tasks:
                tid = t["id"]
                bname = str(t.get("board") or "main")
                labels = t["_labels"]
                raw_type = str(labels.get("type") or "").lower()
                if t.get("cmd"):
                    t_type = "cmd"
                elif raw_type in TASK_TYPES:
                    t_type = raw_type
                else:
                    t_type = "code"
                complexity = _TIER_TO_COMPLEXITY.get(str(t.get("tier") or "medium").lower(), "standard")
                goal_id: str | None = None
                g_ref = str(labels.get("goal") or "").strip()
                if g_ref and g_ref in v1_goal_to_v2:
                    goal_id = v1_goal_to_v2[g_ref]
                else:
                    for dep_id in task_deps_map.get(tid, ()):
                        if dep_id in v1_goal_to_v2:
                            goal_id = v1_goal_to_v2[dep_id]
                            break

                route_pin = None
                if t.get("harness") and t.get("model"):
                    route_pin = f"{t['harness']}:{t['model']}"
                elif t.get("harness"):
                    route_pin = str(t["harness"])

                hold_reason = str(labels.get("hold")) if labels.get("hold") is not None else None
                if db.get_task(v2_conn, tid) is None:
                    db.create_task(
                        v2_conn,
                        bname,
                        t["title"],
                        goal_id=goal_id,
                        key=t.get("key"),
                        kind=t.get("kind") or ("cmd" if t.get("cmd") else "agent"),
                        type=t_type,
                        complexity=complexity,
                        body=str(t.get("body") or ""),
                        status="open",
                        runnable=bool(t.get("runnable", 1)),
                        hold_reason=hold_reason,
                        priority=int(t.get("priority") or 0),
                        route_pin=route_pin,
                        workdir=t.get("workdir"),
                        cmd=t.get("cmd"),
                        verify=t.get("verify"),
                        resources=_extract_resources(labels),
                        max_attempts=int(t.get("max_attempts") or 3),
                        not_before=t.get("not_before"),
                        labels=labels,
                        created_by=str(t.get("created_by") or "import-v1"),
                        task_id=tid,
                    )
                    if int(t.get("attempts") or 0) > 0:
                        db.update_task(v2_conn, tid, attempts=int(t["attempts"]))
                    imported_tasks.append(tid)

            # Wire deps between imported tasks
            for t in regular_tasks:
                tid = t["id"]
                for dep_id in task_deps_map.get(tid, ()):
                    if dep_id in open_regular_ids and db.get_task(v2_conn, dep_id) is not None:
                        try:
                            db.add_dep(v2_conn, tid, dep_id)
                            imported_deps += 1
                        except (ValueError, KeyError):
                            skipped_deps += 1

            # Merge caps and usage_rates from v1 control without clobbering existing v2 entries
            if v1_caps:
                cur_caps = dict(config.get_cfg(v2_conn, "caps") or {})
                for k, v in v1_caps.items():
                    if k not in cur_caps:
                        cur_caps[k] = v
                        caps_imported += 1
                if caps_imported:
                    config.set_cfg(v2_conn, "caps", cur_caps)

            if v1_usage_rates:
                cur_rates = dict(config.get_cfg(v2_conn, "usage_rates") or {})
                for k, v in v1_usage_rates.items():
                    if k not in cur_rates:
                        cur_rates[k] = v
                        usage_rates_imported += 1
                if usage_rates_imported:
                    config.set_cfg(v2_conn, "usage_rates", cur_rates)

        if dry_run:
            with db.tx(v2_conn):
                _apply()
                raise _DryRunRollback()
        else:
            with db.tx(v2_conn):
                _apply()
    except _DryRunRollback:
        pass
    finally:
        src.close()

    return {
        "dry_run": dry_run,
        "source": str(v1_db_path),
        "projects_imported": len(imported_projects),
        "goals_imported": len(imported_goals),
        "tasks_imported": len(imported_tasks),
        "deps_imported": imported_deps,
        "deps_skipped": skipped_deps,
        "closed_skipped": skipped_closed,
        "caps_imported": caps_imported,
        "usage_rates_imported": usage_rates_imported,
        "projects": imported_projects,
        "goals": imported_goals,
        "tasks": imported_tasks,
    }


class _DryRunRollback(Exception):
    pass
