"""2-tier CLI generated directly from `agentboard.api.commands.COMMANDS`."""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from agentboard.core import db

from .commands import COMMANDS, ArgSpec, CommandSpec, dispatch_command

_GROUP_HELP = {
    "task": "Task DAG operations (add, plan, ls, show, claim, note, done, fail, park, defer, release, edit, approve, deny, retry, cancel, merge, waves)",
    "route": "Adaptive route & quota controls (ls, check, add, rm, enable, disable, caps, limits, usage, outcomes, endpoints)",
    "sys": "System diagnostics & configuration (runner, config, priors, selfheal, worktrees, packs, snapshot, unseen, whoami, version)",
}


def _add_arg_to_parser(parser: argparse.ArgumentParser, arg: ArgSpec) -> None:
    kwargs: dict[str, Any] = {"help": arg.help}
    if arg.choices:
        kwargs["choices"] = list(arg.choices)

    if arg.positional:
        if arg.nargs is not None:
            kwargs["nargs"] = arg.nargs
            kwargs["default"] = arg.default
        elif not arg.required:
            kwargs["nargs"] = "?"
            kwargs["default"] = arg.default
        if arg.kind == "int":
            kwargs["type"] = int
        elif arg.kind == "float":
            kwargs["type"] = float
        parser.add_argument(arg.name, **kwargs)
        return

    flags = list(arg.flags) or [f"--{arg.name.replace('_', '-')}"]
    kwargs["dest"] = arg.name
    if arg.kind == "bool":
        kwargs["action"] = "store_true"
        kwargs["default"] = bool(arg.default) if arg.default is not None else False
    elif arg.kind == "list":
        kwargs["action"] = "append"
        kwargs["default"] = None
    elif arg.kind == "int":
        kwargs["type"] = int
        kwargs["default"] = arg.default
    elif arg.kind == "float":
        kwargs["type"] = float
        kwargs["default"] = arg.default
    else:
        kwargs["default"] = arg.default
    if arg.required and arg.kind != "bool":
        kwargs["required"] = True
    parser.add_argument(*flags, **kwargs)


def _add_global_flags(
    p: argparse.ArgumentParser,
    *,
    suppress_defaults: bool = False,
    skip_project: bool = False,
) -> None:
    d_str = argparse.SUPPRESS if suppress_defaults else None
    p.add_argument("--json", dest="_json", action="store_true", default=(argparse.SUPPRESS if suppress_defaults else False), help="Emit machine-readable JSON.")
    if not skip_project:
        p.add_argument("-p", "--project", dest="_project", default=d_str, help="Default project scope.")
    p.add_argument("--as", dest="_actor", default=(argparse.SUPPRESS if suppress_defaults else "user"), help="Actor identity.")
    p.add_argument("--home", dest="_home", default=d_str, help="Override AB_HOME directory.")


def build_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="ab",
        description="AgentBoard v2 — autonomous Overseer, adaptive routing, and isolated task execution.",
    )
    _add_global_flags(root, suppress_defaults=False)
    sub = root.add_subparsers(dest="_top", metavar="COMMAND")

    group_parsers: dict[str, Any] = {}
    for cmd in COMMANDS:
        has_proj = any(a.name == "project" for a in cmd.args)
        if not cmd.group:
            p = sub.add_parser(cmd.verb, help=cmd.summary, description=cmd.summary)
            _add_global_flags(p, suppress_defaults=True, skip_project=has_proj)
            for arg in cmd.args:
                _add_arg_to_parser(p, arg)
            p.set_defaults(_spec=cmd)
            continue

        if cmd.group not in group_parsers:
            gp = sub.add_parser(cmd.group, help=_GROUP_HELP.get(cmd.group, cmd.group))
            _add_global_flags(gp, suppress_defaults=True)
            group_parsers[cmd.group] = gp.add_subparsers(dest=f"_{cmd.group}", metavar="SUBCOMMAND")
        cp = group_parsers[cmd.group].add_parser(cmd.verb, help=cmd.summary, description=cmd.summary)
        _add_global_flags(cp, suppress_defaults=True, skip_project=has_proj)
        for arg in cmd.args:
            _add_arg_to_parser(cp, arg)
        cp.set_defaults(_spec=cmd)

    return root


