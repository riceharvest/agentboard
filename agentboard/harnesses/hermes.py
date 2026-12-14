"""Hermes CLI adapter, isolated profile home sanitization, gateway stop/WS-RPC interrupt, and log probe."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import ssl
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .base import (
    GATEWAY_UP_RE,
    HARNESS_OUT_LINE,
    RL_RE,
    Adapter,
    Result,
    _BOXED,
    _finish,
    _read_tail,
    _streak,
    _tail,
    _without_session_id,
    stop_banner,
)

_DEFAULT_HERMES_HOME = Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()
HERMES_HOME = _DEFAULT_HERMES_HOME
RUN_PROFILE_PREFIX = "ab-run-"


def _hermes_home() -> Path:
    if HERMES_HOME != _DEFAULT_HERMES_HOME:
        return Path(HERMES_HOME)
    env_val = os.environ.get("HERMES_HOME")
    return Path(env_val).expanduser() if env_val else HERMES_HOME


_HERMES_STRIP_ENV_PREFIXES = (
    "TELEGRAM_",
    "DISCORD_",
    "SLACK_",
    "WHATSAPP_",
    "MATRIX_",
    "SIGNAL_",
    "WEIXIN_",
    "WECHAT_",
    "IMESSAGE_",
    "SMS_",
    "MSTEAMS_",
    "TEAMS_",
    "BLUEBUBBLES_",
    "DINGTALK_",
    "FEISHU_",
    "LARK_",
    "LINE_",
    "MATTERMOST_",
    "IRC_",
    "ZULIP_",
    "HERMES_GATEWAY_",
    "HERMES_TUI_GATEWAY_",
    "HERMES_KANBAN_",
    "RELAY_",
    "GATEWAY_",
    "API_SERVER_",
)
_HERMES_STRIP_ENV_SUFFIXES = (
    "_BOT_TOKEN",
    "_APP_TOKEN",
    "_WEBHOOK_URL",
    "_WEBHOOK_SECRET",
)
_HERMES_STRIP_ENV_EXACT = frozenset({"SUDO_PASSWORD", "HERMES_PROFILE"})
_HERMES_STRIP_YAML_KEYS = frozenset({
    "platforms",
    "discord",
    "telegram",
    "slack",
    "whatsapp",
    "signal",
    "matrix",
    "weixin",
    "wechat",
    "imessage",
    "sms",
    "msteams",
    "teams",
    "bluebubbles",
    "dingtalk",
    "feishu",
    "lark",
    "line",
    "mattermost",
    "irc",
    "zulip",
    "gateway",
    "kanban",
    "dashboard",
    "cron",
    "desktop",
    "updates",
    "onboarding",
    "platform_toolsets",
    "plugins",
})

_HERMES_LINE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(\d{3}) (?:DEBUG|INFO|WARNING|ERROR) "
    r"(?:\[[^\]\s]+\] )?(agent\.[\w.]+): (.*)$"
)
_HERMES_OK = re.compile(r"API call #\d+:")
_HERMES_RETRY = re.compile(r"Retrying API call in|API call failed \(attempt|Nous 429 looks like upstream capacity")


def _is_stripped_hermes_env_key(key: str) -> bool:
    k = key.strip().upper()
    return (
        k in _HERMES_STRIP_ENV_EXACT
        or k.startswith(_HERMES_STRIP_ENV_PREFIXES)
        or k.endswith(_HERMES_STRIP_ENV_SUFFIXES)
    )


def _sanitize_hermes_env(text: str) -> str:
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            out.append(line)
            continue
        lhs = s.split("=", 1)[0].strip()
        if lhs.startswith("export "):
            lhs = lhs[7:].strip()
        if _is_stripped_hermes_env_key(lhs):
            continue
        out.append(line)
    return "".join(out)


def _sanitize_hermes_config(text: str) -> str:
    out: list[str] = []
    skipping = False
    for line in text.splitlines(keepends=True):
        if line and not line[0].isspace() and not line.startswith("#"):
            m = re.match(r"^([A-Za-z0-9_.-]+)\s*:", line)
            if m:
                skipping = m.group(1) in _HERMES_STRIP_YAML_KEYS
                if skipping:
                    continue
            else:
                skipping = False
        elif skipping:
            continue
        out.append(line)
    return "".join(out)


def hermes_run_home(run_id: int | str, root: Path | str | None = None) -> Path:
    """Per-run HERMES_HOME shaped as a named profile (`<root>/profiles/ab-run-<id>`)."""
    base = Path(root) if root is not None else _hermes_home()
    return base / "profiles" / f"{RUN_PROFILE_PREFIX}{run_id}"


def keep_hermes_agent_log(home: Path | str, dest: Path | str, cap: int = 2 * 1024 * 1024) -> int | None:
    """Copy the tail of `logs/agent.log` from an isolated home to `dest` before cleanup."""
    src = Path(home) / "logs" / "agent.log"
    try:
        with open(src, "rb") as f:
            size = f.seek(0, 2)
            f.seek(max(0, size - cap))
            data = f.read()
        Path(dest).write_bytes(data)
        return len(data)
    except OSError:
        return None


def _is_model_provider_plugin(plugin_dir: Path) -> bool:
    """Return True if *plugin_dir*'s `plugin.yaml` declares `kind: model-provider`."""
    manifest = plugin_dir / "plugin.yaml"
    if not manifest.is_file():
        return False
    try:
        for line in manifest.read_text(errors="replace").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or ":" not in s:
                continue
            k, v = s.split(":", 1)
            if k.strip() == "kind":
                return v.strip().strip("\"'") == "model-provider"
    except OSError:
        return False
    return False


