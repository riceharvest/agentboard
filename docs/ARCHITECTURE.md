# AgentBoard v2 Architecture

AgentBoard v2 is a zero-dependency (stdlib Python 3.10+ + SQLite WAL, plus optional Rust `ab-tui`) orchestration platform built around a single **autonomous Overseer**, an **adaptive cost/quality router**, and **isolated task execution**.

---

## Package Layout

```text
agentboard/
├── __init__.py
├── __main__.py
├── _entry.py               # CLI entry point & checkout sanity guard
├── _sanity.py              # Recursive merge-conflict & SyntaxError scanner
├── core/
│   ├── db.py               # SQLite WAL connection, 10-table schema, DAG cycle checks, CRUD
│   ├── config.py           # 13 essential keys + typed advanced overrides in `kv`
│   ├── models.py           # Project, Goal, Task, Run, Message, Route dataclasses
│   └── hygiene.py          # Invisible/bidi Unicode stripping, worker env sanitization, shell quoting
├── packs/
│   ├── builtins.py         # Generic task types: plan, code, research, review, release, cmd
│   └── loader.py           # Portable `.ab/pack.toml` + templates/ + hooks/ + AGENTS.md loader
├── prompts/
│   ├── composer.py         # Cache-stable layered prompt builder
│   ├── worker.md           # Worker execution contract
│   ├── overseer.md         # Autonomous Overseer contract
│   └── reviewer.md         # Cross-family reviewer contract (`PASS | WEAKER | FAIL`)
├── harnesses/
│   ├── base.py             # Adapter protocol, Result, failure classification, reset-time parser
│   ├── registry.py         # ADAPTERS, spec parser, endpoint resolution, route auto-discovery
│   ├── managed.py          # Managed local OpenAI-compatible server Lifecycle
│   └── <harness>.py        # 12 modular CLI adapters (claude, codex, hermes, agy, gemini, opencode, pi, kimi, deepseek, cursor, cline, openhands)
├── routing/
│   ├── quota.py            # Local session usage harvesting, plan guards, AIMD launch pacing
│   ├── outcomes.py         # Accepted-outcome ledger and failure taxonomy
│   ├── priors.py           # Compact auto-mined failure & review priors persisted in `kv`
│   └── router.py           # Adaptive cost/quality selection, escalation, and circuit breaker
├── runtime/
│   ├── runner.py           # Single-instance daemon loop, lease renewal, child adoption, dispatch
│   ├── worktree.py         # Automatic git worktree isolation, merge/push, and pruning
│   ├── resources.py        # Pre-launch named resource pools & OS flock checks
│   ├── verify.py           # Deterministic `--verify` done gate & verdict validation
│   └── selfheal.py         # Zero-token self-healing (expired leases, cycles, priors, worktrees)
├── overseer/
│   ├── wake.py             # Zero-token event/message triage (`ignore | routine | strong`)
│   ├── digest.py           # Dependency waves + compact ~2–4k token live board snapshot
│   ├── journal.py          # Persistent ring-buffer Overseer decision memory (`_overseer_journal`)
│   └── engine.py           # `send_user_message`, `create_user_goal`, `run_overseer_turn`
├── api/
│   ├── commands.py         # Single authoritative `CommandSpec` registry
│   ├── cli.py              # 2-tier CLI generated from `COMMANDS`
│   ├── mcp.py              # Stdio MCP server auto-generated from `COMMANDS`
│   ├── snapshot.py         # Fast read-only JSON snapshot + `snapshot.schema.json`
│   └── import_v1.py        # One-time importer from v1 SQLite boards
└── web/
    ├── server.py           # Stdlib ThreadingHTTPServer + SSE event stream
    └── index.html          # Self-contained dark-mode Web UI

tui/                        # Rust ratatui + tachyonfx terminal UI (`ab-tui`)
```

---

## Data Model (`$AB_HOME/agentboard.sqlite`)

v2 consolidates storage into 10 focused SQLite WAL tables:

