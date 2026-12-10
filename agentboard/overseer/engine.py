"""Overseer execution engine: user messages, goal intake, and headless Overseer turns."""
from __future__ import annotations

import os
import re
import sqlite3
import subprocess
from pathlib import Path
from typing import Any, Callable

from agentboard.core import config, db, hygiene
from agentboard.core.models import Route
from agentboard.packs import loader
from agentboard.prompts import composer

from . import digest, journal, notify, proactive, wake

RunnerFn = Callable[[str, Route | None, str], Any]


def scope_for(*, project: str | None = None, goal_id: str | None = None) -> str:
    """Resolve the canonical message scope for a goal, project, or global Overseer channel."""
    if goal_id:
        return f"goal:{goal_id}"
    if project:
        return f"project:{project}"
    return "overseer"


def send_user_message(
    conn: sqlite3.Connection,
    text: str,
    *,
    project: str | None = None,
    goal_id: str | None = None,
    author: str = "user",
    run_sync: bool = False,
    runner_fn: RunnerFn | None = None,
) -> dict[str, Any]:
    """Post a user message to the Overseer/project/goal scope and optionally run an Overseer turn."""
    body = str(text or "").strip()
    if not body:
        raise ValueError("message text must be non-empty")

    resolved_project = project
    if goal_id and resolved_project is None:
        g = db.get_goal(conn, goal_id)
        if g is not None:
            resolved_project = g.project

    scope = scope_for(project=resolved_project, goal_id=goal_id)
    msg = db.post_message(conn, scope, "user", author, body)
    db.emit_event(
        conn,
        author,
        "user_message",
        {"message_id": msg.id, "scope": scope, "preview": msg.body[:200]},
        project=resolved_project,
        goal_id=goal_id,
        ts=msg.ts,
    )

    turn: dict[str, Any] | None = None
    if run_sync:
        turn = run_overseer_turn(
            conn,
            scope=scope,
            project=resolved_project,
            goal_id=goal_id,
            wake_reason=f"user_message:{scope}",
            level="strong",
            runner_fn=runner_fn,
        )
    return {"message": msg.to_dict(), "turn": turn}


def create_user_goal(
    conn: sqlite3.Connection,
    title: str,
    *,
    brief: str = "",
    project: str | None = None,
    workdir: str = "",
    autonomy: str | None = None,
    cost_mode: str | None = None,
    author: str = "user",
    run_sync: bool = False,
    runner_fn: RunnerFn | None = None,
) -> dict[str, Any]:
    """Ensure project exists, create a Goal, post its initial user message, and optionally run Overseer."""
    clean_title = str(title or "").strip()
    if not clean_title:
        raise ValueError("goal title must be non-empty")

    if project and str(project).strip():
        proj_name = str(project).strip()
    elif workdir and str(workdir).strip():
        proj_name = Path(str(workdir)).expanduser().resolve().name or "default"
    else:
        proj_name = "default"

    existing = db.get_project(conn, proj_name)
    if existing is None:
        resolved_autonomy = autonomy or config.get_cfg(conn, "autonomy")
        resolved_cost_mode = cost_mode or config.get_cfg(conn, "cost_mode")
        proj = db.create_project(
            conn,
            proj_name,
            workdir=str(workdir or ""),
            autonomy=resolved_autonomy,
            cost_mode=resolved_cost_mode,
        )
    else:
        updates: dict[str, Any] = {}
        if workdir and not existing.workdir:
            updates["workdir"] = str(workdir)
        if autonomy is not None:
            updates["autonomy"] = autonomy
        if cost_mode is not None:
            updates["cost_mode"] = cost_mode
        proj = db.update_project(conn, proj_name, **updates) if updates else existing

    goal = db.create_goal(conn, proj.name, clean_title, brief=brief, created_by=author)
    scope = f"goal:{goal.id}"
    msg_body = f"{clean_title}\n\n{brief.strip()}".strip() if brief and brief.strip() else clean_title
    msg = db.post_message(conn, scope, "user", author, msg_body)

    turn: dict[str, Any] | None = None
    if run_sync:
        turn = run_overseer_turn(
            conn,
            scope=scope,
            project=proj.name,
            goal_id=goal.id,
            wake_reason=f"goal_created:{goal.id}",
            level="strong",
            runner_fn=runner_fn,
        )
    return {
        "project": proj.to_dict(),
        "goal": goal.to_dict(),
        "message": msg.to_dict(),
        "turn": turn,
    }