def prepare_hermes_home(dest: Path | str, source: Path | str | None = None) -> Path:
    """Create an isolated per-run HERMES_HOME with provider auth/config but no bot tokens or gateway locks."""
    src = Path(source) if source else _hermes_home()
    dst = Path(dest)
    dst.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(dst, 0o700)
    except OSError:
        pass
    auth_file = src / "auth.json"
    if auth_file.is_file():
        shutil.copy2(auth_file, dst / "auth.json")
        try:
            os.chmod(dst / "auth.json", 0o600)
        except OSError:
            pass
    auth_dir = src / "auth"
    if auth_dir.is_dir():
        shutil.copytree(auth_dir, dst / "auth", dirs_exist_ok=True)
    plugins_dir = src / "plugins"
    if plugins_dir.is_dir():
        dst_plugins = dst / "plugins"
        ignore = shutil.ignore_patterns(".git", "__pycache__", "*.pyc")
        mp_dir = plugins_dir / "model-providers"
        if mp_dir.is_dir():
            shutil.copytree(mp_dir, dst_plugins / "model-providers", dirs_exist_ok=True, symlinks=True, ignore=ignore)
        for child in sorted(plugins_dir.iterdir()):
            if not child.is_dir() or child.name.startswith(("_", ".")) or child.name == "model-providers":
                continue
            if _is_model_provider_plugin(child):
                shutil.copytree(child, dst_plugins / child.name, dirs_exist_ok=True, symlinks=True, ignore=ignore)
    env_file = src / ".env"
    if env_file.is_file():
        out_env = dst / ".env"
        out_env.write_text(_sanitize_hermes_env(env_file.read_text(errors="replace")))
        try:
            os.chmod(out_env, 0o600)
        except OSError:
            pass
    cfg_file = src / "config.yaml"
    if cfg_file.is_file():
        out_cfg = dst / "config.yaml"
        out_cfg.write_text(_sanitize_hermes_config(cfg_file.read_text(errors="replace")))
        try:
            os.chmod(out_cfg, 0o600)
        except OSError:
            pass
    return dst


def _pid_start(pid: int) -> str | None:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def _pid_alive(pid: int | None, start: str | None = None) -> bool:
    if not pid or pid <= 1:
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
    return start is None or str(st) == str(start)


def read_hermes_gateway_pid(home: Path | str) -> tuple[int | None, str | None]:
    """Return `(pid, start_time)` from `<home>/gateway.pid` if it belongs to `home`, else `(None, None)`."""
    home_p = Path(home)
    pid_file = home_p / "gateway.pid"
    if not pid_file.is_file():
        return None, None
    try:
        raw = pid_file.read_text(errors="replace").strip()
    except OSError:
        return None, None
    if not raw:
        return None, None
    pid: int | None = None
    start: str | None = None
    if raw.startswith("{"):
        try:
            doc = json.loads(raw)
        except ValueError:
            return None, None
        recorded_home = doc.get("hermes_home")
        if recorded_home:
            try:
                if os.path.realpath(recorded_home) != os.path.realpath(home_p):
                    return None, None
            except OSError:
                return None, None
        try:
            pid = int(doc["pid"])
        except (KeyError, TypeError, ValueError):
            return None, None
        if doc.get("start_time") is not None:
            start = str(doc["start_time"])
    else:
        try:
            pid = int(raw.splitlines()[0].strip())
        except ValueError:
            return None, None
    if not pid or pid <= 1:
        return None, None
    return pid, start