| Table | Purpose |
|---|---|
| `projects` | Registered repositories (`workdir`, `autonomy`, `cost_mode`, `budget_usd`, `max_slots`, `allowed_routes`, `pack_path`, `paused`) |
| `goals` | High-level objectives owned by a project (`active \| blocked \| done \| cancelled`, priority, summary) |
| `tasks` | Atomic units of work (`kind`, `type`, `complexity`, `status`, `runnable`, `hold_reason`, `route_pin`, `cmd`, `verify`, `resources`, `park`, `result`, `outcome_tag`) |
| `deps` | Directed task dependency edges (`task_id -> dep_id`, cycle-checked on insert) |
| `messages` | Scoped conversations (`overseer`, `project:<name>`, `goal:<id>`, `task:<id>`) across `user`, `overseer`, `worker`, `system` |
| `runs` | Concrete execution attempts (`harness`, `provider`, `endpoint`, `model`, `bucket`, `route_key`, PID, token usage, cost, outcome) |
| `routes` | Discovered & manual routes (`route_key`, `tier_hint`, `cost_rank`, `health_state`, `cooldown_until`, rolling `stats_json`) |
| `usage` | Deduplicated token/cost records harvested from runs and local harness session logs |
| `events` | Structured audit stream (`project`, `goal_id`, `task_id`, `actor`, `kind`, JSON `payload`) |
| `kv` | JSON key-value store for typed config (`cfg:*`), runner heartbeat (`_runner`), endpoint state (`_endpoint_state`), Overseer journal/wake cursor, and mined priors |

---

## Overseer & Runner Control Loop

```mermaid
sequenceDiagram
    participant U as User (CLI / TUI / Web / MCP)
    participant DB as SQLite WAL Store
    participant R as Runner + Zero-Token Wake
    participant OV as Overseer Turn
    participant RT as Adaptive Router
    participant W as Worker Harness

    U->>DB: ab goal "Ship feature X" (or chat message)
    R->>DB: wake.evaluate_wake() detects user_message / goal_created
    R->>OV: Spawn Overseer turn on strong route with digest + journal
    OV->>DB: Reply to user + create Task DAG with verify/review gates
    loop Every poll_s (5s)
        R->>R: selfheal_tick() + poll_children() + wake_parked() + lifecycle.tick()
        R->>RT: select_route(task, project)
        RT-->>R: Cheapest healthy route meeting quality floor
        R->>W: Spawn in isolated git worktree with layered prompt
        W-->>DB: ab task done (checked by --verify)
        R->>DB: record_outcome() + record_run_usage()
        R->>DB: Zero-token wake triage (silent on routine done; wake on goal complete/dead/fail)
    end
    OV->>DB: Merge verified branches, push if autonomous, report summary to User
```

### Zero-Token Wake Classification (`overseer/wake.py`)

- **Strong wake (skips cooldown):** New user message, `goal_created`, `dead` task (unless `outcome_tag == "negative"`), dependency cycle, stuck hold, budget cap hit, review `FAIL`, or all tasks in an active goal completed.
- **Routine wake (respects 5m cooldown):** Review `WEAKER`, `verify_failed`, stalled/budget hold, or idle active goal with zero open/claimed tasks.
- **Ignored (zero tokens):** Routine `started`, `note`, `heartbeat`, normal `done`, and Overseer's own events.

---

## Adaptive Routing & Circuit Breaking (`routing/router.py`)

1. **Quality Floors:** `eco` = `0.70`, `balanced` = `0.85`, `quality` = `0.92` (raised automatically for `hard`/`critical` complexity and `plan`/`review`/`release` tasks).
2. **Candidate Filtering:** Excludes disabled routes, active cooldowns, quota/pacer blocks (`routing/quota.py`), project/daily budget breaches, disallowed project routes, and same-family routes on `review` tasks.
3. **Selection:** Picks the lowest `cost_per_accepted` (tie-broken by `cost_rank`) among routes with `runs >= 5` meeting the floor; permits bounded exploration (`n < 5`, 1 active probe per route).
4. **Escalation & Circuit Breaker:** Retries (`task.attempts > 0`) escalate `+1` rung in `cost_rank`. Any route whose infra/stall failure rate exceeds 40% over its last 5+ recent runs transitions to `health_state = "degraded"` with a 30-minute cooldown.

---

## Unified Command Surface & Snapshots

`agentboard/api/commands.py` defines every command once as a `CommandSpec`. Both `agentboard/api/cli.py` and `agentboard/api/mcp.py` derive argument parsers, JSON schemas, help text, and dispatch directly from `COMMANDS`.

`agentboard/api/snapshot.py` exposes a fast read-only `take_snapshot(conn, ...)` payload (matching `snapshot.schema.json`) consumed identically by the Rust `ab-tui` client and the `ab web` server + SSE frontend.