def _format_human(spec: CommandSpec, result: Any) -> str:
    if result is None:
        return ""
    if spec.name == "up" and isinstance(result, dict) and "service" in result:
        return str(result["service"])
    if spec.name == "status" and isinstance(result, dict):
        r = result.get("runner", {})
        lines = [
            f"Runner: {'running' if r.get('running') else 'stopped'} "
            f"(slots {r.get('active', 0)}/{r.get('slots', 0)}, paused={r.get('paused')}, "
            f"free_ram={r.get('free_gib')} GiB, today=${result.get('today_usd', 0.0):.2f})",
            f"Projects: {len(result.get('projects', []))} | Active goals: {len(result.get('goals', []))} | "
            f"Routes: {result.get('routes_total', 0)} (degraded: {len(result.get('routes_degraded', []))})",
        ]
        for g in result.get("goals", []):
            lines.append(f"  Goal {g['id']} [{g['project']}] ({g['tasks_done']}/{g['tasks_total']}): {g['title']}")
        for c in result.get("running", []):
            lines.append(f"  Running #{c['run_id']} {c.get('task_id') or '-'} [{c.get('harness')}:{c.get('model')}] ({c.get('elapsed_s')}s): {c.get('title')}")
        for p in result.get("pending_approvals", []):
            kind_lbl = "Edit approval" if p.get("kind") == "edit_approval" else "Proposal"
            lines.append(f"  {kind_lbl} {p['id']} [{p['project']}]: {p['title']} — {p.get('detail', '')[:100]}")
        for b in result.get("blocked_tasks", []):
            lines.append(f"  Blocked {b['id']} ({b['status']}): {b['title']} [{b.get('hold_reason') or b.get('outcome_tag') or ''}]")
        return "\n".join(lines)
    if isinstance(result, list):
        if not result:
            return "(none)"
        return json.dumps(result, indent=2, default=str)
    if isinstance(result, dict):
        return json.dumps(result, indent=2, default=str)
    return str(result)


def _chat_repl(args_dict: dict[str, Any], *, home: str | None, actor: str, project: str | None) -> int:
    print("AgentBoard Overseer chat (type /quit to exit).", flush=True)
    while True:
        try:
            line = input("ab> ")
        except EOFError:
            print()
            return 0
        except KeyboardInterrupt:
            print()
            return 0
        text = line.strip()
        if not text:
            continue
        if text in ("/quit", "/exit", "quit", "exit"):
            return 0
        payload = dict(args_dict)
        payload["message"] = text
        res = dispatch_command(
            "chat",
            payload,
            home=home,
            actor=actor,
            project=project,
        )
        replies = res.get("replies") or []
        if replies:
            for rep in replies:
                print(f"[overseer] {rep['body']}")
        elif res.get("turn") and res["turn"].get("summary"):
            print(f"[overseer] {res['turn']['summary']}")
        else:
            print(f"[sent #{res['message']['id']} -> {res['message']['scope']}]")


# v1 worker verbs (`ab done ID "..."`) map onto `ab task <verb>`; imported
# task bodies and existing worker prompts still use the short form.
_TASK_VERB_ALIASES = frozenset({"done", "fail", "note", "defer", "park", "release", "show", "claim", "retry", "approve", "deny"})
_GLOBAL_VALUE_FLAGS = frozenset({"-p", "--project", "--as", "--home"})


def _expand_task_aliases(argv: list[str]) -> list[str]:
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in _GLOBAL_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        if tok in _TASK_VERB_ALIASES:
            return argv[:i] + ["task"] + argv[i:]
        return argv
    return argv


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    argv = _expand_task_aliases(list(sys.argv[1:] if argv is None else argv))
    try:
        ns = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    spec: CommandSpec | None = getattr(ns, "_spec", None)
    if spec is None:
        parser.print_help()
        return 0

    raw = vars(ns)
    json_mode = bool(raw.pop("_json", False))
    project = raw.pop("_project", None)
    actor = str(raw.pop("_actor", "user") or "user")
    home = raw.pop("_home", None)
    raw.pop("_top", None)
    raw.pop("_spec", None)
    for g in ("_task", "_route", "_sys"):
        raw.pop(g, None)

    # Preserve command-level --project when passed both globally and locally
    if project and not raw.get("project"):
        raw["project"] = project

    if spec.name == "chat" and not raw.get("message") and not json_mode:
        return _chat_repl(raw, home=home, actor=actor, project=project)

    try:
        res = dispatch_command(
            spec.name,
            raw,
            home=home,
            actor=actor,
            project=project,
            json_mode=json_mode,
        )
    except (ValueError, KeyError, FileNotFoundError, PermissionError) as exc:
        if json_mode:
            print(json.dumps({"error": str(exc)}), file=sys.stderr)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        if json_mode:
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}), file=sys.stderr)
        else:
            print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if spec.name in ("mcp", "tui") and isinstance(res, dict) and "exit_code" in res:
        return int(res["exit_code"] or 0)

    if json_mode:
        print(json.dumps(res, indent=2, default=str))
    else:
        rendered = _format_human(spec, res)
        if rendered:
            print(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