def _signal_pid_or_pgid(pid: int, sig: int) -> None:
    try:
        pgid = os.getpgid(pid)
        my_pgid = os.getpgid(0)
        if pgid == pid and pgid != my_pgid:
            os.killpg(pgid, sig)
            return
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def stop_hermes_gateway(home: Path | str | None, force: bool = False, wait_s: float = 0.0) -> bool:
    """Stop the ephemeral Hermes gateway owned by an isolated per-run `home` (never targets shared HERMES_HOME)."""
    if not home:
        return False
    home_p = Path(home)
    if not home_p.exists():
        return False
    try:
        if os.path.realpath(home_p) == os.path.realpath(_hermes_home()):
            return False
    except OSError:
        pass
    pid, start = read_hermes_gateway_pid(home_p)
    if pid is not None and not _pid_alive(pid, start):
        return False
    has_live = pid is not None or (home_p / "gateway.lock").exists()
    if not has_live:
        return False
    if not force:
        if shutil.which("hermes"):
            env = {k: v for k, v in os.environ.items() if not _is_stripped_hermes_env_key(k)}
            env["HERMES_HOME"] = str(home_p)
            try:
                subprocess.run(
                    ["hermes", "gateway", "stop", "--yes"],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                )
            except (OSError, subprocess.SubprocessError):
                pass
        pid, start = read_hermes_gateway_pid(home_p)
        if pid and _pid_alive(pid, start):
            _signal_pid_or_pgid(pid, signal.SIGTERM)
        if wait_s > 0 and pid and _pid_alive(pid, start):
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline and _pid_alive(pid, start):
                time.sleep(0.05)
            if _pid_alive(pid, start):
                _signal_pid_or_pgid(pid, signal.SIGKILL)
        return True
    if pid and _pid_alive(pid, start):
        _signal_pid_or_pgid(pid, signal.SIGKILL)
        return True
    return False


def hermes_session_id_from_log(text: str | None) -> str | None:
    """Return the session id printed on stderr/stdout (`Session: <id>` or `session_id: <id>`)."""
    m = re.search(r"(?m)^Session:[ \t]*(\S+)[ \t]*$", text or "") or re.search(
        r"(?m)^session_id:[ \t]*(\S+)[ \t]*$", text or ""
    )
    return m[1] if m else None


def hermes_run_session_id(workdir: str | None, started_at: float | None, home: Path | str | None = None) -> str | None:
    """Return the newest unterminated session in `workdir` created around/after `started_at`."""
    if not workdir or not started_at:
        return None
    try:
        wd = os.path.realpath(workdir)
    except OSError:
        return None
    for _, p in hermes_dbs(home):
        try:
            c = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5)
            rows = c.execute(
                "SELECT id, cwd FROM sessions WHERE ended_at IS NULL AND started_at >= ? "
                "ORDER BY started_at DESC LIMIT 20",
                (started_at - 10,),
            ).fetchall()
            c.close()
            for sid, cwd in rows:
                if cwd and os.path.realpath(cwd) == wd:
                    return sid
        except (sqlite3.Error, OSError):
            continue
    return None


class _HermesRpcError(Exception):
    """A gateway JSON-RPC error answer."""


