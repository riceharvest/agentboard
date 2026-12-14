"""Comprehensive fast tests for AgentBoard v2 harnesses, adapters, managed endpoints, and route discovery."""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from pathlib import Path

import pytest

from agentboard.core import config, db
from agentboard.harnesses import (
    ADAPTERS,
    DEFAULT_AGENT_GUARD,
    Candidate,
    Endpoint,
    EndpointUnsupported,
    Lifecycle,
    Result,
    allowlist_args,
    bucket_for,
    check_harnesses,
    classify,
    discover_routes,
    export_hermes_session,
    extra_args_for,
    get_adapter,
    get_endpoint,
    hermes_bucket,
    hermes_run_home,
    interrupt_hermes_session,
    is_managed,
    keep_hermes_agent_log,
    merge_settings_args,
    parse_reset,
    parse_spec,
    prepare_hermes_home,
    probe,
    probe_claude_transcript,
    probe_hermes_log,
    stop_banner,
    stop_hermes_gateway,
    strip_custom_agent_args,
    yield_active,
)
from agentboard.harnesses.base import _finish, _strip_agent_code


@pytest.fixture()
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    home = tmp_path / "ab_home"
    monkeypatch.setenv("AB_HOME", str(home))
    c = db.connect(home / "agentboard.sqlite")
    try:
        yield c
    finally:
        c.close()


# ---------------------------------------------------------------- spec parsing
def test_parse_spec_and_labels() -> None:
    c1 = parse_spec("claude:sonnet@high")
    assert c1.harness == "claude"
    assert c1.model == "sonnet"
    assert c1.effort == "high"
    assert c1.endpoint is None and c1.provider is None
    assert c1.label() == "claude:sonnet@high"

    c2 = parse_spec("hermes/nous:qwen/qwen3-coder:free")
    assert c2.harness == "hermes"
    assert c2.provider == "nous"
    assert c2.model == "qwen/qwen3-coder:free"
    assert c2.effort is None

    c3 = parse_spec("pi@local-gpu:spark-2b@medium")
    assert c3.harness == "pi"
    assert c3.endpoint == "local-gpu"
    assert c3.model == "spark-2b"
    assert c3.effort == "medium"

    c4 = parse_spec("codex:@low")
    assert c4.harness == "codex"
    assert c4.model is None
    assert c4.effort == "low"

    c5 = parse_spec("hermes")
    assert c5.harness == "hermes"
    assert c5.model is None

    for bad in (
        "unknown:model",
        "pi@local-gpu:",
        "pi@local-gpu",
        "claude/anthropic:sonnet",
        "hermes/bad provider:m",
        "hermes/nous@local-gpu:m",
    ):
        with pytest.raises(ValueError):
            parse_spec(bad)


# ---------------------------------------------------------------- failure classification & reset parsing
def test_classify_reset_and_strip_agent_code() -> None:
    assert classify("HTTP 401 unauthorized: invalid api key") == "auth"
    assert classify("429 rate limit exceeded and 503 service unavailable") == "limit"
    assert classify("HTTP 503 overloaded") == "unavailable"
    assert classify("normal test failure") is None

    # Auth beats limit beats unavailable
    assert classify("401 unauthorized + 429 rate limit + 503") == "auth"

    # Strip boxed/code lines before classifying
    code_text = "│ if err.code in (429, 500):\n+    return 401\nactual failure: syntax error\n"
    stripped = _strip_agent_code(code_text)
    assert "429" not in stripped and "401" not in stripped
    r = _finish(Result(ok=False), 1, "", code_text)
    assert r.error_kind == "failed"

    base = 1_700_000_000.0
    assert parse_reset("Claude AI usage limit reached|1700001234", base=base) == 1700001234.0
    assert parse_reset("Resets at: 2026-01-02T03:04:05Z", base=base) > base
    assert parse_reset("Please try again in 1h 30m", base=base) == pytest.approx(base + 5400.0)
    assert parse_reset("retry-after: 45", base=base) == pytest.approx(base + 45.0)
    t_clock = parse_reset("resets at 5:30pm", base=base)
    assert t_clock is not None and t_clock > base

    out_with_banner = "some log\n│ boxed line\nResponse Stopped — Repetition Detected\n-> repeated 3 times\n"
    assert stop_banner(out_with_banner) == "Response Stopped — Repetition Detected repeated 3 times"


