"""SQLite WAL store, v2 schema, transactions, dependency DAG checks, and CRUD helpers."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from .hygiene import strip_invisible
from .models import (
    AUTONOMY_MODES,
    COST_MODES,
    GOAL_STATUSES,
    HEALTH_STATES,
    MSG_ROLES,
    TASK_COMPLEXITIES,
    TASK_KINDS,
    TASK_STATUSES,
    TASK_TYPES,
    Goal,
    Message,
    Project,
    Route,
    Run,
    Task,
)

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects(
  name TEXT PRIMARY KEY,
  workdir TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '',
  autonomy TEXT NOT NULL DEFAULT 'autonomous',
  cost_mode TEXT NOT NULL DEFAULT 'balanced',
  budget_usd REAL,
  max_slots INTEGER,
  allowed_routes TEXT NOT NULL DEFAULT '[]',
  pack_path TEXT NOT NULL DEFAULT '',
  paused INTEGER NOT NULL DEFAULT 0,
  instructions TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS goals(
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  title TEXT NOT NULL,
  brief TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active',
  priority INTEGER NOT NULL DEFAULT 0,
  created_by TEXT NOT NULL DEFAULT 'user',
  summary TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS goals_project_status ON goals(project, status, priority);

CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  goal_id TEXT,
  key TEXT,
  kind TEXT NOT NULL DEFAULT 'agent',
  type TEXT NOT NULL DEFAULT 'code',
  complexity TEXT NOT NULL DEFAULT 'standard',
  title TEXT NOT NULL,
  body TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'open',
  runnable INTEGER NOT NULL DEFAULT 1,
  hold_reason TEXT,
  priority INTEGER NOT NULL DEFAULT 0,
  route_pin TEXT,
  workdir TEXT,
  worktree_branch TEXT,
  cmd TEXT,
  verify TEXT,
  resources TEXT NOT NULL DEFAULT '[]',
  recur_every TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  max_attempts INTEGER NOT NULL DEFAULT 3,
  owner TEXT,
  lease_until REAL,
  not_before REAL,
  park TEXT,
  result TEXT,
  outcome_tag TEXT,
  labels TEXT NOT NULL DEFAULT '{}',
  created_by TEXT NOT NULL DEFAULT 'user',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status, priority);
CREATE INDEX IF NOT EXISTS tasks_project_key ON tasks(project, key);
CREATE INDEX IF NOT EXISTS tasks_goal ON tasks(goal_id);

CREATE TABLE IF NOT EXISTS deps(
  task_id TEXT NOT NULL,
  dep_id TEXT NOT NULL,
  PRIMARY KEY(task_id, dep_id)
);
CREATE INDEX IF NOT EXISTS deps_dep ON deps(dep_id);

CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  scope TEXT NOT NULL,
  role TEXT NOT NULL,
  author TEXT NOT NULL,
  body TEXT NOT NULL,
  attachments TEXT NOT NULL DEFAULT '[]',
  ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_scope ON messages(scope, id);

CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT,
  scope TEXT NOT NULL DEFAULT 'worker',
  harness TEXT NOT NULL DEFAULT '',
  provider TEXT,
  endpoint TEXT,
  model TEXT,
  effort TEXT,
  bucket TEXT,
  route_key TEXT,
  pid INTEGER,
  pid_start TEXT,
  started_at REAL NOT NULL,
  ended_at REAL,
  exit_code INTEGER,
  outcome TEXT,
  input INTEGER NOT NULL DEFAULT 0,
  output INTEGER NOT NULL DEFAULT 0,
  cache_read INTEGER NOT NULL DEFAULT 0,
  cache_write INTEGER NOT NULL DEFAULT 0,
  reasoning INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL,
  detail TEXT,
  out_path TEXT,
  err_path TEXT
);
CREATE INDEX IF NOT EXISTS runs_open ON runs(ended_at);
CREATE INDEX IF NOT EXISTS runs_task ON runs(task_id, id);
CREATE INDEX IF NOT EXISTS runs_route ON runs(route_key, started_at);

CREATE TABLE IF NOT EXISTS routes(
  route_key TEXT PRIMARY KEY,
  harness TEXT NOT NULL,
  model TEXT NOT NULL DEFAULT '',
  bucket TEXT NOT NULL DEFAULT '',
  tier_hint TEXT NOT NULL DEFAULT 'standard',
  cost_rank INTEGER NOT NULL DEFAULT 50,
  enabled INTEGER NOT NULL DEFAULT 1,
  auto_discovered INTEGER NOT NULL DEFAULT 1,
  health_state TEXT NOT NULL DEFAULT 'healthy',
  cooldown_until REAL,
  cooldown_reason TEXT,
  stats_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS usage(
  source TEXT NOT NULL,
  key TEXT NOT NULL,
  ts REAL NOT NULL,
  harness TEXT NOT NULL DEFAULT '',
  bucket TEXT NOT NULL DEFAULT '',
  model TEXT NOT NULL DEFAULT '',
  task_id TEXT,
  input INTEGER NOT NULL DEFAULT 0,
  output INTEGER NOT NULL DEFAULT 0,
  cache_read INTEGER NOT NULL DEFAULT 0,
  cache_write INTEGER NOT NULL DEFAULT 0,
  reasoning INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL,
  PRIMARY KEY(source, key)
);
CREATE INDEX IF NOT EXISTS usage_bucket_ts ON usage(bucket, ts);
CREATE INDEX IF NOT EXISTS usage_ts ON usage(ts);

CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  project TEXT,
  goal_id TEXT,
  task_id TEXT,
  actor TEXT NOT NULL,
  kind TEXT NOT NULL,
  payload TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS events_project ON events(project, id);
CREATE INDEX IF NOT EXISTS events_task ON events(task_id, id);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);

CREATE TABLE IF NOT EXISTS kv(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""

_TABLES = ("projects", "goals", "tasks", "deps", "messages", "runs", "routes", "usage", "events", "kv")


def ab_home(override: Path | str | None = None) -> Path:
    """Resolve AB_HOME (defaults to `Path.home() / '.agentboard'`)."""
    if override is not None:
        return Path(override).expanduser()
    env_home = os.environ.get("AB_HOME")
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".agentboard"


def db_path(home: Path | str | None = None) -> Path:
    """Resolve the v2 SQLite database path (`agentboard.sqlite`) inside AB_HOME."""
    return ab_home(home) / "agentboard.sqlite"


def now() -> float:
    return time.time()


def parse_dur(s: str | int | float | None, default_unit: str = "s") -> float | None:
    """Parse '90s', '30m', '2h', '1d', '1w', '1h30m', or a plain number of seconds -> float seconds."""
    if s is None or s == "":
        return None
    if isinstance(s, (int, float)):
        return float(s)
    rest = str(s).strip()
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*([a-zA-Z]*)", rest)
    if not parts or "".join(a + b for a, b in parts) != re.sub(r"\s+", "", rest):
        raise ValueError(f"bad duration: {s!r}")
    total = 0.0
    mults = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
    for num, unit in parts:
        u = (unit or default_unit).lower()
        if u.startswith("mo") or u[0] not in mults:
            raise ValueError(f"bad duration unit: {s!r}")
        total += float(num) * mults[u[0]]
    return total


def parse_time(s: str | int | float | None, base: float | None = None) -> float | None:
    """Parse '+2h', 'now', 'HH:MM', ISO datetime, duration, or epoch seconds -> float epoch."""
    if s is None or s == "":
        return None
    if isinstance(s, (int, float)):
        return float(s)
    text = str(s).strip()
    ref = now() if base is None else float(base)
    if text.startswith("+"):
        dur = parse_dur(text[1:])
        assert dur is not None
        return ref + dur
    if text.lower() == "now":
        return ref
    if re.fullmatch(r"\d{9,11}(?:\.\d+)?", text):
        return float(text)
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if m:
        dt_base = datetime.fromtimestamp(ref)
        target = dt_base.replace(hour=int(m[1]), minute=int(m[2]), second=0, microsecond=0)
        if target.timestamp() <= ref and ref - target.timestamp() >= 60:
            target += timedelta(days=1)
        return target.timestamp()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        pass
    try:
        dur = parse_dur(text)
        if dur is not None:
            return ref + dur
    except ValueError:
        pass
    raise ValueError(f"bad time: {s!r}")


def fmt_ts(t: float | None) -> str:
    if not t:
        return "-"
    return datetime.fromtimestamp(float(t)).strftime("%m-%d %H:%M")


def fmt_dur(sec: float | int | None) -> str:
    if sec is None:
        return "-"
    s = max(0, int(sec))
    if s < 90:
        return f"{s}s"
    if s < 5400:
        return f"{s // 60}m"
    if s < 172800:
        return f"{s / 3600:.1f}h"
    return f"{s / 86400:.1f}d"


def code_version(package_dir: Path | str | None = None) -> str:
    """Recursive SHA-1 fingerprint of all `*.py` files under the `agentboard` package."""
    pkg = Path(package_dir or Path(__file__).resolve().parent.parent).resolve()
    h = hashlib.sha1()
    for path in sorted(pkg.rglob("*.py")):
        try:
            st = path.stat()
            rel = path.relative_to(pkg).as_posix()
        except OSError:
            continue
        h.update(f"{rel}:{st.st_size}:{st.st_mtime_ns}\n".encode("utf-8"))
    return h.hexdigest()[:12]


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    """Open a WAL SQLite connection and initialize the v2 schema if needed."""
    p = Path(path) if path is not None else db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT OR IGNORE INTO kv(key, value) VALUES(?, ?)",
        ("_schema_version", json.dumps(SCHEMA_VERSION)),
    )
    return conn


def connect_ro(path: Path | str | None = None) -> sqlite3.Connection | None:
    """Open a read-only SQLite connection without creating or migrating the DB. Returns None if missing/unready."""
    p = Path(path) if path is not None else db_path()
    if not p.exists():
        return None
    try:
        escaped = os.path.abspath(p).replace("%", "%25").replace("?", "%3f").replace("#", "%23")
        conn = sqlite3.connect(f"file:{escaped}?mode=ro", uri=True, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if not set(_TABLES).issubset(tables):
            conn.close()
            return None
        row = conn.execute("SELECT value FROM kv WHERE key='_schema_version'").fetchone()
        if row is None or json.loads(row["value"]) != SCHEMA_VERSION:
            conn.close()
            return None
        return conn
    except (sqlite3.Error, ValueError):
        return None


_savepoint_counter = 0


@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Immediate write transaction (safe to nest via SQLite SAVEPOINT)."""
    global _savepoint_counter
    if conn.in_transaction:
        _savepoint_counter += 1
        sp = f"ab_sp_{_savepoint_counter}"
        conn.execute(f"SAVEPOINT {sp}")
        try:
            yield conn
            if conn.in_transaction:
                conn.execute(f"RELEASE SAVEPOINT {sp}")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                    conn.execute(f"RELEASE SAVEPOINT {sp}")
                except sqlite3.OperationalError:
                    pass
            raise
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        if conn.in_transaction:
            conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
        raise


