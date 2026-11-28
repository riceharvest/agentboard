"""Pre-launch named resource checks, OS flock detection, and orphan lock reaping."""
from __future__ import annotations

import fcntl
import fnmatch
import json
import os
import re
import signal
import sqlite3
import time
from typing import Any, Callable, Mapping, Sequence

from agentboard.core import config, db


def _opt_cfg(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    if key in config.KEY_SPECS:
        return config.get_cfg(conn, key)
    return db.kv_get(conn, f"{config.CFG_PREFIX}{key}", default)


def _normalize_resources(
    conn: sqlite3.Connection,
    resources: Sequence[str] | str | Mapping[str, Any] | None,
    project: str | None = None,
) -> list[str]:
    if not resources:
        return []
    raw: list[str] = []
    if isinstance(resources, str):
        raw = [x.strip().lower() for x in resources.split(",") if x.strip()]
    elif isinstance(resources, Mapping):
        needs = resources.get("needs")
        if needs:
            raw.extend(x.strip().lower() for x in str(needs).split(",") if x.strip())
        for flag in ("gpu", "cpu"):
            val = str(resources.get(flag, "")).strip().lower()
            if val not in ("", "0", "off", "no", "false", "none") and flag not in raw:
                raw.append(flag)
    else:
        raw = [str(x).strip().lower() for x in resources if str(x).strip()]

    aliases_map = _opt_cfg(conn, "project_resources") or _opt_cfg(conn, "board_resources") or {}
    proj_aliases = aliases_map.get(project) or {} if project and isinstance(aliases_map, dict) else {}
    out: list[str] = []
    for name in raw:
        mapped = str(proj_aliases.get(name, name)).strip().lower()
        if mapped and mapped not in out:
            out.append(mapped)
    return out


def _flock_holder_pid(path: str) -> int | None:
    """Return PID holding an exclusive OS flock on `path` via `/proc/locks`, else None."""
    try:
        ino = os.stat(path).st_ino
        with open("/proc/locks", encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return None
    for line in lines:
        fields = line.split()
        if len(fields) >= 6 and fields[1] == "FLOCK" and fields[3] == "WRITE":
            if fields[5].rsplit(":", 1)[-1] == str(ino):
                try:
                    return int(fields[4])
                except ValueError:
                    return None
    return None


def _is_flock_held(path: str) -> bool:
    """True if `path` exists and an exclusive non-blocking flock cannot be acquired on it."""
    if not os.path.exists(path):
        return False
    if _flock_holder_pid(path) is not None:
        return True
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def _pid_chain(pid: int) -> list[tuple[int, str]]:
    """Return `(pid, cmdline)` chain from `pid` up through its ancestors."""
    out: list[tuple[int, str]] = []
    cur = pid
    while cur and cur > 1 and len(out) < 40:
        try:
            with open(f"/proc/{cur}/cmdline", "rb") as fc:
                cmd = fc.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
            with open(f"/proc/{cur}/stat", encoding="utf-8", errors="replace") as fs:
                ppid = int(fs.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
        out.append((cur, cmd))
        cur = ppid
    return out


def _lock_holder_info(conn: sqlite3.Connection, path: str) -> tuple[str, int | None] | None:
    """Return `(holder_label, pid)` if the OS flock at `path` is held, else None."""
    hp = _flock_holder_pid(path)
    if hp is None:
        if _is_flock_held(path):
            return "flock", None
        return None
    chain = _pid_chain(hp)
    ancestors = {p for p, _ in chain if p != hp}
    exact: str | None = None
    rows = conn.execute(
        "SELECT t.id, t.park, t.status, run.pid AS rpid "
        "FROM tasks t LEFT JOIN runs run ON run.task_id=t.id AND run.ended_at IS NULL "
        "WHERE t.status='claimed' OR (t.status='open' AND t.park IS NOT NULL)"
    ).fetchall()
    for r in rows:
        try:
            pk = json.loads(r["park"] or "null") or {}
        except ValueError:
            pk = {}
        pids = {int(x) for x in (pk.get("pid"), r["rpid"]) if x}
        if pids & ancestors:
            return r["id"], hp
        if hp in pids and exact is None:
            exact = r["id"]
    for _, cmd in chain:
        for tid in re.findall(r"t_[0-9a-f]{8}", cmd):
            if conn.execute("SELECT 1 FROM tasks WHERE id=?", (tid,)).fetchone():
                return tid, hp
    return (exact or f"pid:{hp}"), hp


def _resource_holders(
    conn: sqlite3.Connection,
    *,
    exclude_task: str | None = None,
) -> tuple[dict[str, list[str]], dict[str, tuple[str, int | None] | None]]:
    """Map each resource name -> deduplicated holder IDs (claimed tasks + OS flock holders)."""
    locks_cfg = config.get_cfg(conn, "resource_locks") or {}
    locks = {str(k).strip().lower(): os.path.expanduser(str(v)) for k, v in locks_cfg.items()}

    holders: dict[str, list[str]] = {}
    lock_info: dict[str, tuple[str, int | None] | None] = {}

    for name, path in locks.items():
        info = _lock_holder_info(conn, path)
        lock_info[name] = info
        if info is not None and info[0] != exclude_task:
            holders.setdefault(name, []).append(info[0])

    claimed_rows = conn.execute(
        "SELECT id, project, resources FROM tasks WHERE status='claimed'"
    ).fetchall()
    for row in claimed_rows:
        tid = row["id"]
        if tid == exclude_task:
            continue
        try:
            res_list = json.loads(row["resources"] or "[]")
        except ValueError:
            res_list = []
        for name in _normalize_resources(conn, res_list, project=row["project"]):
            lst = holders.setdefault(name, [])
            if tid not in lst:
                lst.append(tid)

    return holders, lock_info


def resource_block(
    conn: sqlite3.Connection,
    resources: Sequence[str] | str | Mapping[str, Any] | None,
    *,
    project: str | None = None,
    exclude_task: str | None = None,
) -> str | None:
    """Return human reason why a task declaring `resources` must wait pre-launch, or None if clear."""
    names = _normalize_resources(conn, resources, project=project)
    if not names:
        return None
    down = {str(x).strip().lower() for x in (_opt_cfg(conn, "resources_down", []) or [])}
    caps_raw = config.get_cfg(conn, "resources") or {}
    caps = {str(k).strip().lower(): int(v) for k, v in caps_raw.items()}
    locks_cfg = config.get_cfg(conn, "resource_locks") or {}
    locks = {str(k).strip().lower(): os.path.expanduser(str(v)) for k, v in locks_cfg.items()}

    holders, lock_info = _resource_holders(conn, exclude_task=exclude_task)
    for name in names:
        if name in down:
            return f"resource:{name} is down"
        if name == "cpu" and name not in caps and name not in locks:
            continue
        cap = caps.get(name, 1)
        if cap <= 0:
            return f"resource:{name} capacity is {cap}"
        held = holders.get(name, [])
        if name in locks and lock_info.get(name) is not None:
            holder_lbl, pid = lock_info[name]
            if holder_lbl != exclude_task:
                suffix = f" (lock pid {pid})" if pid else " (flock held)"
                return f"resource:{name} {len(held)}/{cap} held by {holder_lbl}{suffix}"
        if len(held) >= cap:
            return f"resource:{name} {len(held)}/{cap} held by {', '.join(held)}"
    return None


def resources_report(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Return status summary for all configured or task-declared resources."""
    down = {str(x).strip().lower() for x in (_opt_cfg(conn, "resources_down", []) or [])}
    caps_raw = config.get_cfg(conn, "resources") or {}
    caps = {str(k).strip().lower(): int(v) for k, v in caps_raw.items()}
    locks_cfg = config.get_cfg(conn, "resource_locks") or {}
    locks = {str(k).strip().lower(): os.path.expanduser(str(v)) for k, v in locks_cfg.items()}

    all_names: set[str] = set(caps) | set(locks) | down
    for row in conn.execute("SELECT project, resources FROM tasks WHERE status IN ('open', 'claimed')"):
        try:
            res_list = json.loads(row["resources"] or "[]")
        except ValueError:
            res_list = []
        all_names.update(_normalize_resources(conn, res_list, project=row["project"]))

    holders, lock_info = _resource_holders(conn)
    all_names.update(holders)

    out: list[dict[str, Any]] = []
    for name in sorted(all_names):
        cap = caps.get(name, 1)
        held = holders.get(name, [])
        linfo = lock_info.get(name)
        is_down = name in down
        out.append({
            "name": name,
            "capacity": cap,
            "used": len(held),
            "available": 0 if is_down else max(0, cap - len(held)),
            "down": is_down,
            "status": "down" if is_down else "ok",
            "holders": list(held),
            "lock_path": locks.get(name),
            "lock_held": linfo is not None,
            "lock_pid": linfo[1] if linfo else None,
        })
    return out


def _pid_tree(root: int) -> list[int]:
    kids: dict[int, list[int]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return [root]
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", encoding="utf-8", errors="replace") as fh:
                ppid = int(fh.read().rsplit(")", 1)[1].split()[1])
            kids.setdefault(ppid, []).append(int(entry))
        except (OSError, ValueError, IndexError):
            continue
    out: list[int] = []
    todo = [root]
    while todo:
        cur = todo.pop()
        out.append(cur)
        todo.extend(kids.get(cur, ()))
    return out


def _cpu_ticks(pids: Sequence[int]) -> int:
    total = 0
    for pid in pids:
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
                fields = fh.read().rsplit(")", 1)[1].split()
            total += int(fields[11]) + int(fields[12])
        except (OSError, ValueError, IndexError):
            pass
    return total


def _vram_kib(pids: Sequence[int]) -> int:
    seen: set[str | None] = set()
    total = 0
    for pid in pids:
        try:
            fds = os.listdir(f"/proc/{pid}/fdinfo")
        except OSError:
            continue
        for fd in fds:
            try:
                with open(f"/proc/{pid}/fdinfo/{fd}", encoding="utf-8", errors="replace") as fh:
                    txt = fh.read()
            except OSError:
                continue
            if "drm-driver" not in txt:
                continue
            cid: str | None = None
            res = 0
            for line in txt.splitlines():
                key, _, val = line.partition(":")
                if key == "drm-client-id":
                    cid = val.strip()
                elif key.startswith("drm-resident-vram") or key.startswith("drm-total-vram"):
                    try:
                        res = max(res, int(val.split()[0]))
                    except (ValueError, IndexError):
                        pass
            if cid is not None and cid in seen:
                continue
            seen.add(cid)
            total += res
    return total


def _lock_owner_task(conn: sqlite3.Connection, hp: int) -> str | None:
    chain = _pid_chain(hp)
    ancestors = {p for p, _ in chain if p != hp}
    rows = conn.execute(
        "SELECT t.id, t.park, t.status, run.pid AS rpid "
        "FROM tasks t LEFT JOIN runs run ON run.task_id=t.id AND run.ended_at IS NULL "
        "WHERE t.status='claimed' OR t.park IS NOT NULL"
    ).fetchall()
    for row in rows:
        try:
            pk = json.loads(row["park"] or "null") or {}
        except ValueError:
            pk = {}
        pids = {int(x) for x in (pk.get("pid"), row["rpid"]) if x}
        if pids & ancestors:
            return row["id"]
    for _, cmd in chain:
        for tid in re.findall(r"t_[0-9a-f]{8}", cmd):
            found = conn.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()
            if found and found["status"] == "claimed":
                return tid
    return None


def _matches_keep(cmds: str, patterns: Sequence[str]) -> bool:
    for pat in patterns:
        p = str(pat).strip()
        if not p:
            continue
        if p in cmds or fnmatch.fnmatch(cmds, p):
            return True
    return False


def reap_orphan_locks(
    conn: sqlite3.Connection,
    log: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """Reap idle/orphaned OS flock holders for configured `resource_locks`.

    Safe no-op when `orphan_lock_after`, `idle_lock_after`, and `novram_lock_after` are disabled/unset.
    Never touches holders matching `orphan_lock_keep`.
    """
    after = db.parse_dur(_opt_cfg(conn, "orphan_lock_after", 0)) or 0.0
    idle_owned = db.parse_dur(_opt_cfg(conn, "idle_lock_after", 0)) or 0.0
    novram = db.parse_dur(_opt_cfg(conn, "novram_lock_after", 0)) or 0.0
    min_kib = int(_opt_cfg(conn, "novram_min_mib", 256) or 256) * 1024
    locks = config.get_cfg(conn, "resource_locks") or {}
    if not (after or idle_owned or novram) or not locks:
        return []

    keep = _opt_cfg(conn, "orphan_lock_keep", []) or []
    state = db.kv_get(conn, "_orphan_locks", {}) or {}
    now_ts = db.now()
    reaped: list[dict[str, Any]] = []
    new_state: dict[str, Any] = {}

    for name, raw_path in locks.items():
        path = os.path.expanduser(str(raw_path))
        hp = _flock_holder_pid(path)
        if hp is None:
            continue
        owner_tid = _lock_owner_task(conn, hp)
        limit = idle_owned if owner_tid else after
        tree = _pid_tree(hp)
        cmd_parts = [c for _, c in _pid_chain(hp)]
        for pid in tree:
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as fh:
                    cmd_parts.append(fh.read().replace(b"\0", b" ").decode("utf-8", "replace"))
            except OSError:
                pass
        cmds = " | ".join(p for p in cmd_parts if p)
        if keep and _matches_keep(cmds, keep):
            continue

        ticks = _cpu_ticks(tree)
        st = dict(state.get(name) or {})
        if st.get("pid") != hp or ticks - st.get("ticks", ticks) > 0.02 * 100 * max(now_ts - st.get("at", now_ts), 1.0):
            st = {
                "pid": hp,
                "since": now_ts,
                "ticks": ticks,
                "at": now_ts,
                "gpu_at": st.get("gpu_at") if st.get("pid") == hp else now_ts,
            }
        else:
            st["ticks"] = ticks
            st["at"] = now_ts
        if "gpu_at" not in st:
            st["gpu_at"] = now_ts
        if _vram_kib(tree) >= min_kib:
            st["gpu_at"] = now_ts

        new_state[name] = st
        cpu_idle = bool(limit) and (now_ts - float(st["since"])) >= limit
        no_gpu = bool(novram) and (now_ts - float(st["gpu_at"])) >= novram
        if not (cpu_idle or no_gpu):
            continue

        idle_s = int(now_ts - float(st["since"]))
        for sig in (signal.SIGTERM, signal.SIGKILL):
            for p in reversed(tree):
                try:
                    os.kill(p, sig)
                except OSError:
                    pass
            time.sleep(0.2)
            if _flock_holder_pid(path) is None:
                break

        reason = "no_vram" if (no_gpu and not cpu_idle) else ("idle_owned" if owner_tid else "orphan_idle")
        db.emit_event(
            conn,
            "runtime",
            "orphan_lock_reaped",
            {"resource": name, "pid": hp, "idle_s": idle_s, "reason": reason, "cmd": cmds[:300]},
        )
        if log is not None:
            log(f"reaped orphan lock {name} (pid {hp}, {reason}, {idle_s}s)")
        reaped.append({"resource": name, "pid": hp, "idle_s": idle_s, "reason": reason})
        new_state.pop(name, None)

    db.kv_set(conn, "_orphan_locks", new_state)
    return reaped