# ---------------------------------------------------------------- all 12 adapters
def test_all_twelve_adapters_registered_and_command_parse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AB_HOME", str(tmp_path / "ab_home"))
    expected = {"claude", "agy", "opencode", "gemini", "pi", "hermes", "codex", "kimi", "cursor", "cline", "openhands", "deepseek"}
    assert set(ADAPTERS) == expected
    assert get_adapter("missing") is None
    assert get_adapter("claude") is ADAPTERS["claude"]

    ep = Endpoint(name="local", base_url="http://127.0.0.1:8080/v1", context=65536)

    # 1. Claude
    cl = ADAPTERS["claude"]
    cmd, env = cl.build("do work", Candidate("claude", "sonnet", "high"), ep=ep)
    assert cmd[:4] == ["claude", "-p", "do work", "--output-format"]
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:8080"
    res = cl.parse(
        0,
        json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "result": "done",
                "session_id": "s_cl",
                "total_cost_usd": 0.05,
                "usage": {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 5},
                "modelUsage": {"claude-sonnet": {"outputTokens": 20}},
            }
        ),
        "",
    )
    assert res.ok and res.text == "done" and res.model == "claude-sonnet" and res.input == 10 and res.cache_read == 5
    assert cl.bucket("sonnet") == "claude-sub"

    # Claude allowlist & settings merge
    assert allowlist_args({"tools": "Bash,Read", "skills": "none", "mcp": "none"}, "claude") == [
        "--tools",
        "Bash,Read",
        "--disable-slash-commands",
        "--strict-mcp-config",
    ]
    assert allowlist_args({"tools": "Bash"}, "codex") == []
    merged_args = merge_settings_args(
        ["--settings", '{"hooks":{"Pre":["a"]},"x":1}', "--verbose", "--settings", '{"hooks":{"Pre":["b"]},"y":2}']
    )
    assert merged_args[0] == "--settings" and merged_args[2] == "--verbose"
    assert json.loads(merged_args[1]) == {"hooks": {"Pre": ["a", "b"]}, "x": 1, "y": 2}

    # Claude transcript probe
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude_cfg"))
    proj_work = tmp_path / "proj"
    proj_work.mkdir()
    slug = re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(proj_work))
    proj_dir = Path(str(tmp_path / "claude_cfg")) / "projects" / slug
    proj_dir.mkdir(parents=True)
    transcript = proj_dir / "sess1.jsonl"
    transcript.write_text(
        json.dumps({"type": "assistant", "timestamp": "2026-01-01T00:00:00Z"}) + "\n"
        + json.dumps({"type": "system", "subtype": "api_error", "timestamp": "2026-01-01T00:01:00Z", "error": {"status": 429}}) + "\n"
    )
    p = probe_claude_transcript(SimpleNamespace(workdir=str(proj_work), started=0.0, cache={}))
    assert p is not None and p["retry_count"] == 1 and p["last_progress_at"] is not None

    # 2. Codex
    cx = ADAPTERS["codex"]
    assert cx.shell_env_args({"AB_TASK": "t_1"}) == ["-c", 'shell_environment_policy.set={AB_TASK="t_1"}']
    cmd, env = cx.build("do work", Candidate("codex", "gpt-5", "high"), ep=ep)
    assert 'wire_api="responses"' in " ".join(cmd) and env["AB_EP_KEY"] == "local"
    res = cx.parse(
        0,
        "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "th_1"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 11, "cached_input_tokens": 3, "output_tokens": 7}}),
            ]
        ),
        "",
    )
    assert res.ok and res.session_id == "th_1" and res.text == "ok" and res.cache_read == 3

    # 3. Agy
    ag = ADAPTERS["agy"]
    with pytest.raises(EndpointUnsupported):
        ag.build("hi", Candidate("agy", "m"), ep=ep)
    res = ag.parse(0, json.dumps({"status": "SUCCESS", "response": "hi", "conversation_id": "c1", "usage": {"input_tokens": 4, "output_tokens": 2}}), "")
    assert res.ok and res.text == "hi" and res.session_id == "c1"
    assert ag.bucket("Claude Sonnet") == "agy-claude-gpt"
    assert ag.bucket("GPT-OSS 120B") == "agy-claude-gpt"
    assert ag.bucket("Gemini 4 Argon") == "agy-gemini"
    assert ag.bucket("Gemini 4 Neon") == "agy-gemini"

    # 4. Gemini
    gm = ADAPTERS["gemini"]
    with pytest.raises(EndpointUnsupported):
        gm.build("hi", Candidate("gemini", "m"), ep=ep)
    res = gm.parse(
        0,
        json.dumps({"response": "gem", "stats": {"models": {"gemini-2.5": {"tokens": {"prompt": 9, "candidates": 3, "cached": 1, "thoughts": 2}}}}}),
        "",
    )
    assert res.ok and res.model == "gemini-2.5" and res.reasoning == 2

    # 5. OpenCode
    oc = ADAPTERS["opencode"]
    cmd, env = oc.build("do", Candidate("opencode", "qwen3"), ep=ep)
    assert "XDG_CONFIG_HOME" in env and "ab-local/qwen3" in cmd
    res = oc.parse(
        0,
        "\n".join(
            [
                json.dumps({"type": "text", "sessionID": "oc1", "part": {"text": "hello"}}),
                json.dumps({"type": "step_finish", "part": {"tokens": {"input": 5, "output": 6, "cache": {"read": 2}}, "cost": 0.01}}),
            ]
        ),
        "",
    )
    assert res.ok and res.text == "hello" and res.cost_usd == pytest.approx(0.01)
    assert oc.bucket("openrouter/qwen:free") == "opencode-free"

    # 6. Pi
    pi = ADAPTERS["pi"]
    cmd, env = pi.build("do", Candidate("pi", "qwen3", "low"), ep=ep)
    assert "PI_CODING_AGENT_DIR" in env and "--model" in cmd
    res = pi.parse(
        0,
        json.dumps(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "provider": "ab-local",
                    "model": "qwen3",
                    "content": [{"type": "text", "text": "pi-ok"}],
                    "usage": {"input": 3, "output": 4, "cost": {"total": 0.0}},
                },
            }
        ),
        "",
    )
    assert res.ok and res.text == "pi-ok" and res.model == "ab-local/qwen3"

    # 7. Hermes
    hm = ADAPTERS["hermes"]
    cmd, env = hm.build("do", Candidate("hermes", "qwen3", provider="nous"))
    assert "--provider" in cmd and "nous" in cmd
    cmd_ep, _ = hm.build("do", Candidate("hermes", "qwen3"), ep=ep)
    assert "--base-url" in cmd_ep and ep.base_url in cmd_ep
    res = hm.parse(0, "session_id: s_h1\nall good", "")
    assert res.ok and res.session_id == "s_h1" and res.text == "all good"
    res_gw = hm.parse(1, "Couldn't start the model connection\nsession_id: s_h2", "")
    assert not res_gw.ok and "model connection" in res_gw.error.lower()

    # 8. Kimi
    km = ADAPTERS["kimi"]
    cmd, env = km.build("do", Candidate("kimi", "k2"), ep=ep)
    assert "KIMI_CODE_HOME" in env and (Path(env["KIMI_CODE_HOME"]) / "config.toml").is_file()
    res = km.parse(0, json.dumps({"role": "assistant", "content": [{"text": "kimi-ok"}], "session_id": "k1", "usage": {"input_tokens": 2, "output_tokens": 3}}), "")
    assert res.ok and res.text == "kimi-ok"

    # 9. DeepSeek
    ds = ADAPTERS["deepseek"]
    cmd, env = ds.build("do", Candidate("deepseek", "ds-r1"), ep=ep)
    assert env["DSH_PERMISSION_MODE"] == "danger-full-access" and "--patch" in cmd
    res = ds.parse(
        0,
        "\n".join(
            [
                json.dumps({"type": "status", "phase": "step_end", "sessionId": "d1", "usage": {"inputTokens": 4, "outputTokens": 5}}),
                json.dumps({"type": "final", "text": "ds-ok"}),
            ]
        ),
        "",
    )
    assert res.ok and res.text == "ds-ok" and res.session_id == "d1"

    # 10. Cursor
    cu = ADAPTERS["cursor"]
    with pytest.raises(EndpointUnsupported):
        cu.build("hi", Candidate("cursor", "m"), ep=ep)
    res = cu.parse(0, json.dumps({"type": "result", "subtype": "success", "result": "cur-ok", "sessionId": "cu1", "usage": {"inputTokens": 8, "outputTokens": 2}}), "")
    assert res.ok and res.text == "cur-ok" and res.session_id == "cu1"

    # 11. Cline
    cn = ADAPTERS["cline"]
    # Pre-mark configured to avoid invoking external `cline auth` binary
    from agentboard.harnesses.base import _cache_dir

    cd = _cache_dir(ep, "cline", "m1")
    (cd / ".ab-configured").write_text("ok")
    cmd, _ = cn.build("do", Candidate("cline", "m1", "high"), ep=ep)
    assert "--config" in cmd
    res = cn.parse(0, json.dumps({"type": "run_result", "finishReason": "completed", "text": "cline-ok", "sessionId": "cn1", "usage": {"inputTokens": 1, "outputTokens": 2}}), "")
    assert res.ok and res.text == "cline-ok"

    # 12. OpenHands
    oh = ADAPTERS["openhands"]
    cmd, env = oh.build("do", Candidate("openhands"))
    assert env["COLUMNS"] == "100000"
    oh_out = "\x1b[32mAgent is working\n--JSON Event--\n" + json.dumps(
        {"kind": "MessageEvent", "source": "agent", "llm_message": {"content": [{"text": "oh-ok"}]}}
    ) + "\nConversation ID: conv-1\n"
    res = oh.parse(0, oh_out, "")
    assert res.ok and res.text == "oh-ok" and res.session_id == "conv-1"