def _strip_enabled(conn: sqlite3.Connection) -> bool:
    raw = kv_get(conn, "cfg:strip_invisible")
    return True if raw is None else bool(raw)


def _clean_texts(conn: sqlite3.Connection, *texts: str | None) -> tuple[list[str | None], int]:
    return strip_invisible(*texts, enabled=_strip_enabled(conn))


def _gen_id(conn: sqlite3.Connection, table: str, prefix: str) -> str:
    while True:
        candidate = f"{prefix}_{os.urandom(4).hex()}"
        if not conn.execute(f"SELECT 1 FROM {table} WHERE id=?", (candidate,)).fetchone():
            return candidate


def new_goal_id(conn: sqlite3.Connection) -> str:
    return _gen_id(conn, "goals", "g")


def new_task_id(conn: sqlite3.Connection) -> str:
    return _gen_id(conn, "tasks", "t")


# ---------------------------------------------------------------- kv helpers
def kv_get(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    if row is None:
        return default
    return json.loads(row["value"])


def kv_set(conn: sqlite3.Connection, key: str, value: Any) -> None:
    encoded = json.dumps(value)
    with tx(conn):
        conn.execute(
            "INSERT INTO kv(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, encoded),
        )


def kv_delete(conn: sqlite3.Connection, key: str) -> bool:
    with tx(conn):
        cur = conn.execute("DELETE FROM kv WHERE key=?", (key,))
        return cur.rowcount > 0


def kv_all(conn: sqlite3.Connection, prefix: str = "") -> dict[str, Any]:
    if prefix:
        rows = conn.execute("SELECT key, value FROM kv WHERE key LIKE ?", (prefix + "%",)).fetchall()
    else:
        rows = conn.execute("SELECT key, value FROM kv").fetchall()
    return {r["key"]: json.loads(r["value"]) for r in rows}


# ---------------------------------------------------------------- events
def emit_event(
    conn: sqlite3.Connection,
    actor: str,
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    project: str | None = None,
    goal_id: str | None = None,
    task_id: str | None = None,
    ts: float | None = None,
) -> int:
    t = now() if ts is None else float(ts)
    enc = json.dumps(payload or {})
    with tx(conn):
        cur = conn.execute(
            "INSERT INTO events(ts, project, goal_id, task_id, actor, kind, payload) "
            "VALUES(?, ?, ?, ?, ?, ?, ?)",
            (t, project, goal_id, task_id, actor, kind, enc),
        )
        return int(cur.lastrowid)


def list_events(
    conn: sqlite3.Connection,
    *,
    project: str | None = None,
    goal_id: str | None = None,
    task_id: str | None = None,
    since_id: int | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if project is not None:
        clauses.append("project=?")
        params.append(project)
    if goal_id is not None:
        clauses.append("goal_id=?")
        params.append(goal_id)
    if task_id is not None:
        clauses.append("task_id=?")
        params.append(task_id)
    if since_id is not None:
        clauses.append("id>?")
        params.append(int(since_id))
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = f"SELECT * FROM events {where} ORDER BY id DESC LIMIT ?"
    params.append(int(limit))
    rows = conn.execute(sql, params).fetchall()
    out = []
    for r in reversed(rows):
        d = dict(r)
        d["payload"] = json.loads(d["payload"] or "{}")
        out.append(d)
    return out


# ---------------------------------------------------------------- projects
def create_project(
    conn: sqlite3.Connection,
    name: str,
    *,
    workdir: str = "",
    description: str = "",
    autonomy: str = "autonomous",
    cost_mode: str = "balanced",
    budget_usd: float | None = None,
    max_slots: int | None = None,
    allowed_routes: list[str] | None = None,
    pack_path: str = "",
    paused: bool = False,
    instructions: str = "",
) -> Project:
    if not name or not str(name).strip():
        raise ValueError("project name must be non-empty")
    if autonomy not in AUTONOMY_MODES:
        raise ValueError(f"invalid autonomy {autonomy!r}; expected one of {AUTONOMY_MODES}")
    if cost_mode not in COST_MODES:
        raise ValueError(f"invalid cost_mode {cost_mode!r}; expected one of {COST_MODES}")
    t = now()
    [desc_c, inst_c], _ = _clean_texts(conn, description, instructions)
    with tx(conn):
        conn.execute(
            "INSERT INTO projects(name, workdir, description, autonomy, cost_mode, budget_usd, "
            "max_slots, allowed_routes, pack_path, paused, instructions, created_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                name.strip(),
                str(workdir),
                desc_c or "",
                autonomy,
                cost_mode,
                budget_usd,
                max_slots,
                json.dumps(list(allowed_routes or [])),
                str(pack_path),
                int(bool(paused)),
                inst_c or "",
                t,
                t,
            ),
        )
    proj = get_project(conn, name.strip())
    assert proj is not None
    return proj


def ensure_project(conn: sqlite3.Connection, name: str, **kwargs: Any) -> Project:
    existing = get_project(conn, name)
    if existing is not None:
        return existing
    return create_project(conn, name, **kwargs)


def get_project(conn: sqlite3.Connection, name: str) -> Project | None:
    row = conn.execute("SELECT * FROM projects WHERE name=?", (name,)).fetchone()
    return Project.from_row(row) if row is not None else None


def list_projects(conn: sqlite3.Connection, *, include_paused: bool = True) -> list[Project]:
    if include_paused:
        rows = conn.execute("SELECT * FROM projects ORDER BY name").fetchall()
    else:
        rows = conn.execute("SELECT * FROM projects WHERE paused=0 ORDER BY name").fetchall()
    return [Project.from_row(r) for r in rows]


def update_project(conn: sqlite3.Connection, name: str, **fields: Any) -> Project:
    proj = get_project(conn, name)
    if proj is None:
        raise KeyError(f"project not found: {name!r}")
    allowed = {
        "workdir",
        "description",
        "autonomy",
        "cost_mode",
        "budget_usd",
        "max_slots",
        "allowed_routes",
        "pack_path",
        "paused",
        "instructions",
    }
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"unknown project fields: {sorted(unknown)}")
    if "autonomy" in fields and fields["autonomy"] not in AUTONOMY_MODES:
        raise ValueError(f"invalid autonomy {fields['autonomy']!r}")
    if "cost_mode" in fields and fields["cost_mode"] not in COST_MODES:
        raise ValueError(f"invalid cost_mode {fields['cost_mode']!r}")

    sets: list[str] = []
    params: list[Any] = []
    for k, v in fields.items():
        if k in ("description", "instructions") and isinstance(v, str):
            [v], _ = _clean_texts(conn, v)
        elif k == "allowed_routes":
            v = json.dumps(list(v or []))
        elif k == "paused":
            v = int(bool(v))
        sets.append(f"{k}=?")
        params.append(v)
    sets.append("updated_at=?")
    params.append(now())
    params.append(name)
    with tx(conn):
        conn.execute(f"UPDATE projects SET {', '.join(sets)} WHERE name=?", params)
    updated = get_project(conn, name)
    assert updated is not None
    return updated


