"""Managed local OpenAI-compatible endpoints: start-on-demand, health match, idle-stop, yield-file, device groups."""
from __future__ import annotations

import json
import os
import re
import signal
import sqlite3
import subprocess
import urllib.request
from typing import Any, Callable

from agentboard.core.config import get_cfg
from agentboard.core.db import ab_home, emit_event, fmt_ts, kv_delete, kv_get, kv_set, now, tx

STATE_KEY = "_endpoint_state"
LIMIT_PREFIX = "_endpoint_limit:"
DEF_START_TIMEOUT = 900      # s from start_cmd to healthy before the start counts as failed
DEF_IDLE_STOP = 300          # s without a board run before an owned server is stopped
STOP_GRACE = 120             # s after stop before SIGKILL to the process group
FAIL_COOLDOWN = 1800         # s an endpoint is skipped after a failed start
BUSY_RC, BUSY_COOLDOWN = 75, 300  # start_cmd exit 75 = device busy: retry after 5 min
HEALTH_TTL = 5               # s a health result is reused within one runner
DEMAND_WINDOW = 30           # s: an endpoint wanted this recently is not switched away from
DEF_SWITCH_AFTER = 1800      # s a card may wait on a wanted group-mate before switching


def is_managed(e: dict[str, Any] | None) -> bool:
    return bool(e and e.get("start_cmd"))


def _pid_start(pid: int) -> str | None:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def _alive(pid: int | None, start: str | None) -> bool:
    if not pid:
        return False
    st = _pid_start(pid)
    if st is None:
        return False
    try:
        with open(f"/proc/{pid}/stat") as f:
            if f.read().rsplit(")", 1)[1].split()[0] == "Z":
                return False
    except OSError:
        return False
    return start is None or st == start


def yield_active(e: dict[str, Any] | None) -> bool:
    """True while the endpoint's yield_file exists (stale dead-PID yield files are auto-removed)."""
    path = e.get("yield_file") if e else None
    if not path:
        return False
    try:
        with open(path) as f:
            head = f.read(200).split()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if head and head[0].isdigit() and _pid_start(int(head[0])) is None:
        try:
            os.unlink(path)
        except OSError:
            pass
        return False
    return True


def probe(e: dict[str, Any], timeout: float = 3) -> tuple[bool, str]:
    """Return `(ok, detail)` from `health_url` (default `<base_url>/models`)."""
    url = e.get("health_url") or e["base_url"].rstrip("/") + "/models"
    key = (os.environ.get(e["api_key_env"]) if e.get("api_key_env") else None) or "local"
    try:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(1 << 20).decode("utf-8", "replace")
            code = r.status
    except Exception as ex:
        return False, f"down ({type(ex).__name__})"
    if code != 200:
        return False, f"HTTP {code}"
    if e.get("health_match"):
        return (True, "up") if re.search(e["health_match"], body) else (False, "up, but health_match not found")
    try:
        d = json.loads(body)
        if isinstance(d, dict) and isinstance(d.get("data"), list) and not d["data"]:
            return False, "up, no model loaded"
    except ValueError:
        pass
    return True, "up"


