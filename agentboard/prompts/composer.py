"""Single composable layered prompt builder (cache-stable prefix first, dynamic context last)."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Sequence

from agentboard.core.models import Goal, Message, Project, Task
from agentboard.packs.builtins import BUILTIN_TYPES
from agentboard.packs.loader import Pack

_PROMPTS_DIR = Path(__file__).resolve().parent


def load_prompt_template(name: str) -> str:
    """Load one of the built-in markdown prompt contracts (`worker`, `overseer`, `reviewer`)."""
    stem = name[:-3] if name.endswith(".md") else name
    path = _PROMPTS_DIR / f"{stem}.md"
    if not path.is_file():
        raise FileNotFoundError(f"prompt template not found: {path}")
    return path.read_text(encoding="utf-8").strip()


def _field(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _join_layers(layers: list[tuple[str, str]]) -> str:
    blocks: list[str] = []
    for heading, content in layers:
        text = (content or "").strip()
        if not text:
            continue
        if heading:
            blocks.append(f"## {heading}\n{text}")
        else:
            blocks.append(text)
    return "\n\n".join(blocks).strip() + "\n"


def _project_and_pack_layers(
    project: Project | Mapping[str, Any] | None,
    pack: Pack | None,
    project_agents_md: str,
    priors: Sequence[str],
) -> list[tuple[str, str]]:
    layers: list[tuple[str, str]] = []
    proj_lines: list[str] = []
    if project is not None:
        pname = _field(project, "name", "")
        pworkdir = _field(project, "workdir", "")
        pdesc = _field(project, "description", "")
        pinst = _field(project, "instructions", "")
        if pname:
            proj_lines.append(f"- project: {pname}")
        if pworkdir:
            proj_lines.append(f"- workdir: {pworkdir}")
        if pdesc:
            proj_lines.append(f"- description: {pdesc}")
        if pinst:
            proj_lines.append(f"\n{pinst}")
    if proj_lines:
        layers.append(("Project Context", "\n".join(proj_lines)))

    if project_agents_md and project_agents_md.strip():
        layers.append(("Project Instructions (AGENTS.md)", project_agents_md.strip()))

    if pack is not None:
        pack_parts: list[str] = []
        if pack.rules:
            pack_parts.append("\n".join(f"- {r}" for r in pack.rules))
        if pack.instructions:
            pack_parts.append(pack.instructions)
        if pack_parts:
            layers.append((f"Pack Rules ({pack.name})", "\n\n".join(pack_parts)))

    if priors:
        clean_priors = [str(p).strip() for p in priors if str(p).strip()]
        if clean_priors:
            layers.append(("Verified Priors", "\n".join(f"- {p}" for p in clean_priors)))

    return layers


def _dep_results_block(dep_results: Sequence[Mapping[str, Any]]) -> str:
    if not dep_results:
        return ""
    lines: list[str] = []
    for dep in dep_results:
        did = dep.get("id", "?")
        title = dep.get("title", "")
        status = dep.get("status", "")
        result = (dep.get("result") or "").strip()
        header = f"- **{did}** ({status})" + (f": {title}" if title else "")
        lines.append(header)
        if result:
            lines.append(f"  Result: {result}")
        artifacts = dep.get("artifacts") or []
        if artifacts:
            lines.append(f"  Artifacts: {', '.join(str(a) for a in artifacts)}")
    return "\n".join(lines)


def _task_body_block(
    task: Task | Mapping[str, Any],
    *,
    worktree_info: Mapping[str, Any] | None = None,
    run_env_note: str = "",
    run_id: int | None = None,
    actor: str = "",
) -> str:
    tid = _field(task, "id", "")
    project = _field(task, "project", "")
    goal_id = _field(task, "goal_id", None)
    ttype = _field(task, "type", "code")
    complexity = _field(task, "complexity", "standard")
    title = _field(task, "title", "")
    body = (_field(task, "body", "") or "").strip()
    workdir = _field(task, "workdir", "")
    verify = _field(task, "verify", "")

    lines = [
        f"- task_id: {tid}",
        f"- project: {project}",
    ]
    if goal_id:
        lines.append(f"- goal_id: {goal_id}")
    lines.append(f"- type: {ttype} (complexity: {complexity})")
    if run_id is not None:
        lines.append(f"- run_id: {run_id}")
    if actor:
        lines.append(f"- actor: {actor}")
    if worktree_info:
        wt_path = worktree_info.get("path", workdir)
        wt_branch = worktree_info.get("branch", "")
        main_repo = worktree_info.get("repo_root", "")
        lines.append(f"- workdir: {wt_path}")
        if wt_branch:
            lines.append(f"- worktree_branch: {wt_branch} (isolated git worktree; commit here before `ab task done`)")
        if main_repo:
            lines.append(f"- base_repo: {main_repo}")
    elif workdir:
        lines.append(f"- workdir: {workdir}")
    if verify:
        lines.append(f"- verify_command: `{verify}` (automatically checked when you run `ab task done`)")
    if run_env_note:
        lines.append(f"- environment_note: {run_env_note}")

    lines.append(f"\n### Title\n{title}")
    if body:
        lines.append(f"\n### Assignment\n{body}")
    return "\n".join(lines)


def compose_worker_prompt(
    task: Task | Mapping[str, Any],
    *,
    project: Project | Mapping[str, Any] | None = None,
    pack: Pack | None = None,
    project_agents_md: str = "",
    priors: Sequence[str] = (),
    dep_results: Sequence[Mapping[str, Any]] = (),
    resume_context: Mapping[str, Any] | None = None,
    verify_feedback: str = "",
    worktree_info: Mapping[str, Any] | None = None,
    run_env_note: str = "",
    run_id: int | None = None,
    actor: str = "",
) -> str:
    """Build a cache-stable layered prompt for a worker task."""
    layers: list[tuple[str, str]] = [("", load_prompt_template("worker"))]

    ttype = str(_field(task, "type", "code") or "code")
    type_lines: list[str] = []
    if ttype in BUILTIN_TYPES:
        type_lines.append(BUILTIN_TYPES[ttype].instructions)
    if pack is not None:
        pack_type = pack.task_types.get(ttype)
        if isinstance(pack_type, Mapping) and pack_type.get("instructions"):
            type_lines.append(str(pack_type["instructions"]))
        if ttype in pack.templates:
            type_lines.append(pack.templates[ttype].strip())
    if type_lines:
        layers.append((f"Task Type Guidance ({ttype})", "\n\n".join(type_lines)))

    layers.extend(_project_and_pack_layers(project, pack, project_agents_md, priors))

    deps_text = _dep_results_block(dep_results)
    if deps_text:
        layers.append(("Dependency Results", deps_text))

    if resume_context:
        res_lines: list[str] = []
        for k, v in resume_context.items():
            if v:
                res_lines.append(f"- {k}: {v}")
        if res_lines:
            layers.append(("Resume Context", "\n".join(res_lines)))

    if verify_feedback and verify_feedback.strip():
        layers.append(("Previous Verification Failure (Fix Before Done)", verify_feedback.strip()))

    task_labels = _field(task, "labels", {}) or {}
    if isinstance(task_labels, Mapping) and task_labels.get("watch_output"):
        layers.append(("Watch Trigger Output", str(task_labels["watch_output"]).strip()))

    layers.append((
        "THIS RUN",
        _task_body_block(
            task,
            worktree_info=worktree_info,
            run_env_note=run_env_note,
            run_id=run_id,
            actor=actor,
        ),
    ))
    return _join_layers(layers)


def compose_reviewer_prompt(
    task: Task | Mapping[str, Any],
    *,
    author_result: str = "",
    diff_summary: str = "",
    project: Project | Mapping[str, Any] | None = None,
    pack: Pack | None = None,
    project_agents_md: str = "",
    priors: Sequence[str] = (),
    dep_results: Sequence[Mapping[str, Any]] = (),
    worktree_info: Mapping[str, Any] | None = None,
    run_id: int | None = None,
    actor: str = "",
) -> str:
    """Build a cache-stable layered prompt for an independent cross-family review task."""
    layers: list[tuple[str, str]] = [("", load_prompt_template("reviewer"))]
    layers.extend(_project_and_pack_layers(project, pack, project_agents_md, priors))

    deps_text = _dep_results_block(dep_results)
    if deps_text:
        layers.append(("Upstream Deliverables", deps_text))
    if author_result and author_result.strip():
        layers.append(("Author Claimed Result", author_result.strip()))
    if diff_summary and diff_summary.strip():
        layers.append(("Diff Summary", diff_summary.strip()))

    layers.append((
        "THIS RUN",
        _task_body_block(
            task,
            worktree_info=worktree_info,
            run_id=run_id,
            actor=actor,
        ),
    ))
    return _join_layers(layers)


def is_direct_user_wake(wake_reason: str) -> bool:
    """Return True when a wake reason originates from a direct user message or goal intake."""
    low = (wake_reason or "").strip().lower()
    if not low:
        return False
    return any(
        part.strip().startswith(("user_message", "goal_created"))
        for part in low.split(";")
    )


def compose_overseer_prompt(
    digest: str,
    *,
    project: Project | Mapping[str, Any] | None = None,
    goal: Goal | Mapping[str, Any] | None = None,
    conversation: Sequence[Message | Mapping[str, Any]] = (),
    journal_entries: Sequence[str] = (),
    declines: Sequence[str] = (),
    proactive_mode: str = "propose",
    pack: Pack | None = None,
    project_agents_md: str = "",
    wake_reason: str = "",
) -> str:
    """Build a cache-stable layered prompt for an autonomous Overseer turn."""
    layers: list[tuple[str, str]] = [("", load_prompt_template("overseer"))]
    layers.extend(_project_and_pack_layers(project, pack, project_agents_md, ()))

    if journal_entries:
        entries = [str(e).strip() for e in journal_entries if str(e).strip()]
        if entries:
            layers.append(("Overseer Journal", "\n".join(f"- {e}" for e in entries)))

    if declines:
        dec_lines = [str(d).strip() for d in declines if str(d).strip()]
        if dec_lines:
            layers.append((
                "Declined Proposals (Do Not Re-Propose)",
                "\n".join(f"- {d}" for d in dec_lines),
            ))

    mode = str(proactive_mode or "propose").strip().lower()
    if mode != "off":
        autonomy = _field(project, "autonomy", "autonomous") if project is not None else "autonomous"
        if mode == "propose" or autonomy in ("supervised", "balanced"):
            pro_line = (
                "Proactivity is ON (propose mode): when the user mentions time-bound work, follow-ups, "
                "post-deploy/post-merge checks, or recurring watches — or when a goal finishes with a clear next step — "
                "create the task directly with `--propose` (plus `--after`, `--recur`, `--max-runs`, or `--watch-cmd` as appropriate) "
                "instead of merely offering in chat. The approval card IS the user's yes/no. "
                "Check `### Scheduled & Recurring Tasks` first to avoid duplicates, never re-propose anything in `Declined Proposals`, "
                "and never propose work for past events, finished items, or tasks the user explicitly deferred or opted out of."
            )
        else:
            pro_line = (
                "Proactivity is ON (auto mode): you may schedule bounded one-shot follow-ups (`--after`) or change-gated "
                "watch tasks (`--recur` + `--watch-cmd` + `--max-runs`) directly when clearly helpful, while still checking "
                "`### Scheduled & Recurring Tasks` to prevent duplicates and respecting `Declined Proposals`."
            )
        layers.append(("Proactivity Policy", pro_line))

    if goal is not None:
        gid = _field(goal, "id", "")
        gtitle = _field(goal, "title", "")
        gbrief = (_field(goal, "brief", "") or "").strip()
        gstatus = _field(goal, "status", "active")
        g_lines = [f"- goal_id: {gid}", f"- status: {gstatus}", f"- title: {gtitle}"]
        if gbrief:
            g_lines.append(f"\n{gbrief}")
        layers.append(("Active Goal Focus", "\n".join(g_lines)))

    if conversation:
        conv_lines: list[str] = []
        for msg in conversation:
            role = _field(msg, "role", "user")
            author = _field(msg, "author", role)
            body = (_field(msg, "body", "") or "").strip()
            conv_lines.append(f"[{role} / {author}]: {body}")
        layers.append(("Recent Conversation", "\n".join(conv_lines)))

    if wake_reason and wake_reason.strip():
        layers.append(("Wake Reason", wake_reason.strip()))

    layers.append(("Live Digest", (digest or "").strip()))
    if is_direct_user_wake(wake_reason):
        layers.append((
            "Response Requirement",
            "Reply directly to the user in 2-5 short lines max (no essays, no tool narration, no filler).",
        ))
    else:
        layers.append((
            "Response Requirement",
            "Background wake: if nothing needs the user's attention or decision, reply starting with [SILENT] <1-line journal note> so the user chat stays clean. Otherwise keep your update to 2-4 short lines max.",
        ))
    return _join_layers(layers)
