"""AgentBoard v2 Runner: single-instance loop, process lifecycle, stall watchdog, verify gate, and Overseer wake."""
from __future__ import annotations

import fcntl
import inspect
import json
import os
import re
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from agentboard import _sanity
from agentboard.core import config, db, hygiene
from agentboard.core.models import Project, Route, Task
from agentboard.packs import loader as pack_loader
from agentboard.prompts import composer
from agentboard.runtime import resources, selfheal, verify, worktree

PKG_ROOT = Path(__file__).resolve().parent.parent.parent
CMD_TAIL_LINES = 40
CMD_RELEASE_RC = 75
RUNNER_LEASE_DEFAULT = 600
GATEWAY_LOST_RE = re.compile(r"Gateway disconnected")
GATEWAY_UP_RE = re.compile(
    r"couldn't start the model connection|could not start the model connection|"
    r"gateway did not answer|gateway connection (?:failed|timed out)",
    re.I,
)
GATEWAY_LOST_MAX = 3

_PROBE_CACHE: dict[str, Any] = {}


def _opt_cfg(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    if key in config.KEY_SPECS:
        return config.get_cfg(conn, key)
    return db.kv_get(conn, f"{config.CFG_PREFIX}{key}", default)


def ab_path_dirs() -> list[str]:
    """Return PATH directories so worker subprocesses resolve `ab`."""
    dirs: list[str] = []
    which_ab = shutil.which("ab")
    if which_ab:
        dirs.append(str(Path(which_ab).resolve().parent))
    if (PKG_ROOT / "ab").exists():
        dirs.append(str(PKG_ROOT))
    if not dirs:
        dirs.append(str(Path(sys.executable).parent))
    return list(dict.fromkeys(dirs))


def _pythonpath(env: dict[str, str]) -> str:
    cur = env.get("PYTHONPATH", "")
    return f"{PKG_ROOT}:{cur}" if cur else str(PKG_ROOT)


def free_gib() -> float:
    """Return available system RAM in GiB from `/proc/meminfo`."""
    try:
        with open("/proc/meminfo", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1048576.0
    except OSError:
        pass
    return 999.0


def pid_start(pid: int | None) -> str | None:
    if not pid:
        return None
    try:
        with open(f"/proc/{int(pid)}/stat", encoding="utf-8", errors="replace") as fh:
            return fh.read().rsplit(")", 1)[1].split()[19]
    except (OSError, ValueError, IndexError):
        return None


def alive(pid: int | None, start: str | None = None) -> bool:
    if not pid:
        return False
    st = pid_start(pid)
    if st is None:
        return False
    try:
        with open(f"/proc/{int(pid)}/stat", encoding="utf-8", errors="replace") as fh:
            if fh.read().rsplit(")", 1)[1].split()[0] == "Z":
                return False
    except OSError:
        return False
    return start is None or st == start


def lock_free(path: str | Path) -> bool:
    """True when `path` does not exist or a non-blocking exclusive flock succeeds on it."""
    if not os.path.exists(path):
        return True
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    except BlockingIOError:
        return False
    except OSError:
        return True
    finally:
        os.close(fd)


def _pkg_key() -> tuple[tuple[str, int, int], ...]:
    pkg_dir = Path(__file__).resolve().parent.parent
    return tuple(
        (str(f.relative_to(pkg_dir)), f.stat().st_size, f.stat().st_mtime_ns)
        for f in sorted(pkg_dir.rglob("*.py"))
    )


def checkout_unloadable() -> str | None:
    """Return None if checkout loads cleanly, else a one-line conflict/syntax error (mtime-cached)."""
    try:
        key = _pkg_key()
    except OSError:
        return None
    if _PROBE_CACHE.get("key") != key:
        _PROBE_CACHE["key"] = key
        _PROBE_CACHE["reason"] = _sanity.unloadable_reason(Path(__file__).resolve().parent.parent)
    return _PROBE_CACHE.get("reason")


def dur_or_off(value: Any) -> float | None:
    if value in (None, False, "", 0, "0") or str(value).strip().lower() in ("off", "no", "none", "false"):
        return None
    return db.parse_dur(value)


def fmt_age(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 90:
        return f"{s}s"
    if s < 5400:
        return f"{s // 60}m"
    return f"{s // 3600}h{s % 3600 // 60:02d}m"


def exit_signal(rc: int | None) -> int | None:
    if rc is None:
        return None
    if rc < 0:
        return -rc
    if 128 < rc <= 128 + 64:
        return rc - 128
    return None


def stall_label(conn: sqlite3.Connection, st: dict[str, Any] | None, t: float | None = None) -> str | None:
    if not st:
        return None
    ref = db.now() if t is None else float(t)
    age = max(0.0, ref - float(st.get("since") or ref))
    if st.get("kind") == "retry":
        limit = dur_or_off(config.get_cfg(conn, "stall_retry_after")) or 600.0
        return f"retrying 429 ({fmt_age(age)})" if age >= min(60.0, limit / 2.0) else None
    limit = dur_or_off(config.get_cfg(conn, "stall_idle_after")) or 2700.0
    return f"idle {fmt_age(age)}" if age >= min(600.0, limit / 2.0) else None


@dataclass
class Child:
    run_id: int
    task_id: str | None
    owner: str
    harness: str
    model: str | None
    bucket: str | None
    pid: int
    start: str | None
    proc: subprocess.Popen[Any] | None
    timeout_s: float | None
    workdir: str | None
    out_path: str | None
    err_path: str | None
    started: float
    scope: str = "worker"
    project: str = ""
    route_key: str | None = None
    endpoint: str | None = None
    provider: str | None = None
    effort: str | None = None
    holds_lock: bool = True
    kill_reason: str | None = None
    kill_at: float | None = None
    kill_why: str | None = None
    hermes_home: str | None = None
    hermes_stop: str | None = None
    stall: dict[str, Any] | None = None
    stall_error: str | None = None
    stall_reset_at: float | None = None
    probe_cache: dict[str, Any] = field(default_factory=dict)
    original_workdir: str | None = None
    worktree_branch: str | None = None
    _hermes_session_stopped: bool = False
    _sigterm_sent: bool = False


class _FallbackResult:
    """Minimal result shape used when a harness adapter is unavailable."""

    def __init__(
        self,
        ok: bool = False,
        text: str = "",
        session_id: str | None = None,
        model: str | None = None,
        input: int = 0,
        output: int = 0,
        cache_read: int = 0,
        cache_write: int = 0,
        reasoning: int = 0,
        cost_usd: float | None = None,
        error_kind: str | None = None,
        error: str = "",
        reset_at: float | None = None,
    ) -> None:
        self.ok = ok
        self.text = text
        self.session_id = session_id
        self.model = model
        self.input = input
        self.output = output
        self.cache_read = cache_read
        self.cache_write = cache_write
        self.reasoning = reasoning
        self.cost_usd = cost_usd
        self.error_kind = error_kind
        self.error = error
        self.reset_at = reset_at


def _lazy_harnesses() -> tuple[Any, Any]:
    try:
        from agentboard.harnesses import registry
    except ImportError:
        registry = None
    try:
        from agentboard.harnesses import managed
    except ImportError:
        managed = None
    return registry, managed


def _lazy_hermes() -> Any:
    try:
        from agentboard.harnesses import hermes
        return hermes
    except ImportError:
        return None


def _lazy_routing() -> tuple[Any, Any, Any]:
    try:
        from agentboard.routing import router
    except ImportError:
        router = None
    try:
        from agentboard.routing import quota
    except ImportError:
        quota = None
    try:
        from agentboard.routing import priors
    except ImportError:
        priors = None
    return router, quota, priors


def _lazy_overseer() -> tuple[Any, Any]:
    try:
        from agentboard.overseer import wake
    except ImportError:
        wake = None
    try:
        from agentboard.overseer import engine
    except ImportError:
        engine = None
    return wake, engine


def _db_file_for_conn(conn: sqlite3.Connection) -> str | None:
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
        for row in rows:
            if row["name"] == "main":
                fpath = row["file"]
                return fpath if fpath else None
    except sqlite3.Error:
        pass
    return None


def _parse_route_spec(route: Route) -> tuple[str, str | None, str | None, str | None, str | None]:
    """Return `(harness, model, effort, endpoint, provider)` from a `Route`."""
    registry, _ = _lazy_harnesses()
    if registry is not None and hasattr(registry, "parse_spec"):
        try:
            cand = registry.parse_spec(route.route_key)
            return (
                getattr(cand, "harness", route.harness) or route.harness,
                getattr(cand, "model", None) or route.model or None,
                getattr(cand, "effort", None),
                getattr(cand, "endpoint", None),
                getattr(cand, "provider", None),
            )
        except Exception:
            pass
    # Fallback parsing for harness[:model][@effort] or harness@endpoint:model.
    spec = route.route_key
    effort: str | None = None
    endpoint: str | None = None
    provider: str | None = None
    model: str | None = route.model or None
    harness = route.harness
    if ":" in spec:
        left, right = spec.split(":", 1)
        if "@" in right:
            model_part, effort = right.rsplit("@", 1)
            model = model_part or model
        else:
            model = right or model
        if "@" in left:
            harness, endpoint = left.split("@", 1)
        elif "/" in left:
            harness, provider = left.split("/", 1)
        else:
            harness = left or harness
    return harness, model, effort, endpoint, provider


class Runner:
    """Single-instance AgentBoard v2 runner managing workers, watchdogs, verifies, and Overseer wakes."""

    def __init__(self, conn: sqlite3.Connection, log: Any = None) -> None:
        self.conn = conn
        self.children: dict[int, Child] = {}
        self.host = socket.gethostname()
        self.waiting: dict[str, str] = {}
        self.gates: dict[str, str] = {}
        self.gate_since: float | None = None
        self.gate_probe: str | None = None
        self.last_harvest: float = 0.0
        self.unloadable_note: str | None = None
        self.wt_err: str | None = None
        self.log_f = log or sys.stderr
        self.lock_f: Any = None
        self.code_ver = db.code_version()
        self.overseer_threads: list[threading.Thread] = []
        self._overseer_lock = threading.Lock()
        self._overseer_active = False
        self._lifecycle: Any = None
        self._lifecycle_init = False

    def log(self, msg: str) -> None:
        print(f"{datetime.now():%H:%M:%S} {msg}", file=self.log_f, flush=True)

    @property
    def lifecycle(self) -> Any:
        if not self._lifecycle_init:
            self._lifecycle_init = True
            _, managed = _lazy_harnesses()
            if managed is not None and hasattr(managed, "Lifecycle"):
                try:
                    self._lifecycle = managed.Lifecycle(self.conn, self.log)
                except Exception:
                    self._lifecycle = None
        return self._lifecycle

    # ---------------------------------------------------------------- lifecycle
    def acquire(self, home: Path | str | None = None) -> None:
        home_dir = db.ab_home(home)
        home_dir.mkdir(parents=True, exist_ok=True)
        self.lock_f = open(home_dir / "runner.lock", "w", encoding="utf-8")
        try:
            fcntl.flock(self.lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock_f.close()
            self.lock_f = None
            raise SystemExit("another runner is already running")
        self.lock_f.write(str(os.getpid()))
        self.lock_f.flush()

    def release_lock(self) -> None:
        if self.lock_f is not None:
            try:
                fcntl.flock(self.lock_f, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                self.lock_f.close()
            except OSError:
                pass
            self.lock_f = None

    def heartbeat(self, state: str, slots: int, note: str | None = None) -> None:
        prev = db.kv_get(self.conn, "_runner", {}) or {}
        now_ts = db.now()
        pid = os.getpid()
        started_at = prev.get("started_at") if prev.get("pid") == pid and prev.get("started_at") else now_ts
        payload = {
            "pid": pid,
            "pid_start": pid_start(pid),
            "host": self.host,
            "started_at": started_at,
            "heartbeat": now_ts,
            "state": state,
            "active": len(self.children),
            "slots": int(slots),
            "note": note,
            "code_ver": self.code_ver,
        }
        db.kv_set(self.conn, "_runner", payload)

    def adopt(self) -> None:
        """Re-adopt live runs left by a previous runner process and settle any that already exited."""
        default_to = db.parse_dur(config.get_cfg(self.conn, "timeout") or "2h")
        registry, _ = _lazy_harnesses()
        open_runs = db.list_runs(self.conn, open_only=True, limit=500)
        for run in reversed(open_runs):
            if run.id is None:
                continue
            task = db.get_task(self.conn, run.task_id) if run.task_id else None
            timeout_s = default_to
            if task is not None and task.labels.get("timeout"):
                try:
                    timeout_s = db.parse_dur(task.labels["timeout"]) or default_to
                except ValueError:
                    pass
            if task is not None and task.owner and task.owner.endswith(f"#{run.id}"):
                owner = task.owner
            else:
                prefix = run.scope if run.scope != "worker" else (run.harness or "worker")
                owner = f"{prefix}#{run.id}"

            workdir = None
            worktree_branch = None
            if task is not None:
                workdir = str(task.labels.get("worktree_dir") or "") or task.workdir
                worktree_branch = task.worktree_branch
                if not workdir:
                    proj = db.get_project(self.conn, task.project)
                    workdir = proj.workdir if proj else None

            ch = Child(
                run_id=run.id,
                task_id=run.task_id,
                owner=owner,
                harness=run.harness or "cmd",
                model=run.model,
                bucket=run.bucket,
                pid=run.pid or 0,
                start=run.pid_start,
                proc=None,
                timeout_s=timeout_s,
                workdir=workdir,
                out_path=run.out_path,
                err_path=run.err_path,
                started=run.started_at,
                scope=run.scope,
                project=task.project if task else "",
                route_key=run.route_key,
                endpoint=run.endpoint,
                provider=run.provider,
                effort=run.effort,
                holds_lock=not bool(worktree_branch),
                worktree_branch=worktree_branch,
            )
            if run.harness == "hermes":
                hermes_mod = _lazy_hermes()
                if hermes_mod is not None and hasattr(hermes_mod, "hermes_run_home"):
                    hh = Path(hermes_mod.hermes_run_home(run.id))
                    if hh.is_dir():
                        ch.hermes_home = str(hh)
            if ch.pid and alive(ch.pid, ch.start):
                self.children[run.id] = ch
                self.log(f"adopted run {run.id} ({run.task_id or run.scope}, pid {ch.pid})")
            else:
                self.finalize(ch, None)

    def reload(self) -> None:
        """Pre-flight import check then `os.execv` into the updated codebase."""
        db.kv_delete(self.conn, "_runner_reload")
        if db.kv_get(self.conn, "cfg:stop") == "reload":
            config.set_cfg(self.conn, "stop", "")
        chk = subprocess.run(
            [
                sys.executable,
                "-c",
                "import agentboard.core, agentboard.packs, agentboard.prompts, agentboard.runtime",
            ],
            capture_output=True,
            text=True,
            cwd=str(PKG_ROOT),
            stdin=subprocess.DEVNULL,
        )
        if chk.returncode != 0:
            err = (chk.stderr or chk.stdout or "").strip()[-400:]
            self.log(f"reload refused, import failed: {err}")
            db.emit_event(self.conn, "runner", "runner_reload_refused", {"error": err})
            return
        self.log(f"reloading with {len(self.children)} run(s) in flight")
        db.emit_event(self.conn, "runner", "runner_reload", {"pid": os.getpid(), "runs": len(self.children)})
        self.conn.close()
        self.release_lock()
        os.execv(sys.executable, [sys.executable, "-m", "agentboard.runtime.runner"])

    def run(self) -> None:
        self.acquire()
        self.log(f"runner up, pid {os.getpid()}")
        config.set_cfg(self.conn, "stop", "")
        db.emit_event(self.conn, "runner", "runner_start", {"pid": os.getpid()})
        self.adopt()
        while True:
            try:
                if self.tick():
                    break
            except Exception as exc:
                self.log(f"tick error: {exc!r}")
                time.sleep(5)
            time.sleep(float(config.get_cfg(self.conn, "poll_s") or 5.0))
        if self.lifecycle is not None and hasattr(self.lifecycle, "stop_all"):
            try:
                self.lifecycle.stop_all("runner stopped")
            except Exception as exc:
                self.log(f"endpoint stop error: {exc!r}")
        self.heartbeat("stopped", 0)
        config.set_cfg(self.conn, "stop", "")
        db.emit_event(self.conn, "runner", "runner_stop", {"pid": os.getpid()})
        self.release_lock()
        self.log("runner stopped")

    # ---------------------------------------------------------------- tick
    def _renew_child_leases(self) -> None:
        lease_s = db.parse_dur(config.get_cfg(self.conn, "lease") or "30m") or RUNNER_LEASE_DEFAULT
        now_ts = db.now()
        with db.tx(self.conn):
            for ch in self.children.values():
                if not ch.task_id:
                    continue
                self.conn.execute(
                    "UPDATE tasks SET lease_until=? WHERE id=? AND owner=? AND status='claimed'",
                    (now_ts + lease_s, ch.task_id, ch.owner),
                )

    def _overseer_live(self) -> bool:
        with self._overseer_lock:
            self.overseer_threads = [t for t in self.overseer_threads if t.is_alive()]
            if self._overseer_active or self.overseer_threads:
                return True
        if any(ch.scope == "overseer" for ch in self.children.values()):
            return True
        rows = self.conn.execute(
            "SELECT pid, pid_start FROM runs WHERE scope='overseer' AND ended_at IS NULL"
        ).fetchall()
        for row in rows:
            if row["pid"] and alive(row["pid"], row["pid_start"]):
                return True
        return False

    def _spawn_overseer_background(self, wake_info: dict[str, Any]) -> bool:
        _, engine = _lazy_overseer()
        if engine is None or not hasattr(engine, "run_overseer_turn"):
            return False
        if self._overseer_live():
            return False

        db_file = _db_file_for_conn(self.conn)
        reasons = wake_info.get("reasons") or []
        wake_reason = "; ".join(str(r) for r in reasons) if isinstance(reasons, list) else str(reasons)
        kwargs: dict[str, Any] = {
            "scope": wake_info.get("scope") or "overseer",
            "project": wake_info.get("project"),
            "goal_id": wake_info.get("goal_id"),
            "wake_reason": wake_reason,
            "level": wake_info.get("level") or "strong",
        }
        try:
            sig = inspect.signature(engine.run_overseer_turn)
            accepts_bg = "is_background" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            if accepts_bg:
                kwargs["is_background"] = not composer.is_direct_user_wake(wake_reason)
        except (TypeError, ValueError):
            pass

        if not db_file:
            # In-memory test connection cannot be opened from another thread safely.
            with self._overseer_lock:
                self._overseer_active = True
            try:
                engine.run_overseer_turn(self.conn, **kwargs)
            finally:
                with self._overseer_lock:
                    self._overseer_active = False
            return True

        with self._overseer_lock:
            if self._overseer_active:
                return False
            self._overseer_active = True

        def _worker() -> None:
            tconn: sqlite3.Connection | None = None
            try:
                tconn = db.connect(db_file)
                engine.run_overseer_turn(tconn, **kwargs)
            except Exception as exc:
                self.log(f"overseer turn error: {exc!r}")
            finally:
                if tconn is not None:
                    tconn.close()
                with self._overseer_lock:
                    self._overseer_active = False

        th = threading.Thread(target=_worker, name="ab-overseer-turn", daemon=True)
        with self._overseer_lock:
            self.overseer_threads.append(th)
        th.start()
        return True

    def tick(self) -> bool:
        """Execute one runner cycle. Returns True when the runner should exit."""
        c = self.conn
        self._renew_child_leases()

        heal_res = selfheal.selfheal_tick(c, log=self.log)
        reaped_set = set(heal_res.get("reaped_leases") or []) | set(heal_res.get("dead_tasks") or [])
        if reaped_set:
            for ch in list(self.children.values()):
                if ch.task_id in reaped_set:
                    self.kill(ch, "expired", "task lease expired")

        self.poll_children()

        for tid, why in self.wake_parked():
            self.log(f"{tid} park woke: {why}")

        if self.lifecycle is not None and hasattr(self.lifecycle, "tick"):
            try:
                self.lifecycle.tick(self.children)
            except Exception as exc:
                self.log(f"endpoint lifecycle error: {exc!r}")

        _, quota, _ = _lazy_routing()
        if quota is not None:
            now_ts = db.now()
            harvest_every = float(_opt_cfg(c, "harvest_every_s", 60.0) or 60.0)
            if now_ts - self.last_harvest >= harvest_every and hasattr(quota, "harvest"):
                self.last_harvest = now_ts
                try:
                    quota.harvest(c)
                except Exception as exc:
                    self.log(f"quota harvest error: {exc!r}")
            for fn_name in ("refresh_plan", "pacer_tick"):
                fn = getattr(quota, fn_name, None)
                if fn is not None:
                    try:
                        fn(c)
                    except Exception as exc:
                        self.log(f"quota {fn_name} error: {exc!r}")

        reload_flag = bool(db.kv_get(c, "_runner_reload", False)) or db.kv_get(c, "cfg:stop") == "reload"
        if reload_flag:
            self.reload()

        stop = config.get_cfg(c, "stop") or ""
        if stop == "now":
            for ch in list(self.children.values()):
                self.kill(ch, "stopped", "runner stop requested")
            deadline = db.now() + 20.0
            while self.children and db.now() < deadline:
                time.sleep(0.25)
                self.poll_children()
            return True

        # Zero-token Overseer wake evaluation.
        wake_mod, _ = _lazy_overseer()
        if wake_mod is not None and hasattr(wake_mod, "evaluate_wake"):
            try:
                wake_res = wake_mod.evaluate_wake(c, commit=True)
                if isinstance(wake_res, dict):
                    for reason in (wake_res.get("reasons") or ()):
                        r_str = str(reason or "")
                        if r_str.startswith("budget_cap"):
                            from agentboard.overseer import notify as _notify
                            _notify.notify_if_configured(
                                c,
                                "budget_cap",
                                f"AgentBoard Budget Cap ({wake_res.get('project') or 'daily'})",
                                f"Budget limit reached ({r_str}).",
                                level="critical",
                                project=wake_res.get("project"),
                                goal_id=wake_res.get("goal_id"),
                            )
                            break
                    if wake_res.get("wake") and not self._overseer_live():
                        allow_wake = True
                        if wake_res.get("level") == "routine":
                            try:
                                from agentboard.overseer import triage as _triage
                                allow_wake, _why = _triage.should_wake_routine(c, wake_res)
                                if not allow_wake:
                                    self.log(f"routine wake suppressed by triage: {_why}")
                            except Exception as _texc:
                                self.log(f"wake triage error (failing open): {_texc!r}")
                        if allow_wake:
                            self._spawn_overseer_background(wake_res)
            except Exception as exc:
                self.log(f"overseer wake error: {exc!r}")

        slots = int(config.get_cfg(c, "slots") or 2)
        paused = bool(config.get_cfg(c, "paused"))
        draining = bool(config.get_cfg(c, "draining"))

        if stop == "graceful":
            if not self.children:
                return True
            self.heartbeat("stopping", slots, f"waiting for {len(self.children)} run(s)")
            return False

        if draining and not self.children:
            config.set_cfg(c, "draining", False)
            config.set_cfg(c, "paused", True)
            db.emit_event(c, "runner", "drained", {})
            paused, draining = True, False

        state = "paused" if paused else ("draining" if draining else "running")
        note: str | None = None
        if not paused and not draining:
            note = self.fill(slots)
        self.heartbeat(state, slots, note)
        return False

    # ---------------------------------------------------------------- park waking
    def wake_parked(self) -> list[tuple[str, str]]:
        """Evaluate all parked open tasks and wake eligible ones (max 1 per shared resource/lock per tick)."""
        c = self.conn
        woken: list[tuple[str, str]] = []
        woken_resources: set[str] = set()
        woken_locks: set[str] = set()
        rows = c.execute(
            "SELECT id, project, park FROM tasks "
            "WHERE status='open' AND park IS NOT NULL ORDER BY priority DESC, created_at ASC"
        ).fetchall()
        for row in rows:
            try:
                spec = json.loads(row["park"] or "null")
            except ValueError:
                continue
            if not isinstance(spec, dict) or spec.get("woken_at"):
                continue
            if c.execute("SELECT 1 FROM runs WHERE task_id=? AND ended_at IS NULL", (row["id"],)).fetchone():
                continue

            why: str | None = None
            now_ts = db.now()
            if spec.get("reply_thread"):
                scope = str(spec["reply_thread"])
                after_id = int(spec.get("reply_after") or 0)
                reply_by = str(spec.get("reply_by") or "")
                replies = c.execute(
                    "SELECT author FROM messages WHERE scope=? AND id>? AND author NOT IN (?, 'runner') ORDER BY id LIMIT 1",
                    (scope, after_id, reply_by),
                ).fetchall()
                if replies:
                    why = f"reply in {scope} from {replies[0]['author']}"
            elif spec.get("resource"):
                res_name = str(spec["resource"]).strip().lower()
                if res_name not in woken_resources:
                    if resources.resource_block(c, [res_name], project=row["project"], exclude_task=row["id"]) is None:
                        why = f"resource {res_name} is free"
                        woken_resources.add(res_name)
            elif spec.get("lock"):
                lpath = str(spec["lock"])
                if lpath not in woken_locks and lock_free(lpath):
                    why = f"lock {lpath} is free"
                    woken_locks.add(lpath)
            elif spec.get("pid"):
                if not alive(int(spec["pid"]), spec.get("pid_start")):
                    why = f"pid {spec['pid']} exited"
            elif spec.get("until") is not None:
                try:
                    until_ts = float(spec["until"])
                except (TypeError, ValueError):
                    until_ts = 0.0
                if now_ts >= until_ts:
                    why = f"until {db.fmt_ts(until_ts)} reached"
            elif spec.get("file") or spec.get("path"):
                fpath = str(spec.get("file") or spec.get("path"))
                try:
                    st = os.stat(fpath)
                except OSError:
                    st = None
                if st is None:
                    if spec.get("file_size") is not None:
                        spec.update(file_size=None, file_mtime=None, stable_since=None)
                        db.update_task(c, row["id"], park=spec)
                elif (st.st_size, st.st_mtime) != (spec.get("file_size"), spec.get("file_mtime")):
                    spec.update(file_size=st.st_size, file_mtime=st.st_mtime, stable_since=now_ts)
                    db.update_task(c, row["id"], park=spec)
                else:
                    grace = float(spec.get("grace_s") or 0.0)
                    stable_since = float(spec.get("stable_since") or spec.get("at") or now_ts)
                    if now_ts - stable_since >= grace:
                        why = f"file {fpath} stable ({st.st_size} bytes)"

            if why:
                spec["woken_at"] = now_ts
                spec["woke"] = why
                with db.tx(c):
                    db.update_task(c, row["id"], park=spec)
                    db.post_message(
                        c,
                        f"task:{row['id']}",
                        "system",
                        "runner",
                        f"PARK WOKE ({why}): {spec.get('note', '')}",
                        ts=now_ts,
                    )
                    db.emit_event(c, "runner", "park_woken", {"why": why, "run": spec.get("run")}, project=row["project"], task_id=row["id"], ts=now_ts)
                woken.append((row["id"], why))
        return woken

    # ---------------------------------------------------------------- child watching & killing
    def _stop_hermes_session(self, ch: Child) -> None:
        if ch._hermes_session_stopped:
            return
        hermes_mod = _lazy_hermes()
        if hermes_mod is None:
            return
        try:
            err = Path(ch.err_path).read_text(errors="replace") if ch.err_path else ""
        except OSError:
            err = ""
        sid = None
        if hasattr(hermes_mod, "hermes_session_id_from_log"):
            sid = hermes_mod.hermes_session_id_from_log(err)
        if not sid and hasattr(hermes_mod, "hermes_run_session_id"):
            sid = hermes_mod.hermes_run_session_id(ch.workdir, ch.started)
        if not sid or not hasattr(hermes_mod, "interrupt_hermes_session"):
            return
        ch._hermes_session_stopped = True
        ok, detail = hermes_mod.interrupt_hermes_session(sid)
        ch.hermes_stop = f"hermes session {sid} stop {'ok' if ok else 'FAILED'}: {detail}"

    def kill(self, ch: Child, reason: str, why: str | None = None) -> None:
        hermes_home = ch.hermes_home
        hermes_mod = _lazy_hermes() if ch.harness == "hermes" else None

        if ch.kill_reason is None:
            ch.kill_reason = reason
            ch.kill_at = db.now()
            ch.kill_why = why
            if ch.harness == "hermes" and not hermes_home:
                try:
                    os.killpg(ch.pid, signal.SIGINT)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
                self._stop_hermes_session(ch)
                return
            try:
                os.killpg(ch.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    os.kill(ch.pid, signal.SIGTERM)
                except OSError:
                    pass
            if hermes_mod is not None and hermes_home and hasattr(hermes_mod, "stop_hermes_gateway"):
                hermes_mod.stop_hermes_gateway(hermes_home, force=False)
            return

        elapsed = db.now() - (ch.kill_at or db.now())
        if ch.harness == "hermes" and not hermes_home:
            self._stop_hermes_session(ch)
            if elapsed > 5 and not ch._sigterm_sent:
                ch._sigterm_sent = True
                try:
                    os.killpg(ch.pid, signal.SIGTERM)
                except OSError:
                    pass
        if elapsed > 15:
            try:
                os.killpg(ch.pid, signal.SIGKILL)
            except OSError:
                try:
                    os.kill(ch.pid, signal.SIGKILL)
                except OSError:
                    pass
            if hermes_mod is not None and hermes_home and hasattr(hermes_mod, "stop_hermes_gateway"):
                hermes_mod.stop_hermes_gateway(hermes_home, force=True)

    def _take_kill_requests(self) -> set[int]:
        ids = db.kv_get(self.conn, "_kill_runs", []) or []
        if not ids:
            return set()
        mine = {int(i) for i in ids} & set(self.children)
        if mine:
            rest = [int(i) for i in ids if int(i) not in mine and int(i) in self.children]
            db.kv_set(self.conn, "_kill_runs", rest)
        return mine

    def poll_children(self) -> None:
        c = self.conn
        for rid in self._take_kill_requests():
            ch = self.children[rid]
            self.log(f"run {rid} ({ch.task_id}): kill requested")
            self.kill(ch, "killed", "kill requested")

        for rid, ch in list(self.children.items()):
            if ch.proc is not None:
                rc = ch.proc.poll()
                finished = rc is not None
            else:
                rc = None
                finished = not alive(ch.pid, ch.start)
                if finished and ch.pid:
                    try:
                        wp, st = os.waitpid(ch.pid, os.WNOHANG)
                        if wp:
                            rc = os.waitstatus_to_exitcode(st)
                    except OSError:
                        pass
            if finished:
                del self.children[rid]
                self.finalize(ch, rc)
                continue

            if ch.kill_reason or (ch.timeout_s and db.now() - ch.started > ch.timeout_s):
                self.kill(
                    ch,
                    ch.kill_reason or "timeout",
                    f"run exceeded its {int(ch.timeout_s or 0)}s timeout",
                )
                continue

            if ch.task_id:
                task = db.get_task(c, ch.task_id)
                if task is not None and task.status == "cancelled":
                    self.kill(ch, "cancelled", "task was cancelled")
                    continue
                if task is not None and task.status == "claimed" and task.owner != ch.owner:
                    self.kill(ch, "expired", f"task owner changed to {task.owner!r}")
                    continue
            else:
                task = None

            try:
                self.watch_stall(ch, task)
            except Exception as exc:
                self.log(f"run {rid}: stall watchdog error: {exc!r}")

        self._save_stall_state()

    def stall_policy(self, ch: Child, task: Task | None = None) -> tuple[float | None, float | None]:
        retry_after = dur_or_off(config.get_cfg(self.conn, "stall_retry_after"))
        idle_after = dur_or_off(config.get_cfg(self.conn, "stall_idle_after"))
        if task is None and ch.task_id:
            task = db.get_task(self.conn, ch.task_id)
        if task is not None:
            label = str(task.labels.get("stall", "")).strip().lower()
            if label in ("off", "no", "false", "0", "never"):
                return None, None
            if task.park and not task.park.get("woken_at") and task.park.get("run") == ch.run_id:
                return None, None
            if label:
                try:
                    idle_after = db.parse_dur(label)
                except ValueError:
                    pass
        return retry_after, idle_after

    def watch_stall(self, ch: Child, task: Task | None = None) -> None:
        retry_after, idle_after = self.stall_policy(ch, task)
        if retry_after is None and idle_after is None:
            ch.stall = None
            return

        now_ts = db.now()
        if ch.harness == "cmd":
            if not idle_after:
                return
            last = ch.started
            for pth in (ch.out_path, ch.err_path):
                try:
                    if pth:
                        last = max(last, os.stat(pth).st_mtime)
                except OSError:
                    pass
            if now_ts - last > idle_after:
                ch.stall_error = f"no output for {fmt_age(now_ts - last)} (stall_idle_after {fmt_age(idle_after)})"
                db.emit_event(
                    self.conn,
                    "runner",
                    "stall",
                    {"run": ch.run_id, "kind": "idle", "since": last},
                    project=ch.project,
                    task_id=ch.task_id,
                    ts=now_ts,
                )
                self.kill(ch, "idle", ch.stall_error)
            elif now_ts - last >= 60:
                ch.stall = {"kind": "idle", "since": last, "count": 0}
            else:
                ch.stall = None
            return

        registry, _ = _lazy_harnesses()
        adapter = registry.get_adapter(ch.harness) if (registry and hasattr(registry, "get_adapter")) else None

        pr: dict[str, Any] | None = None
        if adapter is not None and hasattr(adapter, "probe"):
            view = type(
                "RunView",
                (),
                {
                    "started": ch.started,
                    "workdir": ch.workdir,
                    "hermes_home": ch.hermes_home,
                    "out_path": ch.out_path,
                    "err_path": ch.err_path,
                    "cache": ch.probe_cache,
                },
            )()
            pr = adapter.probe(view)

        state: dict[str, Any] | None = None
        if pr and pr.get("retry_count") and pr.get("retry_since"):
            since = float(pr["retry_since"])
            state = {"kind": "retry", "since": since, "count": int(pr["retry_count"])}
            max_n_raw = _opt_cfg(self.conn, "stall_retry_count", 0)
            max_n = int(max_n_raw) if str(max_n_raw).strip().isdigit() else 0
            if (retry_after and now_ts - since > retry_after) or (max_n and int(pr["retry_count"]) >= max_n):
                cool = dur_or_off(_opt_cfg(self.conn, "stall_cooldown")) or 1800.0
                until = max(float(pr.get("reset_at") or 0.0), now_ts + cool)
                ch.stall_reset_at = until
                ch.stall_error = (
                    f"stalled in provider rate-limit retries: {pr['retry_count']} x 429 "
                    f"over {fmt_age(now_ts - since)}"
                )
                db.emit_event(
                    self.conn,
                    "runner",
                    "stall",
                    {
                        "run": ch.run_id,
                        "kind": "retry",
                        "bucket": ch.bucket,
                        "retries": pr["retry_count"],
                        "since": since,
                    },
                    project=ch.project,
                    task_id=ch.task_id,
                    ts=now_ts,
                )
                self.kill(ch, "limit", ch.stall_error)
                return

        sig = getattr(adapter, "idle_signal", None) if adapter is not None else "out"
        if sig is None:
            sig = "out"
        if sig and idle_after:
            last: float | None = ch.started
            if sig == "out":
                for pth in (ch.out_path, ch.err_path):
                    try:
                        if pth:
                            last = max(last, os.stat(pth).st_mtime)
                    except OSError:
                        pass
            elif pr is not None:
                last = max(ch.started, float(pr.get("last_progress_at") or 0.0))
            else:
                last = None

            if last is not None:
                if now_ts - last > idle_after:
                    ch.stall_error = f"no sign of life for {fmt_age(now_ts - last)} (stall_idle_after {fmt_age(idle_after)})"
                    db.emit_event(
                        self.conn,
                        "runner",
                        "stall",
                        {"run": ch.run_id, "kind": "idle", "since": last},
                        project=ch.project,
                        task_id=ch.task_id,
                        ts=now_ts,
                    )
                    self.kill(ch, "idle", ch.stall_error)
                    return
                if state is None and now_ts - last >= 60:
                    state = {"kind": "idle", "since": last, "count": 0}
        ch.stall = state

    def _save_stall_state(self) -> None:
        want = {str(rid): ch.stall for rid, ch in self.children.items() if ch.stall}
        have = db.kv_get(self.conn, "_stall_state", {}) or {}
        if want != have:
            db.kv_set(self.conn, "_stall_state", want)

    # ---------------------------------------------------------------- filling & spawning
    def has_live_run(self, task_id: str) -> bool:
        if any(ch.task_id == task_id for ch in self.children.values()):
            return True
        for row in self.conn.execute("SELECT pid, pid_start FROM runs WHERE task_id=? AND ended_at IS NULL", (task_id,)):
            if row["pid"] and alive(row["pid"], row["pid_start"]):
                return True
        return False

    def _lockfree(self, task: Task) -> bool:
        raw = str(task.labels.get("lock", "")).strip().lower()
        if raw:
            return raw in ("none", "off", "no", "free")
        default_free = _opt_cfg(self.conn, "lockfree_types", ["research", "plan"])
        return task.type in (default_free or ())

    def _want_worktree(self, task: Task) -> bool:
        raw = str(task.labels.get("worktree", "")).strip().lower()
        if raw:
            return raw in ("on", "1", "yes", "true")
        return bool(config.get_cfg(self.conn, "auto_worktree"))

    def busy_dirs(self) -> set[str]:
        held: set[str] = set()
        for row in self.conn.execute(
            "SELECT workdir, worktree_branch, type, labels FROM tasks "
            "WHERE status='claimed' AND workdir IS NOT NULL AND workdir!=''"
        ):
            try:
                labels = json.loads(row["labels"] or "{}")
            except ValueError:
                labels = {}
            lock_lbl = str(labels.get("lock", "")).strip().lower()
            is_free = (lock_lbl in ("none", "off", "no", "free")) if lock_lbl else (
                row["type"] in (_opt_cfg(self.conn, "lockfree_types", ["research", "plan"]) or ())
            )
            if not row["worktree_branch"] and not labels.get("worktree_dir") and not is_free:
                held.add(worktree.norm_dir(row["workdir"]))
        for ch in self.children.values():
            wd = ch.original_workdir or ch.workdir
            if wd and ch.holds_lock:
                held.add(worktree.norm_dir(wd))
        return held

    def _record_wait(self, task: Task, why: str) -> None:
        if self.waiting.get(task.id) != why:
            self.waiting[task.id] = why
            db.emit_event(
                self.conn,
                "runner",
                "waiting",
                {"why": why},
                project=task.project,
                goal_id=task.goal_id,
                task_id=task.id,
            )

    def _set_hold_reason(self, task: Task, reason: str | None) -> None:
        if task.hold_reason != reason:
            db.update_task(self.conn, task.id, hold_reason=reason)

    def _select_route_for(self, task: Task, project: Project | None) -> tuple[Route | None, str | None]:
        router, _, _ = _lazy_routing()
        exclude_families: tuple[str, ...] = ()
        raw_excl = task.labels.get("exclude_families")
        if isinstance(raw_excl, (list, tuple)):
            exclude_families = tuple(str(x) for x in raw_excl if x)
        elif isinstance(raw_excl, str) and raw_excl.strip():
            exclude_families = tuple(x.strip() for x in raw_excl.split(",") if x.strip())
        elif task.type == "review" and task.labels.get("author_family"):
            exclude_families = (str(task.labels["author_family"]),)
        elif task.type == "review" and router is not None and hasattr(router, "route_family"):
            target_id = str(task.labels.get("reviews") or (task.deps[0] if task.deps else "") or "").strip()
            if target_id:
                row = self.conn.execute(
                    "SELECT route_key FROM runs WHERE task_id=? AND route_key IS NOT NULL "
                    "AND outcome IN ('agent_done', 'done', 'done_auto') ORDER BY id DESC LIMIT 1",
                    (target_id,),
                ).fetchone()
                if row and row["route_key"]:
                    fam = router.route_family(str(row["route_key"]))
                    if fam and fam != "unknown":
                        exclude_families = (fam,)

        if router is not None and hasattr(router, "select_route"):
            return router.select_route(self.conn, task, project, exclude_families=exclude_families)

        # Fallback route selection when routing package is absent.
        if task.route_pin:
            pinned = db.get_route(self.conn, task.route_pin)
            if pinned is not None and pinned.enabled:
                return pinned, None
        now_ts = db.now()
        for r in db.list_routes(self.conn, enabled_only=True):
            if r.cooldown_until and r.cooldown_until > now_ts:
                continue
            if project and project.allowed_routes and r.route_key not in project.allowed_routes:
                continue
            if exclude_families and r.harness in exclude_families:
                continue
            return r, None
        return None, "no healthy route available"

    def _check_watch_gate(self, task: Task, workdir: str) -> bool:
        """Run a task's zero-token `labels.watch_cmd` probe before launching an agent/cmd run.

        Returns True when the task should proceed to launch, False when skipped (unchanged or probe failed).
        """
        labels = dict(task.labels or {})
        watch_cmd = str(labels.get("watch_cmd") or "").strip()
        if not watch_cmd:
            return True

        from agentboard.overseer import notify, proactive

        now_ts = db.now()
        watch_mode = str(labels.get("watch_mode") or "change").strip().lower()
        try:
            every_s = db.parse_dur(task.recur_every) if task.recur_every else None
        except ValueError:
            every_s = None
        rearm_s = float(every_s) if every_s and every_s > 0 else 300.0
        wd = workdir if workdir and Path(workdir).is_dir() else str(db.ab_home())

        try:
            proc = subprocess.run(
                watch_cmd,
                shell=True,
                cwd=wd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            rc = int(proc.returncode)
            out = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()[:4000]
        except (OSError, subprocess.SubprocessError) as exc:
            rc = 127
            out = str(exc)[:400]

        labels["last_watch_at"] = now_ts
        labels["last_watch_rc"] = rc

        if watch_mode == "fail":
            if rc == 0:
                labels["watch_fail_streak"] = 0
                labels.pop("watch_output", None)
                db.update_task(self.conn, task.id, not_before=now_ts + rearm_s, labels=labels)
                db.emit_event(
                    self.conn,
                    "runner",
                    "watch_unchanged",
                    {"mode": "fail", "rc": rc, "next_at": now_ts + rearm_s},
                    project=task.project,
                    goal_id=task.goal_id,
                    task_id=task.id,
                    ts=now_ts,
                )
                return False
            labels["watch_output"] = f"watch_cmd exited {rc}:\n{out}".strip()[:2000]
            labels["watch_fail_streak"] = int(labels.get("watch_fail_streak") or 0) + 1
            db.update_task(self.conn, task.id, labels=labels)
            return True

        # Default mode: "change" — non-zero exit is a broken check (never silently treated as unchanged).
        if rc != 0:
            streak = int(labels.get("watch_fail_streak") or 0) + 1
            labels["watch_fail_streak"] = streak
            labels["last_watch_error"] = out[:400]
            db.update_task(self.conn, task.id, not_before=now_ts + rearm_s, labels=labels)
            if streak == 1 or streak % 3 == 0:
                db.emit_event(
                    self.conn,
                    "runner",
                    "watch_check_failed",
                    {"rc": rc, "streak": streak, "error": out[:300], "watch_cmd": watch_cmd[:120]},
                    project=task.project,
                    goal_id=task.goal_id,
                    task_id=task.id,
                    ts=now_ts,
                )
                notify.notify_if_configured(
                    self.conn,
                    "watch_check_failed",
                    f"AgentBoard Watch Failed ({task.project})",
                    f"{task.id}: {task.title} (rc={rc}, streak={streak})",
                    project=task.project,
                    goal_id=task.goal_id,
                    task_id=task.id,
                )
            return False

        digest_hash = proactive.text_fingerprint(f"{rc}:{out}")
        prev_hash = labels.get("last_watch_hash")
        labels["watch_fail_streak"] = 0
        labels.pop("last_watch_error", None)
        if prev_hash is not None and prev_hash == digest_hash:
            db.update_task(self.conn, task.id, not_before=now_ts + rearm_s, labels=labels)
            db.emit_event(
                self.conn,
                "runner",
                "watch_unchanged",
                {"mode": "change", "hash": digest_hash, "next_at": now_ts + rearm_s},
                project=task.project,
                goal_id=task.goal_id,
                task_id=task.id,
                ts=now_ts,
            )
            return False

        labels["last_watch_hash"] = digest_hash
        if out:
            labels["watch_output"] = out[:2000]
        db.update_task(self.conn, task.id, labels=labels)
        return True

    def fill(self, slots: int) -> str | None:
        """Attempt to claim and launch ready tasks up to `slots`."""
        c = self.conn
        bad = checkout_unloadable()
        if bad:
            note = f"checkout_unloadable: {bad}"
            if self.unloadable_note != note:
                self.unloadable_note = note
                self.log(f"not claiming tasks: {note}")
            return note

        self.gates = {}
        if len(self.children) >= slots:
            return None

        projects = {p.name: p for p in db.list_projects(c, include_paused=True)}
        ready = db.ready_tasks(c)
        if _opt_cfg(c, "compute_lock", False):
            for u in ready:
                self.gates.setdefault(u.id, "compute_lock")
            return "compute_lock enabled"

        has_non_opportunistic = any(
            not bool((t.labels or {}).get("opportunistic"))
            and not (projects.get(t.project) and projects[t.project].paused)
            and not (t.park and not t.park.get("woken_at"))
            for t in ready
        )
        busy_dirs = self.busy_dirs()
        max_per_tick = int(_opt_cfg(c, "launch_per_tick", 0) or 0)
        launched = 0
        note: str | None = None

        for i, task in enumerate(ready):
            proj = projects.get(task.project)
            if proj is not None and proj.paused:
                continue
            if task.park and not task.park.get("woken_at"):
                continue

            if bool((task.labels or {}).get("opportunistic")):
                gib_now = free_gib()
                floor_now = float(config.get_cfg(c, "min_free_gib") or 0.0)
                if has_non_opportunistic or (slots > 1 and len(self.children) >= slots - 1) or (floor_now > 0 and gib_now < floor_now + 2.0):
                    self.gates[task.id] = "opportunistic_wait"
                    continue

            # Pre-launch resource gate: hold task before claiming so we avoid park-loop churn.
            rb = resources.resource_block(c, task.resources, project=task.project, exclude_task=task.id)
            if rb:
                self.gates[task.id] = rb
                self._set_hold_reason(task, rb)
                continue
            if task.hold_reason and task.hold_reason.startswith("resource:"):
                self._set_hold_reason(task, None)

            if self.has_live_run(task.id):
                continue

            if len(self.children) >= slots or (max_per_tick > 0 and launched >= max_per_tick):
                break

            if proj is not None and proj.max_slots is not None:
                active_proj = sum(1 for ch in self.children.values() if ch.project == proj.name)
                if active_proj >= proj.max_slots:
                    reason = f"project_slots:{proj.name} {active_proj}/{proj.max_slots}"
                    self.gates[task.id] = reason
                    continue

            # RAM gate with idle probe.
            gib = free_gib()
            floor = float(config.get_cfg(c, "min_free_gib") or 0.0)
            if gib >= floor:
                self.gate_since = None
                self.gate_probe = None
            else:
                if not self.children:
                    if self.gate_since is None:
                        self.gate_since = time.monotonic()
                else:
                    self.gate_since = None
                slack = float(_opt_cfg(c, "ram_gate_idle_slack_gib", 0.0) or 0.0)
                hard_floor = float(_opt_cfg(c, "ram_gate_idle_hard_floor_gib", 0.0) or 0.0)
                band = max(hard_floor, floor - slack)
                grace = float(_opt_cfg(c, "ram_gate_idle_grace_s", 0.0) or 0.0)
                if (
                    not self.children
                    and self.gate_probe is None
                    and gib >= band
                    and self.gate_since is not None
                    and (time.monotonic() - self.gate_since) >= grace
                ):
                    self.gate_probe = task.id
                    self.log("ram gate: nothing running, launching idle probe task")
                else:
                    note = f"waiting for RAM: {gib:.1f} GiB < {floor:g} GiB"
                    reason = f"ram_gate:{gib:.1f}GiB<{floor:g}"
                    for rem in ready[i:]:
                        self.gates.setdefault(rem.id, reason)
                    break

            workdir = task.workdir or (proj.workdir if proj and proj.workdir else str(db.ab_home() / "work" / task.id))

            # Zero-token watch_cmd gate: skip launching LLM/cmd when watch probe is unchanged or broken.
            if not self._check_watch_gate(task, workdir):
                continue
            refreshed = db.get_task(c, task.id)
            if refreshed is not None:
                task = refreshed

            if task.kind == "cmd" or task.cmd:
                if not task.cmd:
                    self._record_wait(task, "cmd task missing cmd")
                    continue
                self.waiting.pop(task.id, None)
                if self.spawn_cmd(task, workdir):
                    launched += 1
                continue

            free = self._lockfree(task)
            use_wt = False
            explicit_wt = str(task.labels.get("worktree", "")).strip().lower() in ("on", "1", "yes", "true")
            share_wd = bool(_opt_cfg(c, "share_workdir", False))

            if explicit_wt and not share_wd:
                if not worktree.is_git_dir(workdir):
                    why = "not a git dir (worktree=on requires git)"
                    self._record_wait(task, why)
                    continue
                use_wt = True
            elif not free and not share_wd and worktree.norm_dir(workdir) in busy_dirs:
                if not worktree.is_git_dir(workdir) or not self._want_worktree(task):
                    why = "workdir busy" if not worktree.is_git_dir(workdir) else "workdir busy (auto_worktree off)"
                    self._record_wait(task, why)
                    continue
                use_wt = True

            route, why = self._select_route_for(task, proj)
            if route is None:
                msg = why or "no route available"
                self._record_wait(task, msg)
                note = f"{task.id} waiting: {msg}"
                continue

            _, _, _, endpoint, _ = _parse_route_spec(route)
            if endpoint and self.lifecycle is not None and hasattr(self.lifecycle, "gate"):
                gate_res = self.lifecycle.gate(endpoint, self.children)
                if gate_res:
                    gwhy = gate_res[0] if isinstance(gate_res, tuple) else str(gate_res)
                    self._record_wait(task, gwhy)
                    continue

            self.waiting.pop(task.id, None)
            if self.spawn(task, route, workdir, project=proj, worktree_enabled=use_wt, lockfree=free):
                launched += 1
                if not use_wt and not free:
                    busy_dirs.add(worktree.norm_dir(workdir))

        return note

    def _compose_prompt(
        self,
        task: Task,
        project: Project | None,
        workdir: str,
        *,
        wtinfo: tuple[str, str, str] | None,
        run_id: int,
        actor: str,
        run_env_note: str = "",
    ) -> str:
        c = self.conn
        pack = pack_loader.load_pack(
            project.pack_path if project and project.pack_path else None,
            project_workdir=project.workdir if project and project.workdir else workdir,
        )
        agents_md = pack_loader.discover_project_instructions(
            project.workdir if project and project.workdir else workdir
        )

        priors_list: list[str] = []
        _, _, priors_mod = _lazy_routing()
        if priors_mod is not None and hasattr(priors_mod, "get_priors_for"):
            try:
                priors_list = list(priors_mod.get_priors_for(c, task.project, task.type) or [])
            except Exception:
                priors_list = []

        dep_results: list[dict[str, Any]] = []
        for dep_id in task.deps:
            dep = db.get_task(c, dep_id)
            if dep is not None:
                dep_results.append({
                    "id": dep.id,
                    "title": dep.title,
                    "status": dep.status,
                    "result": dep.result or "",
                })

        resume_context: dict[str, Any] | None = None
        if task.park and task.park.get("woken_at"):
            resume_context = {
                "note": task.park.get("note") or "",
                "wake_reason": task.park.get("woke") or "",
            }

        verify_feedback = ""
        last_run = c.execute(
            "SELECT outcome, detail FROM runs WHERE task_id=? AND ended_at IS NOT NULL ORDER BY id DESC LIMIT 1",
            (task.id,),
        ).fetchone()
        if last_run and last_run["outcome"] == "verify_failed":
            verify_feedback = str(last_run["detail"] or "")

        worktree_info = None
        if wtinfo is not None:
            worktree_info = {"path": wtinfo[0], "branch": wtinfo[1], "repo_root": wtinfo[2]}

        if task.type == "review":
            author_result = ""
            if dep_results:
                author_result = dep_results[-1].get("result", "")
            return composer.compose_reviewer_prompt(
                task,
                author_result=author_result,
                project=project,
                pack=pack,
                project_agents_md=agents_md,
                priors=priors_list,
                dep_results=dep_results,
                worktree_info=worktree_info,
                run_id=run_id,
                actor=actor,
            )

        return composer.compose_worker_prompt(
            task,
            project=project,
            pack=pack,
            project_agents_md=agents_md,
            priors=priors_list,
            dep_results=dep_results,
            resume_context=resume_context,
            verify_feedback=verify_feedback,
            worktree_info=worktree_info,
            run_env_note=run_env_note,
            run_id=run_id,
            actor=actor,
        )

    def spawn(
        self,
        task: Task,
        route: Route,
        workdir: str,
        *,
        project: Project | None = None,
        worktree_enabled: bool = False,
        lockfree: bool = False,
    ) -> bool:
        c = self.conn
        orig_workdir = workdir
        wtinfo: tuple[str, str, str] | None = None
        if worktree_enabled:
            wtinfo = worktree.make_worktree(task.id, workdir)
            if wtinfo is None:
                self._record_wait(task, "git worktree creation failed")
                return False

        harness, model, effort, endpoint, provider = _parse_route_spec(route)
        registry, _ = _lazy_harnesses()
        adapter = registry.get_adapter(harness) if (registry and hasattr(registry, "get_adapter")) else None
        if adapter is None:
            self._record_wait(task, f"adapter {harness!r} unavailable")
            return False

        bucket = route.bucket or harness
        with db.tx(c):
            cur = db.get_task(c, task.id)
            ready_ids = {t.id for t in db.ready_tasks(c, project=task.project, limit=100000)}
            if cur is None or cur.status != "open" or self.has_live_run(task.id) or task.id not in ready_ids:
                return False

            t_start = db.now()
            lease_s = db.parse_dur(config.get_cfg(c, "lease") or "30m") or RUNNER_LEASE_DEFAULT
            run = db.create_run(
                c,
                task_id=task.id,
                scope="worker",
                harness=harness,
                provider=provider,
                endpoint=endpoint,
                model=model,
                effort=effort,
                bucket=bucket,
                route_key=route.route_key,
                started_at=t_start,
            )
            assert run.id is not None
            run_id = run.id
            role = str(cur.labels.get("role") or "").strip()
            if role and re.fullmatch(r"[a-z][a-z0-9_-]{0,30}", role):
                owner = f"{role}#{run_id}"
            else:
                owner = f"{harness}#{run_id}"

            upd: dict[str, Any] = {
                "status": "claimed",
                "owner": owner,
                "lease_until": t_start + lease_s,
                "hold_reason": None,
            }
            if wtinfo is not None:
                labels = dict(cur.labels)
                labels["worktree_dir"] = wtinfo[0]
                labels["worktree_branch"] = wtinfo[1]
                upd["worktree_branch"] = wtinfo[1]
                upd["labels"] = labels
                workdir = wtinfo[0]
                db.emit_event(
                    c,
                    "runner",
                    "worktree",
                    {"dir": wtinfo[0], "branch": wtinfo[1], "from": orig_workdir},
                    project=cur.project,
                    goal_id=cur.goal_id,
                    task_id=cur.id,
                    ts=t_start,
                )
            elif cur.labels.get("worktree_dir"):
                labels = dict(cur.labels)
                labels.pop("worktree_dir", None)
                upd["labels"] = labels
            cur = db.update_task(c, cur.id, **upd)

            _, quota, _ = _lazy_routing()
            if quota is not None and hasattr(quota, "pacer_on_spawn") and bucket:
                try:
                    quota.pacer_on_spawn(c, bucket)
                except Exception:
                    pass
            db.emit_event(
                c,
                "runner",
                "started",
                {
                    "run": run_id,
                    "harness": harness,
                    "model": model,
                    "effort": effort,
                    "bucket": bucket,
                    "route_key": route.route_key,
                },
                project=cur.project,
                goal_id=cur.goal_id,
                task_id=cur.id,
                ts=t_start,
            )

        Path(workdir).mkdir(parents=True, exist_ok=True)
        runs_dir = db.ab_home() / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        out_path = str(runs_dir / f"{run_id}.out")
        err_path = str(runs_dir / f"{run_id}.err")

        prompt = self._compose_prompt(
            cur,
            project,
            workdir,
            wtinfo=wtinfo,
            run_id=run_id,
            actor=owner,
        )

        extra = list(registry.extra_args_for(c, harness)) if hasattr(registry, "extra_args_for") else []
        if hasattr(registry, "allowlist_args"):
            extra = extra + list(registry.allowlist_args(cur.labels, harness))
        ep = registry.get_endpoint(c, endpoint) if (endpoint and hasattr(registry, "get_endpoint")) else None
        cand = registry.parse_spec(route.route_key) if hasattr(registry, "parse_spec") else type(
            "Cand",
            (),
            {"harness": harness, "model": model, "effort": effort, "endpoint": endpoint, "provider": provider},
        )()

        try:
            cmd, xenv = adapter.build(prompt, cand, ep, extra)
        except Exception as exc:
            with db.tx(c):
                db.finish_run(c, run_id, outcome="spawn_failed", detail=str(exc)[:1000])
                db.update_task(c, cur.id, status="open", owner=None, lease_until=None)
            self.log(f"setup failed for {route.route_key}: {exc}")
            return False

        home_str = str(db.ab_home())
        out_dir = db.ab_home() / "out" / cur.id
        out_dir.mkdir(parents=True, exist_ok=True)

        ab_overrides: dict[str, str] = {
            "AB_TASK": cur.id,
            "AB_ACTOR": owner,
            "AB_RUN": str(run_id),
            "AB_HOME": home_str,
            "AB_RUN_HOME": home_str,
            "AB_PROJECT": cur.project,
            "AB_WORKDIR": str(workdir),
            "AB_OUT": str(out_dir),
            "PATH": ":".join(ab_path_dirs() + [os.environ.get("PATH", "")]),
        }
        if cur.goal_id:
            ab_overrides["AB_GOAL"] = cur.goal_id

        env = hygiene.sanitize_env(overrides={**{k: str(v) for k, v in (xenv or {}).items()}, **ab_overrides})
        abenv = {k: env[k] for k in ("AB_TASK", "AB_ACTOR", "AB_PROJECT", "AB_RUN", "AB_HOME") if k in env}
        env_file = runs_dir / f"{run_id}.env"
        env_file.write_text("".join(f"export {k}={shlex.quote(v)}\n" for k, v in abenv.items()), encoding="utf-8")
        env["BASH_ENV"] = str(env_file)

        if hasattr(adapter, "shell_env_args"):
            sea = adapter.shell_env_args(abenv)
            if sea and len(cmd) > 1:
                cmd = list(cmd[:-1]) + list(sea) + [cmd[-1]]

        hermes_home: str | None = None
        if harness == "hermes" and _opt_cfg(c, "hermes_isolate", True):
            hermes_mod = _lazy_hermes()
            if hermes_mod is not None and hasattr(hermes_mod, "prepare_hermes_home") and hasattr(hermes_mod, "hermes_run_home"):
                try:
                    hermes_home = str(hermes_mod.prepare_hermes_home(hermes_mod.hermes_run_home(run_id)))
                    if hasattr(hermes_mod, "_is_stripped_hermes_env_key"):
                        env = {k: v for k, v in env.items() if not hermes_mod._is_stripped_hermes_env_key(k)}
                    env["HERMES_HOME"] = hermes_home
                    Path(hermes_home, "ab-run.json").write_text(
                        json.dumps({
                            "run": run_id,
                            "task": cur.id,
                            "actor": owner,
                            "project": cur.project,
                            "ab_home": home_str,
                        }),
                        encoding="utf-8",
                    )
                except Exception:
                    hermes_home = None

        try:
            with open(out_path, "wb") as fo, open(err_path, "wb") as fe:
                proc = subprocess.Popen(
                    cmd,
                    cwd=workdir,
                    stdout=fo,
                    stderr=fe,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                    env=env,
                )
        except OSError as exc:
            if hermes_home:
                shutil.rmtree(hermes_home, ignore_errors=True)
            with db.tx(c):
                db.finish_run(c, run_id, outcome="spawn_failed", detail=str(exc)[:1000])
                db.update_task(c, cur.id, status="open", owner=None, lease_until=None)
            self.log(f"spawn failed for {route.route_key}: {exc}")
            return False

        pstart = pid_start(proc.pid)
        with db.tx(c):
            c.execute(
                "UPDATE runs SET pid=?, pid_start=?, out_path=?, err_path=? WHERE id=?",
                (proc.pid, pstart, out_path, err_path, run_id),
            )
            if cur.park and cur.park.get("woken_at"):
                db.update_task(c, cur.id, park=None)

        timeout_s = db.parse_dur(config.get_cfg(c, "timeout") or "2h")
        if cur.labels.get("timeout"):
            try:
                timeout_s = db.parse_dur(cur.labels["timeout"]) or timeout_s
            except ValueError:
                pass

        ch = Child(
            run_id=run_id,
            task_id=cur.id,
            owner=owner,
            harness=harness,
            model=model,
            bucket=bucket,
            pid=proc.pid,
            start=pstart,
            proc=proc,
            timeout_s=timeout_s,
            workdir=workdir,
            out_path=out_path,
            err_path=err_path,
            started=db.now(),
            scope="worker",
            project=cur.project,
            route_key=route.route_key,
            endpoint=endpoint,
            provider=provider,
            effort=effort,
            holds_lock=not (wtinfo is not None or lockfree),
            hermes_home=hermes_home,
            original_workdir=orig_workdir,
            worktree_branch=wtinfo[1] if wtinfo else None,
        )
        self.children[run_id] = ch
        self.log(f"run {run_id}: {cur.id} -> {route.route_key} pid {proc.pid}")
        return True

    def spawn_cmd(self, task: Task, workdir: str) -> bool:
        """Launch a deterministic `--cmd` task directly via `/bin/sh -c` without an LLM harness."""
        c = self.conn
        with db.tx(c):
            cur = db.get_task(c, task.id)
            ready_ids = {t.id for t in db.ready_tasks(c, project=task.project, limit=100000)}
            if cur is None or cur.status != "open" or task.id not in ready_ids:
                return False
            t_start = db.now()
            lease_s = db.parse_dur(config.get_cfg(c, "lease") or "30m") or RUNNER_LEASE_DEFAULT
            run = db.create_run(c, task_id=task.id, scope="worker", harness="cmd", started_at=t_start)
            assert run.id is not None
            run_id = run.id
            owner = f"cmd#{run_id}"
            cur = db.update_task(
                c,
                task.id,
                status="claimed",
                owner=owner,
                lease_until=t_start + lease_s,
                hold_reason=None,
            )
            db.emit_event(
                c,
                "runner",
                "started",
                {"run": run_id, "harness": "cmd", "cmd": cur.cmd},
                project=cur.project,
                goal_id=cur.goal_id,
                task_id=cur.id,
                ts=t_start,
            )

        runs_dir = db.ab_home() / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        out_path = str(runs_dir / f"{run_id}.out")
        err_path = str(runs_dir / f"{run_id}.err")
        home_str = str(db.ab_home())
        out_dir = db.ab_home() / "out" / cur.id
        out_dir.mkdir(parents=True, exist_ok=True)

        env = hygiene.sanitize_env(
            overrides={
                "AB_TASK": cur.id,
                "AB_ACTOR": owner,
                "AB_RUN": str(run_id),
                "AB_HOME": home_str,
                "AB_RUN_HOME": home_str,
                "AB_PROJECT": cur.project,
                "AB_WORKDIR": str(workdir),
                "AB_OUT": str(out_dir),
                "PATH": ":".join(ab_path_dirs() + [os.environ.get("PATH", "")]),
                **({"AB_GOAL": cur.goal_id} if cur.goal_id else {}),
            }
        )

        try:
            Path(workdir).mkdir(parents=True, exist_ok=True)
            with open(out_path, "wb") as fo:
                proc = subprocess.Popen(
                    ["/bin/sh", "-c", cur.cmd or ""],
                    cwd=workdir,
                    stdout=fo,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                    env=env,
                )
        except OSError as exc:
            why = f"could not start command: {exc}"
            with db.tx(c):
                db.finish_run(c, run_id, outcome="spawn_failed", detail=why)
                self._fail_attempt(c, cur, why, "failed")
            self.log(f"cmd run {run_id}: {cur.id} {why}")
            return False

        pstart = pid_start(proc.pid)
        c.execute(
            "UPDATE runs SET pid=?, pid_start=?, out_path=?, err_path=? WHERE id=?",
            (proc.pid, pstart, out_path, err_path, run_id),
        )
        timeout_s = db.parse_dur(config.get_cfg(c, "timeout") or "2h")
        if cur.labels.get("timeout"):
            try:
                timeout_s = db.parse_dur(cur.labels["timeout"]) or timeout_s
            except ValueError:
                pass
        ch = Child(
            run_id=run_id,
            task_id=cur.id,
            owner=owner,
            harness="cmd",
            model=None,
            bucket=None,
            pid=proc.pid,
            start=pstart,
            proc=proc,
            timeout_s=timeout_s,
            workdir=workdir,
            out_path=out_path,
            err_path=err_path,
            started=db.now(),
            scope="worker",
            project=cur.project,
            holds_lock=False,
        )
        self.children[run_id] = ch
        self.log(f"run {run_id}: {cur.id} -> cmd pid {proc.pid}")
        return True

    # ---------------------------------------------------------------- finalization helpers
    def _fail_attempt(
        self,
        conn: sqlite3.Connection,
        task: Task,
        why: str,
        kind: str = "failed",
    ) -> str:
        attempts = task.attempts + 1
        now_ts = db.now()
        if attempts >= task.max_attempts:
            db.update_task(
                conn,
                task.id,
                status="dead",
                attempts=attempts,
                owner=None,
                lease_until=None,
                park=None,
                hold_reason=None,
                result=why[:1500],
            )
            db.emit_event(
                conn,
                "runner",
                "dead",
                {"why": why[:500], "attempts": attempts, "after": kind},
                project=task.project,
                goal_id=task.goal_id,
                task_id=task.id,
                ts=now_ts,
            )
            from agentboard.overseer import notify as _notify
            _notify.notify_if_configured(
                conn,
                "dead",
                f"AgentBoard Task Dead ({task.project})",
                f"{task.id}: {task.title} — {why[:240]}",
                project=task.project,
                goal_id=task.goal_id,
                task_id=task.id,
            )
            return "dead"

        backoff_base = db.parse_dur(config.get_cfg(conn, "backoff") or "2m") or 0.0
        nb = now_ts + backoff_base * attempts
        labels = dict(task.labels)
        hold = "retry_backoff" if (task.runnable and nb > now_ts) else None
        if hold:
            labels["hold"] = "retry_backoff"
        db.update_task(
            conn,
            task.id,
            status="open",
            attempts=attempts,
            owner=None,
            lease_until=None,
            park=None,
            not_before=nb if nb > now_ts else task.not_before,
            runnable=False if hold else task.runnable,
            hold_reason=hold,
            labels=labels,
        )
        db.emit_event(
            conn,
            "runner",
            kind,
            {"why": why[:500], "attempts": attempts, "retry_at": nb},
            project=task.project,
            goal_id=task.goal_id,
            task_id=task.id,
            ts=now_ts,
        )
        return "open"

    def _recur_task(self, conn: sqlite3.Connection, task: Task) -> bool:
        if not task.recur_every:
            return False
        try:
            every = db.parse_dur(task.recur_every)
        except ValueError:
            every = None
        if not every or every <= 0:
            return False

        from agentboard.overseer import notify, proactive

        now_ts = db.now()
        labels = dict(task.labels or {})

        # Repeat-output circuit breaker: pause recurring tasks emitting identical output N runs in a row.
        repeat_limit = int(config.get_cfg(conn, "repeat_pause_runs") or 0)
        if repeat_limit > 0 and task.result:
            res_hash = proactive.text_fingerprint(task.result)
            prev_hash = labels.get("last_result_hash")
            streak = (int(labels.get("repeat_result_streak") or 0) + 1) if prev_hash == res_hash else 1
            labels["last_result_hash"] = res_hash
            labels["repeat_result_streak"] = streak
            if streak >= repeat_limit:
                db.update_task(
                    conn,
                    task.id,
                    status="open",
                    owner=None,
                    lease_until=None,
                    attempts=0,
                    park=None,
                    runnable=False,
                    hold_reason=proactive.HOLD_REPEAT_PAUSED,
                    labels=labels,
                )
                db.emit_event(
                    conn,
                    "runner",
                    "recur_repeat_paused",
                    {"streak": streak, "limit": repeat_limit, "hash": res_hash},
                    project=task.project,
                    goal_id=task.goal_id,
                    task_id=task.id,
                    ts=now_ts,
                )
                notify.notify_if_configured(
                    conn,
                    "recur_repeat_paused",
                    f"AgentBoard Recurring Task Paused ({task.project})",
                    f"{task.id}: {task.title} produced identical output {streak} times in a row.",
                    project=task.project,
                    goal_id=task.goal_id,
                    task_id=task.id,
                )
                return False

        n = conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE task_id=? AND kind='recurred'",
            (task.id,),
        ).fetchone()["n"] + 1
        max_runs = int(labels.get("max_runs") or 0)
        end_ts: float | None = None
        if labels.get("ends"):
            try:
                end_ts = db.parse_time(labels["ends"])
            except ValueError:
                end_ts = None
        if (max_runs and n > max_runs) or (end_ts is not None and now_ts + every > end_ts):
            db.update_task(conn, task.id, labels=labels)
            db.emit_event(
                conn,
                "runner",
                "recur_ended",
                {"runs": n - 1, "why": "limit reached"},
                project=task.project,
                goal_id=task.goal_id,
                task_id=task.id,
                ts=now_ts,
            )
            return False

        nb = now_ts + every
        db.update_task(
            conn,
            task.id,
            status="open",
            owner=None,
            lease_until=None,
            attempts=0,
            park=None,
            not_before=nb,
            hold_reason=None,
            runnable=True,
            labels=labels,
        )
        db.emit_event(
            conn,
            "runner",
            "recurred",
            {"run": n, "next_at": nb},
            project=task.project,
            goal_id=task.goal_id,
            task_id=task.id,
            ts=now_ts,
        )
        return True

    def _maybe_notify_goal_complete(self, conn: sqlite3.Connection, task: Task | None) -> None:
        """Emit `goal_complete` and notify once when the final task of an active goal finishes."""
        if task is None or not task.goal_id:
            return
        goal = db.get_goal(conn, task.goal_id)
        if goal is None or goal.status != "active":
            return
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM tasks WHERE goal_id=? GROUP BY status",
            (goal.id,),
        ).fetchall()
        counts = {r["status"]: int(r["n"] or 0) for r in rows}
        done_n = counts.get("done", 0)
        if done_n == 0 or counts.get("open", 0) > 0 or counts.get("claimed", 0) > 0 or counts.get("dead", 0) > 0:
            return
        notified = db.kv_get(conn, "_notified_goals", {}) or {}
        if not isinstance(notified, dict):
            notified = {}
        if notified.get(goal.id) == done_n:
            return
        notified[goal.id] = done_n
        db.kv_set(conn, "_notified_goals", notified)
        db.emit_event(
            conn,
            "runner",
            "goal_complete",
            {"goal_id": goal.id, "title": goal.title, "done": done_n},
            project=goal.project,
            goal_id=goal.id,
        )
        from agentboard.overseer import notify as _notify
        _notify.notify_if_configured(
            conn,
            "goal_complete",
            f"AgentBoard Goal Ready ({goal.project})",
            f"{goal.id}: {goal.title} ({done_n} task(s) done)",
            project=goal.project,
            goal_id=goal.id,
        )

    def _release_loop_backoff(self, conn: sqlite3.Connection, task: Task, run_id: int) -> bool:
        n = dur_or_off(_opt_cfg(conn, "release_loop_runs", 3))
        mm = _opt_cfg(conn, "release_loop_minutes", "10m")
        mins = None if dur_or_off(mm) is None else db.parse_dur(mm, "m")
        if not n or not mins:
            return False
        n = int(n)
        cur_run = db.get_run(conn, run_id)
        now_ts = db.now()
        if cur_run is None or (now_ts - cur_run.started_at) > mins:
            return False
        streak = 1
        prev_rows = conn.execute(
            "SELECT outcome, started_at, ended_at FROM runs WHERE task_id=? AND id<? ORDER BY id DESC",
            (task.id, run_id),
        ).fetchall()
        for pr in prev_rows:
            if pr["outcome"] in ("agent_open", "agent_claimed", "release_loop") and pr["ended_at"] and (
                pr["ended_at"] - (pr["started_at"] or 0) <= mins
            ):
                streak += 1
            else:
                break
        if streak < n:
            return False
        base = dur_or_off(_opt_cfg(conn, "release_loop_backoff", 600)) or 600.0
        cap = dur_or_off(_opt_cfg(conn, "release_loop_max", 21600)) or 21600.0
        delay = min(cap, base * (2 ** (streak - n)))
        until = now_ts + delay
        db.update_task(conn, task.id, not_before=until)
        db.post_message(
            conn,
            f"task:{task.id}",
            "system",
            "runner",
            f"relaunch loop: {streak} quick released runs; backing off until {db.fmt_ts(until)}",
            ts=now_ts,
        )
        db.emit_event(
            conn,
            "runner",
            "release_loop",
            {"run": run_id, "streak": streak, "until": until},
            project=task.project,
            goal_id=task.goal_id,
            task_id=task.id,
            ts=now_ts,
        )
        return True

    def _cooldown_route(
        self,
        conn: sqlite3.Connection,
        ch: Child,
        kind: str,
        until: float,
        reason: str,
    ) -> None:
        router, quota, _ = _lazy_routing()
        if router is not None and ch.route_key and hasattr(router, "record_outcome"):
            try:
                router.record_outcome(
                    conn,
                    ch.route_key,
                    accepted=False,
                    infra_fail=(kind == "unavailable"),
                    limit_hit=(kind == "limit"),
                    auth_fail=(kind == "auth"),
                    reset_at=until,
                    reason=reason[:500],
                )
            except Exception:
                pass
        elif ch.route_key:
            route = db.get_route(conn, ch.route_key)
            if route is not None:
                db.update_route_health(
                    conn,
                    ch.route_key,
                    health_state="cooldown",
                    cooldown_until=until,
                    cooldown_reason=reason[:500],
                )
        if kind == "limit" and ch.bucket and quota is not None and hasattr(quota, "pacer_on_limit"):
            try:
                quota.pacer_on_limit(conn, ch.bucket)
            except Exception:
                pass

    def finalize_cmd(self, ch: Child, rc: int | None) -> None:
        c = self.conn
        try:
            raw = Path(ch.out_path).read_text(encoding="utf-8", errors="replace") if ch.out_path else ""
        except OSError:
            raw = ""
        lines = [ln.rstrip() for ln in raw.splitlines()]
        tail = "\n".join(lines[-CMD_TAIL_LINES:])[-6000:]
        last = next((ln.strip() for ln in reversed(lines) if ln.strip()), "")

        with db.tx(c):
            task = db.get_task(c, ch.task_id) if ch.task_id else None
            mine = task is not None and task.status == "claimed" and task.owner == ch.owner
            detail: str | None = None
            outcome: str
            if ch.kill_reason in ("stopped", "cancelled", "killed", "expired"):
                outcome = ch.kill_reason
                if mine and task is not None:
                    db.update_task(c, task.id, status="open", owner=None, lease_until=None)
                    db.emit_event(
                        c,
                        "runner",
                        "released",
                        {"run": ch.run_id, "why": ch.kill_why or ch.kill_reason},
                        project=task.project,
                        goal_id=task.goal_id,
                        task_id=task.id,
                    )
            elif ch.kill_reason in ("timeout", "idle"):
                outcome = ch.kill_reason
                detail = f"killed by runner: {ch.stall_error or ch.kill_reason}"
                if mine and task is not None:
                    db.post_message(c, f"task:{task.id}", "system", "runner", f"Command run {ch.run_id} {detail}.")
                    self._fail_attempt(c, task, detail, outcome)
            elif not mine:
                outcome = f"agent_{task.status}" if task is not None else "task_gone"
            elif exit_signal(rc) and not raw.strip():
                outcome = "interrupted"
                sig = exit_signal(rc)
                backoff_s = db.parse_dur(config.get_cfg(c, "backoff") or "2m") or 0.0
                nb = db.now() + backoff_s
                detail = f"killed by signal {sig} before any output"
                assert task is not None
                db.update_task(c, task.id, status="open", owner=None, lease_until=None, not_before=nb)
                db.emit_event(c, "runner", "released", {"run": ch.run_id, "why": detail}, project=task.project, task_id=task.id)
            elif rc == 0:
                outcome = "done"
                assert task is not None
                fixed = task.labels.get("cmd_result")
                result = (str(fixed) if fixed else (last or "finished, no output"))[:8000]
                db.post_message(c, f"task:{task.id}", "system", "runner", f"Command exited 0.\n{tail}".strip())
                task = db.update_task(c, task.id, status="done", result=result, owner=None, lease_until=None)
                db.emit_event(c, "runner", "done", {"run": ch.run_id, "auto": True, "cmd": True}, project=task.project, goal_id=task.goal_id, task_id=task.id)
                self._recur_task(c, task)
                self._maybe_notify_goal_complete(c, task)
            elif rc == CMD_RELEASE_RC:
                outcome = "released"
                assert task is not None
                backoff_s = db.parse_dur(config.get_cfg(c, "backoff") or "2m") or 0.0
                nb = db.now() + backoff_s
                detail = f"exit {rc}: released without using an attempt"
                db.update_task(c, task.id, status="open", owner=None, lease_until=None, not_before=nb)
                db.post_message(c, f"task:{task.id}", "system", "runner", f"Command exited {rc}: released without burning an attempt.")
                db.emit_event(c, "runner", "released", {"run": ch.run_id, "why": detail, "retry_at": nb}, project=task.project, task_id=task.id)
            else:
                outcome = "failed"
                assert task is not None
                why = (f"command exited {rc}" if rc is not None else "command exit status lost") + (f": {last}" if last else "")
                detail = why
                db.post_message(c, f"task:{task.id}", "system", "runner", f"Command run {ch.run_id} failed ({why[:200]}).")
                self._fail_attempt(c, task, (why + "\n" + tail)[-1500:], "failed")

            db.finish_run(c, ch.run_id, exit_code=rc, outcome=outcome, detail=(detail or last)[:2000])
            db.emit_event(
                c,
                "runner",
                "run_end",
                {"run": ch.run_id, "outcome": outcome, "rc": rc},
                project=ch.project or None,
                task_id=ch.task_id,
            )
        self.log(f"run {ch.run_id} ({ch.task_id}, cmd) -> {outcome}")

    def finalize(self, ch: Child, rc: int | None) -> None:
        if ch.harness == "cmd":
            self.finalize_cmd(ch, rc)
            return

        c = self.conn
        registry, _ = _lazy_harnesses()
        adapter = registry.get_adapter(ch.harness) if (registry and hasattr(registry, "get_adapter")) else None
        hermes_home = ch.hermes_home

        def _read_text(path: str | None) -> str:
            if not path:
                return ""
            try:
                return Path(path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                return ""

        try:
            hermes_mod = _lazy_hermes() if ch.harness == "hermes" else None
            if ch.harness == "hermes" and hermes_home and hermes_mod is not None and hasattr(hermes_mod, "stop_hermes_gateway"):
                hermes_mod.stop_hermes_gateway(hermes_home, force=False, wait_s=3.0)
            if ch.harness == "hermes" and not hermes_home and ch.kill_reason:
                self._stop_hermes_session(ch)

            out = _read_text(ch.out_path)
            err = _read_text(ch.err_path)
            if adapter is not None:
                try:
                    if ch.harness == "hermes" and hermes_home:
                        res = adapter.parse(0 if rc is None else rc, out, err, hermes_home=hermes_home)
                    else:
                        res = adapter.parse(0 if rc is None else rc, out, err)
                except TypeError:
                    res = adapter.parse(0 if rc is None else rc, out, err)
            else:
                res = _FallbackResult(ok=(rc == 0), text=out.strip(), error=err.strip())

            if ch.kill_reason:
                res.ok = False
                res.error_kind = ch.kill_reason
                res.error = f"killed by runner: {ch.kill_reason}" + (f" ({ch.kill_why})" if ch.kill_why else "")
                if ch.stall_error:
                    res.error = f"killed by runner: {ch.stall_error}"
                    res.reset_at = ch.stall_reset_at
                if ch.hermes_stop:
                    res.error += f"; {ch.hermes_stop}"

            model = res.model or ch.model
            t0 = db.get_task(c, ch.task_id) if ch.task_id else None
            vfail: tuple[int, str] | None = None
            verdict_fail: str | None = None

            should_check_gate = (
                t0 is not None
                and not ch.kill_reason
                and res.error_kind not in ("auth", "limit", "unavailable")
                and (t0.status == "done" or (t0.status == "claimed" and t0.owner == ch.owner and res.ok))
            )

            if should_check_gate and t0 is not None:
                # Verdict token check if configured.
                vtokens = t0.labels.get("verdict_tokens") or _opt_cfg(c, "verdict_tokens")
                if vtokens:
                    cand_text = t0.result if t0.status == "done" else res.text
                    vok_tok, vreason = verify.check_verdict(cand_text, vtokens)
                    if not vok_tok:
                        verdict_fail = vreason

                # Deterministic `--verify` command gate.
                if t0.verify and not verdict_fail:
                    self.log(f"run {ch.run_id} ({ch.task_id}): verify: {t0.verify[:120]}")
                    vtimeout = db.parse_dur(config.get_cfg(c, "verify_timeout") or "10m") or 600.0
                    vok, vtail = verify.run_verify(t0.verify, ch.workdir, timeout_s=vtimeout)
                    if not vok:
                        prior_vf = c.execute(
                            "SELECT COUNT(*) FROM runs WHERE task_id=? AND outcome='verify_failed'",
                            (ch.task_id,),
                        ).fetchone()[0]
                        vfail = (prior_vf + 1, vtail)

            accepted = False
            with db.tx(c):
                task = db.get_task(c, ch.task_id) if ch.task_id else None
                mine = task is not None and task.status == "claimed" and task.owner == ch.owner

                if vfail and not (task is not None and t0 is not None and task.verify == t0.verify and (mine or task.status == "done")):
                    vfail = None

                park = task.park if task is not None else None
                parked_by_me = bool(park) and not park.get("woken_at") and park.get("run") == ch.run_id
                outcome: str

                overseer_detail: str | None = None
                if parked_by_me:
                    outcome = "parked"
                elif res.error_kind in ("auth", "limit", "unavailable"):
                    kind = str(res.error_kind)
                    cool_key = f"cooldown_{kind}"
                    cool_dur = db.parse_dur(_opt_cfg(c, cool_key, "30m") or "30m") or 1800.0
                    until = float(res.reset_at or (db.now() + cool_dur))
                    self._cooldown_route(c, ch, kind, until, res.error or kind)
                    if mine and task is not None:
                        db.update_task(c, task.id, status="open", owner=None, lease_until=None)
                        db.emit_event(
                            c,
                            "runner",
                            "rerouted",
                            {"run": ch.run_id, "kind": kind, "until": until},
                            project=task.project,
                            goal_id=task.goal_id,
                            task_id=task.id,
                        )
                    outcome = kind
                elif ch.kill_reason == "idle":
                    prior_idle = c.execute(
                        "SELECT COUNT(*) FROM runs WHERE task_id=? AND outcome='idle' AND id!=?",
                        (ch.task_id, ch.run_id),
                    ).fetchone()[0]
                    idle_cool = dur_or_off(_opt_cfg(c, "stall_idle_cooldown"))
                    if idle_cool:
                        self._cooldown_route(c, ch, "limit", db.now() + idle_cool, ch.stall_error or "idle stall")
                    if mine and task is not None:
                        if prior_idle == 0:
                            db.update_task(c, task.id, status="open", owner=None, lease_until=None)
                            db.emit_event(
                                c,
                                "runner",
                                "stalled",
                                {"run": ch.run_id, "retry": True, "why": ch.stall_error},
                                project=task.project,
                                goal_id=task.goal_id,
                                task_id=task.id,
                            )
                            db.post_message(
                                c,
                                f"task:{task.id}",
                                "system",
                                "runner",
                                f"Run {ch.run_id} stalled ({ch.stall_error}); retrying once.",
                            )
                        else:
                            labels = dict(task.labels)
                            labels["stalled"] = "overseer"
                            db.update_task(
                                c,
                                task.id,
                                status="open",
                                owner=None,
                                lease_until=None,
                                runnable=False,
                                hold_reason="stalled:overseer",
                                labels=labels,
                            )
                            db.emit_event(
                                c,
                                "runner",
                                "task_held",
                                {"run": ch.run_id, "reason": "stalled", "why": ch.stall_error},
                                project=task.project,
                                goal_id=task.goal_id,
                                task_id=task.id,
                            )
                            db.post_message(
                                c,
                                f"task:{task.id}",
                                "system",
                                "runner",
                                f"Run {ch.run_id} stalled again ({ch.stall_error}); held for Overseer.",
                            )
                    outcome = "idle"
                elif ch.kill_reason in ("stopped", "cancelled", "killed", "expired"):
                    if mine and task is not None:
                        db.update_task(c, task.id, status="open", owner=None, lease_until=None)
                        db.emit_event(
                            c,
                            "runner",
                            "released",
                            {"run": ch.run_id, "why": ch.kill_why or ch.kill_reason},
                            project=task.project,
                            goal_id=task.goal_id,
                            task_id=task.id,
                        )
                    outcome = ch.kill_reason
                elif verdict_fail and task is not None:
                    outcome = "verify_failed"
                    db.update_task(c, task.id, status="open", owner=None, lease_until=None, result=None, park=None)
                    db.emit_event(
                        c,
                        "runner",
                        "verify_failed",
                        {"run": ch.run_id, "why": verdict_fail},
                        project=task.project,
                        goal_id=task.goal_id,
                        task_id=task.id,
                    )
                elif vfail and task is not None:
                    rounds, vtail = vfail
                    max_rounds = int(config.get_cfg(c, "verify_rounds") or 2) + 1
                    outcome = "verify_failed"
                    if rounds >= max_rounds:
                        why = f"verify `{task.verify}` failed {rounds} times:\n{vtail}"[-1500:]
                        db.update_task(
                            c,
                            task.id,
                            status="dead",
                            owner=None,
                            lease_until=None,
                            park=None,
                            result=why,
                        )
                        db.post_message(
                            c,
                            f"task:{task.id}",
                            "system",
                            "runner",
                            f"Verify `{task.verify}` failed on round {rounds}/{max_rounds}; task marked dead.",
                        )
                        db.emit_event(
                            c,
                            "runner",
                            "dead",
                            {"why": why[:500], "after": "verify_failed", "rounds": rounds},
                            project=task.project,
                            goal_id=task.goal_id,
                            task_id=task.id,
                        )
                        from agentboard.overseer import notify as _notify
                        _notify.notify_if_configured(
                            c,
                            "dead",
                            f"AgentBoard Verify Failed ({task.project})",
                            f"{task.id}: {task.title} — verify failed {rounds}x",
                            project=task.project,
                            goal_id=task.goal_id,
                            task_id=task.id,
                        )
                    else:
                        db.update_task(
                            c,
                            task.id,
                            status="open",
                            owner=None,
                            lease_until=None,
                            park=None,
                            result=None,
                        )
                        db.post_message(
                            c,
                            f"task:{task.id}",
                            "system",
                            "runner",
                            f"Done rejected: verify `{task.verify}` failed (round {rounds}/{max_rounds}); reopened.\n{vtail}",
                        )
                        db.emit_event(
                            c,
                            "runner",
                            "verify_failed",
                            {"run": ch.run_id, "round": rounds, "of": max_rounds},
                            project=task.project,
                            goal_id=task.goal_id,
                            task_id=task.id,
                        )
                elif mine and not res.ok and exit_signal(rc) and not out.strip() and not err.strip():
                    outcome = "interrupted"
                    assert task is not None
                    backoff_s = db.parse_dur(config.get_cfg(c, "backoff") or "2m") or 0.0
                    nb = db.now() + backoff_s
                    res.error = f"killed by signal {exit_signal(rc)} before any output"
                    db.update_task(c, task.id, status="open", owner=None, lease_until=None, not_before=nb)
                    db.emit_event(c, "runner", "released", {"run": ch.run_id, "why": res.error}, project=task.project, task_id=task.id)
                elif mine and not res.ok and ch.harness == "hermes" and (
                    GATEWAY_LOST_RE.search(err) or (GATEWAY_UP_RE.search(err + "\n" + out[-8000:]) and not res.output)
                ):
                    assert task is not None
                    down = not GATEWAY_LOST_RE.search(err)
                    gw_win = db.parse_dur(_opt_cfg(c, "gateway_window", "1h") or "1h") or 3600.0
                    gw_since = db.now() - gw_win
                    prior_gw = 0
                    for pr in c.execute(
                        "SELECT outcome, started_at FROM runs WHERE task_id=? AND id!=? ORDER BY id DESC",
                        (task.id, ch.run_id),
                    ).fetchall():
                        if pr["outcome"] not in ("gateway_lost", "gateway_down") or (pr["started_at"] or 0) < gw_since:
                            break
                        prior_gw += 1
                    if prior_gw < GATEWAY_LOST_MAX:
                        if down:
                            cool = db.parse_dur(config.get_cfg(c, "cooldown_gateway") or "2m") or 120.0
                            self._cooldown_route(c, ch, "unavailable", db.now() + cool, res.error or "gateway down")
                        db.update_task(c, task.id, status="open", owner=None, lease_until=None)
                        outcome = "gateway_down" if down else "gateway_lost"
                        db.emit_event(
                            c,
                            "runner",
                            outcome,
                            {"run": ch.run_id, "n": prior_gw + 1},
                            project=task.project,
                            goal_id=task.goal_id,
                            task_id=task.id,
                        )
                    else:
                        why = (res.error or "gateway disconnected")[:1500]
                        outcome = "failed"
                        self._fail_attempt(c, task, why, outcome)
                elif mine:
                    assert task is not None
                    if res.ok:
                        result_txt = (res.text or "finished, no summary")[:8000]
                        task = db.update_task(c, task.id, status="done", result=result_txt, owner=None, lease_until=None)
                        db.emit_event(
                            c,
                            "runner",
                            "done",
                            {"run": ch.run_id, "auto": True},
                            project=task.project,
                            goal_id=task.goal_id,
                            task_id=task.id,
                        )
                        self._recur_task(c, task)
                        self._maybe_notify_goal_complete(c, task)
                        outcome = "done_auto"
                        accepted = True
                    else:
                        why = (res.error or "agent failed")[:1500]
                        db.post_message(c, f"task:{task.id}", "system", "runner", f"Run {ch.run_id} failed ({res.error_kind}): {why}")
                        outcome = "timeout" if ch.kill_reason == "timeout" else "failed"
                        self._fail_attempt(c, task, why, outcome)
                else:
                    if task is None and ch.scope == "overseer":
                        _, engine_mod = _lazy_overseer()
                        raw_txt = res.text or ""
                        if engine_mod is not None and hasattr(engine_mod, "parse_overseer_reply"):
                            chat_text, summary = engine_mod.parse_overseer_reply(raw_txt, is_background=True)
                        else:
                            chat_text = raw_txt.strip() or None
                            summary = (chat_text or "")[:240]
                        outcome = "done" if res.ok else ("timeout" if ch.kill_reason == "timeout" else "failed")
                        accepted = bool(res.ok)
                        overseer_detail = chat_text or summary or res.error or ""
                    elif task is None:
                        outcome = "task_gone"
                    elif task.status == "done":
                        outcome = "agent_done"
                        accepted = True
                        self._recur_task(c, task)
                        self._maybe_notify_goal_complete(c, task)
                    elif task.status == "open":
                        outcome = "release_loop" if self._release_loop_backoff(c, task, ch.run_id) else "agent_open"
                    else:
                        outcome = f"agent_{task.status}"

                detail_txt = (
                    overseer_detail
                    if overseer_detail is not None
                    else (
                        vfail[1]
                        if vfail
                        else (verdict_fail or (res.error if not res.ok else res.text))
                    )
                )
                db.finish_run(
                    c,
                    ch.run_id,
                    exit_code=rc,
                    outcome=outcome,
                    input=int(getattr(res, "input", 0) or 0),
                    output=int(getattr(res, "output", 0) or 0),
                    cache_read=int(getattr(res, "cache_read", 0) or 0),
                    cache_write=int(getattr(res, "cache_write", 0) or 0),
                    reasoning=int(getattr(res, "reasoning", 0) or 0),
                    cost_usd=getattr(res, "cost_usd", None),
                    detail=(detail_txt or "")[:2000],
                )
                if model and model != ch.model:
                    c.execute("UPDATE runs SET model=? WHERE id=?", (model, ch.run_id))

                router, quota, _ = _lazy_routing()
                if quota is not None and hasattr(quota, "record_run_usage"):
                    try:
                        quota.record_run_usage(
                            c,
                            ch.run_id,
                            ch.harness,
                            ch.bucket or "",
                            model or "",
                            ch.task_id,
                            res,
                            force=bool(hermes_home),
                        )
                    except Exception:
                        pass
                if router is not None and ch.route_key and hasattr(router, "record_outcome") and res.error_kind not in ("auth", "limit", "unavailable"):
                    try:
                        router.record_outcome(
                            c,
                            ch.route_key,
                            accepted=accepted,
                            infra_fail=(outcome in ("gateway_down", "gateway_lost", "idle", "spawn_failed")),
                            reason=(detail_txt or "")[:300],
                        )
                    except Exception:
                        pass

                db.emit_event(
                    c,
                    "runner",
                    "run_end",
                    {
                        "run": ch.run_id,
                        "outcome": outcome,
                        "rc": rc,
                        "out": int(getattr(res, "output", 0) or 0),
                        "in": int(getattr(res, "input", 0) or 0),
                        "cost": getattr(res, "cost_usd", None),
                    },
                    project=ch.project or None,
                    task_id=ch.task_id,
                )
            self.log(f"run {ch.run_id} ({ch.task_id}, {ch.harness}) -> {outcome}")
        finally:
            if hermes_home:
                hermes_mod = _lazy_hermes()
                if hermes_mod is not None:
                    for fn_name, dst_name in (
                        ("export_hermes_session", f"{ch.run_id}.hermes-session.jsonl"),
                        ("keep_hermes_agent_log", f"{ch.run_id}.hermes-agent.log"),
                    ):
                        fn = getattr(hermes_mod, fn_name, None)
                        if fn is not None:
                            try:
                                fn(hermes_home, db.ab_home() / "runs" / dst_name)
                            except Exception:
                                pass
                delay = db.parse_dur(config.get_cfg(c, "home_cleanup_delay") or "0s") or 0.0
                if delay > 0:
                    selfheal.home_trash_add(c, hermes_home, delay)
                elif not selfheal.remove_run_home(hermes_home):
                    selfheal.home_trash_add(c, hermes_home, selfheal.HOME_TRASH_RETRY_S)


# ---------------------------------------------------------------- module-level runner control helpers
def runner_status(conn: sqlite3.Connection) -> dict[str, Any]:
    """Return live runner status, heartbeat freshness, stale code flag, and active runs."""
    raw = db.kv_get(conn, "_runner", None)
    data = dict(raw) if isinstance(raw, dict) else {}
    poll_s = float(config.get_cfg(conn, "poll_s") or 5.0)
    hb = data.get("heartbeat")
    now_ts = db.now()
    hb_age = (now_ts - float(hb)) if hb else None
    running = bool(
        data.get("pid")
        and alive(int(data["pid"]), data.get("pid_start"))
        and hb_age is not None
        and hb_age < (poll_s * 3.0 + 30.0)
    )
    stale = bool(running and data.get("code_ver") and data["code_ver"] != db.code_version())

    stalls = db.kv_get(conn, "_stall_state", {}) or {}
    default_to = db.parse_dur(config.get_cfg(conn, "timeout") or "2h")
    rows = conn.execute(
        "SELECT r.id, r.task_id, r.scope, r.harness, r.endpoint, r.model, r.effort, r.bucket, "
        "r.route_key, r.pid, r.started_at, r.out_path, r.err_path, t.title, t.project "
        "FROM runs r LEFT JOIN tasks t ON t.id=r.task_id WHERE r.ended_at IS NULL ORDER BY r.id"
    ).fetchall()
    children: list[dict[str, Any]] = []
    for row in rows:
        ch = dict(row)
        ch["run_id"] = ch.pop("id")
        ch["elapsed_s"] = round(max(0.0, now_ts - float(ch["started_at"] or now_ts)), 1)
        ch["timeout_s"] = default_to
        ch["stall"] = stall_label(conn, stalls.get(str(ch["run_id"])), now_ts)
        children.append(ch)

    return {
        "running": running,
        "state": data.get("state", "stopped") if running else "stopped",
        "pid": data.get("pid") if running else None,
        "host": data.get("host"),
        "started_at": data.get("started_at"),
        "heartbeat": hb,
        "heartbeat_age_s": hb_age,
        "slots": int(config.get_cfg(conn, "slots") or 2),
        "active": len(children),
        "paused": bool(config.get_cfg(conn, "paused")),
        "draining": bool(config.get_cfg(conn, "draining")),
        "free_gib": round(free_gib(), 2),
        "stale": stale,
        "code_ver": data.get("code_ver"),
        "note": data.get("note"),
        "checkout_unloadable": checkout_unloadable(),
        "children": children,
    }


def start_detached(home: Path | str | None = None) -> int:
    """Start the runner in the background detached from the current terminal; return its PID."""
    ab_dir = db.ab_home(home)
    ab_dir.mkdir(parents=True, exist_ok=True)
    log_path = ab_dir / "runner.log"
    env = dict(os.environ, AB_HOME=str(ab_dir))
    env["PYTHONPATH"] = _pythonpath(env)
    with open(log_path, "ab") as logf:
        proc = subprocess.Popen(
            [sys.executable, "-m", "agentboard.runtime.runner"],
            stdout=logf,
            stderr=logf,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
    return proc.pid


def stop_runner(conn: sqlite3.Connection, now_flag: bool = False) -> None:
    """Signal the running runner to stop gracefully or immediately (`now_flag=True`)."""
    mode = "now" if now_flag else "graceful"
    config.set_cfg(conn, "stop", mode)
    db.emit_event(conn, "runtime", "runner_stop_requested", {"mode": mode})


_SERVICE_TEMPLATE = """[Unit]
Description=agentboard runner
After=network-online.target

[Service]
Type=simple
Environment="AB_HOME={home}"
Environment="PATH={path}"
Environment="PYTHONPATH={pythonpath}"
ExecStart={py} -m agentboard.runtime.runner
Restart=on-failure
RestartSec=10
KillMode=process

[Install]
WantedBy=default.target
"""


def service_text(home: Path | str | None = None) -> str:
    """Generate a systemd user unit file for running the AgentBoard runner."""
    ab_dir = db.ab_home(home)
    path_val = ":".join(ab_path_dirs() + [os.environ.get("PATH", "")])
    return _SERVICE_TEMPLATE.format(
        home=ab_dir,
        path=path_val,
        pythonpath=_pythonpath(dict(os.environ)),
        py=sys.executable,
    )


def main() -> int:
    conn = db.connect()
    try:
        Runner(conn).run()
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