def delete_project(conn: sqlite3.Connection, name: str) -> bool:
    with tx(conn):
        cur = conn.execute("DELETE FROM projects WHERE name=?", (name,))
        return cur.rowcount > 0


# ---------------------------------------------------------------- goals
def create_goal(
    conn: sqlite3.Connection,
    project: str,
    title: str,
    *,
    brief: str = "",
    status: str = "active",
    priority: int = 0,
    created_by: str = "user",
    summary: str = "",
    goal_id: str | None = None,
) -> Goal:
    if status not in GOAL_STATUSES:
        raise ValueError(f"invalid goal status {status!r}")
    if not title or not title.strip():
        raise ValueError("goal title must be non-empty")
    [title_c, brief_c, summary_c], stripped = _clean_texts(conn, title.strip(), brief, summary)
    t = now()
    with tx(conn):
        ensure_project(conn, project)
        gid = goal_id or new_goal_id(conn)
        conn.execute(
            "INSERT INTO goals(id, project, title, brief, status, priority, created_by, summary, created_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (gid, project, title_c, brief_c or "", status, int(priority), created_by, summary_c or "", t, t),
        )
        emit_event(
            conn,
            created_by,
            "goal_created",
            {"title": title_c, **({"stripped_invisible": stripped} if stripped else {})},
            project=project,
            goal_id=gid,
            ts=t,
        )
    goal = get_goal(conn, gid)
    assert goal is not None
    return goal


