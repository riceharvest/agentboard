"""Single authoritative command registry (`COMMANDS`) shared by CLI, MCP, and Web UI."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from agentboard import _sanity
from agentboard.core import config, db
from agentboard.core.models import (
    AUTONOMY_MODES,
    COST_MODES,
    HEALTH_STATES,
    TASK_COMPLEXITIES,
    TASK_TYPES,
)
from agentboard.packs import loader as pack_loader


@dataclass(frozen=True)
class ArgSpec:
    name: str
    flags: tuple[str, ...] = ()
    kind: str = "str"  # "str" | "int" | "float" | "bool" | "list"
    required: bool = False
    default: Any = None
    choices: tuple[str, ...] = ()
    positional: bool = False
    nargs: str | None = None
    help: str = ""


@dataclass
class CommandContext:
    conn: sqlite3.Connection
    home: Path
    actor: str = "user"
    project: str | None = None
    json_mode: bool = False


@dataclass(frozen=True)
class CommandSpec:
    name: str
    group: str
    verb: str
    summary: str
    handler: Callable[[CommandContext, dict[str, Any]], Any]
    args: tuple[ArgSpec, ...] = field(default_factory=tuple)
    mcp_expose: bool = True

    @property
    def mcp_name(self) -> str:
        return "ab_" + self.name.replace(".", "_").replace("-", "_")


def _resolve_project(ctx: CommandContext, args: dict[str, Any], default: str | None = None) -> str | None:
    return args.get("project") or ctx.project or default


def _split_list(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, list):
        out: list[str] = []
        for item in val:
            out.extend(p.strip() for p in str(item).split(",") if p.strip())
        return out
    return [p.strip() for p in str(val).split(",") if p.strip()]


def _parse_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"invalid boolean: {val!r}")


# ---------------------------------------------------------------- top-level handlers
def _h_init(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    probe = bool(args.get("probe_models"))
    workdir_raw = args.get("workdir") or os.getcwd()
    wd = Path(workdir_raw).expanduser().resolve()

    routes_discovered: list[dict[str, Any]] = []
    try:
        from agentboard.harnesses import registry
        routes = registry.discover_routes(ctx.conn, probe_models=probe)
        routes_discovered = [r.to_dict() for r in routes]
    except ImportError:
        routes_discovered = [r.to_dict() for r in db.list_routes(ctx.conn)]

    proj_obj: dict[str, Any] | None = None
    explicit_proj = args.get("project") or ctx.project
    is_git = (wd / ".git").exists()
    if bool(args.get("here")) or explicit_proj or is_git:
        pname = str(explicit_proj or wd.name or "default")
        existing = db.get_project(ctx.conn, pname)
        if existing is None:
            proj_obj = db.create_project(ctx.conn, pname, workdir=str(wd)).to_dict()
        else:
            if not existing.workdir and is_git:
                proj_obj = db.update_project(ctx.conn, pname, workdir=str(wd)).to_dict()
            else:
                proj_obj = existing.to_dict()

    return {
        "home": str(ctx.home),
        "db_path": str(db.db_path(ctx.home)),
        "routes_discovered": len(routes_discovered),
        "routes": routes_discovered,
        "project": proj_obj,
    }


def _h_up(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    from agentboard.runtime import runner as rt_runner

    if args.get("service"):
        return {"service": rt_runner.service_text()}
    if args.get("foreground"):
        r = rt_runner.Runner(ctx.conn)
        r.run()
        return {"started": True, "foreground": True}
    pid = rt_runner.start_detached()
    return {"started": True, "pid": pid, "home": str(ctx.home)}


def _h_down(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    from agentboard.runtime import runner as rt_runner

    rt_runner.stop_runner(ctx.conn, now_flag=bool(args.get("now")))
    return {"stopping": True, "now": bool(args.get("now"))}


def _h_goal(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    from agentboard.overseer import engine

    title = str(args.get("title") or "").strip()
    if not title:
        raise ValueError("goal title is required")
    proj = _resolve_project(ctx, args)
    workdir = str(args.get("workdir") or "")
    if not workdir and proj is None:
        cwd = Path.cwd()
        if (cwd / ".git").exists():
            workdir = str(cwd)
    res = engine.create_user_goal(
        ctx.conn,
        title,
        brief=str(args.get("brief") or ""),
        project=proj,
        workdir=workdir,
        autonomy=args.get("autonomy"),
        cost_mode=args.get("cost_mode"),
        author=ctx.actor,
        run_sync=bool(args.get("sync")),
    )
    if args.get("follow") and not args.get("sync"):
        gid = res["goal"]["id"]
        deadline = time.time() + 15.0
        while time.time() < deadline:
            g = db.get_goal(ctx.conn, gid)
            msgs = db.list_messages(ctx.conn, f"goal:{gid}")
            if g and g.status != "active":
                res["goal"] = g.to_dict()
                break
            if any(m.role == "overseer" for m in msgs):
                res["replies"] = [m.to_dict() for m in msgs if m.role == "overseer"]
                break
            time.sleep(0.5)
    return res


def _h_chat(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    from agentboard.overseer import engine

    msg_text = str(args.get("message") or "").strip()
    if not msg_text:
        raise ValueError("message is required")
    proj = _resolve_project(ctx, args)
    goal_id = args.get("goal")
    res = engine.send_user_message(
        ctx.conn,
        msg_text,
        project=proj,
        goal_id=goal_id,
        author=ctx.actor,
        run_sync=bool(args.get("sync")),
    )
    wait_s = float(args.get("wait") or 0.0)
    if wait_s > 0 and not args.get("sync"):
        scope = res["message"]["scope"]
        msg_id = int(res["message"]["id"])
        deadline = time.time() + wait_s
        while time.time() < deadline:
            replies = [
                m.to_dict()
                for m in db.list_messages(ctx.conn, scope, since_id=msg_id)
                if m.role == "overseer"
            ]
            if replies:
                res["replies"] = replies
                break
            time.sleep(0.4)
    return res


def _h_status(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    from .snapshot import take_snapshot

    proj = _resolve_project(ctx, args)
    snap = take_snapshot(ctx.conn, project=proj, closed_limit=10)
    pending_user = [
        m for m in snap["messages"][-20:] if m["role"] == "overseer"
    ]
    return {
        "project": proj,
        "runner": snap["runner"],
        "projects": snap["projects"],
        "goals": [g for g in snap["goals"] if g["status"] in ("active", "blocked")],
        "running": snap["runner"]["children"],
        "parked_jobs": snap["runner"]["jobs"],
        "inbox": snap.get("inbox", []),
        "pending_approvals": [
            it for it in snap.get("inbox", []) if it.get("kind") in ("approval", "edit_approval")
        ],
        "blocked_tasks": [
            t for t in snap["tasks"]
            if t["status"] == "dead" or (t["status"] == "open" and t["hold_reason"])
        ],
        "today_usd": snap["usage"].get("today_usd", 0.0),
        "routes_total": len(snap["routes"]),
        "routes_degraded": [r for r in snap["routes"] if r["health_state"] != "healthy" or not r["enabled"]],
        "recent_overseer_replies": pending_user[-5:],
    }


def _h_projects(ctx: CommandContext, args: dict[str, Any]) -> Any:
    action = str(args.get("action") or "ls")
    name = args.get("name")
    if action == "ls":
        return [p.to_dict() for p in db.list_projects(ctx.conn)]
    if not name:
        raise ValueError(f"project name is required for `projects {action}`")
    if action == "add":
        routes = _split_list(args.get("allowed_routes"))
        paused = _parse_bool(args["paused"]) if args.get("paused") is not None else False
        return db.create_project(
            ctx.conn,
            name,
            workdir=str(args.get("workdir") or ""),
            description=str(args.get("description") or ""),
            autonomy=str(args.get("autonomy") or config.get_cfg(ctx.conn, "autonomy")),
            cost_mode=str(args.get("cost_mode") or config.get_cfg(ctx.conn, "cost_mode")),
            budget_usd=args.get("budget"),
            max_slots=args.get("slots"),
            allowed_routes=routes,
            pack_path=str(args.get("pack") or ""),
            paused=paused,
            instructions=str(args.get("instructions") or ""),
        ).to_dict()
    if action == "set":
        updates: dict[str, Any] = {}
        for src_k, dst_k in (
            ("workdir", "workdir"),
            ("description", "description"),
            ("autonomy", "autonomy"),
            ("cost_mode", "cost_mode"),
            ("budget", "budget_usd"),
            ("slots", "max_slots"),
            ("pack", "pack_path"),
            ("instructions", "instructions"),
        ):
            if args.get(src_k) is not None:
                updates[dst_k] = args[src_k]
        if args.get("allowed_routes") is not None:
            updates["allowed_routes"] = _split_list(args["allowed_routes"])
        if args.get("paused") is not None:
            updates["paused"] = _parse_bool(args["paused"])
        if not updates:
            proj = db.get_project(ctx.conn, name)
            if proj is None:
                raise KeyError(f"project not found: {name!r}")
            return proj.to_dict()
        return db.update_project(ctx.conn, name, **updates).to_dict()
    if action == "rm":
        ok = db.delete_project(ctx.conn, name)
        if not ok:
            raise KeyError(f"project not found: {name!r}")
        return {"deleted": name}
    raise ValueError(f"unknown projects action: {action!r}")


def _h_tui(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    tui_bin = shutil.which("ab-tui") or str(Path.home() / ".cargo/bin/ab-tui")
    if not Path(tui_bin).exists():
        raise FileNotFoundError("`ab-tui` binary not found in PATH or ~/.cargo/bin")
    cmd = [tui_bin]
    if args.get("no_fx"):
        cmd.append("--no-fx")
    env = dict(os.environ)
    env["AB_HOME"] = str(ctx.home)
    proc = subprocess.run(cmd, env=env)
    return {"exit_code": proc.returncode}


def _h_web(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    from agentboard.web.server import serve_web

    host = str(args.get("host") or "127.0.0.1")
    port = int(args.get("port") or 7420)
    serve_web(host=host, port=port, home=ctx.home, open_browser=bool(args.get("open")))
    return {"served": True, "host": host, "port": port}


def _h_mcp(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    from .mcp import serve_stdio

    rc = serve_stdio(home=ctx.home, actor=ctx.actor or "mcp")
    return {"exit_code": rc}


def _h_import_v1(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    from .import_v1 import import_v1_db

    path = str(args.get("path") or "").strip()
    if not path:
        raise ValueError("v1 database path is required")
    return import_v1_db(path, ctx.conn, dry_run=bool(args.get("dry_run")))


# ---------------------------------------------------------------- task handlers
def _h_task_add(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    from agentboard.overseer import notify, proactive

    proj = _resolve_project(ctx, args, "default") or "default"
    deps = _split_list(args.get("dep"))
    resources = _split_list(args.get("resource"))
    nb = db.parse_time(args.get("not_before")) if args.get("not_before") else None
    recur_every = args.get("recur_every")
    if recur_every:
        db.parse_dur(recur_every)  # validate syntax before saving or proposing
    task_type = str(args.get("type") or ("cmd" if args.get("cmd") else "code"))
    labels: dict[str, Any] = {}
    if args.get("max_runs") is not None:
        labels["max_runs"] = int(args["max_runs"])
    if args.get("ends"):
        db.parse_time(args["ends"])  # validate syntax
        labels["ends"] = str(args["ends"])
    if args.get("watch_cmd"):
        labels["watch_cmd"] = str(args["watch_cmd"])
    if args.get("watch_mode"):
        labels["watch_mode"] = str(args["watch_mode"])
    if args.get("opportunistic"):
        labels["opportunistic"] = True

    proj_obj = db.get_project(ctx.conn, proj)
    wants_approval, gate_reason = proactive.needs_create_approval(
        ctx.conn,
        proj_obj,
        actor=ctx.actor,
        propose=bool(args.get("propose")),
        goal_id=args.get("goal"),
        task_type=task_type,
        recur_every=recur_every,
        not_before=nb,
        watch_cmd=args.get("watch_cmd"),
    )

    runnable = not bool(args.get("manual"))
    hold_reason: str | None = None
    if wants_approval:
        runnable = False
        hold_reason = proactive.HOLD_AWAITING_APPROVAL
        labels["proposal"] = proactive.build_proposal_metadata(
            actor=ctx.actor,
            gate_reason=gate_reason,
            reason=str(args.get("reason") or ""),
            recur_every=recur_every,
            not_before=nb,
            watch_cmd=args.get("watch_cmd"),
            max_runs=labels.get("max_runs"),
            ends=labels.get("ends"),
        )

    t = db.create_task(
        ctx.conn,
        proj,
        str(args["title"]),
        goal_id=args.get("goal"),
        key=args.get("key"),
        type=task_type,
        complexity=str(args.get("complexity") or "standard"),
        body=str(args.get("body") or ""),
        runnable=runnable,
        hold_reason=hold_reason,
        priority=int(args.get("priority") or 0),
        route_pin=args.get("route_pin"),
        workdir=args.get("workdir"),
        cmd=args.get("cmd"),
        verify=args.get("verify"),
        resources=resources,
        recur_every=recur_every,
        not_before=nb,
        labels=labels,
        created_by=ctx.actor,
        deps=deps,
    )
    if wants_approval:
        db.emit_event(
            ctx.conn,
            ctx.actor,
            "proposal_created",
            {
                "title": t.title,
                "gate_reason": gate_reason,
                "recur_every": recur_every,
                "not_before": nb,
                "watch_cmd": args.get("watch_cmd"),
            },
            project=t.project,
            goal_id=t.goal_id,
            task_id=t.id,
        )
        notify.notify_if_configured(
            ctx.conn,
            "proposal_created",
            f"AgentBoard Proposal ({t.project})",
            f"{t.id}: {t.title}",
            project=t.project,
            goal_id=t.goal_id,
            task_id=t.id,
        )
    out = t.to_dict()
    if wants_approval:
        out["awaiting_approval"] = True
        out["gate_reason"] = gate_reason
    return out


def _h_task_plan(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    proj = _resolve_project(ctx, args, "default") or "default"
    raw = args.get("json")
    if args.get("file"):
        raw = Path(str(args["file"])).expanduser().read_text(encoding="utf-8")
    if not raw:
        raise ValueError("provide --file or --json with a JSON array of task specs")
    specs = json.loads(str(raw))
    if not isinstance(specs, list):
        raise ValueError("plan must be a JSON array of task objects")

    key_to_id: dict[str, str] = {}
    created: list[dict[str, Any]] = []
    with db.tx(ctx.conn):
        for idx, spec in enumerate(specs):
            if not isinstance(spec, dict) or not spec.get("title"):
                raise ValueError(f"plan item #{idx} must be an object with 'title'")
            dep_ids = [key_to_id.get(str(d), str(d)) for d in spec.get("deps", [])]
            t = db.create_task(
                ctx.conn,
                str(spec.get("project") or proj),
                str(spec["title"]),
                goal_id=spec.get("goal_id") or args.get("goal"),
                key=spec.get("key"),
                type=str(spec.get("type") or ("cmd" if spec.get("cmd") else "code")),
                complexity=str(spec.get("complexity") or "standard"),
                body=str(spec.get("body") or ""),
                runnable=bool(spec.get("runnable", True)),
                priority=int(spec.get("priority") or 0),
                route_pin=spec.get("route_pin"),
                workdir=spec.get("workdir"),
                cmd=spec.get("cmd"),
                verify=spec.get("verify"),
                resources=list(spec.get("resources") or []),
                created_by=ctx.actor,
                deps=dep_ids,
            )
            if spec.get("key"):
                key_to_id[str(spec["key"])] = t.id
            created.append(t.to_dict())
    return {"created": len(created), "tasks": created}


def _h_task_ls(ctx: CommandContext, args: dict[str, Any]) -> list[dict[str, Any]]:
    proj = _resolve_project(ctx, args)
    if args.get("ready"):
        tasks = db.ready_tasks(ctx.conn, project=proj, limit=int(args.get("limit") or 100))
    else:
        tasks = db.list_tasks(
            ctx.conn,
            project=proj,
            goal_id=args.get("goal"),
            status=args.get("status"),
            limit=int(args.get("limit") or 100),
        )
    return [t.to_dict() for t in tasks]


def _h_task_show(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    tid = str(args["task_id"])
    t = db.get_task(ctx.conn, tid)
    if t is None:
        raise KeyError(f"task not found: {tid!r}")
    out = t.to_dict()
    out["notes"] = [m.to_dict() for m in db.list_messages(ctx.conn, f"task:{tid}")]
    out["runs"] = [r.to_dict() for r in db.list_runs(ctx.conn, task_id=tid, limit=20)]
    out["dependents"] = db.get_dependents(ctx.conn, tid)
    return out


def _h_task_claim(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    tid = str(args["task_id"])
    t = db.get_task(ctx.conn, tid)
    if t is None:
        raise KeyError(f"task not found: {tid!r}")
    if t.status != "open":
        raise ValueError(f"cannot claim task {tid} in status {t.status!r}")
    lease_s = db.parse_dur(args.get("lease") or config.get_cfg(ctx.conn, "lease")) or 1800.0
    updated = db.update_task(
        ctx.conn,
        tid,
        status="claimed",
        owner=ctx.actor,
        lease_until=db.now() + lease_s,
    )
    db.emit_event(ctx.conn, ctx.actor, "claimed", {}, project=t.project, goal_id=t.goal_id, task_id=tid)
    return updated.to_dict()


def _h_task_note(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    tid = str(args["task_id"])
    t = db.get_task(ctx.conn, tid)
    if t is None:
        raise KeyError(f"task not found: {tid!r}")
    msg = db.post_message(ctx.conn, f"task:{tid}", "worker", ctx.actor, str(args["text"]))
    db.emit_event(ctx.conn, ctx.actor, "note", {"message_id": msg.id}, project=t.project, goal_id=t.goal_id, task_id=tid)
    return msg.to_dict()


def _h_task_done(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    tid = str(args["task_id"])
    t = db.get_task(ctx.conn, tid)
    if t is None:
        raise KeyError(f"task not found: {tid!r}")
    result_text = str(args.get("result") or "").strip()
    if t.verify and not args.get("verify_skip"):
        wd = t.workdir or (db.get_project(ctx.conn, t.project).workdir if db.get_project(ctx.conn, t.project) else "") or os.getcwd()
        timeout_s = db.parse_dur(config.get_cfg(ctx.conn, "verify_timeout")) or 600.0
        try:
            from agentboard.runtime import verify as rt_verify
            ok, out_tail = rt_verify.run_verify(t.verify, wd, timeout_s=int(timeout_s))
        except ImportError:
            proc = subprocess.run(t.verify, shell=True, cwd=wd, capture_output=True, text=True, timeout=timeout_s)
            ok = proc.returncode == 0
            out_tail = (proc.stdout + "\n" + proc.stderr).strip()[-2000:]
        if not ok:
            raise ValueError(f"verify command failed for {tid}: {out_tail}")

    updated = db.update_task(
        ctx.conn,
        tid,
        status="done",
        owner=None,
        lease_until=None,
        park=None,
        result=result_text,
        outcome_tag="agent_done",
    )
    db.emit_event(ctx.conn, ctx.actor, "done", {"result": result_text[:400]}, project=t.project, goal_id=t.goal_id, task_id=tid)
    return updated.to_dict()


def _h_task_fail(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    tid = str(args["task_id"])
    t = db.get_task(ctx.conn, tid)
    if t is None:
        raise KeyError(f"task not found: {tid!r}")
    reason = str(args.get("reason") or "failed").strip()
    updated = db.update_task(
        ctx.conn,
        tid,
        status="dead",
        owner=None,
        lease_until=None,
        park=None,
        result=reason,
        outcome_tag="failed",
    )
    db.emit_event(ctx.conn, ctx.actor, "dead", {"reason": reason[:400]}, project=t.project, goal_id=t.goal_id, task_id=tid)
    return updated.to_dict()


def _h_task_park(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    tid = str(args["task_id"])
    t = db.get_task(ctx.conn, tid)
    if t is None:
        raise KeyError(f"task not found: {tid!r}")
    park: dict[str, Any] = {"note": str(args.get("note") or ""), "at": db.now()}
    if args.get("pid") is not None:
        park["kind"] = "pid"
        park["pid"] = int(args["pid"])
    elif args.get("file"):
        park["kind"] = "file"
        park["path"] = str(args["file"])
    elif args.get("until"):
        park["kind"] = "until"
        park["until"] = db.parse_time(args["until"])
    else:
        raise ValueError("park requires --pid, --file, or --until")
    updated = db.update_task(ctx.conn, tid, status="open", owner=None, lease_until=None, park=park)
    db.emit_event(ctx.conn, ctx.actor, "parked", park, project=t.project, goal_id=t.goal_id, task_id=tid)
    return updated.to_dict()


def _h_task_defer(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    tid = str(args["task_id"])
    t = db.get_task(ctx.conn, tid)
    if t is None:
        raise KeyError(f"task not found: {tid!r}")
    after = args.get("after")
    until = args.get("until")
    if not after and not until:
        raise ValueError("defer requires --after TASK_ID or --until TIME")
    if after:
        db.add_dep(ctx.conn, tid, str(after))
    nb = db.parse_time(until) if until else t.not_before
    updated = db.update_task(ctx.conn, tid, status="open", owner=None, lease_until=None, not_before=nb)
    if args.get("why"):
        db.post_message(ctx.conn, f"task:{tid}", "worker", ctx.actor, f"deferred: {args['why']}")
    db.emit_event(ctx.conn, ctx.actor, "deferred", {"after": after, "not_before": nb}, project=t.project, goal_id=t.goal_id, task_id=tid)
    return updated.to_dict()


def _h_task_release(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    tid = str(args["task_id"])
    t = db.get_task(ctx.conn, tid)
    if t is None:
        raise KeyError(f"task not found: {tid!r}")
    updated = db.update_task(ctx.conn, tid, status="open", owner=None, lease_until=None, park=None)
    if args.get("why"):
        db.post_message(ctx.conn, f"task:{tid}", "worker", ctx.actor, f"released: {args['why']}")
    db.emit_event(ctx.conn, ctx.actor, "released", {"why": args.get("why")}, project=t.project, goal_id=t.goal_id, task_id=tid)
    return updated.to_dict()


def _h_task_edit(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    from agentboard.overseer import notify, proactive

    tid = str(args["task_id"])
    t = db.get_task(ctx.conn, tid)
    if t is None:
        raise KeyError(f"task not found: {tid!r}")
    updates: dict[str, Any] = {}
    for k in ("title", "body", "type", "complexity", "priority", "route_pin", "workdir", "cmd", "verify", "hold_reason"):
        if args.get(k) is not None:
            updates[k] = args[k]
    if args.get("recur_every") is not None:
        rv = str(args["recur_every"]).strip()
        if rv:
            db.parse_dur(rv)
            updates["recur_every"] = rv
        else:
            updates["recur_every"] = None
    if args.get("not_before") is not None:
        nv = str(args["not_before"]).strip()
        updates["not_before"] = db.parse_time(nv) if nv else None
    if args.get("runnable") is not None:
        updates["runnable"] = _parse_bool(args["runnable"])
    if args.get("resource") is not None:
        updates["resources"] = _split_list(args["resource"])
    if args.get("dep") is not None:
        for d in _split_list(args["dep"]):
            db.add_dep(ctx.conn, tid, d)

    label_updates: dict[str, Any] = {}
    if args.get("max_runs") is not None:
        mr = int(args["max_runs"])
        label_updates["max_runs"] = mr if mr > 0 else None
    if args.get("ends") is not None:
        ev = str(args["ends"]).strip()
        if ev:
            db.parse_time(ev)
            label_updates["ends"] = ev
        else:
            label_updates["ends"] = None
    if args.get("watch_cmd") is not None:
        wc = str(args["watch_cmd"]).strip()
        label_updates["watch_cmd"] = wc if wc else None
    if args.get("watch_mode") is not None:
        label_updates["watch_mode"] = str(args["watch_mode"]).strip() or None
    if args.get("opportunistic") is not None:
        label_updates["opportunistic"] = _parse_bool(args["opportunistic"])

    changes = proactive.compute_edit_changes(t, updates, label_updates=label_updates)
    if proactive.needs_edit_approval(ctx.conn, t, changes, actor=ctx.actor):
        staged = proactive.stage_edit_proposal(
            ctx.conn,
            t,
            updates,
            changes,
            label_updates=label_updates,
            actor=ctx.actor,
        )
        notify.notify_if_configured(
            ctx.conn,
            "edit_proposed",
            f"AgentBoard Edit Proposal ({t.project})",
            f"{t.id}: {t.title}",
            project=t.project,
            goal_id=t.goal_id,
            task_id=t.id,
        )
        out = staged.to_dict()
        out["awaiting_edit_approval"] = True
        out["changes"] = changes
        return out

    if label_updates:
        merged_labels = dict(t.labels or {})
        for lk, lv in label_updates.items():
            if lv is None:
                merged_labels.pop(lk, None)
            else:
                merged_labels[lk] = lv
        updates["labels"] = merged_labels
    return db.update_task(ctx.conn, tid, **updates).to_dict() if updates else t.to_dict()


def _h_task_approve(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    from agentboard.overseer import proactive

    return proactive.approve_task(
        ctx.conn,
        str(args["task_id"]),
        actor=ctx.actor,
        always=bool(args.get("always")),
        force=bool(args.get("force")),
    )


def _h_task_deny(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    from agentboard.overseer import proactive

    return proactive.deny_task(
        ctx.conn,
        str(args["task_id"]),
        actor=ctx.actor,
        reason=str(args.get("why") or ""),
        remember=not bool(args.get("no_remember")),
    )


def _h_task_retry(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    tid = str(args["task_id"])
    t = db.get_task(ctx.conn, tid)
    if t is None:
        raise KeyError(f"task not found: {tid!r}")
    updated = db.update_task(
        ctx.conn,
        tid,
        status="open",
        runnable=True,
        hold_reason=None,
        owner=None,
        lease_until=None,
        not_before=None,
        park=None,
        attempts=0,
    )
    db.emit_event(ctx.conn, ctx.actor, "retried", {}, project=t.project, goal_id=t.goal_id, task_id=tid)
    return updated.to_dict()


def _h_task_cancel(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    tid = str(args["task_id"])
    t = db.get_task(ctx.conn, tid)
    if t is None:
        raise KeyError(f"task not found: {tid!r}")
    why = str(args.get("why") or "cancelled").strip()
    updated = db.update_task(ctx.conn, tid, status="cancelled", owner=None, lease_until=None, park=None, result=why)
    db.emit_event(ctx.conn, ctx.actor, "cancelled", {"why": why}, project=t.project, goal_id=t.goal_id, task_id=tid)
    return updated.to_dict()


def _h_task_merge(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    from agentboard.runtime import worktree

    return worktree.merge_task(
        ctx.conn,
        str(args["task_id"]),
        branch=args.get("branch"),
        into=args.get("into"),
        push=bool(args.get("push")),
    )


def _h_task_waves(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    from agentboard.overseer import digest

    return digest.compute_waves(ctx.conn, project=_resolve_project(ctx, args))


# ---------------------------------------------------------------- route handlers
def _h_route_ls(ctx: CommandContext, args: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        from agentboard.routing import router
        return list(router.route_scoreboard(ctx.conn))
    except ImportError:
        return [r.to_dict() for r in db.list_routes(ctx.conn, enabled_only=bool(args.get("enabled_only")))]


def _h_route_check(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    from agentboard.harnesses import registry

    harnesses = registry.check_harnesses(ctx.conn)
    routes = [r.to_dict() for r in registry.discover_routes(ctx.conn, probe_models=bool(args.get("probe_models")))]
    return {"harnesses": harnesses, "routes": routes}


def _h_route_add(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    route_key = str(args["route_key"]).strip()
    harness = str(args.get("harness") or route_key.split(":", 1)[0].split("/", 1)[0].split("@", 1)[0])
    model = str(args.get("model") or (route_key.split(":", 1)[1] if ":" in route_key else ""))
    bucket = str(args.get("bucket") or harness)
    rt = db.upsert_route(
        ctx.conn,
        route_key,
        harness,
        model=model,
        bucket=bucket,
        tier_hint=str(args.get("tier_hint") or "standard"),
        cost_rank=int(args.get("cost_rank") if args.get("cost_rank") is not None else 50),
        enabled=True,
        auto_discovered=False,
    )
    return rt.to_dict()


def _h_route_rm(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    rk = str(args["route_key"])
    with db.tx(ctx.conn):
        cur = ctx.conn.execute("DELETE FROM routes WHERE route_key=?", (rk,))
    if cur.rowcount == 0:
        raise KeyError(f"route not found: {rk!r}")
    return {"deleted": rk}


def _h_route_enable(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    return db.update_route_health(
        ctx.conn,
        str(args["route_key"]),
        enabled=True,
        health_state="healthy",
        cooldown_until=None,
        cooldown_reason=None,
    ).to_dict()


def _h_route_disable(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    return db.update_route_health(
        ctx.conn,
        str(args["route_key"]),
        enabled=False,
        health_state="disabled",
        cooldown_reason=str(args.get("reason") or "disabled by user"),
    ).to_dict()


def _parse_json_dict_arg(raw: Any, flag: str) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{flag} must be valid JSON object: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"{flag} must be a JSON object")
    return parsed


def _h_route_caps(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    caps = dict(config.get_cfg(ctx.conn, "caps") or {})
    action = str(args.get("action") or "ls")
    bucket = str(args["bucket"]).strip() if args.get("bucket") else None

    option_keys = (
        "window",
        "max_output",
        "max_cost",
        "max_runs",
        "max_calls",
        "max_5h_pct",
        "max_7d_pct",
        "pace_lead_h",
        "pace_7d_lead_h",
        "ignore_7d_until",
        "provider",
        "windows",
        "max_pct",
        "set_json",
    )
    has_options = any(args.get(k) is not None for k in option_keys)

    if args.get("rm"):
        action = "clear"
    elif action == "ls" and has_options:
        action = "set"

    if action == "ls":
        if bucket:
            return {"caps": {bucket: caps[bucket]} if bucket in caps else {}}
        return {"caps": caps}

    if not bucket:
        raise ValueError(f"bucket name is required for `route caps {action}`")

    if action == "clear":
        existed = bucket in caps
        caps.pop(bucket, None)
        config.set_cfg(ctx.conn, "caps", caps)
        return {"cleared": bucket, "existed": existed, "caps": caps}

    if action == "set":
        if not has_options:
            raise ValueError("provide cap options or --set JSON for `route caps set`")
        if args.get("set_json") is not None:
            spec = _parse_json_dict_arg(args["set_json"], "--set")
        else:
            spec = dict(caps.get(bucket) or {})

        if args.get("window") is not None:
            win = str(args["window"]).strip()
            dur_s = db.parse_dur(win)
            if not dur_s or dur_s <= 0:
                raise ValueError(f"invalid --window duration: {win!r}")
            spec["window"] = win
        for int_k in ("max_output", "max_runs", "max_calls"):
            if args.get(int_k) is not None:
                spec[int_k] = int(args[int_k])
        for flt_k in ("max_cost", "max_5h_pct", "max_7d_pct", "pace_lead_h", "pace_7d_lead_h"):
            if args.get(flt_k) is not None:
                spec[flt_k] = float(args[flt_k])
        if args.get("provider") is not None:
            prov = str(args["provider"]).strip()
            if prov:
                spec["provider"] = prov
            else:
                spec.pop("provider", None)
        if args.get("ignore_7d_until") is not None:
            raw_ig = args["ignore_7d_until"]
            if str(raw_ig).strip().lower() in ("", "none", "null", "clear", "0"):
                spec.pop("ignore_7d_until", None)
            else:
                ts = db.parse_time(raw_ig)
                if ts is None:
                    raise ValueError(f"invalid --ignore-7d-until value: {raw_ig!r}")
                spec["ignore_7d_until"] = float(ts)
        if args.get("windows") is not None:
            w_dict = _parse_json_dict_arg(args["windows"], "--windows")
            clean_w: dict[str, float] = {}
            for dur_k, lim_v in w_dict.items():
                dur_s = db.parse_dur(str(dur_k))
                if not dur_s or dur_s <= 0:
                    raise ValueError(f"invalid duration in --windows: {dur_k!r}")
                clean_w[str(dur_k)] = float(lim_v)
            spec["windows"] = clean_w
        if args.get("max_pct") is not None:
            mp_dict = _parse_json_dict_arg(args["max_pct"], "--max-pct")
            spec["max_pct"] = {str(k): float(v) for k, v in mp_dict.items()}

        caps[bucket] = spec
        config.set_cfg(ctx.conn, "caps", caps)
        return {"bucket": bucket, "cap": spec, "caps": caps}

    raise ValueError(f"unknown route caps action: {action!r}")


def _h_route_limits(ctx: CommandContext, args: dict[str, Any]) -> list[dict[str, Any]]:
    now_ts = db.now()
    rows = []
    for r in db.list_routes(ctx.conn):
        if r.health_state in ("cooldown", "degraded") or (r.cooldown_until and r.cooldown_until > now_ts):
            rows.append(r.to_dict())
    return rows


def _h_route_usage(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    since_s = db.parse_dur(args["since"]) if args.get("since") else None
    try:
        from agentboard.routing import quota
        if args.get("harvest"):
            quota.harvest(ctx.conn)
        return {
            "buckets": quota.buckets_report(ctx.conn),
            "summary": quota.usage_summary(
                ctx.conn,
                by=str(args.get("by") or "bucket"),
                since_s=since_s,
                limit=int(args.get("limit") or 30),
            ),
        }
    except ImportError:
        return {"buckets": [], "summary": db.sum_usage(ctx.conn, since_ts=(db.now() - since_s) if since_s else None)}


def _h_route_outcomes(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    from agentboard.routing import outcomes

    since_s = db.parse_dur(args["since"]) if args.get("since") else None
    rep = outcomes.ledger(
        ctx.conn,
        since_s=since_s,
        by=str(args.get("by") or "type,harness,route"),
        project=_resolve_project(ctx, args),
    )
    return rep


def _h_route_endpoints(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    endpoints = dict(config.get_cfg(ctx.conn, "endpoints") or {})
    name = args.get("name")
    if name and args.get("base_url"):
        endpoints[str(name)] = {
            "base_url": str(args["base_url"]),
            "api_key_env": str(args.get("api_key_env") or ""),
            "context": int(args.get("context") or 32768),
            "bucket": str(args.get("bucket") or name),
        }
        config.set_cfg(ctx.conn, "endpoints", endpoints)
    elif name and args.get("rm"):
        endpoints.pop(str(name), None)
        config.set_cfg(ctx.conn, "endpoints", endpoints)
    return {"endpoints": endpoints}


# ---------------------------------------------------------------- sys handlers
def _h_sys_runner(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "status")
    val = args.get("value")
    if action == "status":
        try:
            from agentboard.runtime import runner as rt_runner
            return rt_runner.runner_status(ctx.conn)
        except ImportError:
            from .snapshot import take_snapshot
            return take_snapshot(ctx.conn, closed_limit=0)["runner"]
    if action == "pause":
        config.set_cfg(ctx.conn, "paused", True)
        return {"paused": True}
    if action == "resume":
        config.set_cfg(ctx.conn, "paused", False)
        config.set_cfg(ctx.conn, "draining", False)
        return {"paused": False, "draining": False}
    if action == "drain":
        config.set_cfg(ctx.conn, "draining", True)
        return {"draining": True}
    if action == "reload":
        db.kv_set(ctx.conn, "_runner_reload", True)
        return {"reload_requested": True}
    if action == "stop":
        from agentboard.runtime import runner as rt_runner
        rt_runner.stop_runner(ctx.conn, now_flag=(str(val or "").lower() == "now"))
        return {"stopping": True, "now": str(val or "").lower() == "now"}
    if action == "slots":
        if val is None:
            return {"slots": config.get_cfg(ctx.conn, "slots")}
        return {"slots": config.set_cfg(ctx.conn, "slots", int(val))}
    if action == "kill":
        if val is None:
            raise ValueError("run_id is required for `sys runner kill`")
        run_id = int(val)
        cur = [int(i) for i in (db.kv_get(ctx.conn, "_kill_runs", []) or [])]
        if run_id not in cur:
            cur.append(run_id)
        db.kv_set(ctx.conn, "_kill_runs", cur)
        return {"kill_requested": run_id, "kill_runs": cur}
    raise ValueError(f"unknown sys runner action: {action!r}")


def _h_sys_config(ctx: CommandContext, args: dict[str, Any]) -> Any:
    action = str(args.get("action") or "ls")
    key = args.get("key")
    val = args.get("value")
    if action == "ls":
        return config.all_cfg(ctx.conn, include_advanced=bool(args.get("all")))
    if not key:
        raise ValueError(f"config key is required for `sys config {action}`")
    if action == "get":
        return {key: config.get_cfg(ctx.conn, key)}
    if action == "set":
        if val is None:
            raise ValueError("config value is required for `sys config set`")
        return {key: config.set_cfg(ctx.conn, key, val)}
    if action == "unset":
        return {"unset": key, "changed": config.unset_cfg(ctx.conn, key)}
    raise ValueError(f"unknown config action: {action!r}")


def _h_sys_priors(ctx: CommandContext, args: dict[str, Any]) -> Any:
    from agentboard.routing import priors

    if args.get("refresh"):
        n = priors.refresh_priors(ctx.conn)
        return {"refreshed": n}
    if args.get("mine"):
        return priors.mine(ctx.conn, project=_resolve_project(ctx, args))
    proj = _resolve_project(ctx, args, "default") or "default"
    ttype = str(args.get("type") or "code")
    return {"project": proj, "type": ttype, "priors": priors.get_priors_for(ctx.conn, proj, ttype)}


def _h_sys_selfheal(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    from agentboard.runtime import selfheal

    return selfheal.selfheal_tick(ctx.conn, force=bool(args.get("force", True)))


def _h_sys_worktrees(ctx: CommandContext, args: dict[str, Any]) -> list[dict[str, Any]]:
    from agentboard.runtime import worktree

    return worktree.prune_worktrees(
        ctx.conn,
        apply=bool(args.get("apply")),
        include_unmerged=bool(args.get("include_unmerged")),
        project=_resolve_project(ctx, args),
    )


def _h_sys_packs(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    installed = [
        {
            "name": p.name,
            "version": p.version,
            "description": p.description,
            "root": str(p.root),
            "rules": len(p.rules),
            "templates": sorted(p.templates),
            "hooks": sorted(p.hooks),
        }
        for p in pack_loader.list_installed_packs(ctx.home)
    ]
    wd = args.get("workdir")
    proj_name = _resolve_project(ctx, args)
    if not wd and proj_name:
        p = db.get_project(ctx.conn, proj_name)
        if p:
            wd = p.workdir
    local_pack = pack_loader.load_pack(project_workdir=wd, home=ctx.home) if wd else None
    return {
        "installed": installed,
        "project_pack": (
            {
                "name": local_pack.name,
                "version": local_pack.version,
                "root": str(local_pack.root),
                "rules": local_pack.rules,
                "templates": sorted(local_pack.templates),
                "hooks": sorted(local_pack.hooks),
            }
            if local_pack
            else None
        ),
    }


def _h_sys_snapshot(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    from .snapshot import take_snapshot

    tail_run: int | None = None
    tail_bytes = 4000
    if args.get("tail"):
        raw_tail = str(args["tail"])
        if ":" in raw_tail:
            r_str, b_str = raw_tail.split(":", 1)
            tail_run = int(r_str)
            tail_bytes = int(b_str)
        else:
            tail_run = int(raw_tail)
    return take_snapshot(
        ctx.conn,
        project=_resolve_project(ctx, args),
        closed_limit=int(args.get("closed") if args.get("closed") is not None else 40),
        events_after=int(args["events_after"]) if args.get("events_after") is not None else None,
        events_limit=int(args.get("events_limit") if args.get("events_limit") is not None else 200),
        tail_run=tail_run,
        tail_bytes=tail_bytes,
    )


def _h_sys_unseen(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    from agentboard.overseer import proactive

    since_val = args.get("since")
    since_ts = float(since_val) if since_val is not None else None
    consumer = str(args.get("consumer") or "").strip() or None
    limit_val = args.get("limit")
    limit = 20 if limit_val is None else int(limit_val)
    return proactive.build_unseen_digest(
        ctx.conn,
        since_ts=since_ts,
        project=_resolve_project(ctx, args),
        consumer=consumer,
        mark_seen=bool(args.get("mark_seen")),
        limit=limit,
    )


def _h_sys_whoami(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    return {
        "actor": ctx.actor,
        "home": str(ctx.home),
        "db_path": str(db.db_path(ctx.home)),
        "project": _resolve_project(ctx, args),
        "ab_task": os.environ.get("AB_TASK"),
        "ab_run": os.environ.get("AB_RUN"),
    }


def _h_sys_version(ctx: CommandContext, args: dict[str, Any]) -> dict[str, Any]:
    return {
        "version": _sanity.version_string(),
        "code_version": db.code_version(),
        "schema_version": db.SCHEMA_VERSION,
        "checkout": str(_sanity.checkout_root()),
    }


# ---------------------------------------------------------------- Registry
COMMANDS: tuple[CommandSpec, ...] = (
    # Top-level human commands
    CommandSpec(
        "init", "", "init", "Discover installed CLIs/endpoints, initialize DB, and optionally register repo.", _h_init,
        args=(
            ArgSpec("workdir", ("--workdir", "-w"), help="Repo directory to inspect."),
            ArgSpec("project", ("--project", "-p"), help="Project name to create or update."),
            ArgSpec("here", ("--here",), kind="bool", default=False, help="Register workdir as a project even without .git."),
            ArgSpec("probe_models", ("--probe-models",), kind="bool", default=False, help="Probe harnesses/endpoints for model lists."),
        ),
    ),
    CommandSpec(
        "up", "", "up", "Start the background runner & autonomous Overseer daemon.", _h_up,
        args=(
            ArgSpec("service", ("--service",), kind="bool", default=False, help="Print systemd user unit template instead of starting."),
            ArgSpec("foreground", ("--foreground",), kind="bool", default=False, help="Run the runner loop in the foreground."),
        ),
        mcp_expose=False,
    ),
    CommandSpec(
        "down", "", "down", "Stop the background runner.", _h_down,
        args=(ArgSpec("now", ("--now",), kind="bool", default=False, help="Stop immediately instead of waiting for active runs."),),
    ),
    CommandSpec(
        "goal", "", "goal", "Hand a high-level goal to the Overseer.", _h_goal,
        args=(
            ArgSpec("title", positional=True, required=True, help="Goal title / intent."),
            ArgSpec("brief", ("--brief", "-b"), default="", help="Detailed requirements, constraints, or verify expectations."),
            ArgSpec("project", ("--project", "-p"), help="Target project name."),
            ArgSpec("workdir", ("--workdir", "-w"), help="Project working directory."),
            ArgSpec("autonomy", ("--autonomy",), choices=AUTONOMY_MODES, help="Project autonomy override."),
            ArgSpec("cost_mode", ("--cost-mode",), choices=COST_MODES, help="Project cost mode override."),
            ArgSpec("sync", ("--sync",), kind="bool", default=False, help="Run the initial Overseer planning turn synchronously."),
            ArgSpec("follow", ("--follow", "-f"), kind="bool", default=False, help="Wait briefly for the initial Overseer reply."),
        ),
    ),
    CommandSpec(
        "chat", "", "chat", "Talk with the built-in Overseer (one-shot message or interactive REPL).", _h_chat,
        args=(
            ArgSpec("message", positional=True, nargs="?", help="Message for the Overseer (omit in CLI for interactive REPL)."),
            ArgSpec("project", ("--project", "-p"), help="Scope chat to a project."),
            ArgSpec("goal", ("--goal", "-g"), help="Scope chat to a goal ID."),
            ArgSpec("sync", ("--sync",), kind="bool", default=False, help="Run Overseer turn synchronously."),
            ArgSpec("wait", ("--wait",), kind="float", default=0.0, help="Wait up to N seconds for an Overseer reply."),
        ),
    ),
    CommandSpec(
        "status", "", "status", "One-screen summary of goals, running tasks, blockers, spend, and routes.", _h_status,
        args=(ArgSpec("project", ("--project", "-p"), help="Filter by project."),),
    ),
    CommandSpec(
        "projects", "", "projects", "Manage projects (ls | add | set | rm).", _h_projects,
        args=(
            ArgSpec("action", positional=True, nargs="?", default="ls", choices=("ls", "add", "set", "rm"), help="Action to perform."),
            ArgSpec("name", positional=True, nargs="?", help="Project name (for add/set/rm)."),
            ArgSpec("workdir", ("--workdir", "-w"), help="Project directory."),
            ArgSpec("description", ("--description",), help="Project description."),
            ArgSpec("autonomy", ("--autonomy",), choices=AUTONOMY_MODES, help="Autonomy mode."),
            ArgSpec("cost_mode", ("--cost-mode",), choices=COST_MODES, help="Cost/quality mode."),
            ArgSpec("budget", ("--budget",), kind="float", help="Project USD budget."),
            ArgSpec("slots", ("--slots",), kind="int", help="Max concurrent worker slots for this project."),
            ArgSpec("allowed_routes", ("--allowed-routes",), help="Comma-separated allowed route keys."),
            ArgSpec("pack", ("--pack",), help="Pack path or installed pack name."),
            ArgSpec("paused", ("--paused",), help="Set paused true|false."),
            ArgSpec("instructions", ("--instructions",), help="Persistent project instructions."),
        ),
    ),
    CommandSpec(
        "tui", "", "tui", "Launch the Rust terminal UI (Overseer Chat & Goals).", _h_tui,
        args=(ArgSpec("no_fx", ("--no-fx",), kind="bool", default=False, help="Disable tachyonfx animations."),),
        mcp_expose=False,
    ),
    CommandSpec(
        "web", "", "web", "Start the local Web UI & live SSE dashboard.", _h_web,
        args=(
            ArgSpec("port", ("--port",), kind="int", default=7420, help="HTTP port (default 7420)."),
            ArgSpec("host", ("--host",), default="127.0.0.1", help="Bind host (default 127.0.0.1)."),
            ArgSpec("open", ("--open",), kind="bool", default=False, help="Open browser automatically."),
        ),
        mcp_expose=False,
    ),
    CommandSpec("mcp", "", "mcp", "Run the auto-generated stdio MCP server.", _h_mcp, mcp_expose=False),
    CommandSpec(
        "import-v1", "", "import-v1", "One-time importer for active projects & open tasks from a v1 SQLite database.", _h_import_v1,
        args=(
            ArgSpec("path", positional=True, required=True, help="Path to the v1 SQLite database file."),
            ArgSpec("dry_run", ("--dry-run",), kind="bool", default=False, help="Preview import counts without committing."),
        ),
    ),
    # `ab task ...`
    CommandSpec(
        "task.add", "task", "add", "Create a task.", _h_task_add,
        args=(
            ArgSpec("title", positional=True, required=True, help="Task title."),
            ArgSpec("body", ("--body", "-b"), default="", help="Detailed assignment instructions."),
            ArgSpec("project", ("--project", "-p"), help="Project name."),
            ArgSpec("goal", ("--goal", "-g"), help="Parent goal ID."),
            ArgSpec("key", ("--key",), help="Idempotent deduplication key."),
            ArgSpec("type", ("--type", "-t"), choices=TASK_TYPES, default="code", help="Task type."),
            ArgSpec("complexity", ("--complexity", "-c"), choices=TASK_COMPLEXITIES, default="standard", help="Complexity tier."),
            ArgSpec("dep", ("--dep",), kind="list", help="Dependency task ID(s) (comma-separated or repeated)."),
            ArgSpec("verify", ("--verify",), help="Shell verify command run on `ab task done`."),
            ArgSpec("cmd", ("--cmd",), help="Shell command for `cmd` tasks."),
            ArgSpec("resource", ("--resource", "-r"), kind="list", help="Required resource pool name(s)."),
            ArgSpec("priority", ("--priority",), kind="int", default=0, help="Scheduling priority."),
            ArgSpec("route_pin", ("--route-pin",), help="Pin task to a specific route key."),
            ArgSpec("workdir", ("--workdir", "-w"), help="Override task working directory."),
            ArgSpec("recur_every", ("--recur",), help="Recurrence interval for recurring tasks."),
            ArgSpec("not_before", ("--after",), help="Defer launch until time/duration."),
            ArgSpec("max_runs", ("--max-runs",), kind="int", help="Maximum runs for a recurring task."),
            ArgSpec("ends", ("--ends",), help="End time/duration after which a recurring task stops."),
            ArgSpec("watch_cmd", ("--watch-cmd",), help="Zero-token shell probe run before launching a recurring task (skips run when unchanged)."),
            ArgSpec("watch_mode", ("--watch-mode",), choices=("change", "fail"), help="Trigger mode for --watch-cmd: 'change' (default) or 'fail' (non-zero exit triggers)."),
            ArgSpec("opportunistic", ("--opportunistic",), kind="bool", default=False, help="Run only when slots and RAM have idle headroom."),
            ArgSpec("propose", ("--propose",), kind="bool", default=False, help="Hold task behind a user approval card before running."),
            ArgSpec("reason", ("--reason",), help="Short rationale displayed on a proposal approval card."),
            ArgSpec("manual", ("--manual",), kind="bool", default=False, help="Create with runnable=false."),
        ),
    ),
    CommandSpec(
        "task.plan", "task", "plan", "Create a dependency DAG of tasks atomically from JSON.", _h_task_plan,
        args=(
            ArgSpec("file", ("--file", "-f"), help="Path to JSON plan file."),
            ArgSpec("json", ("--json-plan",), help="Inline JSON array of task specs."),
            ArgSpec("project", ("--project", "-p"), help="Default project name."),
            ArgSpec("goal", ("--goal", "-g"), help="Default parent goal ID."),
        ),
    ),
    CommandSpec(
        "task.ls", "task", "ls", "List tasks.", _h_task_ls,
        args=(
            ArgSpec("project", ("--project", "-p"), help="Filter by project."),
            ArgSpec("goal", ("--goal", "-g"), help="Filter by goal ID."),
            ArgSpec("status", ("--status", "-s"), help="Filter by status."),
            ArgSpec("ready", ("--ready",), kind="bool", default=False, help="Show only ready-to-run tasks."),
            ArgSpec("limit", ("--limit",), kind="int", default=100, help="Maximum rows."),
        ),
    ),
    CommandSpec(
        "task.show", "task", "show", "Show detailed task info, notes, runs, and dependents.", _h_task_show,
        args=(ArgSpec("task_id", positional=True, required=True, help="Task ID."),),
    ),
    CommandSpec(
        "task.claim", "task", "claim", "Claim an open task.", _h_task_claim,
        args=(
            ArgSpec("task_id", positional=True, required=True, help="Task ID."),
            ArgSpec("lease", ("--lease",), help="Lease duration (e.g. 30m)."),
        ),
    ),
    CommandSpec(
        "task.note", "task", "note", "Append a note to a task thread.", _h_task_note,
        args=(
            ArgSpec("task_id", positional=True, required=True, help="Task ID."),
            ArgSpec("text", positional=True, required=True, help="Note text."),
        ),
    ),
    CommandSpec(
        "task.done", "task", "done", "Mark a task done (running its verify check if configured).", _h_task_done,
        args=(
            ArgSpec("task_id", positional=True, required=True, help="Task ID."),
            ArgSpec("result", positional=True, nargs="?", default="done", help="Concise verified result summary."),
            ArgSpec("verify_skip", ("--verify-skip",), kind="bool", default=False, help="Skip running task.verify."),
        ),
    ),
    CommandSpec(
        "task.fail", "task", "fail", "Mark a task failed/dead with a concrete reason.", _h_task_fail,
        args=(
            ArgSpec("task_id", positional=True, required=True, help="Task ID."),
            ArgSpec("reason", positional=True, nargs="?", default="failed", help="Failure reason."),
        ),
    ),
    CommandSpec(
        "task.park", "task", "park", "Park a task on a detached PID, file, or wake time.", _h_task_park,
        args=(
            ArgSpec("task_id", positional=True, required=True, help="Task ID."),
            ArgSpec("pid", ("--pid",), kind="int", help="Detached process PID."),
            ArgSpec("file", ("--file",), help="File path to wait on."),
            ArgSpec("until", ("--until",), help="Wake time or duration."),
            ArgSpec("note", ("--note",), default="", help="Park context note."),
        ),
    ),
    CommandSpec(
        "task.defer", "task", "defer", "Defer a task until another task finishes or a time elapses.", _h_task_defer,
        args=(
            ArgSpec("task_id", positional=True, required=True, help="Task ID."),
            ArgSpec("after", ("--after",), help="Dependency task ID."),
            ArgSpec("until", ("--until",), help="Defer until time/duration."),
            ArgSpec("why", ("--why",), help="Reason for deferral."),
        ),
    ),
    CommandSpec(
        "task.release", "task", "release", "Release a claimed task back to open.", _h_task_release,
        args=(
            ArgSpec("task_id", positional=True, required=True, help="Task ID."),
            ArgSpec("why", ("--why",), help="Reason for release."),
        ),
    ),
    CommandSpec(
        "task.edit", "task", "edit", "Edit fields or dependencies of a task.", _h_task_edit,
        args=(
            ArgSpec("task_id", positional=True, required=True, help="Task ID."),
            ArgSpec("title", ("--title",), help="New title."),
            ArgSpec("body", ("--body",), help="New body."),
            ArgSpec("type", ("--type",), choices=TASK_TYPES, help="New task type."),
            ArgSpec("complexity", ("--complexity",), choices=TASK_COMPLEXITIES, help="New complexity."),
            ArgSpec("priority", ("--priority",), kind="int", help="New priority."),
            ArgSpec("route_pin", ("--route-pin",), help="Pin route key."),
            ArgSpec("workdir", ("--workdir",), help="New workdir."),
            ArgSpec("cmd", ("--cmd",), help="New shell command."),
            ArgSpec("verify", ("--verify",), help="New verify command."),
            ArgSpec("hold_reason", ("--hold-reason",), help="Set or clear hold reason."),
            ArgSpec("runnable", ("--runnable",), help="Set runnable true|false."),
            ArgSpec("recur_every", ("--recur",), help="Set or clear recurrence interval."),
            ArgSpec("not_before", ("--after",), help="Set or clear deferred launch time/duration."),
            ArgSpec("max_runs", ("--max-runs",), kind="int", help="Set or clear max runs for recurring task (0 clears)."),
            ArgSpec("ends", ("--ends",), help="Set or clear recurrence end time."),
            ArgSpec("watch_cmd", ("--watch-cmd",), help="Set or clear zero-token watch command."),
            ArgSpec("watch_mode", ("--watch-mode",), choices=("change", "fail"), help="Watch trigger mode ('change' | 'fail')."),
            ArgSpec("opportunistic", ("--opportunistic",), help="Set opportunistic idle-capacity scheduling true|false."),
            ArgSpec("resource", ("--resource",), kind="list", help="Replace required resources."),
            ArgSpec("dep", ("--dep",), kind="list", help="Add dependency task ID(s)."),
        ),
    ),
    CommandSpec(
        "task.approve", "task", "approve", "Approve a proposed task or staged edit so it can run.", _h_task_approve,
        args=(
            ArgSpec("task_id", positional=True, required=True, help="Task ID."),
            ArgSpec("always", ("--always",), kind="bool", default=False, help="Auto-approve future proactive creations in this project (never covers edits)."),
            ArgSpec("force", ("--force",), kind="bool", default=False, help="Approve even if a one-shot --after timestamp already passed."),
        ),
    ),
    CommandSpec(
        "task.deny", "task", "deny", "Decline a proposed task or staged edit and remember the preference.", _h_task_deny,
        args=(
            ArgSpec("task_id", positional=True, required=True, help="Task ID."),
            ArgSpec("why", ("--why",), help="Optional reason recorded so the Overseer avoids similar proposals."),
            ArgSpec("no_remember", ("--no-remember",), kind="bool", default=False, help="Do not record a negative preference in Overseer memory."),
        ),
    ),
    CommandSpec(
        "task.retry", "task", "retry", "Reset a dead/held task to open and runnable.", _h_task_retry,
        args=(ArgSpec("task_id", positional=True, required=True, help="Task ID."),),
    ),
    CommandSpec(
        "task.cancel", "task", "cancel", "Cancel a task.", _h_task_cancel,
        args=(
            ArgSpec("task_id", positional=True, required=True, help="Task ID."),
            ArgSpec("why", ("--why",), help="Cancellation reason."),
        ),
    ),
    CommandSpec(
        "task.merge", "task", "merge", "Merge a task's worktree branch back into target branch.", _h_task_merge,
        args=(
            ArgSpec("task_id", positional=True, required=True, help="Task ID."),
            ArgSpec("branch", ("--branch",), help="Explicit source branch."),
            ArgSpec("into", ("--into",), help="Target branch."),
            ArgSpec("push", ("--push",), kind="bool", default=False, help="Push merged target branch to origin."),
        ),
    ),
    CommandSpec(
        "task.waves", "task", "waves", "Compute execution waves and critical path for open tasks.", _h_task_waves,
        args=(ArgSpec("project", ("--project", "-p"), help="Filter by project."),),
    ),
    # `ab route ...`
    CommandSpec(
        "route.ls", "route", "ls", "List configured and discovered routes with health & cost stats.", _h_route_ls,
        args=(ArgSpec("enabled_only", ("--enabled",), kind="bool", default=False, help="Only show enabled routes."),),
    ),
    CommandSpec(
        "route.check", "route", "check", "Probe installed harnesses and refresh route discovery.", _h_route_check,
        args=(ArgSpec("probe_models", ("--probe-models",), kind="bool", default=False, help="Probe model catalogs."),),
    ),
    CommandSpec(
        "route.add", "route", "add", "Add or update a route manually.", _h_route_add,
        args=(
            ArgSpec("route_key", positional=True, required=True, help="Route key (e.g. claude:sonnet)."),
            ArgSpec("harness", ("--harness",), help="Harness name."),
            ArgSpec("model", ("--model",), help="Model identifier."),
            ArgSpec("bucket", ("--bucket",), help="Quota bucket name."),
            ArgSpec("tier_hint", ("--tier",), default="standard", choices=("eco", "standard", "strong", "frontier"), help="Tier hint."),
            ArgSpec("cost_rank", ("--cost-rank",), kind="int", default=50, help="Relative cost rank (lower = cheaper)."),
        ),
    ),
    CommandSpec(
        "route.rm", "route", "rm", "Remove a route.", _h_route_rm,
        args=(ArgSpec("route_key", positional=True, required=True, help="Route key."),),
    ),
    CommandSpec(
        "route.enable", "route", "enable", "Enable a route and clear cooldowns.", _h_route_enable,
        args=(ArgSpec("route_key", positional=True, required=True, help="Route key."),),
    ),
    CommandSpec(
        "route.disable", "route", "disable", "Disable a route.", _h_route_disable,
        args=(
            ArgSpec("route_key", positional=True, required=True, help="Route key."),
            ArgSpec("reason", ("--reason",), help="Disable reason."),
        ),
    ),
    CommandSpec(
        "route.caps", "route", "caps", "Inspect or configure bucket caps and subscription pacing guards (ls | set | clear).", _h_route_caps,
        args=(
            ArgSpec("action", positional=True, nargs="?", default="ls", choices=("ls", "set", "clear"), help="Cap action (ls | set | clear)."),
            ArgSpec("bucket", positional=True, nargs="?", help="Bucket name (required for set/clear; optional filter for ls)."),
            ArgSpec("window", ("--window",), help="Rolling soft-cap duration window (e.g. 5h, 24h, 7d)."),
            ArgSpec("max_output", ("--max-output",), kind="int", help="Soft cap on output tokens in window."),
            ArgSpec("max_cost", ("--max-cost",), kind="float", help="Soft cap on USD spend in window."),
            ArgSpec("max_runs", ("--max-runs",), kind="int", help="Soft cap on runs in window."),
            ArgSpec("max_calls", ("--max-calls",), kind="int", help="Soft cap on usage calls in window."),
            ArgSpec("max_5h_pct", ("--max-5h-pct",), kind="float", help="Provider 5h window utilization percent cap."),
            ArgSpec("max_7d_pct", ("--max-7d-pct",), kind="float", help="Provider 7d window utilization percent cap."),
            ArgSpec("pace_lead_h", ("--pace-lead-h",), kind="float", help="Lead hours before window reset for pacing."),
            ArgSpec("pace_7d_lead_h", ("--pace-7d-lead-h",), kind="float", help="Lead hours before 7d reset for weekly pacing."),
            ArgSpec("ignore_7d_until", ("--ignore-7d-until",), help="Ignore 7d cap/pace until time, duration, or epoch (or 'clear')."),
            ArgSpec("provider", ("--provider",), help="Subscription provider name (e.g. opencode-go)."),
            ArgSpec("windows", ("--windows",), help="JSON dict of rolling USD cost caps by duration (e.g. '{\"7d\": 40, \"30d\": 85}')."),
            ArgSpec("max_pct", ("--max-pct",), help="JSON dict of provider percent caps by window (e.g. '{\"5h\": 90, \"7d\": 90, \"30d\": 90}')."),
            ArgSpec("set_json", ("--set",), help="JSON cap spec for bucket (optional base when setting flags)."),
            ArgSpec("rm", ("--rm",), kind="bool", default=False, help="Remove cap for bucket (alias for clear)."),
        ),
    ),
    CommandSpec("route.limits", "route", "limits", "Show routes currently in cooldown or degraded state.", _h_route_limits),
    CommandSpec(
        "route.usage", "route", "usage", "Show token & cost usage across buckets.", _h_route_usage,
        args=(
            ArgSpec("since", ("--since",), help="Duration window (e.g. 24h, 7d)."),
            ArgSpec("by", ("--by",), default="bucket", help="Grouping dimension."),
            ArgSpec("limit", ("--limit",), kind="int", default=30, help="Max rows."),
            ArgSpec("harvest", ("--harvest",), kind="bool", default=False, help="Harvest local harness usage logs first."),
        ),
    ),
    CommandSpec(
        "route.outcomes", "route", "outcomes", "Show accepted-outcome rates, cost/accepted, and failure classes.", _h_route_outcomes,
        args=(
            ArgSpec("since", ("--since",), help="Duration window (e.g. 7d)."),
            ArgSpec("by", ("--by",), default="type,harness,route", help="Grouping fields."),
            ArgSpec("project", ("--project", "-p"), help="Filter by project."),
        ),
    ),
    CommandSpec(
        "route.endpoints", "route", "endpoints", "List or manage OpenAI-compatible endpoints.", _h_route_endpoints,
        args=(
            ArgSpec("name", positional=True, nargs="?", help="Endpoint name."),
            ArgSpec("base_url", ("--base-url",), help="Endpoint base URL."),
            ArgSpec("api_key_env", ("--api-key-env",), help="Env var holding API key."),
            ArgSpec("context", ("--context",), kind="int", help="Context window size."),
            ArgSpec("bucket", ("--bucket",), help="Quota bucket name."),
            ArgSpec("rm", ("--rm",), kind="bool", default=False, help="Remove endpoint."),
        ),
    ),
    # `ab sys ...`
    CommandSpec(
        "sys.runner", "sys", "runner", "Inspect or control the runner (status | pause | resume | drain | reload | stop | slots | kill).", _h_sys_runner,
        args=(
            ArgSpec("action", positional=True, nargs="?", default="status", choices=("status", "pause", "resume", "drain", "reload", "stop", "slots", "kill"), help="Runner action."),
            ArgSpec("value", positional=True, nargs="?", help="Optional value (slot count, run_id for kill, or 'now')."),
        ),
    ),
    CommandSpec(
        "sys.config", "sys", "config", "Inspect or update typed configuration (ls | get | set | unset).", _h_sys_config,
        args=(
            ArgSpec("action", positional=True, nargs="?", default="ls", choices=("ls", "get", "set", "unset"), help="Config action."),
            ArgSpec("key", positional=True, nargs="?", help="Config key."),
            ArgSpec("value", positional=True, nargs="?", help="Value for `set`."),
            ArgSpec("all", ("--all", "-a"), kind="bool", default=False, help="Include advanced keys in `ls`."),
        ),
    ),
    CommandSpec(
        "sys.priors", "sys", "priors", "Inspect, mine, or refresh verified failure/review priors.", _h_sys_priors,
        args=(
            ArgSpec("project", ("--project", "-p"), help="Project name."),
            ArgSpec("type", ("--type", "-t"), default="code", help="Task type."),
            ArgSpec("refresh", ("--refresh",), kind="bool", default=False, help="Re-mine and persist priors."),
            ArgSpec("mine", ("--mine",), kind="bool", default=False, help="Run diagnostic prior mining report."),
        ),
    ),
    CommandSpec(
        "sys.selfheal", "sys", "selfheal", "Run zero-token self-healing maintenance pass.", _h_sys_selfheal,
        args=(ArgSpec("force", ("--force",), kind="bool", default=True, help="Force full stats/priors/worktree refresh."),),
    ),
    CommandSpec(
        "sys.worktrees", "sys", "worktrees", "List or prune isolated task worktrees.", _h_sys_worktrees,
        args=(
            ArgSpec("apply", ("--apply",), kind="bool", default=False, help="Actually remove prunable worktrees."),
            ArgSpec("include_unmerged", ("--include-unmerged",), kind="bool", default=False, help="Include unmerged branches."),
            ArgSpec("project", ("--project", "-p"), help="Filter by project."),
        ),
    ),
    CommandSpec(
        "sys.packs", "sys", "packs", "List installed packs and project-local `.ab` pack.", _h_sys_packs,
        args=(
            ArgSpec("project", ("--project", "-p"), help="Project name."),
            ArgSpec("workdir", ("--workdir", "-w"), help="Explicit workdir to inspect."),
        ),
    ),
    CommandSpec(
        "sys.snapshot", "sys", "snapshot", "Emit read-only JSON state snapshot for UIs and automation.", _h_sys_snapshot,
        args=(
            ArgSpec("project", ("--project", "-p"), help="Filter by project."),
            ArgSpec("closed", ("--closed",), kind="int", default=40, help="Closed tasks limit."),
            ArgSpec("events_after", ("--events-after",), kind="int", help="Return events after this ID."),
            ArgSpec("events_limit", ("--events-limit",), kind="int", default=200, help="Max events returned."),
            ArgSpec("tail", ("--tail",), help="Tail run log: RUN_ID[:BYTES]."),
        ),
    ),
    CommandSpec(
        "sys.unseen", "sys", "unseen", "Zero-token digest of board updates since a timestamp or named consumer cursor.", _h_sys_unseen,
        args=(
            ArgSpec("since", ("--since",), kind="float", help="Unix timestamp lower bound (overrides stored consumer cursor)."),
            ArgSpec("project", ("--project", "-p"), help="Filter by project."),
            ArgSpec("consumer", ("--consumer",), help="Named consumer cursor key (e.g. 'hermes')."),
            ArgSpec("mark_seen", ("--mark-seen",), kind="bool", default=False, help="Advance the consumer cursor to now."),
            ArgSpec("limit", ("--limit",), kind="int", default=20, help="Max items per section."),
        ),
    ),
    CommandSpec("sys.whoami", "sys", "whoami", "Show effective actor, AB_HOME, DB path, and run context.", _h_sys_whoami),
    CommandSpec("sys.version", "sys", "version", "Show AgentBoard version, code hash, and checkout path.", _h_sys_version),
)

COMMAND_BY_NAME: dict[str, CommandSpec] = {c.name: c for c in COMMANDS}
COMMAND_BY_MCP: dict[str, CommandSpec] = {c.mcp_name: c for c in COMMANDS if c.mcp_expose}


def mcp_commands() -> tuple[CommandSpec, ...]:
    """Return all commands exposed as MCP tools."""
    return tuple(c for c in COMMANDS if c.mcp_expose)


def dispatch_command(
    name: str,
    args: dict[str, Any] | None = None,
    *,
    conn: sqlite3.Connection | None = None,
    home: Path | str | None = None,
    actor: str = "user",
    project: str | None = None,
    json_mode: bool = False,
) -> Any:
    """Execute a registered CommandSpec by canonical name (e.g. 'goal', 'task.add')."""
    if name not in COMMAND_BY_NAME:
        raise KeyError(f"unknown command: {name!r}")
    spec = COMMAND_BY_NAME[name]
    resolved_home = db.ab_home(home)
    owns_conn = conn is None
    c = conn if conn is not None else db.connect(db.db_path(resolved_home))
    try:
        ctx = CommandContext(conn=c, home=resolved_home, actor=actor, project=project, json_mode=json_mode)
        return spec.handler(ctx, dict(args or {}))
    finally:
        if owns_conn:
            c.close()
