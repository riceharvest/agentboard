"""Git worktree lifecycle management: isolation, base resolution, lock cleanup, merge, and pruning."""
from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any

from agentboard.core import config, db

GIT_LOCK_NAMES: tuple[str, ...] = ("index.lock", "HEAD.lock", "packed-refs.lock", "config.lock")
GIT_LOCK_MIN_AGE_S = 60


def norm_dir(path: str | Path | None) -> str:
    """Return canonical realpath for a directory path, or empty string if unset."""
    return os.path.realpath(os.path.expanduser(str(path))) if path else ""


def _run_git(repo: str | Path, *args: str, timeout: float = 30) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
        return proc.returncode, (proc.stdout + proc.stderr).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)


def _git_stdout(repo: str | Path, *args: str, timeout: float = 30) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
        return proc.returncode, proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def is_git_dir(path: str | Path | None) -> bool:
    """True when `path` is an existing directory inside a git checkout or worktree (same filesystem)."""
    if not path:
        return False
    p = Path(os.path.expanduser(str(path)))
    if not p.is_dir():
        return False
    p = p.resolve()
    try:
        dev = p.stat().st_dev
    except OSError:
        return False
    for cur in (p, *p.parents):
        try:
            if cur.stat().st_dev != dev:
                break
        except OSError:
            break
        if (cur / ".git").exists():
            return True
        if cur == cur.parent:
            break
    return False


def worktree_base(repo_top: str | Path) -> str:
    """Revision to branch a task worktree from, avoiding branching off another `ab/*` branch."""
    forced = os.environ.get("AB_WORKTREE_BASE", "").strip()
    if forced:
        rc, _ = _git_stdout(repo_top, "rev-parse", "--verify", "-q", f"{forced}^{{commit}}")
        if rc == 0:
            return forced
    rc, cur = _git_stdout(repo_top, "symbolic-ref", "-q", "--short", "HEAD")
    if rc == 0 and cur.startswith("ab/"):
        for candidate in ("main", "master"):
            brc, _ = _git_stdout(repo_top, "rev-parse", "--verify", "-q", f"refs/heads/{candidate}")
            if brc == 0:
                return candidate
    return "HEAD"


def _path_open_by_any_process(path: str | Path) -> bool:
    """True when any live process holds `path` open according to `/proc/<pid>/fd`."""
    target = os.path.realpath(path)
    try:
        pids = os.listdir("/proc")
    except OSError:
        return False
    for pid in pids:
        if not pid.isdigit():
            continue
        fd_dir = f"/proc/{pid}/fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                if os.readlink(f"{fd_dir}/{fd}") == target:
                    return True
            except OSError:
                continue
    return False


def clear_stale_git_locks(wt: str | Path, now_ts: float | None = None) -> list[dict[str, Any]]:
    """Remove provably dead 0-byte git lock files older than `GIT_LOCK_MIN_AGE_S` in a worktree."""
    ref_ts = time.time() if now_ts is None else float(now_ts)
    rc, gd_raw = _git_stdout(wt, "rev-parse", "--absolute-git-dir")
    if rc != 0 or not gd_raw:
        return []
    gd = Path(gd_raw)
    out: list[dict[str, Any]] = []
    for name in GIT_LOCK_NAMES:
        lock_file = gd / name
        try:
            st = lock_file.stat()
        except OSError:
            continue
        reason = ""
        if st.st_size:
            reason = f"not empty ({st.st_size} bytes)"
        elif ref_ts - st.st_mtime < GIT_LOCK_MIN_AGE_S:
            reason = f"younger than {GIT_LOCK_MIN_AGE_S}s"
        elif _path_open_by_any_process(lock_file):
            reason = "held open by a live process"
        removed = False
        if not reason:
            try:
                lock_file.unlink()
                removed = True
            except OSError as exc:
                reason = f"unlink failed: {exc}"
        out.append({"file": name, "mtime": st.st_mtime, "removed": removed, "reason": reason})
    return out