def get_goal(conn: sqlite3.Connection, goal_id: str) -> Goal | None:
    row = conn.execute("SELECT * FROM goals WHERE id=?", (goal_id,)).fetchone()
    return Goal.from_row(row) if row is not None else None


def list_goals(
    conn: sqlite3.Connection,
    *,
    project: str | None = None,
    status: str | None = None,
    limit: int = 100,
) -> list[Goal]:
    clauses: list[str] = []
    params: list[Any] = []
    if project is not None:
        clauses.append("project=?")
        params.append(project)
    if status is not None:
        clauses.append("status=?")
        params.append(status)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = f"SELECT * FROM goals {where} ORDER BY priority DESC, created_at ASC LIMIT ?"
    params.append(int(limit))
    return [Goal.from_row(r) for r in conn.execute(sql, params).fetchall()]


def update_goal(conn: sqlite3.Connection, goal_id: str, **fields: Any) -> Goal:
    goal = get_goal(conn, goal_id)
    if goal is None:
        raise KeyError(f"goal not found: {goal_id!r}")
    allowed = {"title", "brief", "status", "priority", "summary"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"unknown goal fields: {sorted(unknown)}")
    if "status" in fields and fields["status"] not in GOAL_STATUSES:
        raise ValueError(f"invalid goal status {fields['status']!r}")
    sets: list[str] = []
    params: list[Any] = []
    for k, v in fields.items():
        if k in ("title", "brief", "summary") and isinstance(v, str):
            [v], _ = _clean_texts(conn, v)
        sets.append(f"{k}=?")
        params.append(v)
    sets.append("updated_at=?")
    params.append(now())
    params.append(goal_id)
    with tx(conn):
        conn.execute(f"UPDATE goals SET {', '.join(sets)} WHERE id=?", params)
    updated = get_goal(conn, goal_id)
    assert updated is not None
    return updated


