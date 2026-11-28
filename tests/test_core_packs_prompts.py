"""Unit tests for AgentBoard v2 foundation packages: core, packs, prompts, and sanity."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from agentboard import _sanity
from agentboard.core import config, db, hygiene, models
from agentboard.packs import builtins, loader
from agentboard.prompts import composer


def test_sanity_recursive_scan_and_version(tmp_path: Path) -> None:
    pkg = tmp_path / "agentboard"
    nested = pkg / "core"
    nested.mkdir(parents=True)
    (pkg / "__init__.py").write_text('__version__ = "2.0.0"\n', encoding="utf-8")
    clean = nested / "ok.py"
    clean.write_text("x = 1\n", encoding="utf-8")
    assert _sanity.conflict_report(pkg) is None
    assert _sanity.syntax_problem(pkg) is None
    assert _sanity.unloadable_reason(pkg) is None

    bad_syntax = nested / "broken.py"
    bad_syntax.write_text("def broken(:\n", encoding="utf-8")
    prob = _sanity.syntax_problem(pkg)
    assert prob is not None and "core/broken.py" in prob

    conflict = nested / "merge.py"
    conflict.write_text("<<<<<<< HEAD\nx = 1\n=======\nx = 2\n>>>>>>> feat\n", encoding="utf-8")
    rep = _sanity.conflict_report(pkg)
    assert rep is not None and "core/merge.py:1" in rep
    reason = _sanity.unloadable_reason(pkg)
    assert reason is not None and "merge-conflict markers" in reason

    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [sys.executable, str(repo_root / "ab"), "--version"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "ab 2.0.0"


def test_db_schema_ro_tx_and_ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "ab_home"
    monkeypatch.setenv("AB_HOME", str(home))
    assert db.ab_home() == home
    assert db.db_path() == home / "agentboard.sqlite"

    assert db.connect_ro() is None

    conn = db.connect()
    try:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        expected = {
            "projects",
            "goals",
            "tasks",
            "deps",
            "messages",
            "runs",
            "routes",
            "usage",
            "events",
            "kv",
        }
        assert expected.issubset(tables)
        assert len(expected) == 10

        ro = db.connect_ro()
        assert ro is not None
        try:
            with pytest.raises(sqlite3.OperationalError):
                ro.execute("INSERT INTO kv(key, value) VALUES('k', '1')")
        finally:
            ro.close()

        gid = db.new_goal_id(conn)
        tid = db.new_task_id(conn)
        assert gid.startswith("g_") and len(gid) == 10
        assert tid.startswith("t_") and len(tid) == 10

        with db.tx(conn):
            db.kv_set(conn, "outer", 1)
            with pytest.raises(RuntimeError):
                with db.tx(conn):
                    db.kv_set(conn, "inner", 2)
                    raise RuntimeError("abort savepoint")
        assert db.kv_get(conn, "outer") == 1
        assert db.kv_get(conn, "inner") is None
    finally:
        conn.close()


def test_db_time_dur_and_code_version(tmp_path: Path) -> None:
    assert db.parse_dur("90s") == 90.0
    assert db.parse_dur("1h30m") == 5400.0
    assert db.parse_dur("2d") == 172800.0
    assert db.parse_dur("1w") == 604800.0
    assert db.parse_dur("") is None
    with pytest.raises(ValueError):
        db.parse_dur("3months")

    base = 1_700_000_000.0
    assert db.parse_time("now", base=base) == base
    assert db.parse_time("+10m", base=base) == base + 600.0
    assert db.parse_time("2026-01-02T03:04:05Z", base=base) > 0
    assert db.fmt_dur(45) == "45s"
    assert db.fmt_dur(300) == "5m"
    assert db.fmt_dur(7200) == "2.0h"
    assert db.fmt_ts(None) == "-"

    v1 = db.code_version()
    assert len(v1) == 12
    pkg = tmp_path / "pkg"
    (pkg / "sub").mkdir(parents=True)
    f = pkg / "sub" / "mod.py"
    f.write_text("a = 1\n", encoding="utf-8")
    h1 = db.code_version(pkg)
    f.write_text("a = 123456\n", encoding="utf-8")
    h2 = db.code_version(pkg)
    assert h1 != h2


def test_db_crud_deps_cycles_and_ready_tasks(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "agentboard.sqlite")
    try:
        proj = db.create_project(conn, "demo", workdir=str(tmp_path), cost_mode="eco")
        assert proj.name == "demo"
        assert proj.cost_mode == "eco"
        proj = db.update_project(conn, "demo", autonomy="balanced", allowed_routes=["claude:sonnet"])
        assert proj.autonomy == "balanced"
        assert proj.allowed_routes == ["claude:sonnet"]

        goal = db.create_goal(conn, "demo", "Ship\u200b feature", brief="Details\u202e here")
        assert goal.title == "Ship feature"
        assert goal.brief == "Details here"

        t1 = db.create_task(conn, "demo", "Step 1", goal_id=goal.id, key="s1")
        t1_dup = db.create_task(conn, "demo", "Step 1 again", goal_id=goal.id, key="s1")
        assert t1_dup.id == t1.id

        t2 = db.create_task(conn, "demo", "Step 2", goal_id=goal.id, deps=[t1.id], priority=5)
        t3 = db.create_task(conn, "demo", "Step 3", goal_id=goal.id, deps=[t2.id])

        assert db.would_cycle(conn, t1.id, t1.id) is True
        assert db.would_cycle(conn, t1.id, t3.id) is True
        assert db.would_cycle(conn, t3.id, t1.id) is False
        with pytest.raises(ValueError, match="cycle"):
            db.add_dep(conn, t1.id, t3.id)

        ready = db.ready_tasks(conn, project="demo")
        assert [t.id for t in ready] == [t1.id]

        db.update_task(conn, t1.id, status="done", result="ok")
        ready2 = db.ready_tasks(conn, project="demo")
        assert [t.id for t in ready2] == [t2.id]

        # Direct cyclic insertion detection via find_cycles
        with db.tx(conn):
            conn.execute("INSERT INTO deps(task_id, dep_id) VALUES(?, ?)", (t1.id, t3.id))
        cycles = db.find_cycles(conn)
        assert cycles and any(t1.id in c and t3.id in c for c in cycles)

        msg = db.post_message(conn, f"goal:{goal.id}", "user", "owner", "hello\u200b")
        assert msg.body == "hello"
        assert len(db.list_messages(conn, f"goal:{goal.id}")) == 1

        run = db.create_run(conn, task_id=t2.id, harness="claude", model="sonnet", route_key="claude:sonnet")
        done_run = db.finish_run(conn, run.id, exit_code=0, outcome="accepted", input=100, output=50, cost_usd=0.01)
        assert done_run.outcome == "accepted"
        assert done_run.cost_usd == pytest.approx(0.01)

        route = db.upsert_route(conn, "claude:sonnet", "claude", model="sonnet", bucket="claude", cost_rank=20)
        assert route.enabled is True
        degraded = db.update_route_health(conn, "claude:sonnet", health_state="cooldown", cooldown_reason="429")
        assert degraded.health_state == "cooldown"

        db.record_usage(conn, "claude", "u1", harness="claude", bucket="claude", model="sonnet", input=10, output=20, cost_usd=0.02)
        summary = db.sum_usage(conn, bucket="claude")
        assert summary["rows"] == 1 and summary["output"] == 20
        assert len(db.list_events(conn, project="demo")) >= 1
    finally:
        conn.close()


def test_config_essential_vs_advanced(tmp_path: Path) -> None:
    assert set(config.ESSENTIAL_KEYS).isdisjoint(set(config.ADVANCED_KEYS))
    assert "slots" in config.ESSENTIAL_KEYS
    assert "cost_mode" in config.ESSENTIAL_KEYS
    assert "home_cleanup_delay" in config.ADVANCED_KEYS
    assert "extra_args" in config.ADVANCED_KEYS

    conn = db.connect(tmp_path / "cfg.db")
    try:
        assert config.get_cfg(conn, "slots") == 2
        assert config.set_cfg(conn, "slots", "4") == 4
        assert config.set_cfg(conn, "auto_worktree", "false") is False
        assert config.set_cfg(conn, "resources", '{"gpu": 1}') == {"gpu": 1}
        assert config.set_cfg(conn, "timeout", "90m") == "90m"

        with pytest.raises(ValueError):
            config.set_cfg(conn, "cost_mode", "invalid_mode")
        with pytest.raises(ValueError):
            config.set_cfg(conn, "timeout", "bogus")
        with pytest.raises(KeyError):
            config.get_cfg(conn, "nonexistent_key")

        ess = config.essential_cfg(conn)
        adv = config.advanced_cfg(conn)
        assert set(ess) == set(config.ESSENTIAL_KEYS)
        assert set(adv) == set(config.ADVANCED_KEYS)

        assert config.unset_cfg(conn, "slots") is True
        assert config.get_cfg(conn, "slots") == 2
    finally:
        conn.close()


def test_hygiene_strip_env_and_shell() -> None:
    raw = "safe\u200btext\u202ehidden\U000e0001 \U0001f469\u200d\U0001f4bb"
    cleaned, count = hygiene.strip_text(raw)
    assert count == 3
    assert cleaned == "safetexthidden \U0001f469\u200d\U0001f4bb"  # ZWJ preserved

    base = {
        "PATH": "/usr/bin",
        "CLAUDECODE": "1",
        "AB_TASK": "t_old",
        "BASH_ENV": "/tmp/stale.sh",
        "CUSTOM_KEEP": "yes",
    }
    env = hygiene.sanitize_env(base, extra_strip=["CUSTOM_KEEP"], overrides={"AB_TASK": "t_new"})
    assert "CLAUDECODE" not in env
    assert "BASH_ENV" not in env
    assert "CUSTOM_KEEP" not in env
    assert env["AB_TASK"] == "t_new"
    assert env["PATH"] == "/usr/bin"

    cmd = hygiene.shell_join(["ab", "task", "note", "t_1", "hello world; rm -rf /"])
    assert "'hello world; rm -rf /'" in cmd
    exp = hygiene.env_export_line({"B": "two words", "A": "1"})
    assert exp == "export A=1 B='two words'"


def test_packs_builtins_and_loader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    names = [spec.name for spec in builtins.list_task_types()]
    assert names == ["plan", "code", "research", "review", "release", "cmd"]
    assert builtins.get_task_type("cmd").kind == "cmd"
    assert builtins.get_task_type("code").review_recommended is True

    toml_sample = """