def make_worktree(
    task_id: str,
    workdir: str | Path,
    *,
    home: Path | str | None = None,
) -> tuple[str, str, str] | None:
    """Create or attach `$AB_HOME/worktrees/<task_id>` on branch `ab/<task_id>`; return `(wt_path, branch, repo_top)` or None."""
    if not workdir or not is_git_dir(workdir):
        return None
    rc, repo_top = _git_stdout(workdir, "rev-parse", "--show-toplevel")
    if rc != 0 or not repo_top:
        return None
    wt = db.ab_home(home) / "worktrees" / task_id
    branch = f"ab/{task_id}"
    if not wt.exists():
        wt.parent.mkdir(parents=True, exist_ok=True)
        base = worktree_base(repo_top)
        rc_add, _ = _run_git(repo_top, "worktree", "add", "-b", branch, str(wt), base, timeout=120)
        if rc_add != 0:
            # Reuse existing branch from a prior attempt if present.
            rc_reuse, _ = _run_git(repo_top, "worktree", "add", str(wt), branch, timeout=120)
            if rc_reuse != 0:
                return None
    clear_stale_git_locks(wt)
    return str(wt), branch, repo_top


def default_branch(repo: str | Path) -> str:
    """Resolve the repository's mainline branch (`origin/HEAD`, `main`, `master`, or current branch)."""
    rc, origin_head = _git_stdout(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    candidates = [origin_head.split("/", 1)[1]] if rc == 0 and "/" in origin_head else []
    for name in [*candidates, "main", "master"]:
        brc, _ = _git_stdout(repo, "rev-parse", "--verify", "-q", f"refs/heads/{name}")
        if brc == 0:
            return name
    rc, head = _git_stdout(repo, "rev-parse", "--abbrev-ref", "HEAD")
    return head if rc == 0 and head != "HEAD" else "HEAD"


def check_branch(repo: str | Path, branch: str, default: str | None = None) -> dict[str, Any] | None:
    """Return None when `branch` is merged into `default`, `{'missing': True}` if gone, else ahead count + subject."""
    base = default or default_branch(repo)
    if _git_stdout(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}")[0] != 0:
        return {"missing": True}
    if _git_stdout(repo, "merge-base", "--is-ancestor", branch, base)[0] == 0:
        return None
    _, count_s = _git_stdout(repo, "rev-list", "--count", f"{base}..{branch}")
    _, subject = _git_stdout(repo, "log", "-1", "--format=%s", branch)
    return {"ahead": int(count_s) if count_s.isdigit() else 0, "subject": subject}


def _git_merge(repo: str | Path, branch: str) -> tuple[bool, str, list[str]]:
    rc, text = _run_git(repo, "merge", "--no-edit", branch, timeout=120)
    if rc == 0:
        return True, text, []
    files: list[str] = []
    grab = False
    for line in text.splitlines():
        if re.search(r"(local changes to the following files|untracked working tree files) would be overwritten", line):
            grab = True
        elif grab and line.startswith(("\t", " ")) and line.strip():
            files.append(line.strip())
        elif grab:
            grab = False
    return False, text, files


def _git_push(repo: str | Path) -> tuple[bool, str]:
    rc, branch = _git_stdout(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if rc != 0 or not branch:
        return False, branch or "could not determine current branch"
    prc, pmsg = _run_git(repo, "push", "-q", "origin", branch, timeout=120)
    return prc == 0, pmsg or f"pushed {branch}"


def merge_task(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    branch: str | None = None,
    into: str | Path | None = None,
    push: bool = False,
) -> dict[str, Any]:
    """Merge a task's worktree branch into `into` (or project/task workdir), optionally pushing to origin."""
    task = db.get_task(conn, task_id)
    if task is None:
        raise KeyError(f"task not found: {task_id!r}")
    br = branch or task.worktree_branch or str(task.labels.get("worktree_branch") or "") or f"ab/{task.id}"
    repo = str(into or task.workdir or "")
    if not repo:
        proj = db.get_project(conn, task.project)
        repo = proj.workdir if proj else ""
    if not repo:
        raise ValueError("no checkout to merge into: pass into=DIR or set project/task workdir")

    ok, msg, overlap = _git_merge(repo, br)
    pushed: bool | None = None
    push_msg: str | None = None
    want_push = bool(push or config.get_cfg(conn, "merge_push"))
    if ok and want_push:
        pushed, push_msg = _git_push(repo)

    if ok:
        db.emit_event(
            conn,
            "runtime",
            "task_merged",
            {"branch": br, "into": repo, "pushed": pushed, "push": push_msg},
            project=task.project,
            goal_id=task.goal_id,
            task_id=task.id,
        )

    return {
        "id": task.id,
        "task_id": task.id,
        "branch": br,
        "into": repo,
        "merged": ok,
        "overlap": overlap,
        "git": msg,
        "pushed": pushed,
        "push": push_msg,
    }


def _worktree_repo(wt_path: Path) -> str | None:
    rc, common = _git_stdout(wt_path, "rev-parse", "--git-common-dir")
    if rc != 0 or not common:
        return None
    p = Path(common)
    if not p.is_absolute():
        p = (wt_path / p).resolve()
    return str(p.parent) if p.name == ".git" else str(p)


def _dir_bytes(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(path, onerror=lambda _: None):
        for fname in files:
            try:
                total += os.lstat(os.path.join(root, fname)).st_size
            except OSError:
                pass
    return total


def prune_worktrees(
    conn: sqlite3.Connection,
    *,
    apply: bool = False,
    include_unmerged: bool = False,
    project: str | None = None,
    home: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Inspect or remove clean finished-task worktrees under `$AB_HOME/worktrees`.

    Never touches `open` or `claimed` tasks, dirty worktrees, or unmerged branches (unless `include_unmerged=True`).
    """
    wt_root = db.ab_home(home) / "worktrees"
    if not wt_root.is_dir():
        return []

    tasks = {t.id: t for t in db.list_tasks(conn, limit=100000)}
    default_cache: dict[str, str] = {}
    repos_to_prune: set[str] = set()
    results: list[dict[str, Any]] = []

    for entry in sorted(wt_root.iterdir()):
        if not entry.is_dir():
            continue
        tid = entry.name
        task = tasks.get(tid)
        if project is not None and (task is None or task.project != project):
            continue
        status = task.status if task is not None else "missing"
        if task is not None and task.status in ("open", "claimed"):
            results.append({
                "task_id": tid,
                "path": str(entry),
                "status": status,
                "action": "skipped_active",
                "bytes": 0,
            })
            continue

        branch = (
            (task.worktree_branch if task else None)
            or (str(task.labels.get("worktree_branch") or "") if task else "")
            or f"ab/{tid}"
        )
        repo = _worktree_repo(entry)
        if not repo and task is not None:
            repo = task.workdir
            if not repo:
                proj = db.get_project(conn, task.project)
                repo = proj.workdir if proj else None

        rc_st, st_out = _git_stdout(entry, "status", "--porcelain")
        if rc_st == 0 and st_out:
            results.append({
                "task_id": tid,
                "path": str(entry),
                "branch": branch,
                "repo": repo,
                "status": status,
                "action": "skipped_dirty",
                "bytes": 0,
            })
            continue

        if repo and os.path.isdir(repo) and not include_unmerged:
            if repo not in default_cache:
                default_cache[repo] = default_branch(repo)
            chk = check_branch(repo, branch, default_cache[repo])
            if chk and not chk.get("missing") and chk.get("ahead", 0) > 0:
                results.append({
                    "task_id": tid,
                    "path": str(entry),
                    "branch": branch,
                    "repo": repo,
                    "status": status,
                    "action": "skipped_unmerged",
                    "ahead": chk["ahead"],
                    "bytes": 0,
                })
                continue

        sz = _dir_bytes(entry)
        if not apply:
            results.append({
                "task_id": tid,
                "path": str(entry),
                "branch": branch,
                "repo": repo,
                "status": status,
                "action": "would_remove",
                "bytes": sz,
            })
            continue

        removed = False
        err_msg = ""
        if repo and os.path.isdir(repo):
            rc_rm, rm_out = _run_git(repo, "worktree", "remove", "--force", str(entry), timeout=60)
            removed = rc_rm == 0
            if not removed:
                err_msg = rm_out
            repos_to_prune.add(repo)
        if not removed and entry.exists():
            try:
                shutil.rmtree(entry)
                removed = True
                err_msg = ""
            except OSError as exc:
                err_msg = str(exc)
        if removed and repo and os.path.isdir(repo):
            # Safe delete (`-d`): only removes the branch if fully merged.
            _run_git(repo, "branch", "-d", branch, timeout=15)

        results.append({
            "task_id": tid,
            "path": str(entry),
            "branch": branch,
            "repo": repo,
            "status": status,
            "action": "removed" if removed else "error",
            "bytes": sz if removed else 0,
            **({"error": err_msg} if err_msg and not removed else {}),
        })

    if apply:
        for repo in sorted(repos_to_prune):
            _run_git(repo, "worktree", "prune", timeout=30)

    return results