# ---------------------------------------------------------------- deps & cycle detection
def dep_path(conn: sqlite3.Connection, src: str, dst: str) -> list[str] | None:
    """Return dependency path [dst, ..., src] if `dst` transitively depends on `src`, else None."""
    if src == dst:
        return [src]
    stack = [dst]
    prev: dict[str, str | None] = {dst: None}
    while stack:
        cur = stack.pop()
        rows = conn.execute("SELECT dep_id FROM deps WHERE task_id=?", (cur,)).fetchall()
        for r in rows:
            nxt = r["dep_id"]
            if nxt == src:
                path = [src]
                node: str | None = cur
                while node is not None:
                    path.append(node)
                    node = prev[node]
                return path[::-1]
            if nxt not in prev:
                prev[nxt] = cur
                stack.append(nxt)
    return None


def would_cycle(conn: sqlite3.Connection, task_id: str, dep_id: str) -> bool:
    """Return True if adding `task_id depends on dep_id` creates a cycle."""
    if task_id == dep_id:
        return True
    return dep_path(conn, task_id, dep_id) is not None


def add_dep(conn: sqlite3.Connection, task_id: str, dep_id: str) -> None:
    """Add dependency `task_id` -> `dep_id`, rejecting self-deps and cycles."""
    if task_id == dep_id:
        raise ValueError(f"dependency cycle: {task_id} -> {dep_id}")
    with tx(conn):
        if not conn.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
            raise KeyError(f"task not found: {task_id!r}")
        if not conn.execute("SELECT 1 FROM tasks WHERE id=?", (dep_id,)).fetchone():
            raise KeyError(f"dependency task not found: {dep_id!r}")
        path = dep_path(conn, task_id, dep_id)
        if path is not None:
            raise ValueError("dependency cycle: " + " -> ".join([task_id] + path))
        conn.execute("INSERT OR IGNORE INTO deps(task_id, dep_id) VALUES(?, ?)", (task_id, dep_id))


def remove_dep(conn: sqlite3.Connection, task_id: str, dep_id: str) -> bool:
    with tx(conn):
        cur = conn.execute("DELETE FROM deps WHERE task_id=? AND dep_id=?", (task_id, dep_id))
        return cur.rowcount > 0


def get_deps(conn: sqlite3.Connection, task_id: str) -> list[str]:
    rows = conn.execute("SELECT dep_id FROM deps WHERE task_id=? ORDER BY dep_id", (task_id,)).fetchall()
    return [r["dep_id"] for r in rows]


def get_dependents(conn: sqlite3.Connection, task_id: str) -> list[str]:
    rows = conn.execute("SELECT task_id FROM deps WHERE dep_id=? ORDER BY task_id", (task_id,)).fetchall()
    return [r["task_id"] for r in rows]


def find_cycles(conn: sqlite3.Connection) -> list[list[str]]:
    """Detect any cycles currently stored in `deps` (for self-heal diagnostics)."""
    adj: dict[str, list[str]] = {}
    for r in conn.execute("SELECT task_id, dep_id FROM deps"):
        adj.setdefault(r["task_id"], []).append(r["dep_id"])
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    stack: list[str] = []
    cycles: list[list[str]] = []

    def dfs(u: str) -> None:
        state[u] = 1
        stack.append(u)
        for v in adj.get(u, ()):
            st = state.get(v, 0)
            if st == 1:
                idx = stack.index(v)
                cycles.append(stack[idx:] + [v])
            elif st == 0:
                dfs(v)
        stack.pop()
        state[u] = 2

    for node in sorted(adj):
        if state.get(node, 0) == 0:
            dfs(node)
    return cycles


# ---------------------------------------------------------------- tasks
def create_task(
    conn: sqlite3.Connection,
    project: str,
    title: str,
    *,
    goal_id: str | None = None,
    key: str | None = None,
    kind: str | None = None,
    type: str = "code",
    complexity: str = "standard",
    body: str = "",
    status: str = "open",
    runnable: bool = True,
    hold_reason: str | None = None,
    priority: int = 0,
    route_pin: str | None = None,
    workdir: str | None = None,
    worktree_branch: str | None = None,
    cmd: str | None = None,
    verify: str | None = None,
    resources: list[str] | None = None,
    recur_every: str | None = None,
    max_attempts: int = 3,
    not_before: float | None = None,
    labels: dict[str, Any] | None = None,
    created_by: str = "user",
    deps: list[str] | tuple[str, ...] = (),
    task_id: str | None = None,
) -> Task:
    if not title or not title.strip():
        raise ValueError("task title must be non-empty")
    resolved_kind = kind or ("cmd" if (cmd or type == "cmd") else "agent")
    if resolved_kind not in TASK_KINDS:
        raise ValueError(f"invalid task kind {resolved_kind!r}")
    if type not in TASK_TYPES:
        raise ValueError(f"invalid task type {type!r}")
    if complexity not in TASK_COMPLEXITIES:
        raise ValueError(f"invalid task complexity {complexity!r}")
    if status not in TASK_STATUSES:
        raise ValueError(f"invalid task status {status!r}")

    [title_c, body_c], stripped = _clean_texts(conn, title.strip(), body)
    t = now()
    with tx(conn):
        ensure_project(conn, project)
        if key:
            existing_key = conn.execute(
                "SELECT id FROM tasks WHERE project=? AND key=? AND status IN ('open', 'claimed') LIMIT 1",
                (project, key),
            ).fetchone()
            if existing_key is not None:
                task = get_task(conn, existing_key["id"])
                assert task is not None
                return task
        tid = task_id or new_task_id(conn)
        conn.execute(
            "INSERT INTO tasks(id, project, goal_id, key, kind, type, complexity, title, body, status, "
            "runnable, hold_reason, priority, route_pin, workdir, worktree_branch, cmd, verify, resources, "
            "recur_every, attempts, max_attempts, not_before, labels, created_by, created_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)",
            (
                tid,
                project,
                goal_id,
                key,
                resolved_kind,
                type,
                complexity,
                title_c,
                body_c or "",
                status,
                int(bool(runnable)),
                hold_reason,
                int(priority),
                route_pin,
                workdir,
                worktree_branch,
                cmd,
                verify,
                json.dumps(list(resources or [])),
                recur_every,
                int(max_attempts),
                not_before,
                json.dumps(dict(labels or {})),
                created_by,
                t,
                t,
            ),
        )
        for dep_id in deps:
            add_dep(conn, tid, dep_id)
        emit_event(
            conn,
            created_by,
            "task_created",
            {
                "title": title_c,
                "type": type,
                "complexity": complexity,
                "deps": list(deps),
                **({"stripped_invisible": stripped} if stripped else {}),
            },
            project=project,
            goal_id=goal_id,
            task_id=tid,
            ts=t,
        )
    created = get_task(conn, tid)
    assert created is not None
    return created