class _StdlibWsRpc:
    """Minimal stdlib RFC 6455 WebSocket JSON-RPC client (text frames, fragmentation, ping/pong, close)."""

    _GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    def __init__(self, url: str, protocols: list[str], timeout_s: float) -> None:
        u = urlsplit(url)
        if u.scheme not in ("ws", "wss") or not u.hostname:
            raise ValueError(f"unsupported gateway url: {url[:80]}")
        port = u.port or (443 if u.scheme == "wss" else 80)
        self._sock = socket.create_connection((u.hostname, port), timeout=timeout_s)
        if u.scheme == "wss":
            self._sock = ssl.create_default_context().wrap_socket(self._sock, server_hostname=u.hostname)
        self._timeout_s = timeout_s
        self._id = 0
        self._buf = b""
        self._deadline = time.monotonic() + timeout_s
        key = base64.b64encode(os.urandom(16)).decode()
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        self._sock.sendall(
            (
                f"GET {path} HTTP/1.1\r\nHost: {u.hostname}:{port}\r\n"
                f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Protocol: {', '.join(protocols)}\r\n\r\n"
            ).encode()
        )
        while b"\r\n\r\n" not in self._buf:
            self._buf += self._recv_chunk()
            if len(self._buf) > 65536:
                raise ConnectionError("gateway handshake too large")
        head, self._buf = self._buf.split(b"\r\n\r\n", 1)
        lines = head.decode(errors="replace").split("\r\n")
        if "101" not in lines[0]:
            raise ConnectionError(f"gateway refused the websocket: {lines[0][:120]}")
        hdrs = {k.strip().lower(): v.strip() for k, v in (l.split(":", 1) for l in lines[1:] if ":" in l)}
        expect = base64.b64encode(hashlib.sha1((key + self._GUID).encode()).digest()).decode()
        if hdrs.get("sec-websocket-accept") != expect:
            raise ConnectionError("gateway websocket accept mismatch")
        if hdrs.get("sec-websocket-protocol") not in protocols:
            raise ConnectionError("gateway websocket protocol mismatch")

    def _recv_chunk(self) -> bytes:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("gateway rpc timed out")
        self._sock.settimeout(remaining)
        chunk = self._sock.recv(65536)
        if not chunk:
            raise ConnectionError("gateway closed the websocket")
        return chunk

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            self._buf += self._recv_chunk()
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _read_frame(self) -> tuple[int, int, bytes]:
        b1, b2 = self._recv_exact(2)
        fin, opcode = b1 & 0x80, b1 & 0x0F
        masked, ln = b2 & 0x80, b2 & 0x7F
        if ln == 126:
            ln = int.from_bytes(self._recv_exact(2), "big")
        elif ln == 127:
            ln = int.from_bytes(self._recv_exact(8), "big")
        if ln > 16 * 1024 * 1024:
            raise ConnectionError("gateway frame too large")
        mask = self._recv_exact(4) if masked else None
        data = self._recv_exact(ln)
        if mask:
            data = bytes(c ^ mask[i % 4] for i, c in enumerate(data))
        return fin, opcode, data

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + n.to_bytes(2, "big")
        else:
            head += bytes([0x80 | 127]) + n.to_bytes(8, "big")
        self._sock.sendall(head + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(payload)))

    def call(self, method: str, **params: Any) -> dict[str, Any]:
        self._id += 1
        self._deadline = time.monotonic() + self._timeout_s
        self._send_frame(1, json.dumps({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}).encode())
        frag = b""
        while True:
            fin, opcode, data = self._read_frame()
            if opcode == 9:
                self._send_frame(10, data)
                continue
            if opcode == 8:
                raise ConnectionError("gateway closed the websocket")
            if opcode not in (0, 1, 2):
                continue
            frag += data
            if not fin:
                continue
            payload, frag = frag, b""
            try:
                doc = json.loads(payload)
            except ValueError:
                continue
            if not isinstance(doc, dict) or doc.get("id") != self._id:
                continue
            if "error" in doc:
                raise _HermesRpcError(str((doc["error"] or {}).get("message") or doc["error"])[:200])
            return doc.get("result") or {}

    def close(self) -> None:
        try:
            self._deadline = time.monotonic() + 2
            self._send_frame(8, (1000).to_bytes(2, "big"))
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass

    def __enter__(self) -> _StdlibWsRpc:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def _hermes_ws_rpc(url: str, protocols: list[str], timeout_s: float) -> _StdlibWsRpc:
    return _StdlibWsRpc(url, protocols, timeout_s)