def _select_route_safe(conn: sqlite3.Connection, level: str) -> tuple[Route | None, str | None]:
    try:
        from agentboard.routing import router

        res = router.select_overseer_route(conn, level=level)
        if isinstance(res, tuple):
            return res[0], res[1]
        return res, None
    except ImportError:
        routes = [r for r in db.list_routes(conn, enabled_only=True) if r.health_state != "disabled"]
        if not routes:
            return None, "routing package unavailable and no routes configured"
        if level == "strong":
            ranked = sorted(routes, key=lambda r: (-r.cost_rank, r.route_key))
        else:
            ranked = sorted(routes, key=lambda r: (r.cost_rank, r.route_key))
        return ranked[0], None


def _record_usage_safe(
    conn: sqlite3.Connection,
    run_id: int,
    harness: str,
    bucket: str,
    model: str,
    res: Any,
) -> None:
    try:
        from agentboard.routing import quota

        quota.record_run_usage(conn, run_id, harness, bucket, model, None, res)
        return
    except Exception:
        pass
    inp = int(getattr(res, "input", 0) or 0)
    out = int(getattr(res, "output", 0) or 0)
    cr = int(getattr(res, "cache_read", 0) or 0)
    cw = int(getattr(res, "cache_write", 0) or 0)
    reas = int(getattr(res, "reasoning", 0) or 0)
    cost = getattr(res, "cost_usd", None)
    if any((inp, out, cr, cw, reas)) or cost is not None:
        db.record_usage(
            conn,
            "run",
            f"run:{run_id}",
            harness=harness,
            bucket=bucket,
            model=model,
            task_id=None,
            input=inp,
            output=out,
            cache_read=cr,
            cache_write=cw,
            reasoning=reas,
            cost_usd=cost,
        )


def _record_outcome_safe(conn: sqlite3.Connection, route_key: str | None, *, ok: bool, error_kind: str | None, reset_at: float | None, error: str) -> None:
    if not route_key:
        return
    try:
        from agentboard.routing import router

        router.record_outcome(
            conn,
            route_key,
            accepted=ok,
            infra_fail=(not ok and error_kind in ("unavailable", "timeout")),
            limit_hit=(not ok and error_kind == "limit"),
            auth_fail=(not ok and error_kind == "auth"),
            reset_at=reset_at,
            reason=error,
        )
    except Exception:
        pass


