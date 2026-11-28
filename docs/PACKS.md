# Portable Project Packs

AgentBoard keeps its core orchestration generic and lets any repository carry its own domain rules, task-type instructions, prompt templates, and lifecycle hooks as a **portable pack**.

---

## Where Packs Live

`agentboard.packs.loader` resolves a pack in the following order:

1. Explicit `pack_path` on a project (either a directory containing `pack.toml`, a direct path to `pack.toml`, or a pack name installed under `$AB_HOME/packs/<name>/`).
2. Repo-local `.ab/pack.toml` inside the project's `workdir`.

Additionally, `discover_project_instructions(workdir)` automatically loads `AGENTS.md` and `.ab/instructions.md` from the project root (capped at 8,000 characters by default).

---

## Directory Layout

```text
my-repo/
├── AGENTS.md                 # Optional repository instructions read by Overseer, workers, and reviewers
└── .ab/
    ├── pack.toml             # Pack metadata, rules, and per-task-type overrides
    ├── instructions.md       # Optional extra instructions (if not inline in pack.toml)
    ├── templates/
    │   ├── code.md           # Extra template appended for `code` tasks (.md, .txt, or .prompt)
    │   └── review.md         # Extra template appended for `review` tasks
    └── hooks/
        └── pre_done.sh       # Optional project hook scripts discovered by stem name
```

---

## Built-In Task Types

AgentBoard ships 6 generic task types in `agentboard/packs/builtins.py`:

| Type | Kind | Default Complexity | Verify Recommended | Review Recommended | Purpose |
|---|---|---|---|---|---|
| `plan` | `agent` | `hard` | No | No | Analyze requirements and produce an actionable design or task DAG |
| `code` | `agent` | `standard` | Yes | Yes | Implement features, fixes, or refactors within assigned file scope |
| `research` | `agent` | `standard` | No | No | Investigate questions, benchmarks, or docs with cited evidence |
| `review` | `agent` | `hard` | No | No | Independent cross-family verification (`PASS \| WEAKER \| FAIL`) |
| `release` | `agent` | `standard` | Yes | No | Merge, package, tag, or publish a verified release |
| `cmd` | `cmd` | `trivial` | No | No | Deterministic shell command executed directly by the runner (no LLM) |

---

## `pack.toml` Reference

`parse_toml` uses stdlib `tomllib` on Python 3.11+ and includes a built-in pure-Python fallback for Python 3.10.

```toml
[pack]
name = "python-service"
version = "1.0.0"
description = "Conventions and verification rules for a Python backend service"

rules = [
  "Run pytest before calling `ab task done`.",
  "Keep functions modular and add type annotations to public APIs.",
  "Never commit secrets, credentials, or generated artifacts.",
]

[task_types.code]
instructions = "Prefer stdlib solutions and add unit tests for every edge case."

[task_types.review]
instructions = "Verify test coverage, error handling, and backward compatibility."
```

### Supported Fields

- `[pack]`: `name`, `version`, `description`
- `rules`: list of concise rule bullets (also accepted under `[pack]` or as `[rules]` with `items = [...]` and `instructions = "..."`)
- `instructions`: optional top-level prose (falls back to `.ab/instructions.md` if omitted)
- `[task_types.<name>]`: per-type `instructions` merged with the built-in guidance for that task type
- `templates/<name>.{md,txt,prompt}`: appended into the task type's prompt layer whenever a task of `<name>` runs
- `hooks/<name>.*`: indexed by stem name on the loaded `Pack.hooks` mapping
- `[[proactive]]`: optional list of zero-token proactive watch routines (`name`, `watch_cmd`, `watch_mode` (`change` | `fail`), `every`, `mode` (`propose` | `auto`), `max_runs_per_day`, `task_type`, `title`, `prompt`, `verify`) evaluated during `selfheal` periodic passes when `proactive != "off"`

---

## How Packs Compose into Prompts

`agentboard.prompts.composer` builds cache-stable prompts (fixed system contract first, per-run details last):

1. **System contract:** `prompts/worker.md`, `prompts/overseer.md`, or `prompts/reviewer.md`
2. **Task Type Guidance** *(workers)*: built-in `TaskTypeSpec.instructions` + `[task_types.<type>].instructions` + `templates/<type>.*`
3. **Project Context:** project name, workdir, description, and project-level `instructions`
4. **Project Instructions:** `AGENTS.md` and `.ab/instructions.md`
5. **Pack Rules:** `pack.rules` bullets + `pack.instructions`
6. **Verified Priors:** compact auto-mined failure/review insights for `(project, task_type)`
7. **Dynamic Run Context:** dependency results, resume context, `--verify` failure feedback, or Overseer journal/conversation/live digest
8. **THIS RUN:** concrete `task_id`, worktree branch, `--verify` command, title, and assignment body

Inspect installed packs anytime with:

```bash
ab sys packs
```