# Comment
[pack]
name = "python-service"
version = "1.2.0"
description = "Service rules"

rules = [
  "Run pytest before done",
  "Keep functions modular",
]

[task_types.code]
instructions = "Type-annotate public functions."

[extra]
inline = { retries = 2, strict = true }
"""
    parsed_std = loader.parse_toml(toml_sample)
    parsed_fb = loader._parse_toml_fallback(toml_sample)
    assert parsed_fb == parsed_std
    assert parsed_fb["pack"]["name"] == "python-service"
    assert parsed_fb["extra"]["inline"] == {"retries": 2, "strict": True}

    proj_dir = tmp_path / "myproj"
    pack_dir = proj_dir / ".ab"
    (pack_dir / "templates").mkdir(parents=True)
    (pack_dir / "hooks").mkdir(parents=True)
    (pack_dir / "pack.toml").write_text(toml_sample, encoding="utf-8")
    (pack_dir / "templates" / "code.md").write_text("Template for code tasks.", encoding="utf-8")
    (pack_dir / "hooks" / "pre_done.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (proj_dir / "AGENTS.md").write_text("Follow PEP 8.", encoding="utf-8")
    (pack_dir / "instructions.md").write_text("Keep modules small.", encoding="utf-8")

    pack = loader.load_pack(project_workdir=proj_dir)
    assert pack is not None
    assert pack.name == "python-service"
    assert pack.rules == ["Run pytest before done", "Keep functions modular"]
    assert "code" in pack.templates
    assert "pre_done" in pack.hooks
    proj_inst = loader.discover_project_instructions(proj_dir)
    assert "Follow PEP 8." in proj_inst
    assert "Keep modules small." in proj_inst

    home = tmp_path / "ab_home"
    installed_dir = home / "packs" / "web-app"
    installed_dir.mkdir(parents=True)
    (installed_dir / "pack.toml").write_text('[pack]\nname = "web-app"\n', encoding="utf-8")
    monkeypatch.setenv("AB_HOME", str(home))
    installed = loader.list_installed_packs()
    assert [p.name for p in installed] == ["web-app"]
    assert loader.load_pack("web-app") is not None


def test_prompts_layered_composition(tmp_path: Path) -> None:
    proj = models.Project(name="app", workdir=str(tmp_path), description="Demo app", instructions="Keep API stable.")
    pack = loader.Pack(
        name="py",
        rules=["Run unit tests"],
        task_types={"code": {"instructions": "Use dataclasses."}},
        templates={"code": "Check edge cases."},
    )
    t_a = models.Task(id="t_11111111", project="app", title="Implement parser", body="Parse JSON.", type="code")
    t_b = models.Task(id="t_22222222", project="app", title="Implement writer", body="Write JSON.", type="code")

    p_a = composer.compose_worker_prompt(
        t_a,
        project=proj,
        pack=pack,
        project_agents_md="Always run pytest.",
        priors=["Avoid bare except."],
        dep_results=[{"id": "t_00000000", "status": "done", "title": "Spec", "result": "Schema ready"}],
        resume_context={"attempt": 2, "note": "previous timed out"},
        verify_feedback="AssertionError in test_parse",
        worktree_info={"path": "/tmp/wt_1", "branch": "ab/t_11111111", "repo_root": str(tmp_path)},
        run_id=7,
        actor="claude#7",
    )
    p_b = composer.compose_worker_prompt(t_b, project=proj, pack=pack, project_agents_md="Always run pytest.")

    base_worker = composer.load_prompt_template("worker")
    assert p_a.startswith(base_worker)
    assert p_b.startswith(base_worker)
    assert p_a.index("## Project Context") < p_a.index("## THIS RUN")
    assert "ab task done" in p_a
    assert "Use dataclasses." in p_a
    assert "Avoid bare except." in p_a
    assert "AssertionError in test_parse" in p_a
    assert "ab/t_11111111" in p_a

    overseer_prompt = composer.compose_overseer_prompt(
        "2 active tasks, $0.12 spent",
        project=proj,
        goal=models.Goal(id="g_12345678", project="app", title="Add auth", brief="JWT auth"),
        conversation=[models.Message(id=1, scope="overseer", role="user", author="user", body="Please add auth")],
        journal_entries=["Chose balanced mode for initial plan"],
        wake_reason="user_message",
    )
    assert overseer_prompt.startswith(composer.load_prompt_template("overseer"))
    assert "## Response Style (Strict)" in overseer_prompt
    assert "Add auth" in overseer_prompt
    assert "2 active tasks" in overseer_prompt
    assert "Reply directly to the user in 2-5 short lines max" in overseer_prompt
    assert overseer_prompt.rindex("Reply directly to the user") > overseer_prompt.rindex("2 active tasks")

    goal_wake_prompt = composer.compose_overseer_prompt("1 task", wake_reason="goal_created:g_12345678")
    assert "Reply directly to the user in 2-5 short lines max" in goal_wake_prompt

    bg_prompt = composer.compose_overseer_prompt("1 task retried", wake_reason="verify_failed:t_11111111")
    assert "Background wake: if nothing needs the user's attention or decision, reply starting with [SILENT]" in bg_prompt
    assert bg_prompt.rindex("Background wake:") > bg_prompt.rindex("1 task retried")

    reviewer_prompt = composer.compose_reviewer_prompt(
        models.Task(id="t_33333333", project="app", title="Review parser", type="review"),
        author_result="Implemented parser cleanly",
        diff_summary="1 file changed, 40 insertions(+)",
        project=proj,
    )
    assert reviewer_prompt.startswith(composer.load_prompt_template("reviewer"))
    assert "PASS" in reviewer_prompt and "WEAKER" in reviewer_prompt and "FAIL" in reviewer_prompt
    assert "Implemented parser cleanly" in reviewer_prompt

    # Ensure built-in prompt contracts stay generic and free of machine-specific paths
    for tpl_name in ("worker", "overseer", "reviewer"):
        txt = composer.load_prompt_template(tpl_name)
        assert "/home/" not in txt and "/mnt/" not in txt