# ---------------------------------------------------------------- Hermes isolation, probe, WS-RPC
def test_hermes_isolation_export_log_probe_and_ws_rpc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "hermes_shared"
    src.mkdir()
    (src / "auth.json").write_text('{"token":"secret"}')
    (src / ".env").write_text(
        "OPENAI_API_KEY=sk-keep\nDISCORD_BOT_TOKEN=drop-me\nexport SUDO_PASSWORD=drop-me\nTELEGRAM_TOKEN=drop\n"
    )
    (src / "config.yaml").write_text(
        "model:\n  provider: nous\n  name: qwen3\ndiscord:\n  token: abc\ngateway:\n  port: 1234\nterminal:\n  backend: local\n"
    )
    (src / "plugins" / "google").mkdir(parents=True)
    (src / "plugins" / "google" / "plugin.yaml").write_text("name: google\nkind: model-provider\n")
    (src / "plugins" / "google" / "__init__.py").write_text("# provider\n")
    (src / "plugins" / "model-providers" / "custom").mkdir(parents=True)
    (src / "plugins" / "model-providers" / "custom" / "__init__.py").write_text("# custom\n")
    (src / "plugins" / "qqbot").mkdir(parents=True)
    (src / "plugins" / "qqbot" / "plugin.yaml").write_text("name: qqbot\nkind: platform\n")
    (src / "plugins" / "bridge").mkdir(parents=True)
    (src / "plugins" / "bridge" / "plugin.yaml").write_text("name: bridge\n")
    monkeypatch.setenv("HERMES_HOME", str(src))

    run_home = hermes_run_home(42)
    assert run_home == src / "profiles" / "ab-run-42"
    prepare_hermes_home(run_home, source=src)
    assert (run_home / "auth.json").is_file()
    assert (run_home / "plugins" / "google" / "__init__.py").is_file()
    assert (run_home / "plugins" / "model-providers" / "custom" / "__init__.py").is_file()
    assert not (run_home / "plugins" / "qqbot").exists()
    assert not (run_home / "plugins" / "bridge").exists()
    env_txt = (run_home / ".env").read_text()
    assert "OPENAI_API_KEY=sk-keep" in env_txt
    assert "DISCORD_BOT_TOKEN" not in env_txt
    assert "SUDO_PASSWORD" not in env_txt
    cfg_txt = (run_home / "config.yaml").read_text()
    assert "provider: nous" in cfg_txt
    assert "terminal:" in cfg_txt
    assert "discord:" not in cfg_txt and "gateway:" not in cfg_txt

    # Refuses to stop shared HERMES_HOME
    (src / "gateway.lock").write_text("1")
    assert stop_hermes_gateway(src) is False

    # Agent log probe & keep
    log_dir = run_home / "logs"
    log_dir.mkdir(parents=True)
    log_file = log_dir / "agent.log"
    log_file.write_text(
        "2026-01-01 00:00:01,000 INFO agent.conversation_loop: API call #1: ok\n"
        "2026-01-01 00:00:05,000 WARNING agent.retry: API call failed (attempt 1): 429 retry-after: 30\n"
    )
    pr = probe_hermes_log(log_file)
    assert pr["retry_count"] == 1 and pr["last_progress_at"] is not None and pr["reset_at"] is not None
    kept = tmp_path / "kept.log"
    assert keep_hermes_agent_log(run_home, kept) is not None and "API call #1" in kept.read_text()

    # Export session SQLite
    sdb = run_home / "state.db"
    sc = sqlite3.connect(sdb)
    sc.execute("CREATE TABLE sessions(id TEXT, cwd TEXT, started_at REAL, ended_at REAL, input_tokens INT, output_tokens INT)")
    sc.execute("CREATE TABLE messages(id INT, session_id TEXT, timestamp REAL, role TEXT, content TEXT)")
    sc.execute("INSERT INTO sessions VALUES('s1', ?, 100.0, NULL, 10, 20)", (str(tmp_path),))
    sc.execute("INSERT INTO messages VALUES(1, 's1', 101.0, 'assistant', 'hi')")
    sc.commit()
    sc.close()
    exp = tmp_path / "export.jsonl"
    assert export_hermes_session(run_home, exp) == 1
    assert "assistant" in exp.read_text()
    assert hermes_bucket("claude-subscription-oauth") == "claude-sub"
    assert hermes_bucket("local-vllm") == "local"

    # Stdlib WebSocket RPC interrupt test using an ephemeral local server
    calls: list[str] = []
    ready = threading.Event()
    port_holder: list[int] = []

    def _ws_server() -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port_holder.append(srv.getsockname()[1])
        ready.set()
        cli, _ = srv.accept()
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += cli.recv(4096)
        hdrs = buf.decode().split("\r\n")
        ws_key = next(h.split(":", 1)[1].strip() for h in hdrs if h.lower().startswith("sec-websocket-key:"))
        accept = base64.b64encode(hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        cli.sendall(
            (
                "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\nSec-WebSocket-Protocol: hermes-rpc\r\n\r\n"
            ).encode()
        )
        for _ in range(3):
            b1, b2 = cli.recv(2)
            ln = b2 & 0x7F
            mask = cli.recv(4)
            data = bytes(c ^ mask[i % 4] for i, c in enumerate(cli.recv(ln)))
            req = json.loads(data.decode())
            calls.append(req["method"])
            if req["method"] == "session.resume":
                res = {"running": True, "execution_generation": 7, "subscription_id": "sub-1"}
            else:
                res = {"ok": True}
            payload = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": res}).encode()
            cli.sendall(bytes([0x81, len(payload)]) + payload)
        cli.close()
        srv.close()

    t = threading.Thread(target=_ws_server, daemon=True)
    t.start()
    ready.wait(timeout=3)

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_hermes = fake_bin / "hermes"
    fake_hermes.write_text(
        f"#!/bin/sh\necho '{{\"url\":\"ws://127.0.0.1:{port_holder[0]}/ws\",\"protocols\":[\"hermes-rpc\"]}}'\n"
    )
    fake_hermes.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

    ok, detail = interrupt_hermes_session("s1", home=run_home, timeout_s=3.0)
    assert ok and "generation 7" in detail
    assert calls == ["session.resume", "session.interrupt", "session.detach"]


# ---------------------------------------------------------------- registry, check_harnesses, discover_routes
def test_registry_and_discover_routes(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    config.set_cfg(conn, "endpoints", {"local-llm": {"base_url": "http://127.0.0.1:9000/v1", "model": "qwen3-32b-coder"}})
    config.set_cfg(conn, "extra_args", {"claude": ["--settings", '{"a":1}', "--settings", '{"b":2}']})

    ep = get_endpoint(conn, "local-llm")
    assert ep.base_url == "http://127.0.0.1:9000/v1"
    assert bucket_for(conn, "pi", "qwen", endpoint="local-llm") == "ep:local-llm"
    assert bucket_for(conn, "claude", "sonnet") == "claude-sub"

    c_args = extra_args_for(conn, "claude")
    assert c_args[0] == "--settings" and json.loads(c_args[1]) == {"a": 1, "b": 2}
    assert extra_args_for(conn, Candidate("claude", "sonnet")) == c_args

    # Mock shutil.which: only claude, codex, pi installed; gemini/cursor/etc. NOT installed
    installed = {"claude", "codex", "pi"}
    monkeypatch.setattr("shutil.which", lambda b: f"/usr/bin/{b}" if b in installed else None)

    checks = check_harnesses(conn)
    by_name = {c["harness"]: c for c in checks}
    assert len(checks) == 12
    assert by_name["claude"]["installed"] is True
    assert by_name["gemini"]["installed"] is False
    assert by_name["codex"]["endpoint_support"] is True
    assert by_name["gemini"]["endpoint_support"] is False

    # Preserve manual non-auto-discovered route across discovery
    db.upsert_route(conn, "claude:sonnet", "claude", model="sonnet", bucket="custom", tier_hint="strong", cost_rank=42, auto_discovered=False)

    routes = discover_routes(conn, probe_models=False)
    route_keys = {r.route_key for r in routes}
    assert "claude:haiku" in route_keys
    assert "claude:opus" in route_keys
    assert "codex" in route_keys
    assert "pi" in route_keys
    assert "pi@local-llm:qwen3-32b-coder" in route_keys
    assert "codex@local-llm:qwen3-32b-coder" in route_keys
    # Uninstalled CLIs must NOT get fake/stale routes
    assert not any(r.harness in ("gemini", "agy", "cursor", "kimi", "cline", "openhands", "deepseek", "opencode", "hermes") for r in routes)

    all_db_routes = {r.route_key: r for r in db.list_routes(conn)}
    assert all_db_routes["claude:haiku"].tier_hint == "eco" and all_db_routes["claude:haiku"].cost_rank == 30
    assert all_db_routes["claude:opus"].tier_hint == "frontier" and all_db_routes["claude:opus"].cost_rank == 95
    assert all_db_routes["codex"].tier_hint == "strong" and all_db_routes["codex"].cost_rank == 80
    assert all_db_routes["pi@local-llm:qwen3-32b-coder"].cost_rank == 10
    assert all_db_routes["claude:sonnet"].auto_discovered is False and all_db_routes["claude:sonnet"].cost_rank == 42


# ---------------------------------------------------------------- managed.Lifecycle
def test_managed_lifecycle_and_probe(conn: sqlite3.Connection, tmp_path: Path) -> None:
    # Local HTTP server for probe()
    payload = {"data": [{"id": "qwen3"}]}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        ep_url = f"http://127.0.0.1:{port}/v1"
        ok, detail = probe({"base_url": ep_url})
        assert ok and detail == "up"
        ok_m, _ = probe({"base_url": ep_url, "health_match": "qwen3"})
        assert ok_m
        payload["data"] = []
        ok_empty, detail_empty = probe({"base_url": ep_url})
        assert not ok_empty and "no model" in detail_empty

        # yield_active removes stale dead-PID yield file
        yf = tmp_path / "gpu.yield"
        yf.write_text("999999999\n")
        assert yield_active({"yield_file": str(yf)}) is False
        assert not yf.exists()
        yf.write_text(f"{os.getpid()}\n")
        assert yield_active({"yield_file": str(yf)}) is True

        # Managed start + gate + tick + stop_all using a harmless python sleep server
        payload["data"] = [{"id": "qwen3"}]
        start_cmd = f"{sys.executable} -c 'import time; time.sleep(30)'"
        config.set_cfg(
            conn,
            "endpoints",
            {
                "local": {
                    "base_url": ep_url,
                    "start_cmd": start_cmd,
                    "idle_stop": 0,
                    "max_runs": 1,
                }
            },
        )
        assert is_managed(config.get_cfg(conn, "endpoints")["local"])

        logs: list[str] = []
        lc = Lifecycle(conn, logs.append)

        # Health is mocked down first so Lifecycle.start runs
        lc._health["local"] = (time.time(), False, "down")
        res = lc.gate("local", {}, {})
        assert res is not None and res[1] is True and "starting" in res[0]
        assert "local" in lc.state()

        # Clear health cache so it probes our live HTTP server -> transitions to up
        lc._health.pop("local", None)
        assert lc.gate("local", {}, {}) is None
        assert lc.state()["local"]["status"] == "up"

        # max_runs full blocks without hold
        busy_children = {1: SimpleNamespace(endpoint="local")}
        full = lc.gate("local", busy_children, {})
        assert full is not None and full[1] is False and "full" in full[0]

        # idle_stop=0 stops server on tick when no children are active
        lc.tick({})
        assert lc.state()["local"]["status"] == "stopping"
        # Wait briefly for process exit and final tick cleanup
        for _ in range(40):
            lc.tick({})
            if "local" not in lc.state():
                break
            time.sleep(0.05)
        assert "local" not in lc.state()
    finally:
        srv.shutdown()
        srv.server_close()


def test_agy_custom_agent_quota_burn_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AB_AGY_ALLOW_CUSTOM_AGENT", raising=False)
    ag = ADAPTERS["agy"]

    cleaned = strip_custom_agent_args(
        [
            "--agent",
            "custom-coder",
            "--agent=other",
            "-agent",
            "legacy",
            "-agent=legacy2",
            "--settings",
            '{"agent":"custom","mode":"auto"}',
            '--settings={"agent":"x","k":1}',
            "--mode",
            "auto",
        ]
    )
    assert "--agent" not in cleaned and "-agent" not in cleaned
    assert not any(a.startswith(("--agent=", "-agent=")) for a in cleaned)
    assert cleaned[-2:] == ["--mode", "auto"]
    assert json.loads(cleaned[1]) == {"mode": "auto"}
    assert json.loads(cleaned[2].split("=", 1)[1]) == {"k": 1}

    cmd, env = ag.build(
        "fix the bug",
        Candidate("agy", "gemini-4-argon", "high"),
        extra=["--agent", "coder", "--agent=reviewer", "--mode", "auto"],
    )
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "1"
    assert "--agent" not in cmd and not any(a.startswith("--agent=") for a in cmd)
    assert "--model" in cmd and "gemini-4-argon" in cmd
    assert "--effort" in cmd and "high" in cmd
    assert "--mode" in cmd and "auto" in cmd
    prompt = cmd[cmd.index("-p") + 1]
    assert DEFAULT_AGENT_GUARD in prompt and "fix the bug" in prompt

    # Guard is not duplicated when already present in the brief
    cmd2 = ag.command(prompt, effort="medium", extra=["--effort", "low"])
    assert cmd2[cmd2.index("-p") + 1].count(DEFAULT_AGENT_GUARD) == 1
    assert cmd2.count("--effort") == 1 and "low" in cmd2

    # Explicit opt-out allows custom agents
    monkeypatch.setenv("AB_AGY_ALLOW_CUSTOM_AGENT", "1")
    cmd3, _ = ag.build("fix", Candidate("agy", "m"), extra=["--agent", "coder"])
    assert "--agent" in cmd3 and "coder" in cmd3
    assert DEFAULT_AGENT_GUARD not in cmd3[cmd3.index("-p") + 1]