def get_task(conn: sqlite3.Connection, task_id: str) -> Task | None:
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None:
        return None
    return Task.from_row(row, deps=get_deps(conn, task_id))


def list_tasks(
    conn: sqlite3.Connection,
    *,
    project: str | None = None,
    goal_id: str | None = None,
    status: str | None = None,
    limit: int = 200,
) -> list[Task]:
    clauses: list[str] = []
    params: list[Any] = []
    if project is not None:
        clauses.append("project=?")
        params.append(project)
    if goal_id is not None:
        clauses.append("goal_id=?")
        params.append(goal_id)
    if status is not None:
        clauses.append("status=?")
        params.append(status)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = f"SELECT * FROM tasks {where} ORDER BY priority DESC, created_at ASC LIMIT ?"
    params.append(int(limit))
    rows = conn.execute(sql, params).fetchall()
    return [Task.from_row(r, deps=get_deps(conn, r["id"])) for r in rows]


def ready_tasks(
    conn: sqlite3.Connection,
    *,
    project: str | None = None,
    at_time: float | None = None,
    limit: int = 100,
) -> list[Task]:
    """Return open, runnable tasks whose dependencies are all `done` and `not_before` has elapsed."""
    ref = now() if at_time is None else float(at_time)
    clauses = [
        "t.status='open'",
        "t.runnable=1",
        "(t.not_before IS NULL OR t.not_before <= ?)",
        "NOT EXISTS (SELECT 1 FROM deps d LEFT JOIN tasks p ON p.id=d.dep_id "
        "WHERE d.task_id=t.id AND (p.id IS NULL OR p.status!='done'))",
    ]
    params: list[Any] = [ref]
    if project is not None:
        clauses.append("t.project=?")
        params.append(project)
    sql = (
        f"SELECT t.* FROM tasks t WHERE {' AND '.join(clauses)} "
        "ORDER BY t.priority DESC, t.created_at ASC LIMIT ?"
    )
    params.append(int(limit))
    rows = conn.execute(sql, params).fetchall()
    return [Task.from_row(r, deps=get_deps(conn, r["id"])) for r in rows]


def update_task(conn: sqlite3.Connection, task_id: str, **fields: Any) -> Task:
    task = get_task(conn, task_id)
    if task is None:
        raise KeyError(f"task not found: {task_id!r}")
    allowed = {
        "goal_id",
        "key",
        "kind",
        "type",
        "complexity",
        "title",
        "body",
        "status",
        "runnable",
        "hold_reason",
        "priority",
        "route_pin",
        "workdir",
        "worktree_branch",
        "cmd",
        "verify",
        "resources",
        "recur_every",
        "attempts",
        "max_attempts",
        "owner",
        "lease_until",
        "not_before",
        "park",
        "result",
        "outcome_tag",
        "labels",
    }
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"unknown task fields: {sorted(unknown)}")
    if "kind" in fields and fields["kind"] not in TASK_KINDS:
        raise ValueError(f"invalid task kind {fields['kind']!r}")
    if "type" in fields and fields["type"] not in TASK_TYPES:
        raise ValueError(f"invalid task type {fields['type']!r}")
    if "complexity" in fields and fields["complexity"] not in TASK_COMPLEXITIES:
        raise ValueError(f"invalid task complexity {fields['complexity']!r}")
    if "status" in fields and fields["status"] not in TASK_STATUSES:
        raise ValueError(f"invalid task status {fields['status']!r}")

    sets: list[str] = []
    params: list[Any] = []
    for k, v in fields.items():
        if k in ("title", "body", "result") and isinstance(v, str):
            [v], _ = _clean_texts(conn, v)
        elif k == "runnable":
            v = int(bool(v))
        elif k == "resources":
            v = json.dumps(list(v or []))
        elif k == "labels":
            v = json.dumps(dict(v or {}))
        elif k == "park":
            v = json.dumps(v) if v is not None else None
        sets.append(f"{k}=?")
        params.append(v)
    sets.append("updated_at=?")
    params.append(now())
    params.append(task_id)
    with tx(conn):
        conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id=?", params)
    updated = get_task(conn, task_id)
    assert updated is not None
    return updated


