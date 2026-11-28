# AgentBoard

**Agent-driven orchestration and project management with a built-in Overseer, adaptive model routing, and isolated execution.**

Give AgentBoard a high-level goal. Its built-in **Overseer** decomposes the work into a dependency-checked task DAG, routes each step to the cheapest healthy AI CLI or local model that meets your quality bar, executes tasks in isolated git worktrees, enforces deterministic verification and cross-family code reviews, and delivers merged results.

Zero external Python dependencies (stdlib Python 3.10+ + SQLite WAL) with an optional Rust terminal UI (`ab-tui`) and an embedded live Web UI.

---

## Quick Start (3 Steps)

### 1. Install & Discover Your Tools

```bash
pip install -e .        # zero pip runtime dependencies
ab init --here          # discovers installed CLIs, probes endpoints, initializes $AB_HOME/agentboard.sqlite
```

### 2. Start the Runner & Overseer Daemon

```bash
ab up                   # starts the background runner (or `ab up --service` for systemd user unit)
```

### 3. Hand Off a Goal

```bash
ab goal "Add OAuth2 PKCE login with unit tests"
ab chat                 # interactive conversation with the Overseer
ab status               # one-screen summary of goals, runs, spend, and route health
```

Or open a visual interface:

```bash
ab tui                  # Rust ratatui dashboard (Overseer Chat & Goals, Board/DAG, Running, Routes, Ops)
ab web                  # Zero-dep dark Web UI + live SSE feed on http://127.0.0.1:7420
ab mcp                  # Auto-generated stdio MCP server for IDE/agent clients
```

---

## How AgentBoard v2 Works

### Built-In Autonomous Overseer

Instead of manually micromanaging task cards, you talk to one built-in **Overseer**:

- **Zero-token wake triage:** The runner watches database events and messages without burning tokens on routine progress. It wakes the Overseer only when needed — immediately (`strong` route) on user messages, new goals, dead/cycled tasks, review failures, budget hits, or completed goals; or coalesced (`routine` route) on verification rejections or stalled holds.
- **Compact live digest & journal:** Each Overseer turn receives a compact ~2–4k token board digest, recent scoped conversation (`overseer`, `project:<name>`, or `goal:<id>`), and its own persistent decision journal (`_overseer_journal`).
- **Configurable autonomy:** Projects default to `autonomous` (plans, dispatches, merges, and reports concisely). Override per project or globally with `balanced` or `supervised`.

### Adaptive Cost/Quality Router

`ab init` auto-discovers installed CLIs and configured endpoints into a live `routes` table—no brittle hardcoded model lists for tools you do not have installed.

Each project picks a `cost_mode`:

| Mode | Acceptance Floor | Behavior |
|---|---|---|
| `eco` | 70% | Strongly prefers local/free and fast/cheap models |
| `balanced` | 85% | Default: cheapest route meeting the reliability bar |
| `quality` | 92% | Prefers high-reliability strong/frontier routes |

Hard/critical complexity and `plan`/`review` tasks automatically raise the quality floor. At dispatch time, the router:

1. Filters routes by `enabled`, active cooldowns, quota headroom/AIMD pacing, project `allowed_routes`, and budgets (`budget_usd` / `budget_daily_usd`).
2. Enforces **cross-family review isolation** so an author model family does not review its own work.
3. Picks the **lowest cost per accepted outcome** (falling back to `cost_rank`: `10` local/free, `30` fast/flash, `50` standard, `80` strong, `95` frontier).
4. Supports bounded exploration (`n < 5`), **automatic +1 rung escalation** on retries, and an **automatic circuit breaker** when a route's rolling infra/stall failure rate exceeds 40%.

### Hardened Execution Runtime

- **Pre-launch resource holding:** Named resource pools (`resources`) and OS `flock` paths (`resource_locks`) are checked before spawning so busy resources never cause park-loop churn.
- **Automatic git worktree isolation:** Concurrent tasks targeting the same repository run in dedicated `$AB_HOME/worktrees/<task_id>` worktrees on `ab/<task_id>` branches, merged cleanly via `ab task merge` and auto-pruned when finished.
- **Deterministic gates:** Tasks accept `--verify CMD` (exit `0` required before completion) and Overseer-inserted cross-family `review` tasks (`PASS | WEAKER | FAIL`).
- **Stall & quota watchdogs:** Live transcript/log probes detect 429 retry loops and silent stalls; harvested session usage and plan guards pace runs before hitting subscription walls.
- **Self-healing tick:** Reaps expired leases, flags dependency cycles, refreshes mined priors and route stats, and cleans merged worktrees automatically.

---

## Supported Harnesses & Local Endpoints

AgentBoard ships modular adapters in `agentboard/harnesses/` for 12 coding CLIs:

| Harness | Binary | Custom Endpoints | Live Stall Probe | Notes |
|---|---|---|---|---|
| `claude` | `claude` | Yes (`/v1/messages`) | Transcript JSONL | `--settings` deep merge, allowlist labels (`tools`, `skills=none`, `mcp=none`) |
| `codex` | `codex` | Yes (`/responses`) | JSON stream | `shell_environment_policy` env forwarding |
| `hermes` | `hermes` | Yes (`--provider custom`) | `logs/agent.log` | Provider pinning (`hermes/prov:model`), isolated profile homes, WS-RPC stop |
| `opencode` | `opencode` | Yes (`XDG_CONFIG_HOME`) | — | Per-run isolated OpenCode config overlay |
| `pi` | `pi` | Yes (`PI_CODING_AGENT_DIR`) | — | Thinking effort suffix (`model:effort`) |
| `kimi` | `kimi` | Yes (`KIMI_CODE_HOME`) | — | Stream-JSON output parsing |
| `deepseek` | `dsh` | Yes (`--patch`) | — | Headless profile with full-access permission env |
| `cline` | `cline` | Yes (`--config`) | — | Isolated auth config overlay |
| `openhands` | `openhands` | Yes (`HOME`) | — | Headless JSON event stream parser |
| `agy` | `agy` | — | — | Multi-family bucket classification |
| `gemini` | `gemini` | — | — | YOLO approval mode JSON parser |
| `cursor` | `cursor-agent` | — | — | Headless JSON parser |

**Managed Local Endpoints:** Configure local OpenAI-compatible servers (e.g., `llama-server`, `vLLM`) with `start_cmd`, `health_url`, `health_match`, `idle_stop`, `yield_file`, and device `group` exclusivity. The runner starts them on demand, switches models only when idle, yields immediately when another job claims the device, and stops them after `idle_stop`.

---

## Portable Project Packs (`.ab/pack.toml`)

Keep core orchestration generic while giving any repository its own domain rules, task-type guidance, prompt templates, and lifecycle hooks. Drop a `.ab/pack.toml` (plus optional `AGENTS.md`, `templates/*.md`, and `hooks/*`) inside your project repo—or install shared packs under `$AB_HOME/packs/<name>/`.

See [docs/PACKS.md](docs/PACKS.md) for the full pack specification.

---

## CLI & Auto-Synced MCP

All CLI commands and MCP tools are generated from a single authoritative `CommandSpec` registry (`agentboard/api/commands.py`), guaranteeing 100% parity.

### Top-Level Human Commands

| Command | Description |
|---|---|
| `ab init` | Auto-discover CLIs/endpoints, initialize `$AB_HOME/agentboard.sqlite`, optionally add current repo |
| `ab up` / `ab down` | Start or stop the background runner + Overseer daemon |
| `ab goal "TITLE" [-p PROJECT]` | Create a goal and hand it to the Overseer |
| `ab chat ["MSG"] [-p PROJECT]` | Send a message or open an interactive REPL with the Overseer |
| `ab status [-p PROJECT]` | Concise status of active goals, live runs, spend, and route health |
| `ab projects [ls\|add\|set\|rm]` | Manage registered projects (`workdir`, `autonomy`, `cost_mode`, `budget_usd`, `max_slots`) |
| `ab tui` | Launch the Rust terminal UI |
| `ab web [--port 7420]` | Launch the local Web UI and SSE stream |
| `ab mcp` | Run the stdio MCP server |
| `ab import-v1 PATH` | One-time importer for active projects and open goals/tasks from a v1 database |

### Namespaced Worker & Power-User Commands

- `ab task add|plan|ls|show|claim|note|done|fail|park|defer|release|edit|retry|cancel|merge|waves`
- `ab route ls|check|add|rm|enable|disable|caps|limits|usage|outcomes|endpoints`
- `ab sys runner|config|priors|selfheal|worktrees|packs|snapshot|whoami|version`

Global flags: `--json`, `-p/--project`, `--as`, `--home`.

---

## Essential Configuration

v2 replaces 80+ legacy settings with 13 essential typed keys (stored in `kv` and managed via `ab sys config`):

| Key | Default | Description |
|---|---|---|
| `slots` | `2` | Maximum concurrent worker runs across projects |
| `autonomy` | `autonomous` | Default Overseer autonomy (`autonomous \| balanced \| supervised`) |
| `cost_mode` | `balanced` | Default adaptive routing mode (`eco \| balanced \| quality`) |
| `overseer_model` | `""` | Preferred route key for strong Overseer turns (empty = auto) |
| `overseer_routine_model` | `""` | Preferred route key for routine Overseer wakes (empty = auto) |
| `poll_s` | `5.0` | Runner tick interval in seconds |
| `min_free_gib` | `6.0` | Minimum free system RAM (GiB) before launching a new worker |
| `timeout` | `2h` | Default per-run wall-clock timeout |
| `auto_worktree` | `true` | Run tasks in isolated git worktrees when a checkout is busy |
| `merge_push` | `false` | Push merged task branches to `origin` when autonomous |
| `stall_retry_after` | `10m` | Cancel and cool down runs stuck retrying 429s this long |
| `stall_idle_after` | `45m` | Kill and retry runs with no log/output progress this long |
| `budget_daily_usd` | `0.0` | Global daily spend cap in USD (`0` = unlimited) |

Advanced operational keys (`resources`, `resource_locks`, `endpoints`, `caps`, `usage_rates`, `extra_args`, `lease`, `backoff`, `verify_timeout`, `verify_rounds`, cooldowns, etc.) remain available when needed.

---

## Documentation

- [Architecture Overview](docs/ARCHITECTURE.md) — package layout, 10-table SQLite schema, Overseer loop, and adaptive router
- [Project Packs Guide](docs/PACKS.md) — authoring portable `.ab/pack.toml` rules, templates, and hooks
- [Changelog](CHANGELOG.md) — v2.0.0 release summary and archived v1 history

## License

MIT — see [LICENSE](LICENSE).