def interrupt_hermes_session(
    session_id: str | None,
    home: Path | str | None = None,
    timeout_s: float = 5.0,
) -> tuple[bool, str]:
    """Stop one session on a Hermes gateway via JSON-RPC `session.interrupt` without stopping the gateway."""
    if not session_id:
        return False, "no session id"
    if not shutil.which("hermes"):
        return False, "hermes binary not found"
    env = {k: v for k, v in os.environ.items() if not _is_stripped_hermes_env_key(k)}
    if home:
        env["HERMES_HOME"] = str(home)
    try:
        p = subprocess.run(
            ["hermes", "gateway", "attach", "--json"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=max(8.0, timeout_s + 3),
        )
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"gateway attach failed: {e}"
    if p.returncode != 0:
        return False, f"gateway attach exited {p.returncode}: {_tail(p.stderr or p.stdout)}"
    try:
        doc = json.loads(p.stdout)
        url, protocols = doc["url"], list(doc["protocols"])
    except (ValueError, KeyError, TypeError) as e:
        return False, f"gateway attach gave no url/protocols: {e}"

    def _detach(rpc: _StdlibWsRpc, sub: str | None) -> None:
        if sub:
            try:
                rpc.call("session.detach", session_id=session_id, subscription_id=sub)
            except (_HermesRpcError, OSError, ValueError):
                pass

    try:
        with _hermes_ws_rpc(url, protocols, timeout_s) as rpc:
            snap = rpc.call("session.resume", session_id=session_id, omit_messages=True)
            sub = snap.get("subscription_id")
            if not snap.get("running"):
                _detach(rpc, sub)
                return True, "session was not running"
            gen = snap.get("execution_generation")
            try:
                rpc.call("session.interrupt", session_id=session_id, execution_generation=gen)
            except _HermesRpcError as e:
                if "stale_generation" not in str(e):
                    raise
                snap = rpc.call("session.resume", session_id=session_id, omit_messages=True)
                sub = snap.get("subscription_id") or sub
                if not snap.get("running"):
                    _detach(rpc, sub)
                    return True, "session was not running"
                gen = snap.get("execution_generation")
                rpc.call("session.interrupt", session_id=session_id, execution_generation=gen)
            _detach(rpc, sub)
            return True, f"interrupted generation {gen}"
    except _HermesRpcError as e:
        if "not_found" in str(e):
            return True, "session not found at the gateway"
        return False, f"gateway refused the stop: {e}"
    except (OSError, ValueError) as e:
        return False, f"gateway rpc failed: {e}"


def hermes_dbs(home: Path | str | None = None) -> list[tuple[str, Path]]:
    base = Path(home) if home else _hermes_home()
    dbs = [("default", base / "state.db")]
    for p in sorted((base / "profiles").glob("*/state.db")):
        dbs.append((p.parent.name, p))
    return [(n, p) for n, p in dbs if p.exists()]


def hermes_session(sid: str | None, home: Path | str | None = None) -> dict[str, Any] | None:
    for _, p in hermes_dbs(home):
        try:
            c = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5)
            c.row_factory = sqlite3.Row
            if sid:
                row = c.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
            elif home:
                row = c.execute("SELECT * FROM sessions ORDER BY started_at DESC LIMIT 1").fetchone()
            else:
                row = None
            c.close()
            if row:
                return dict(row)
        except sqlite3.Error:
            continue
    return None


def export_hermes_session(home: Path | str, dest: Path | str) -> int | None:
    """Export all messages from an isolated per-run Hermes home to JSONL for post-mortem audit."""
    n = 0
    try:
        with open(dest, "w") as fo:
            for _, p in hermes_dbs(home):
                c = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5)
                c.row_factory = sqlite3.Row
                try:
                    for r in c.execute("SELECT * FROM messages ORDER BY timestamp, id"):
                        fo.write(json.dumps(dict(r), default=str) + "\n")
                        n += 1
                finally:
                    c.close()
    except (OSError, sqlite3.Error):
        return None
    return n


def hermes_default_provider() -> str | None:
    try:
        txt = (_hermes_home() / "config.yaml").read_text()
    except OSError:
        return None
    m = re.search(r"(?m)^model:\s*\n(?:[ \t]+.*\n)*?[ \t]+provider:\s*['\"]?([\w.-]+)", txt)
    return m[1] if m else None


def hermes_bucket(provider: str | None) -> str:
    p = (provider or "").lower()
    if p.startswith("claude-subscription") or p == "anthropic-oauth":
        return "claude-sub"
    if p in ("custom", "local", "", "none", "unknown") or "local" in p:
        return "local"
    if p in ("openai-codex",):
        return "openai-codex"
    return f"hermes-{p}"