# ---------------------------------------------------------------- messages
def post_message(
    conn: sqlite3.Connection,
    scope: str,
    role: str,
    author: str,
    body: str,
    *,
    attachments: list[Any] | None = None,
    ts: float | None = None,
) -> Message:
    if role not in MSG_ROLES:
        raise ValueError(f"invalid message role {role!r}")
    [body_c], _ = _clean_texts(conn, body)
    t = now() if ts is None else float(ts)
    enc_att = json.dumps(list(attachments or []))
    with tx(conn):
        cur = conn.execute(
            "INSERT INTO messages(scope, role, author, body, attachments, ts) VALUES(?, ?, ?, ?, ?, ?)",
            (scope, role, author, body_c or "", enc_att, t),
        )
        mid = int(cur.lastrowid)
    return Message(
        id=mid,
        scope=scope,
        role=role,
        author=author,
        body=body_c or "",
        attachments=list(attachments or []),
        ts=t,
    )


def list_messages(
    conn: sqlite3.Connection,
    scope: str | None = None,
    *,
    since_id: int | None = None,
    limit: int = 100,
) -> list[Message]:
    clauses: list[str] = []
    params: list[Any] = []
    if scope is not None:
        clauses.append("scope=?")
        params.append(scope)
    if since_id is not None:
        clauses.append("id>?")
        params.append(int(since_id))
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = f"SELECT * FROM messages {where} ORDER BY id DESC LIMIT ?"
    params.append(int(limit))
    rows = conn.execute(sql, params).fetchall()
    return [Message.from_row(r) for r in reversed(rows)]


# ---------------------------------------------------------------- runs
def create_run(
    conn: sqlite3.Connection,
    *,
    task_id: str | None = None,
    scope: str = "worker",
    harness: str = "",
    provider: str | None = None,
    endpoint: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    bucket: str | None = None,
    route_key: str | None = None,
    pid: int | None = None,
    pid_start: str | None = None,
    out_path: str | None = None,
    err_path: str | None = None,
    started_at: float | None = None,
) -> Run:
    t = now() if started_at is None else float(started_at)
    with tx(conn):
        cur = conn.execute(
            "INSERT INTO runs(task_id, scope, harness, provider, endpoint, model, effort, bucket, "
            "route_key, pid, pid_start, started_at, out_path, err_path) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                task_id,
                scope,
                harness,
                provider,
                endpoint,
                model,
                effort,
                bucket,
                route_key,
                pid,
                pid_start,
                t,
                out_path,
                err_path,
            ),
        )
        rid = int(cur.lastrowid)
    run = get_run(conn, rid)
    assert run is not None
    return run


def finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    exit_code: int | None = None,
    outcome: str | None = None,
    input: int = 0,
    output: int = 0,
    cache_read: int = 0,
    cache_write: int = 0,
    reasoning: int = 0,
    cost_usd: float | None = None,
    detail: str | None = None,
    ended_at: float | None = None,
) -> Run:
    t = now() if ended_at is None else float(ended_at)
    with tx(conn):
        cur = conn.execute(
            "UPDATE runs SET ended_at=?, exit_code=?, outcome=?, input=?, output=?, "
            "cache_read=?, cache_write=?, reasoning=?, cost_usd=?, detail=? WHERE id=?",
            (
                t,
                exit_code,
                outcome,
                int(input),
                int(output),
                int(cache_read),
                int(cache_write),
                int(reasoning),
                cost_usd,
                detail,
                int(run_id),
            ),
        )
        if cur.rowcount == 0:
            raise KeyError(f"run not found: {run_id}")
    run = get_run(conn, run_id)
    assert run is not None
    return run


def get_run(conn: sqlite3.Connection, run_id: int) -> Run | None:
    row = conn.execute("SELECT * FROM runs WHERE id=?", (int(run_id),)).fetchone()
    return Run.from_row(row) if row is not None else None


def list_runs(
    conn: sqlite3.Connection,
    *,
    task_id: str | None = None,
    route_key: str | None = None,
    open_only: bool = False,
    limit: int = 100,
) -> list[Run]:
    clauses: list[str] = []
    params: list[Any] = []
    if task_id is not None:
        clauses.append("task_id=?")
        params.append(task_id)
    if route_key is not None:
        clauses.append("route_key=?")
        params.append(route_key)
    if open_only:
        clauses.append("ended_at IS NULL")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = f"SELECT * FROM runs {where} ORDER BY id DESC LIMIT ?"
    params.append(int(limit))
    return [Run.from_row(r) for r in conn.execute(sql, params).fetchall()]