def _normalize_runner_fn_result(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        return {"ok": True, "text": raw}
    if isinstance(raw, dict):
        return {
            "ok": bool(raw.get("ok", True)),
            "text": str(raw.get("text") or raw.get("reply") or ""),
            "summary": raw.get("summary"),
            "decisions": list(raw.get("decisions") or ()),
            "actions": list(raw.get("actions") or ()),
            "model": raw.get("model"),
            "input": int(raw.get("input") or 0),
            "output": int(raw.get("output") or 0),
            "cache_read": int(raw.get("cache_read") or 0),
            "cache_write": int(raw.get("cache_write") or 0),
            "reasoning": int(raw.get("reasoning") or 0),
            "cost_usd": raw.get("cost_usd"),
            "error_kind": raw.get("error_kind"),
            "error": str(raw.get("error") or ""),
        }
    return {
        "ok": bool(getattr(raw, "ok", False)),
        "text": str(getattr(raw, "text", "") or ""),
        "model": getattr(raw, "model", None),
        "input": int(getattr(raw, "input", 0) or 0),
        "output": int(getattr(raw, "output", 0) or 0),
        "cache_read": int(getattr(raw, "cache_read", 0) or 0),
        "cache_write": int(getattr(raw, "cache_write", 0) or 0),
        "reasoning": int(getattr(raw, "reasoning", 0) or 0),
        "cost_usd": getattr(raw, "cost_usd", None),
        "error_kind": getattr(raw, "error_kind", None),
        "error": str(getattr(raw, "error", "") or ""),
    }


_THINK_BLOCK_RE = re.compile(
    r"<(?:thinking|thought)>.*?</(?:thinking|thought)>",
    re.IGNORECASE | re.DOTALL,
)
_SILENT_PREFIX_RE = re.compile(
    r"^\s*(?:\*{1,2}|`)?(?:\[\s*(?:SILENT|SLENT|SILEN|NO_REPLY|HEARTBEAT_OK)\s*\]?|SILENT\s*:|NO_REPLY\b|HEARTBEAT_OK\b)(?:\*{1,2}|`)?\s*[:\-–—]?\s*",
    re.IGNORECASE,
)
_CUTOFF_SILENT_RE = re.compile(r"^\s*\[\s*(?:S(?:I(?:L(?:E(?:N(?:T)?)?)?)?)?)?\s*$", re.IGNORECASE)
_TOOL_NOISE_LINE_RE = re.compile(
    r"^\s*(?:\[tool[^\]]*\]|Tool\s+(?:call|result|output)\s*:|\$\s+ab\b).*$",
    re.IGNORECASE,
)


def _first_line_summary(text: str, limit: int = 240) -> str:
    for line in (text or "").splitlines():
        clean = line.strip()
        if clean:
            return clean[:limit]
    return ""


def parse_overseer_reply(text: str, *, is_background: bool = False) -> tuple[str | None, str]:
    """Classify and clean an Overseer reply into `(chat_text_or_none, journal_summary)`."""
    raw = str(text or "").strip()
    if not raw:
        return None, ""

    cleaned = _THINK_BLOCK_RE.sub("", raw).strip()
    if not cleaned:
        return None, ""

    if is_background:
        lines = cleaned.splitlines()
        while lines and (not lines[0].strip() or _TOOL_NOISE_LINE_RE.match(lines[0])):
            lines.pop(0)
        cleaned = "\n".join(lines).strip()
        if not cleaned:
            return None, _first_line_summary(raw)

    match = _SILENT_PREFIX_RE.match(cleaned)
    if match:
        remainder = cleaned[match.end():].strip()
        return None, _first_line_summary(remainder)

    if is_background and _CUTOFF_SILENT_RE.match(cleaned):
        return None, "silent (truncated marker)"

    if is_background:
        for line in cleaned.splitlines():
            line_match = _SILENT_PREFIX_RE.match(line)
            if line_match:
                remainder = line[line_match.end():].strip()
                return None, _first_line_summary(remainder) or _first_line_summary(cleaned)

    return cleaned, _first_line_summary(cleaned)


def run_overseer_turn(
    conn: sqlite3.Connection,
    *,
    scope: str = "overseer",
    project: str | None = None,
    goal_id: str | None = None,
    wake_reason: str = "",
    level: str = "strong",
    is_background: bool | None = None,
    runner_fn: RunnerFn | None = None,
) -> dict[str, Any]:
    """Execute one autonomous Overseer turn, persist reply + journal, and advance wake cursor."""
    resolved_goal_id = goal_id or (scope[5:] if scope.startswith("goal:") else None)
    resolved_project = project or (scope[8:] if scope.startswith("project:") else None)

    goal_obj = db.get_goal(conn, resolved_goal_id) if resolved_goal_id else None
    if goal_obj is not None and resolved_project is None:
        resolved_project = goal_obj.project
    proj_obj = db.get_project(conn, resolved_project) if resolved_project else None

    digest_text = digest.build_digest(conn, project=resolved_project, goal_id=resolved_goal_id)
    conversation = db.list_messages(conn, scope=scope, limit=30)
    raw_entries = journal.recent_entries(conn, project=resolved_project, limit=15)
    journal_strs = [journal.format_entry(e) for e in raw_entries]
    raw_declines = proactive.recent_declines(conn, project=resolved_project, limit=12)
    decline_strs = [proactive.format_decline(e) for e in raw_declines]
    proactive_mode = proactive.effective_proactive_mode(conn)

    proj_workdir = proj_obj.workdir if proj_obj else ""
    pack_path = proj_obj.pack_path if proj_obj else ""
    pack = loader.load_pack(pack_path or None, project_workdir=proj_workdir or None)
    agents_md = loader.discover_project_instructions(proj_workdir) if proj_workdir else ""

    prompt = composer.compose_overseer_prompt(
        digest_text,
        project=proj_obj,
        goal=goal_obj,
        conversation=conversation,
        journal_entries=journal_strs,
        declines=decline_strs,
        proactive_mode=proactive_mode,
        pack=pack,
        project_agents_md=agents_md,
        wake_reason=wake_reason,
    )

    if proj_workdir and Path(proj_workdir).expanduser().is_dir():
        workdir = str(Path(proj_workdir).expanduser())
    elif db.ab_home().is_dir():
        workdir = str(db.ab_home())
    else:
        workdir = os.getcwd()

    route, route_reason = _select_route_safe(conn, level=level)

    if runner_fn is not None:
        run_row = db.create_run(
            conn,
            task_id=None,
            scope="overseer",
            harness=route.harness if route else "fake",
            model=route.model if route else "fake",
            bucket=route.bucket if route else "fake",
            route_key=route.route_key if route else None,
        )
        try:
            parsed = _normalize_runner_fn_result(runner_fn(prompt, route, workdir))
        except Exception as exc:
            parsed = {"ok": False, "text": "", "error": str(exc), "error_kind": "failed"}

        ok = bool(parsed["ok"])
        reply_text = str(parsed.get("text") or "").strip()
        err_text = str(parsed.get("error") or "").strip()
        db.finish_run(
            conn,
            run_row.id,
            exit_code=0 if ok else 1,
            outcome="done" if ok else (parsed.get("error_kind") or "failed"),
            input=int(parsed.get("input") or 0),
            output=int(parsed.get("output") or 0),
            cache_read=int(parsed.get("cache_read") or 0),
            cache_write=int(parsed.get("cache_write") or 0),
            reasoning=int(parsed.get("reasoning") or 0),
            cost_usd=parsed.get("cost_usd"),
            detail=err_text or None,
        )
        _record_usage_safe(
            conn,
            int(run_row.id),
            route.harness if route else "fake",
            route.bucket if route else "fake",
            str(parsed.get("model") or (route.model if route else "fake") or ""),
            type("_FakeRes", (), parsed)(),
        )
        effective_bg = (not composer.is_direct_user_wake(wake_reason)) if is_background is None else bool(is_background)
        chat_text, parsed_summary = parse_overseer_reply(reply_text, is_background=effective_bg)
        summary = (
            str(parsed.get("summary") or "").strip()
            or parsed_summary
            or err_text
            or ("overseer turn (silent)" if reply_text and chat_text is None else "overseer turn")
        )
        decisions = parsed.get("decisions") or ()
        actions = parsed.get("actions") or ()
    else:
        if route is None:
            return {
                "ok": False,
                "scope": scope,
                "project": resolved_project,
                "goal_id": resolved_goal_id,
                "level": level,
                "wake_reason": wake_reason,
                "route_key": None,
                "run_id": None,
                "reply": "",
                "silent": False,
                "message": None,
                "journal": None,
                "error": route_reason or "no overseer route available",
            }

        from agentboard.harnesses import registry as hreg

        adapter = hreg.get_adapter(route.harness)
        if adapter is None:
            return {
                "ok": False,
                "scope": scope,
                "project": resolved_project,
                "goal_id": resolved_goal_id,
                "level": level,
                "wake_reason": wake_reason,
                "route_key": route.route_key,
                "run_id": None,
                "reply": "",
                "silent": False,
                "message": None,
                "journal": None,
                "error": f"unknown harness adapter: {route.harness}",
            }

        cand = hreg.parse_spec(route.route_key)
        ep = hreg.get_endpoint(conn, cand.endpoint) if cand.endpoint else None
        extra = hreg.extra_args_for(conn, route.harness)
        argv, ep_env = adapter.build(prompt, cand, ep=ep, extra=extra)
        bucket = route.bucket or hreg.bucket_for(
            conn,
            route.harness,
            model=cand.model or route.model,
            endpoint=cand.endpoint,
            provider=cand.provider,
        )

        run_row = db.create_run(
            conn,
            task_id=None,
            scope="overseer",
            harness=route.harness,
            provider=cand.provider,
            endpoint=cand.endpoint,
            model=cand.model or route.model,
            effort=cand.effort,
            bucket=bucket,
            route_key=route.route_key,
            pid=os.getpid(),
        )

        env_overrides: dict[str, str] = {
            "AB_ACTOR": "overseer",
            "AB_HOME": str(db.ab_home()),
            "AB_SCOPE": scope,
        }
        if resolved_project:
            env_overrides["AB_PROJECT"] = resolved_project
        if resolved_goal_id:
            env_overrides["AB_GOAL"] = resolved_goal_id
        if ep_env:
            env_overrides.update({str(k): str(v) for k, v in ep_env.items()})
        env = hygiene.sanitize_env(overrides=env_overrides)

        timeout_s = db.parse_dur(config.get_cfg(conn, "timeout")) or 7200.0
        try:
            proc = subprocess.run(
                argv,
                cwd=workdir,
                env=env,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=timeout_s,
            )
            res = adapter.parse(proc.returncode, proc.stdout, proc.stderr)
            rc = proc.returncode
        except subprocess.TimeoutExpired as exc:
            res = type(
                "_TimeoutResult",
                (),
                {
                    "ok": False,
                    "text": "",
                    "model": cand.model or route.model,
                    "input": 0,
                    "output": 0,
                    "cache_read": 0,
                    "cache_write": 0,
                    "reasoning": 0,
                    "cost_usd": None,
                    "error_kind": "timeout",
                    "error": f"overseer run timed out after {int(timeout_s)}s ({exc.cmd[0] if exc.cmd else route.harness})",
                    "reset_at": None,
                },
            )()
            rc = -1

        ok = bool(getattr(res, "ok", False))
        reply_text = str(getattr(res, "text", "") or "").strip()
        err_kind = getattr(res, "error_kind", None)
        err_text = str(getattr(res, "error", "") or "").strip()
        db.finish_run(
            conn,
            run_row.id,
            exit_code=rc,
            outcome="done" if ok else (err_kind or "failed"),
            input=int(getattr(res, "input", 0) or 0),
            output=int(getattr(res, "output", 0) or 0),
            cache_read=int(getattr(res, "cache_read", 0) or 0),
            cache_write=int(getattr(res, "cache_write", 0) or 0),
            reasoning=int(getattr(res, "reasoning", 0) or 0),
            cost_usd=getattr(res, "cost_usd", None),
            detail=err_text or None,
        )
        _record_usage_safe(
            conn,
            int(run_row.id),
            route.harness,
            bucket,
            str(getattr(res, "model", None) or cand.model or route.model or ""),
            res,
        )
        _record_outcome_safe(
            conn,
            route.route_key,
            ok=ok,
            error_kind=err_kind,
            reset_at=getattr(res, "reset_at", None),
            error=err_text,
        )
        effective_bg = (not composer.is_direct_user_wake(wake_reason)) if is_background is None else bool(is_background)
        chat_text, parsed_summary = parse_overseer_reply(reply_text, is_background=effective_bg)
        summary = (
            parsed_summary
            or err_text
            or (f"overseer turn (silent, {route.route_key})" if reply_text and chat_text is None else f"overseer turn ({route.route_key})")
        )
        decisions = ()
        actions = ()

    posted_msg = (
        db.post_message(conn, scope, "overseer", "overseer", chat_text)
        if chat_text
        else None
    )
    if posted_msg is not None and effective_bg and chat_text:
        notify.notify_if_configured(
            conn,
            "overseer_reply",
            f"AgentBoard Overseer ({resolved_project or 'board'})",
            chat_text[:400],
            project=resolved_project,
            goal_id=resolved_goal_id,
            payload={"message_id": posted_msg.id, "scope": scope, "wake_reason": wake_reason},
        )
    j_entry = journal.append_entry(
        conn,
        project=resolved_project,
        goal_id=resolved_goal_id,
        summary=summary,
        decisions=decisions,
        actions=actions,
    )
    db.emit_event(
        conn,
        "overseer",
        "overseer_turn",
        {
            "scope": scope,
            "level": level,
            "wake_reason": wake_reason,
            "ok": ok,
            "silent": chat_text is None,
            "run_id": run_row.id,
            "route_key": route.route_key if route else None,
        },
        project=resolved_project,
        goal_id=resolved_goal_id,
    )
    wake.advance_wake(conn)

    return {
        "ok": ok,
        "scope": scope,
        "project": resolved_project,
        "goal_id": resolved_goal_id,
        "level": level,
        "wake_reason": wake_reason,
        "route_key": route.route_key if route else None,
        "run_id": run_row.id,
        "reply": chat_text or "",
        "silent": chat_text is None,
        "message": posted_msg.to_dict() if posted_msg else None,
        "journal": j_entry,
        "error": err_text,
    }