def _provider_error_text(out: str, err: str) -> str:
    """Extract only Hermes-written log/error lines (never transcript/boxed output)."""
    keep = [l for l in (err or "").splitlines()[-200:] if l.strip() and not _BOXED.match(l)]
    keep += [
        l
        for l in (out or "").splitlines()[-200:]
        if l.strip() and not _BOXED.match(l) and (_HERMES_LINE.match(l) or HARNESS_OUT_LINE.match(l))
    ]
    return "\n".join(keep)[-4000:]


def probe_hermes_log(path: Path | str) -> dict[str, Any]:
    """Probe an isolated run's `logs/agent.log` for 429 retry streaks and progress."""
    txt = _read_tail(path)
    if txt is None:
        return {"retry_count": 0, "retry_since": None, "reset_at": None, "last_progress_at": None}
    events: list[tuple[str, float, str]] = []
    for line in txt.splitlines():
        m = _HERMES_LINE.match(line)
        if not m:
            continue
        try:
            ts = datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S").timestamp() + int(m[2]) / 1000.0
        except ValueError:
            continue
        mod, msg = m[3], m[4]
        if mod == "agent.conversation_loop" and _HERMES_OK.match(msg):
            events.append(("ok", ts, msg))
        elif _HERMES_RETRY.search(msg) and RL_RE.search(msg):
            events.append(("rl", ts, msg))
    return _streak(events)


class Hermes(Adapter):
    """Hermes CLI adapter with provider pinning, isolated home probe, and gateway session support."""

    name = "hermes"
    bin = "hermes"
    harvested = True
    provider_pin = True
    idle_signal = "probe"

    def probe(self, run: Any) -> dict[str, Any] | None:
        hh = getattr(run, "hermes_home", None)
        if not hh:
            return None
        return probe_hermes_log(Path(hh) / "logs" / "agent.log")

    def command(
        self,
        brief: str,
        model: str | None = None,
        effort: str | None = None,
        extra: tuple[str, ...] | list[str] = (),
        provider: str | None = None,
    ) -> list[str]:
        cmd = ["hermes", "chat", "-q", brief, "--oneshot", "-Q", "--pass-session-id", "--yolo"]
        if provider:
            cmd += ["--provider", provider]
        if model:
            cmd += ["-m", model]
        if effort:
            cmd += ["--reasoning", effort]
        return cmd + list(extra)

    def endpoint_command(
        self,
        brief: str,
        model: str,
        effort: str | None,
        ep: Any,
        extra: tuple[str, ...] | list[str],
    ) -> tuple[list[str], dict[str, str]]:
        cmd = self.command(brief, model, effort, extra) + [
            "--provider",
            "custom",
            "--base-url",
            ep.base_url,
            "--api-key",
            ep.key,
        ]
        return cmd, {}

    def parse(self, rc: int, out: str, err: str, hermes_home: Path | str | None = None) -> Result:
        r = Result()
        combined = (err or "") + "\n" + (out or "")
        m = re.search(r"session_id:\s*(\S+)", combined) or re.search(r"(?m)^Session:\s*(\S+)", err or "")
        r.session_id = m[1] if m else None
        r.text = re.sub(r"(?m)^session_id:.*$", "", out or "").strip()
        row = hermes_session(r.session_id, home=hermes_home) if (r.session_id or hermes_home) else None
        if row:
            r.session_id = r.session_id or row.get("id")
            r.input, r.output = row.get("input_tokens") or 0, row.get("output_tokens") or 0
            r.cache_read, r.cache_write = row.get("cache_read_tokens") or 0, row.get("cache_write_tokens") or 0
            r.reasoning = row.get("reasoning_tokens") or 0
            r.model = row.get("model")
            cost = row.get("actual_cost_usd")
            if cost is None:
                cost = row.get("estimated_cost_usd")
            if cost is not None:
                r.cost_usd = float(cost)
        gw_down = bool(not r.output and GATEWAY_UP_RE.search(combined[-8000:]))
        r.ok = rc == 0 and bool(r.text) and not gw_down
        if not r.ok:
            cause = _tail(_without_session_id(err))
            if not cause:
                cause = stop_banner(out) or stop_banner(out, GATEWAY_UP_RE) or ""
                if cause and r.session_id:
                    cause = f"{cause} (session {r.session_id})"
            r.error = cause or f"exit {rc}"
        return _finish(r, rc, out, err, scan=_provider_error_text(out, err))

    def bucket(self, model: str | None = None, provider: str | None = None, **kwargs: Any) -> str:
        return hermes_bucket(provider or hermes_default_provider() or "")