# ---------------------------------------------------------------- routes
def upsert_route(
    conn: sqlite3.Connection,
    route_key: str,
    harness: str,
    *,
    model: str = "",
    bucket: str = "",
    tier_hint: str = "standard",
    cost_rank: int = 50,
    enabled: bool = True,
    auto_discovered: bool = True,
    health_state: str = "healthy",
    cooldown_until: float | None = None,
    cooldown_reason: str | None = None,
    stats_json: dict[str, Any] | None = None,
) -> Route:
    if health_state not in HEALTH_STATES:
        raise ValueError(f"invalid health_state {health_state!r}")
    with tx(conn):
        conn.execute(
            "INSERT INTO routes(route_key, harness, model, bucket, tier_hint, cost_rank, enabled, "
            "auto_discovered, health_state, cooldown_until, cooldown_reason, stats_json) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(route_key) DO UPDATE SET "
            "harness=excluded.harness, model=excluded.model, bucket=excluded.bucket, "
            "tier_hint=excluded.tier_hint, cost_rank=excluded.cost_rank, enabled=excluded.enabled, "
            "auto_discovered=excluded.auto_discovered, health_state=excluded.health_state, "
            "cooldown_until=excluded.cooldown_until, cooldown_reason=excluded.cooldown_reason, "
            "stats_json=excluded.stats_json",
            (
                route_key,
                harness,
                model,
                bucket,
                tier_hint,
                int(cost_rank),
                int(bool(enabled)),
                int(bool(auto_discovered)),
                health_state,
                cooldown_until,
                cooldown_reason,
                json.dumps(stats_json or {}),
            ),
        )
    route = get_route(conn, route_key)
    assert route is not None
    return route


def get_route(conn: sqlite3.Connection, route_key: str) -> Route | None:
    row = conn.execute("SELECT * FROM routes WHERE route_key=?", (route_key,)).fetchone()
    return Route.from_row(row) if row is not None else None


def list_routes(conn: sqlite3.Connection, *, enabled_only: bool = False) -> list[Route]:
    if enabled_only:
        rows = conn.execute("SELECT * FROM routes WHERE enabled=1 ORDER BY cost_rank, route_key").fetchall()
    else:
        rows = conn.execute("SELECT * FROM routes ORDER BY cost_rank, route_key").fetchall()
    return [Route.from_row(r) for r in rows]


def update_route_health(
    conn: sqlite3.Connection,
    route_key: str,
    *,
    health_state: str | None = None,
    cooldown_until: float | None = None,
    cooldown_reason: str | None = None,
    enabled: bool | None = None,
    stats_json: dict[str, Any] | None = None,
) -> Route:
    route = get_route(conn, route_key)
    if route is None:
        raise KeyError(f"route not found: {route_key!r}")
    if health_state is not None and health_state not in HEALTH_STATES:
        raise ValueError(f"invalid health_state {health_state!r}")
    sets: list[str] = []
    params: list[Any] = []
    if health_state is not None:
        sets.append("health_state=?")
        params.append(health_state)
    if cooldown_until is not None or health_state == "healthy":
        sets.append("cooldown_until=?")
        params.append(cooldown_until)
    if cooldown_reason is not None or health_state == "healthy":
        sets.append("cooldown_reason=?")
        params.append(cooldown_reason)
    if enabled is not None:
        sets.append("enabled=?")
        params.append(int(bool(enabled)))
    if stats_json is not None:
        sets.append("stats_json=?")
        params.append(json.dumps(stats_json))
    if not sets:
        return route
    params.append(route_key)
    with tx(conn):
        conn.execute(f"UPDATE routes SET {', '.join(sets)} WHERE route_key=?", params)
    updated = get_route(conn, route_key)
    assert updated is not None
    return updated


# ---------------------------------------------------------------- usage
def record_usage(
    conn: sqlite3.Connection,
    source: str,
    key: str,
    *,
    ts: float | None = None,
    harness: str = "",
    bucket: str = "",
    model: str = "",
    task_id: str | None = None,
    input: int = 0,
    output: int = 0,
    cache_read: int = 0,
    cache_write: int = 0,
    reasoning: int = 0,
    cost_usd: float | None = None,
) -> None:
    t = now() if ts is None else float(ts)
    with tx(conn):
        conn.execute(
            "INSERT INTO usage(source, key, ts, harness, bucket, model, task_id, input, output, "
            "cache_read, cache_write, reasoning, cost_usd) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(source, key) DO UPDATE SET "
            "ts=excluded.ts, input=excluded.input, output=excluded.output, "
            "cache_read=excluded.cache_read, cache_write=excluded.cache_write, "
            "reasoning=excluded.reasoning, cost_usd=excluded.cost_usd",
            (
                source,
                key,
                t,
                harness,
                bucket,
                model,
                task_id,
                int(input),
                int(output),
                int(cache_read),
                int(cache_write),
                int(reasoning),
                cost_usd,
            ),
        )


def sum_usage(
    conn: sqlite3.Connection,
    *,
    since_ts: float | None = None,
    bucket: str | None = None,
) -> dict[str, Any]:
    clauses: list[str] = []
    params: list[Any] = []
    if since_ts is not None:
        clauses.append("ts>=?")
        params.append(float(since_ts))
    if bucket is not None:
        clauses.append("bucket=?")
        params.append(bucket)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    row = conn.execute(
        f"SELECT COUNT(*) AS rows, COALESCE(SUM(input),0) AS input, COALESCE(SUM(output),0) AS output, "
        f"COALESCE(SUM(cache_read),0) AS cache_read, COALESCE(SUM(cache_write),0) AS cache_write, "
        f"COALESCE(SUM(reasoning),0) AS reasoning, COALESCE(SUM(cost_usd),0.0) AS cost_usd "
        f"FROM usage {where}",
        params,
    ).fetchone()
    return dict(row) if row is not None else {
        "rows": 0,
        "input": 0,
        "output": 0,
        "cache_read": 0,
        "cache_write": 0,
        "reasoning": 0,
        "cost_usd": 0.0,
    }
