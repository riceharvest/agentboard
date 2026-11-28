"""Tests for AgentBoard v2 runtime package: worktree, resources, verify, selfheal, and runner."""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest

from agentboard.core import config, db
from agentboard.runtime import resources, runner, selfheal, verify, worktree


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test User")
    (path / "README.md").write_text("init\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "initial commit")
    return path


def _make_fake_harness_script(tmp_path: Path, name: str = "fake_agent.py") -> Path:
    script = tmp_path / name
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys, time\n"
        "mode = os.environ.get('FAKE_MODE', 'ok')\n"
        "if mode == 'sleep':\n"
        "    time.sleep(float(os.environ.get('FAKE_SLEEP', '10')))\n"
        "    sys.exit(0)\n"
        "if mode == 'fail':\n"
        "    print(json.dumps({'ok': False, 'error': 'boom'}))\n"
        "    sys.exit(1)\n"
        "if mode == 'verify_fix':\n"
        "    flag = os.environ.get('FAKE_FLAG_FILE', '')\n"
        "    cnt_file = os.environ.get('FAKE_COUNT_FILE', '')\n"
        "    n = 0\n"
        "    if cnt_file and os.path.exists(cnt_file):\n"
        "        n = int(open(cnt_file).read().strip() or '0')\n"
        "    n += 1\n"
        "    if cnt_file:\n"
        "        open(cnt_file, 'w').write(str(n))\n"
        "    if n >= 2 and flag:\n"
        "        open(flag, 'w').write('fixed')\n"
        "    print(json.dumps({'ok': True, 'text': f'attempt {n}', 'input': 10, 'output': 5}))\n"
        "    sys.exit(0)\n"
        "print(json.dumps({'ok': True, 'text': os.environ.get('FAKE_TEXT', 'completed cleanly'), 'input': 12, 'output': 8}))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _install_fake_siblings(
    monkeypatch: pytest.MonkeyPatch,
    script_path: Path,
    *,
    wake_state: dict[str, Any] | None = None,
    overseer_calls: list[dict[str, Any]] | None = None,
    idle_signal: str = "out",
) -> None:
    """Register lightweight fake harnesses/routing/overseer packages for isolated runtime tests."""
    # Fake harnesses
    harnesses_pkg = types.ModuleType("agentboard.harnesses")
    registry_mod = types.ModuleType("agentboard.harnesses.registry")
    managed_mod = types.ModuleType("agentboard.harnesses.managed")

    class _FakeResult:
        def __init__(self, ok: bool, text: str = "", error: str = "", error_kind: str | None = None, input: int = 0, output: int = 0) -> None:
            self.ok = ok
            self.text = text
            self.session_id = "fake-sess"
            self.model = "fake-model"
            self.input = input
            self.output = output
            self.cache_read = 0
            self.cache_write = 0
            self.reasoning = 0
            self.cost_usd = 0.0
            self.error_kind = error_kind
            self.error = error
            self.reset_at = None

    class _FakeAdapter:
        name = "fake"

        def __init__(self, sig: str) -> None:
            self.idle_signal = sig

        def build(self, prompt: str, cand: Any, ep: Any = None, extra: Any = ()) -> tuple[list[str], dict[str, str]]:
            return [str(script_path), prompt], {}

        def parse(self, rc: int, out: str, err: str) -> _FakeResult:
            for line in reversed(out.splitlines()):
                line = line.strip()
                if line.startswith("{"):
                    try:
                        doc = json.loads(line)
                        return _FakeResult(
                            ok=bool(doc.get("ok")) and rc == 0,
                            text=str(doc.get("text") or ""),
                            error=str(doc.get("error") or ""),
                            error_kind=doc.get("error_kind"),
                            input=int(doc.get("input") or 0),
                            output=int(doc.get("output") or 0),
                        )
                    except ValueError:
                        pass
            return _FakeResult(ok=(rc == 0), text=out.strip(), error=err.strip() or f"exit {rc}", error_kind=None if rc == 0 else "failed")

        def probe(self, view: Any) -> dict[str, Any] | None:
            return None

    adapter = _FakeAdapter(idle_signal)

    def get_adapter(h: str) -> Any:
        return adapter if h in ("fake", "claude") else None

    def parse_spec(s: str) -> Any:
        h, _, m = s.partition(":")
        return types.SimpleNamespace(harness=h, model=m or "fake-model", effort=None, endpoint=None, provider=None)

    def get_endpoint(conn: Any, name: str) -> Any:
        return None

    def extra_args_for(conn: Any, h: str) -> list[str]:
        return []

    class _FakeLifecycle:
        def __init__(self, conn: Any, log: Any) -> None:
            self.conn = conn

        def tick(self, children: Any) -> None:
            return None

        def gate(self, ep: str, children: Any) -> None:
            return None

        def stop_all(self, reason: str = "") -> None:
            return None

    registry_mod.get_adapter = get_adapter  # type: ignore[attr-defined]
    registry_mod.parse_spec = parse_spec  # type: ignore[attr-defined]
    registry_mod.get_endpoint = get_endpoint  # type: ignore[attr-defined]
    registry_mod.extra_args_for = extra_args_for  # type: ignore[attr-defined]
    managed_mod.Lifecycle = _FakeLifecycle  # type: ignore[attr-defined]
    harnesses_pkg.registry = registry_mod  # type: ignore[attr-defined]
    harnesses_pkg.managed = managed_mod  # type: ignore[attr-defined]

    # Fake routing
    routing_pkg = types.ModuleType("agentboard.routing")
    router_mod = types.ModuleType("agentboard.routing.router")
    quota_mod = types.ModuleType("agentboard.routing.quota")
    priors_mod = types.ModuleType("agentboard.routing.priors")

    def select_route(conn: Any, task: Any, project: Any = None, *, exclude_families: Any = ()) -> tuple[Any, str | None]:
        for r in db.list_routes(conn, enabled_only=True):
            if r.harness not in exclude_families:
                return r, None
        return None, "no route"

    router_mod.select_route = select_route  # type: ignore[attr-defined]
    router_mod.record_outcome = lambda *a, **kw: None  # type: ignore[attr-defined]
    router_mod.refresh_route_stats = lambda conn: {}  # type: ignore[attr-defined]
    quota_mod.harvest = lambda conn: 0  # type: ignore[attr-defined]
    quota_mod.refresh_plan = lambda conn: None  # type: ignore[attr-defined]
    quota_mod.pacer_tick = lambda conn: None  # type: ignore[attr-defined]
    quota_mod.pacer_on_spawn = lambda conn, bucket: None  # type: ignore[attr-defined]
    quota_mod.pacer_on_limit = lambda conn, bucket: None  # type: ignore[attr-defined]
    quota_mod.record_run_usage = lambda *a, **kw: None  # type: ignore[attr-defined]
    priors_mod.refresh_priors = lambda conn: 0  # type: ignore[attr-defined]
    priors_mod.get_priors_for = lambda conn, project, task_type: []  # type: ignore[attr-defined]
    routing_pkg.router = router_mod  # type: ignore[attr-defined]
    routing_pkg.quota = quota_mod  # type: ignore[attr-defined]
    routing_pkg.priors = priors_mod  # type: ignore[attr-defined]

    # Fake overseer
    overseer_pkg = types.ModuleType("agentboard.overseer")
    wake_mod = types.ModuleType("agentboard.overseer.wake")
    engine_mod = types.ModuleType("agentboard.overseer.engine")

    wstate = wake_state if wake_state is not None else {"wake": False}
    calls = overseer_calls if overseer_calls is not None else []

    def evaluate_wake(conn: Any, *, commit: bool = True) -> dict[str, Any]:
        if wstate.get("wake"):
            res = dict(wstate)
            if commit:
                wstate["wake"] = False
            return res
        return {"wake": False, "level": None, "reasons": [], "project": None, "goal_id": None, "scope": "overseer"}

    def run_overseer_turn(conn: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append({"kwargs": kwargs, "db_ok": conn is not None})
        db.post_message(conn, kwargs.get("scope") or "overseer", "overseer", "overseer", "Acknowledged.")
        return {"ok": True}

    wake_mod.evaluate_wake = evaluate_wake  # type: ignore[attr-defined]
    engine_mod.run_overseer_turn = run_overseer_turn  # type: ignore[attr-defined]
    overseer_pkg.wake = wake_mod  # type: ignore[attr-defined]
    overseer_pkg.engine = engine_mod  # type: ignore[attr-defined]

    for mod_name, mod in (
        ("agentboard.harnesses", harnesses_pkg),
        ("agentboard.harnesses.registry", registry_mod),
        ("agentboard.harnesses.managed", managed_mod),
        ("agentboard.routing", routing_pkg),
        ("agentboard.routing.router", router_mod),
        ("agentboard.routing.quota", quota_mod),
        ("agentboard.routing.priors", priors_mod),
        ("agentboard.overseer", overseer_pkg),
        ("agentboard.overseer.wake", wake_mod),
        ("agentboard.overseer.engine", engine_mod),
    ):
        monkeypatch.setitem(sys.modules, mod_name, mod)


def test_worktree_create_merge_and_prune(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ab_home = tmp_path / "ab_home"
    monkeypatch.setenv("AB_HOME", str(ab_home))
    repo = _init_git_repo(tmp_path / "repo")

    assert worktree.is_git_dir(repo) is True
    assert worktree.is_git_dir(tmp_path / "not_a_repo") is False
    assert worktree.worktree_base(repo) == "HEAD"

    conn = db.connect()
    try:
        db.create_project(conn, "demo", workdir=str(repo))
        task = db.create_task(conn, "demo", "Add feature", workdir=str(repo))

        wt_info = worktree.make_worktree(task.id, repo, home=ab_home)
        assert wt_info is not None
        wt_path, branch, repo_top = wt_info
        assert branch == f"ab/{task.id}"
        assert Path(wt_path).is_dir()
        assert Path(repo_top).resolve() == repo.resolve()

        # Verify worktree_base avoids branching off ab/*
        _git(repo, "checkout", "-b", "ab/other")
        assert worktree.worktree_base(repo) == "main"
        _git(repo, "checkout", "main")
        _git(repo, "branch", "-D", "ab/other")

        # Stale git lock cleanup: 0-byte lock older than 60s is removed
        git_dir = Path(_git(Path(wt_path), "rev-parse", "--absolute-git-dir"))
        stale_lock = git_dir / "index.lock"
        stale_lock.write_bytes(b"")
        old_ts = time.time() - 120
        os.utime(stale_lock, (old_ts, old_ts))
        lock_res = worktree.clear_stale_git_locks(wt_path)
        assert any(r["file"] == "index.lock" and r["removed"] for r in lock_res)
        assert not stale_lock.exists()

        # Commit change in worktree
        (Path(wt_path) / "feature.txt").write_text("hello worktree\n", encoding="utf-8")
        _git(Path(wt_path), "add", "feature.txt")
        _git(Path(wt_path), "commit", "-m", "add feature")

        # Active (open) task is never pruned
        dry_active = worktree.prune_worktrees(conn, apply=False, home=ab_home)
        assert any(r["task_id"] == task.id and r["action"] == "skipped_active" for r in dry_active)

        # Done but unmerged is skipped unless include_unmerged=True
        db.update_task(conn, task.id, status="done", worktree_branch=branch)
        unmerged_res = worktree.prune_worktrees(conn, apply=True, home=ab_home)
        assert any(r["task_id"] == task.id and r["action"] == "skipped_unmerged" for r in unmerged_res)
        assert Path(wt_path).exists()

        # Merge task branch into main
        merge_res = worktree.merge_task(conn, task.id)
        assert merge_res["merged"] is True
        assert (repo / "feature.txt").read_text(encoding="utf-8") == "hello worktree\n"

        # Dry-run prune reports would_remove; apply=True removes worktree cleanly
        dry_merged = worktree.prune_worktrees(conn, apply=False, home=ab_home)
        assert any(r["task_id"] == task.id and r["action"] == "would_remove" for r in dry_merged)
        applied = worktree.prune_worktrees(conn, apply=True, home=ab_home)
        assert any(r["task_id"] == task.id and r["action"] == "removed" for r in applied)
        assert not Path(wt_path).exists()
    finally:
        conn.close()


def test_prelaunch_resource_holding_prevents_park_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ab_home = tmp_path / "ab_home"
    monkeypatch.setenv("AB_HOME", str(ab_home))
    lock_file = tmp_path / "gpu.lock"
    lock_file.write_text("", encoding="utf-8")

    conn = db.connect()
    try:
        config.set_cfg(conn, "resources", {"gpu": 1})
        config.set_cfg(conn, "resource_locks", {"gpu": str(lock_file)})
        config.set_cfg(conn, "min_free_gib", 0.0)
        db.create_project(conn, "demo", workdir=str(tmp_path))
        db.upsert_route(conn, "fake:m1", "fake", model="m1", bucket="fake")

        t1 = db.create_task(conn, "demo", "GPU job 1", cmd="echo job1", resources=["gpu"])
        t2 = db.create_task(conn, "demo", "GPU job 2", cmd="echo job2", resources=["gpu"])

        # Hold OS flock externally: BOTH tasks must be held pre-launch without claiming or parking.
        fd = os.open(str(lock_file), os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            r = runner.Runner(conn)
            r.fill(4)

            assert db.get_task(conn, t1.id).status == "open"
            assert db.get_task(conn, t2.id).status == "open"
            assert t1.id in r.gates and "resource:gpu" in r.gates[t1.id]
            assert t2.id in r.gates and "resource:gpu" in r.gates[t2.id]
            assert len(db.list_runs(conn)) == 0  # Zero wasted spawn/park runs!

            rep = resources.resources_report(conn)
            gpu_rep = next(item for item in rep if item["name"] == "gpu")
            assert gpu_rep["lock_held"] is True
            assert gpu_rep["available"] == 0
            assert gpu_rep["status"] == "ok"
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        # Once flock is released, t1 claims (1/1) and t2 stays held pre-launch on capacity.
        r = runner.Runner(conn)
        r.fill(4)
        assert db.get_task(conn, t1.id).status == "claimed"
        assert db.get_task(conn, t2.id).status == "open"
        assert t2.id in r.gates and "resource:gpu 1/1" in r.gates[t2.id]

        # Wait for t1 cmd to finish and poll it.
        for _ in range(40):
            r.poll_children()
            if not r.children:
                break
            time.sleep(0.05)
        assert db.get_task(conn, t1.id).status == "done"

        # Now t2 can launch cleanly.
        r.fill(4)
        assert db.get_task(conn, t2.id).status == "claimed"
        for _ in range(40):
            r.poll_children()
            if not r.children:
                break
            time.sleep(0.05)
        assert db.get_task(conn, t2.id).status == "done"

        # Safe no-op for reap_orphan_locks when disabled
        assert resources.reap_orphan_locks(conn) == []
    finally:
        conn.close()


def test_verify_reject_and_accept_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ab_home = tmp_path / "ab_home"
    monkeypatch.setenv("AB_HOME", str(ab_home))
    script = _make_fake_harness_script(tmp_path)
    _install_fake_siblings(monkeypatch, script)

    flag_file = tmp_path / "verified.flag"
    count_file = tmp_path / "attempt_count.txt"
    monkeypatch.setenv("FAKE_MODE", "verify_fix")
    monkeypatch.setenv("FAKE_FLAG_FILE", str(flag_file))
    monkeypatch.setenv("FAKE_COUNT_FILE", str(count_file))

    ok_v, msg_v = verify.check_verdict("**PASS**: all checks green", ["PASS", "WEAKER", "FAIL"])
    assert ok_v is True and msg_v == "PASS"
    bad_v, _ = verify.check_verdict("looks good", ["PASS", "FAIL"])
    assert bad_v is False

    conn = db.connect()
    try:
        config.set_cfg(conn, "min_free_gib", 0.0)
        config.set_cfg(conn, "verify_rounds", 2)
        db.create_project(conn, "demo", workdir=str(tmp_path))
        db.upsert_route(conn, "fake:m1", "fake", model="m1", bucket="fake")
        task = db.create_task(
            conn,
            "demo",
            "Task with verify",
            workdir=str(tmp_path),
            verify=f"test -f {flag_file}",
        )

        r = runner.Runner(conn)
        # Round 1: flag file missing -> verify fails, task reopens without burning attempt.
        r.fill(2)
        for _ in range(40):
            r.poll_children()
            if not r.children:
                break
            time.sleep(0.05)

        after_r1 = db.get_task(conn, task.id)
        assert after_r1 is not None
        assert after_r1.status == "open"
        assert after_r1.attempts == 0
        runs_r1 = db.list_runs(conn, task_id=task.id)
        assert len(runs_r1) == 1 and runs_r1[0].outcome == "verify_failed"

        # Round 2: script creates flag file -> verify passes -> task marked done!
        r.fill(2)
        for _ in range(40):
            r.poll_children()
            if not r.children:
                break
            time.sleep(0.05)

        after_r2 = db.get_task(conn, task.id)
        assert after_r2 is not None
        assert after_r2.status == "done"
        runs_r2 = db.list_runs(conn, task_id=task.id)
        assert len(runs_r2) == 2
        assert runs_r2[0].outcome == "done_auto"
    finally:
        conn.close()


def test_command_card_0_75_fail_and_recurring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ab_home = tmp_path / "ab_home"
    monkeypatch.setenv("AB_HOME", str(ab_home))
    conn = db.connect()
    try:
        config.set_cfg(conn, "min_free_gib", 0.0)
        config.set_cfg(conn, "backoff", "0s")
        db.create_project(conn, "demo", workdir=str(tmp_path))

        t_ok = db.create_task(conn, "demo", "Recurring ok cmd", cmd="echo hello-ok", recur_every="30s")
        t_rel = db.create_task(conn, "demo", "Exit 75 cmd", cmd="echo busy-later; exit 75")
        t_fail = db.create_task(conn, "demo", "Failing cmd", cmd="echo bad-cmd; exit 2", max_attempts=2)

        r = runner.Runner(conn)
        r.fill(5)
        for _ in range(40):
            r.poll_children()
            if not r.children:
                break
            time.sleep(0.05)

        # Exit 0 + recur_every -> reopened with future not_before and attempts=0
        ok_after = db.get_task(conn, t_ok.id)
        assert ok_after is not None
        assert ok_after.status == "open"
        assert ok_after.result == "hello-ok"
        assert ok_after.not_before is not None and ok_after.not_before > db.now()
        assert ok_after.attempts == 0
        assert db.list_runs(conn, task_id=t_ok.id)[0].outcome == "done"

        # Exit 75 -> released without burning attempt
        rel_after = db.get_task(conn, t_rel.id)
        assert rel_after is not None
        assert rel_after.status == "open"
        assert rel_after.attempts == 0
        assert db.list_runs(conn, task_id=t_rel.id)[0].outcome == "released"

        # Non-zero fail -> burns attempt, then dies after max_attempts=2
        fail_1 = db.get_task(conn, t_fail.id)
        assert fail_1 is not None
        assert fail_1.status == "open" and fail_1.attempts == 1

        r.fill(5)
        for _ in range(40):
            r.poll_children()
            if not r.children:
                break
            time.sleep(0.05)
        fail_2 = db.get_task(conn, t_fail.id)
        assert fail_2 is not None
        assert fail_2.status == "dead" and fail_2.attempts == 2
    finally:
        conn.close()


def test_stall_watchdog_and_selfheal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ab_home = tmp_path / "ab_home"
    monkeypatch.setenv("AB_HOME", str(ab_home))
    script = _make_fake_harness_script(tmp_path)
    _install_fake_siblings(monkeypatch, script, idle_signal="out")
    monkeypatch.setenv("FAKE_MODE", "sleep")
    monkeypatch.setenv("FAKE_SLEEP", "15")

    conn = db.connect()
    try:
        config.set_cfg(conn, "min_free_gib", 0.0)
        config.set_cfg(conn, "stall_idle_after", "1s")
        db.create_project(conn, "demo", workdir=str(tmp_path))
        db.upsert_route(conn, "fake:m1", "fake", model="m1", bucket="fake")

        task = db.create_task(conn, "demo", "Silent worker", workdir=str(tmp_path))
        r = runner.Runner(conn)
        r.fill(2)
        assert len(r.children) == 1
        ch = next(iter(r.children.values()))

        # Push start time + output mtime back so idle threshold triggers immediately
        past = db.now() - 10.0
        ch.started = past
        if ch.out_path and os.path.exists(ch.out_path):
            os.utime(ch.out_path, (past, past))
        if ch.err_path and os.path.exists(ch.err_path):
            os.utime(ch.err_path, (past, past))

        r.poll_children()
        assert ch.kill_reason == "idle"
        for _ in range(40):
            r.poll_children()
            if not r.children:
                break
            time.sleep(0.05)

        after_first = db.get_task(conn, task.id)
        assert after_first is not None
        assert after_first.status == "open"
        assert after_first.attempts == 0  # Stall does not burn attempt
        assert db.list_runs(conn, task_id=task.id)[0].outcome == "idle"

        # Selfheal: expired lease & cycle detection
        expired_t = db.create_task(conn, "demo", "Stale lease", max_attempts=1)
        db.update_task(conn, expired_t.id, status="claimed", owner="dead#99", lease_until=db.now() - 30.0)
        cyc_a = db.create_task(conn, "demo", "Cycle A")
        cyc_b = db.create_task(conn, "demo", "Cycle B", deps=[cyc_a.id])
        with db.tx(conn):
            conn.execute("INSERT INTO deps(task_id, dep_id) VALUES(?, ?)", (cyc_a.id, cyc_b.id))

        heal = selfheal.selfheal_tick(conn, force=True)
        assert expired_t.id in heal["dead_tasks"]
        assert db.get_task(conn, expired_t.id).status == "dead"
        assert len(heal["cycles"]) >= 1
        assert (db.get_task(conn, cyc_a.id).hold_reason or "").startswith("dep_cycle:")
    finally:
        conn.close()


def test_runner_tick_dispatches_worker_and_wakes_overseer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ab_home = tmp_path / "ab_home"
    monkeypatch.setenv("AB_HOME", str(ab_home))
    script = _make_fake_harness_script(tmp_path)
    wake_state = {
        "wake": True,
        "level": "strong",
        "reasons": ["user_message"],
        "project": "demo",
        "goal_id": None,
        "scope": "project:demo",
    }
    overseer_calls: list[dict[str, Any]] = []
    _install_fake_siblings(monkeypatch, script, wake_state=wake_state, overseer_calls=overseer_calls)
    monkeypatch.setenv("FAKE_MODE", "ok")
    monkeypatch.setenv("FAKE_TEXT", "worker finished")

    conn = db.connect()
    try:
        config.set_cfg(conn, "min_free_gib", 0.0)
        db.create_project(conn, "demo", workdir=str(tmp_path))
        db.upsert_route(conn, "fake:m1", "fake", model="m1", bucket="fake")
        task = db.create_task(conn, "demo", "Implement widget", workdir=str(tmp_path))

        r = runner.Runner(conn)
        r.acquire(ab_home)
        try:
            # Second runner acquire on same AB_HOME must fail single-instance flock
            r2 = runner.Runner(conn)
            with pytest.raises(SystemExit):
                r2.acquire(ab_home)

            should_stop = r.tick()
            assert should_stop is False

            # Worker should be claimed and running
            assert db.get_task(conn, task.id).status == "claimed"

            # Wait for background Overseer thread and worker child
            for th in list(r.overseer_threads):
                th.join(timeout=3.0)
            assert len(overseer_calls) == 1
            assert overseer_calls[0]["kwargs"]["scope"] == "project:demo"
            msgs = db.list_messages(conn, scope="project:demo")
            assert any(m.role == "overseer" for m in msgs)

            for _ in range(40):
                r.poll_children()
                if not r.children:
                    break
                time.sleep(0.05)

            done_task = db.get_task(conn, task.id)
            assert done_task is not None
            assert done_task.status == "done"
            assert done_task.result == "worker finished"

            st = runner.runner_status(conn)
            assert st["running"] is True
            assert st["pid"] == os.getpid()
            assert "ExecStart=" in runner.service_text(ab_home)
        finally:
            r.release_lock()
    finally:
        conn.close()


def test_auto_worktree_on_busy_git_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ab_home = tmp_path / "ab_home"
    monkeypatch.setenv("AB_HOME", str(ab_home))
    repo = _init_git_repo(tmp_path / "repo")
    script = _make_fake_harness_script(tmp_path)
    _install_fake_siblings(monkeypatch, script)
    monkeypatch.setenv("FAKE_MODE", "sleep")
    monkeypatch.setenv("FAKE_SLEEP", "5")

    conn = db.connect()
    try:
        config.set_cfg(conn, "min_free_gib", 0.0)
        config.set_cfg(conn, "slots", 4)
        db.create_project(conn, "demo", workdir=str(repo))
        db.upsert_route(conn, "fake:m1", "fake", model="m1", bucket="fake")

        t1 = db.create_task(conn, "demo", "First git task", workdir=str(repo))
        t2 = db.create_task(conn, "demo", "Second git task", workdir=str(repo))

        r = runner.Runner(conn)
        r.fill(4)
        assert len(r.children) == 2

        c1 = db.get_task(conn, t1.id)
        c2 = db.get_task(conn, t2.id)
        assert c1 is not None and c2 is not None
        assert c1.worktree_branch is None
        assert c2.worktree_branch == f"ab/{t2.id}"
        assert (ab_home / "worktrees" / t2.id).is_dir()

        for ch in list(r.children.values()):
            r.kill(ch, "stopped", "test cleanup")
        for _ in range(40):
            r.poll_children()
            if not r.children:
                break
            time.sleep(0.05)
    finally:
        conn.close()


def test_wake_parked_file_path_and_until(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ab_home = tmp_path / "ab_home"
    monkeypatch.setenv("AB_HOME", str(ab_home))
    script = _make_fake_harness_script(tmp_path)
    _install_fake_siblings(monkeypatch, script)
    monkeypatch.setenv("FAKE_MODE", "ok")

    conn = db.connect()
    try:
        config.set_cfg(conn, "min_free_gib", 0.0)
        db.create_project(conn, "demo", workdir=str(tmp_path))
        db.upsert_route(conn, "fake:m1", "fake", model="m1", bucket="fake")

        watch_file = tmp_path / "ready.txt"
        w1 = tmp_path / "w1"
        w2 = tmp_path / "w2"
        w1.mkdir()
        w2.mkdir()
        t_file = db.create_task(conn, "demo", "Parked on path", workdir=str(w1))
        db.update_task(conn, t_file.id, park={"kind": "file", "path": str(watch_file), "note": "wait file", "at": db.now()})

        t_until = db.create_task(conn, "demo", "Parked on until", workdir=str(w2))
        future = db.now() + 300.0
        db.update_task(conn, t_until.id, park={"kind": "until", "until": future, "note": "wait until", "at": db.now()})

        r = runner.Runner(conn)
        # Neither parked task should wake or be launched yet.
        assert r.wake_parked() == []
        r.fill(4)
        assert len(r.children) == 0

        # Create the watched file (first tick records stat, second wakes since grace_s defaults to 0).
        watch_file.write_text("done\n", encoding="utf-8")
        assert r.wake_parked() == []
        woken_file = r.wake_parked()
        assert [tid for tid, _ in woken_file] == [t_file.id]

        # Move until into the past -> wakes t_until.
        db.update_task(conn, t_until.id, park={"kind": "until", "until": db.now() - 1.0, "note": "wait until", "at": db.now()})
        woken_until = r.wake_parked()
        assert [tid for tid, _ in woken_until] == [t_until.id]

        # Now fill launches both woken tasks.
        r.fill(4)
        assert len(r.children) == 2
        for _ in range(40):
            r.poll_children()
            if not r.children:
                break
            time.sleep(0.05)
        assert db.get_task(conn, t_file.id).status == "done"
        assert db.get_task(conn, t_until.id).status == "done"
    finally:
        conn.close()


def test_runner_background_overseer_suppresses_silent_replies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agentboard.overseer import engine as real_engine
    from agentboard.overseer import journal as real_journal

    ab_home = tmp_path / "ab_home"
    monkeypatch.setenv("AB_HOME", str(ab_home))
    script = _make_fake_harness_script(tmp_path)
    _install_fake_siblings(monkeypatch, script)
    monkeypatch.setenv("FAKE_MODE", "ok")
    monkeypatch.setenv("FAKE_TEXT", "[SILENT] Triaged verify failure cleanly.")

    # Use the real overseer engine + fake subprocess run for background wake
    monkeypatch.setitem(sys.modules, "agentboard.overseer.engine", real_engine)
    monkeypatch.setattr(sys.modules["agentboard.overseer"], "engine", real_engine, raising=False)
    monkeypatch.setattr(
        sys.modules["agentboard.routing.router"],
        "select_overseer_route",
        lambda c, level="strong": (db.list_routes(c, enabled_only=True)[0], None),
        raising=False,
    )
    monkeypatch.setattr(
        sys.modules["agentboard.harnesses.registry"],
        "bucket_for",
        lambda c, h, **kw: "fake",
        raising=False,
    )
    monkeypatch.setattr(
        real_engine.subprocess,
        "run",
        lambda argv, **kw: types.SimpleNamespace(returncode=0, stdout="[SILENT] Triaged verify failure cleanly.", stderr=""),
    )

    conn = db.connect()
    try:
        config.set_cfg(conn, "min_free_gib", 0.0)
        db.create_project(conn, "demo", workdir=str(tmp_path))
        db.upsert_route(conn, "fake:m1", "fake", model="m1", bucket="fake")
        g = db.create_goal(conn, "demo", "Keep clean")

        r = runner.Runner(conn)
        r.acquire(ab_home)
        try:
            launched = r._spawn_overseer_background({
                "wake": True,
                "level": "routine",
                "reasons": ["verify_failed:t_1234"],
                "project": "demo",
                "goal_id": g.id,
                "scope": f"goal:{g.id}",
            })
            assert launched is True
            for th in list(r.overseer_threads):
                th.join(timeout=3.0)

            assert db.list_messages(conn, scope=f"goal:{g.id}") == []
            entries = real_journal.recent_entries(conn, project="demo")
            assert len(entries) == 1
            assert entries[0]["summary"] == "Triaged verify failure cleanly."

            # Also verify finalize() on an adopted scope='overseer' child filters [SILENT]
            out_log = tmp_path / "overseer_adopted.out"
            out_log.write_text("[SILENT] Adopted turn quiet\n", encoding="utf-8")
            run_row = db.create_run(conn, task_id=None, scope="overseer", harness="fake", model="m1", bucket="fake")
            ch = runner.Child(
                run_id=int(run_row.id),
                task_id=None,
                owner="overseer#1",
                harness="fake",
                model="m1",
                bucket="fake",
                pid=999999,
                start=None,
                proc=None,
                timeout_s=60.0,
                workdir=str(tmp_path),
                out_path=str(out_log),
                err_path=None,
                started=db.now(),
                scope="overseer",
            )
            r.finalize(ch, 0)
            finished = db.get_run(conn, run_row.id)
            assert finished is not None
            assert finished.outcome == "done"
            assert finished.detail == "Adopted turn quiet"
            assert db.list_messages(conn, scope="overseer") == []
        finally:
            r.release_lock()
    finally:
        conn.close()