class Lifecycle:
    """Owned by the runner: `gate()` prepares/checks an endpoint before launch; `tick()` stops idle servers."""

    def __init__(self, conn: sqlite3.Connection, log: Callable[[str], None] | None = None) -> None:
        self.conn = conn
        self.log = log or (lambda _msg: None)
        self._health: dict[str, tuple[float, bool, str]] = {}
        self.last_busy: dict[str, float] = {}
        self._proc: dict[str, subprocess.Popen[bytes]] = {}
        self.demand: dict[str, float] = {}
        self.wanting: dict[str, float] = {}

    def state(self) -> dict[str, dict[str, Any]]:
        return dict(kv_get(self.conn, STATE_KEY) or {})

    def _put(self, name: str, rec: dict[str, Any] | None, ev: str | None = None, data: dict[str, Any] | None = None) -> None:
        st = self.state()
        if rec is None:
            st.pop(name, None)
        else:
            st[name] = rec
        with tx(self.conn):
            kv_set(self.conn, STATE_KEY, st)
            if ev:
                emit_event(self.conn, "runner", ev, {"endpoint": name, **(data or {})})

    def _active_limit(self, name: str) -> dict[str, Any] | None:
        key = f"{LIMIT_PREFIX}{name}"
        lim = kv_get(self.conn, key)
        if not lim:
            return None
        if float(lim.get("until") or 0.0) <= now():
            kv_delete(self.conn, key)
            return None
        return lim

    def endpoints(self) -> dict[str, dict[str, Any]]:
        return dict(get_cfg(self.conn, "endpoints") or {})

    def healthy(self, name: str, e: dict[str, Any], fresh: bool = False) -> tuple[bool, str]:
        h = self._health.get(name)
        if h and not fresh and now() - h[0] < HEALTH_TTL:
            return h[1], h[2]
        ok, detail = probe(e)
        self._health[name] = (now(), ok, detail)
        return ok, detail

    def yielding(self, name: str, eps: dict[str, dict[str, Any]] | None = None) -> str | None:
        """Return the active yield file (own or group-mate's) asking this endpoint to yield, else None."""
        eps = self.endpoints() if eps is None else eps
        e = eps.get(name) or {}
        for n, oe in eps.items():
            if (n == name or (e.get("group") and oe.get("group") == e["group"])) and yield_active(oe):
                return oe["yield_file"]
        return None

    @staticmethod
    def runs_on(children: dict[Any, Any], name: str) -> int:
        return sum(1 for ch in children.values() if getattr(ch, "endpoint", None) == name)

    def gate(
        self,
        name: str,
        children: dict[Any, Any],
        limits: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[str, bool] | None:
        r = self._gate(name, children, limits)
        if r is not None:
            self.demand[name] = now()
        return r

    def _gate(
        self,
        name: str,
        children: dict[Any, Any],
        limits: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[str, bool] | None:
        """Return None when ready, else `(reason, hold)` where `hold=True` means wait rather than reroute."""
        eps = self.endpoints()
        e = eps.get(name) or {}
        self.wanting.setdefault(name, now())
        n = self.runs_on(children, name)
        if e.get("max_runs") and n >= int(e["max_runs"]):
            return f"endpoint {name} full ({n}/{e['max_runs']} runs)", False
        if not is_managed(e):
            self.wanting.pop(name, None)
            return None
        lim = (limits or {}).get(f"endpoint:{name}") or self._active_limit(name)
        if lim:
            return f"endpoint {name} {lim['kind']} until {fmt_ts(lim['until'])}: {lim.get('reason') or ''}".strip(), False
        yf = self.yielding(name, eps)
        if yf:
            self.wanting.pop(name, None)
            return f"endpoint {name} yields the device ({yf} exists)", False
        mine = self.state().get(name)
        ok, detail = self.healthy(name, e)
        if ok:
            if mine and mine.get("status") == "stopping":
                return f"endpoint {name} is stopping", True
            if mine and mine.get("status") == "starting":
                load_s = round(now() - mine.get("started_at", now()))
                mine.update(status="up", up_at=now())
                self._put(name, mine, "endpoint_up", {"load_s": load_s})
                self.log(f"endpoint {name} up after {load_s}s")
            self.wanting.pop(name, None)
            return None
        if mine:
            alive = _alive(mine.get("pid"), mine.get("pid_start"))
            status = mine.get("status")
            if status == "stopping":
                return f"endpoint {name} is stopping", True
            age = now() - mine.get("started_at", now())
            if alive:
                limit = int(e.get("start_timeout") or DEF_START_TIMEOUT)
                if status == "starting" and age > limit:
                    self._fail(name, f"not healthy {age:.0f}s after start ({detail})", stop=True)
                    return f"endpoint {name} start timed out", False
                return f"endpoint {name} starting", True
            if status == "starting":
                rc = self._rc(name)
                why = (
                    f"start_cmd refused with exit {rc} (busy), retry in {BUSY_COOLDOWN // 60} min"
                    if rc == BUSY_RC
                    else f"server exited (rc {rc}) {age:.0f}s after start, before it was healthy ({detail})"
                ) + f"; log {mine.get('log')}"
                self._fail(name, why, cooldown=BUSY_COOLDOWN if rc == BUSY_RC else FAIL_COOLDOWN)
                return f"endpoint {name} start failed", False
            self._put(name, None, "endpoint_exited")
        grp = e.get("group")
        if grp:
            st = self.state()
            for other, oe in eps.items():
                if other == name or oe.get("group") != grp:
                    continue
                om = st.get(other)
                o_alive = bool(om) and _alive(om.get("pid"), om.get("pid_start"))
                if not (o_alive or self.healthy(other, oe)[0]):
                    continue
                if not om:
                    return f"group {grp}: {other} is up and was not started by the board (left alone)", False
                busy = self.runs_on(children, other)
                if busy:
                    return f"group {grp}: {other} serves {busy} run(s)", False
                if om.get("status") == "starting":
                    return f"group {grp}: {other} is starting", False
                waited = now() - self.wanting.get(name, now())
                patience = int(e.get("switch_after") or DEF_SWITCH_AFTER)
                if om.get("status") != "stopping" and now() - self.demand.get(other, 0) < DEMAND_WINDOW and waited < patience:
                    return f"group {grp}: {other} is idle but other cards still want it", False
                if om.get("status") != "stopping":
                    self.stop(other, f"switching group {grp} to {name}")
                return f"group {grp}: switching from {other}", True
        return self.start(name, e)

    def start(self, name: str, e: dict[str, Any]) -> tuple[str, bool]:
        home = ab_home()
        logdir = home / "endpoints" / name
        logdir.mkdir(parents=True, exist_ok=True)
        logf = logdir / "server.log"
        env = {k: v for k, v in os.environ.items() if not k.startswith("AB_")}
        try:
            with open(logf, "ab") as fo:
                fo.write(f"\n--- {fmt_ts(now())} start: {e['start_cmd']}\n".encode())
                fo.flush()
                proc = subprocess.Popen(
                    e["start_cmd"],
                    shell=True,
                    stdout=fo,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                    env=env,
                    cwd=e.get("start_dir") or str(home),
                )
        except OSError as ex:
            self._fail(name, f"start_cmd failed: {ex}")
            return f"endpoint {name} start failed: {ex}", False
        self._proc[name] = proc
        self.last_busy[name] = now()
        self._put(
            name,
            {
                "status": "starting",
                "pid": proc.pid,
                "pid_start": _pid_start(proc.pid),
                "started_at": now(),
                "log": str(logf),
            },
            "endpoint_start",
            {"pid": proc.pid},
        )
        self.log(f"endpoint {name}: started pid {proc.pid} ({e['start_cmd']})")
        return f"endpoint {name} starting", True

    def _rc(self, name: str) -> int | None:
        p = self._proc.get(name)
        return p.poll() if p is not None else None

    def _fail(self, name: str, why: str, stop: bool = False, cooldown: int = FAIL_COOLDOWN) -> None:
        if stop:
            self.stop(name, why)
        else:
            self._put(name, None)
        kind = "busy" if cooldown == BUSY_COOLDOWN else "start_failed"
        with tx(self.conn):
            kv_set(self.conn, f"{LIMIT_PREFIX}{name}", {"kind": kind, "until": now() + cooldown, "reason": why[:300]})
            emit_event(self.conn, "runner", "endpoint_failed", {"endpoint": name, "why": why[:300]})
        self.log(f"endpoint {name}: {why}")

    def stop(self, name: str, why: str) -> bool:
        mine = self.state().get(name)
        if not mine:
            return False
        e = self.endpoints().get(name) or {}
        if e.get("stop_cmd"):
            try:
                subprocess.run(
                    e["stop_cmd"],
                    shell=True,
                    timeout=120,
                    capture_output=True,
                    env={k: v for k, v in os.environ.items() if not k.startswith("AB_")},
                )
            except (OSError, subprocess.SubprocessError) as ex:
                self.log(f"endpoint {name}: stop_cmd failed: {ex}")
        if _alive(mine.get("pid"), mine.get("pid_start")):
            try:
                os.killpg(mine["pid"], signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        mine.update(status="stopping", stop_at=now(), stop_why=why)
        self._put(name, mine, "endpoint_stop", {"why": why})
        self.log(f"endpoint {name}: stopping ({why})")
        return True

    def tick(self, children: dict[Any, Any]) -> None:
        """Stop owned servers idle for `idle_stop` seconds; finish stops; reap dead servers."""
        for proc in self._proc.values():
            proc.poll()
        eps = self.endpoints()
        for name, mine in self.state().items():
            e = eps.get(name)
            if mine.get("pid") and name not in self._proc and _pid_start(mine["pid"]) == mine.get("pid_start"):
                try:
                    os.waitpid(int(mine["pid"]), os.WNOHANG)
                except (ChildProcessError, OSError):
                    pass
            alive = _alive(mine.get("pid"), mine.get("pid_start"))
            status = mine.get("status")
            if status == "stopping":
                if not alive:
                    self._put(name, None, "endpoint_stopped")
                    self._proc.pop(name, None)
                    self.log(f"endpoint {name}: stopped")
                elif now() - mine.get("stop_at", now()) > STOP_GRACE:
                    try:
                        os.killpg(mine["pid"], signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                continue
            if not alive:
                if status == "up":
                    self._put(name, None, "endpoint_exited")
                    self.log(f"endpoint {name}: server exited on its own")
                elif now() - mine.get("started_at", now()) > 60:
                    rc = self._rc(name)
                    self._fail(
                        name,
                        f"server exited (rc {rc}) before it was healthy; log {mine.get('log')}",
                        cooldown=BUSY_COOLDOWN if rc == BUSY_RC else FAIL_COOLDOWN,
                    )
                continue
            if e is None:
                self.stop(name, "endpoint removed from the config")
                continue
            if self.runs_on(children, name):
                self.last_busy[name] = now()
                continue
            yf = self.yielding(name, eps)
            if yf:
                self.stop(name, f"yield file {yf}")
                continue
            if status == "starting":
                if self.healthy(name, e)[0]:
                    mine.update(status="up", up_at=now())
                    self._put(name, mine, "endpoint_up", {"load_s": round(now() - mine.get("started_at", now()))})
                    self.last_busy[name] = now()
                elif now() - mine.get("started_at", now()) > int(e.get("start_timeout") or DEF_START_TIMEOUT):
                    self._fail(name, "start timed out", stop=True)
                continue
            idle_s = int(e["idle_stop"]) if e.get("idle_stop") is not None else DEF_IDLE_STOP
            since = max(self.last_busy.get(name, 0.0), mine.get("up_at") or mine.get("started_at") or 0.0)
            if idle_s >= 0 and now() - since >= idle_s:
                self.stop(name, f"idle {now() - since:.0f}s")

    def stop_all(self, why: str) -> None:
        for name, mine in self.state().items():
            if mine.get("status") != "stopping":
                self.stop(name, why)
