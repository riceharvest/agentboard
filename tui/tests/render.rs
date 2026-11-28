//! Render every v2 TUI screen into ratatui's TestBackend from the v2 fixture snapshot.
use ab_tui::ab::Ab;
use ab_tui::app::{split_args, App, Mode, Screen};
use ab_tui::config::Config;
use ab_tui::model::Snapshot;
use ratatui::backend::TestBackend;
use ratatui::crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use ratatui::Terminal;
use std::time::Duration;

const FIXTURE: &str = include_str!("fixtures/snapshot.json");

fn app(fx: bool) -> App {
    let mut app = App::new(Config::default(), Ab::new(None, None), fx);
    let snap: Snapshot = serde_json::from_str(FIXTURE).expect("v2 fixture parses");
    app.clock = Some(snap.ts);
    app.ram = "free RAM 41.2 GiB · room for heavy work 37.2 GiB".into();
    app.gpu = "RTX 3060 12% 1.4/12.0 GiB".into();
    app.on_snapshot(snap, Duration::from_millis(42));
    app
}

fn draw(app: &mut App, w: u16, h: u16) -> String {
    let mut term = Terminal::new(TestBackend::new(w, h)).unwrap();
    term.draw(|f| app.draw(f, Duration::from_millis(16))).unwrap();
    let buf = term.backend().buffer();
    let mut out = String::new();
    for y in 0..buf.area.height {
        for x in 0..buf.area.width {
            out.push_str(buf[(x, y)].symbol());
        }
        out.push('\n');
    }
    out
}

fn key(app: &mut App, c: char) {
    app.on_key(KeyEvent::new(KeyCode::Char(c), KeyModifiers::NONE));
}

fn has(screen: &str, needles: &[&str]) {
    for n in needles {
        assert!(screen.contains(n), "missing {n:?} in:\n{screen}");
    }
}

#[test]
fn fixture_has_every_required_v2_snapshot_key() {
    let fixture: serde_json::Value = serde_json::from_str(FIXTURE).unwrap();
    for key in [
        "schema_version",
        "ts",
        "runner",
        "projects",
        "goals",
        "tasks",
        "messages",
        "routes",
        "usage",
        "resources",
        "events",
        "events_cursor",
    ] {
        assert!(fixture.get(key).is_some(), "fixture lacks required key {key}");
    }
    assert_eq!(fixture["schema_version"], 2);
}

#[test]
fn header_and_overseer_landing_screen() {
    let mut a = app(false);
    assert_eq!(a.screen, Screen::Overseer);
    let s = draw(&mut a, 160, 44);
    has(
        &s,
        &[
            "agentboard v2",
            "runner running",
            "slots",
            "2/4",
            "goals 2",
            "today $1.42",
            "free RAM 41.2 GiB",
            "gpu RTX 3060",
            "cooldowns",
            "codex:gpt-5",
            "1 Overseer (2)",
            "2 Board",
            "3 Running (3)",
            "4 Routes",
            "5 Ops",
            "projects & active goals",
            "core-api",
            "Add JWT authentication",
            "2/5",
            "conversation · overseer",
            "Auth middleware is running on claude:sonnet",
            "chat input",
        ],
    );

    // Selecting goal filters conversation to goal scope
    key(&mut a, 'j'); // project core-api
    key(&mut a, 'j'); // goal g_auth0001
    let s2 = draw(&mut a, 160, 44);
    has(&s2, &["conversation · core-api / g_auth0001", "Decomposed into plan -> code -> release DAG"]);

    // Pressing i enters interactive chat input; g opens Goal prompt
    key(&mut a, 'i');
    assert!(matches!(a.mode, Mode::ChatInput));
    a.on_key(KeyEvent::new(KeyCode::Esc, KeyModifiers::NONE));
    key(&mut a, 'g');
    assert!(matches!(a.mode, Mode::Prompt(_)));
    let sp = draw(&mut a, 160, 44);
    has(&sp, &["New Goal for Overseer", "project: core-api"]);
}

#[test]
fn overseer_chat_input_wraps_grows_and_scrolls_to_cursor() {
    let mut a = app(false);
    key(&mut a, 'i');
    assert!(matches!(a.mode, Mode::ChatInput));

    // Type a very long message that exceeds the input width many times over
    let long_msg = "Please check the deployment pipeline and verify every integration test across all modules before cutting the next release tag because we want zero regressions in production TAIL_MARKER_END";
    for c in long_msg.chars() {
        key(&mut a, c);
    }
    let s = draw(&mut a, 90, 24);
    has(&s, &["TAIL_MARKER_END▌"]);

    // Moving cursor left and inserting text updates the middle of the message
    for _ in 0..3 {
        a.on_key(KeyEvent::new(KeyCode::Left, KeyModifiers::NONE));
    }
    for c in "MID_".chars() {
        key(&mut a, c);
    }
    let s_mid = draw(&mut a, 90, 24);
    has(&s_mid, &["TAIL_MARKER_MID_▌END"]);

    // Home scrolls back to the start of the message so the beginning is visible
    a.on_key(KeyEvent::new(KeyCode::Home, KeyModifiers::NONE));
    let s_top = draw(&mut a, 90, 24);
    has(&s_top, &[" › ▌Please check"]);
}

#[test]
fn board_five_lanes_filter_project_switch_and_card_detail() {
    let mut a = app(false);
    a.set_screen(Screen::Board);
    let s = draw(&mut a, 210, 44);
    has(
        &s,
        &[
            "ready 2",
            "running 3/4",
            "waiting 1",
            "done 1",
            "dead 1",
            "Check key rotation cadence",
            "Implement JWT middleware",
            "Release auth module",
            "Flaky arm64 smoke test",
            "PAUSED",
            "web-ui",
        ],
    );

    // Filter
    key(&mut a, '/');
    for c in "rotation".chars() {
        key(&mut a, c);
    }
    let sf = draw(&mut a, 210, 44);
    has(&sf, &["Check key rotation cadence", "filter: rotation"]);
    assert!(!sf.contains("Flaky arm64 smoke test"));
    a.on_key(KeyEvent::new(KeyCode::Esc, KeyModifiers::NONE));

    // Project switch (`b`)
    key(&mut a, 'b'); // core-api
    key(&mut a, 'b'); // web-ui
    let sw = draw(&mut a, 210, 44);
    has(&sw, &["project: web-ui", "Fix focus outline contrast"]);
    assert!(!sw.contains("Check key rotation cadence"));

    // Open card detail
    a.open_card("t_code0001".into());
    let sd = draw(&mut a, 160, 44);
    has(
        &sd,
        &[
            "task t_code0001",
            "Implement JWT middleware",
            "route_pin claude:sonnet",
            "worktree ab/t_code0001",
            "verify pytest -q tests/test_auth.py",
            "── Depends on ──",
            "Design JWT claims schema",
        ],
    );
    a.on_key(KeyEvent::new(KeyCode::Esc, KeyModifiers::NONE));
    assert!(a.card.is_none());
}

#[test]
fn running_screen_shows_children_parked_jobs_and_live_tail() {
    let mut a = app(false);
    a.set_screen(Screen::Running);
    let s = draw(&mut a, 160, 44);
    has(
        &s,
        &[
            "running 2 agents / 4 slots, 1 parked jobs",
            "claude:sonnet",
            "codex:gpt-5",
            "retrying 429 (3m)",
            "Overnight benchmark sweep",
            "output · run 11 · claude",
            "running pytest tests/test_auth.py",
            "3 passed in 0.42s",
        ],
    );

    // Elapsed time ticks with clock
    a.clock = Some(a.snap.ts + 90.0);
    let s2 = draw(&mut a, 160, 44);
    has(&s2, &["6m30s"]);
}

#[test]
fn routes_screen_shows_scoreboard_and_usage_buckets() {
    let mut a = app(false);
    a.set_screen(Screen::Routes);
    let s = draw(&mut a, 160, 44);
    has(
        &s,
        &[
            "routes scoreboard (2)",
            "claude:sonnet",
            "healthy",
            "93%",
            "$0.086",
            "codex:gpt-5",
            "cooldown",
            "429 rate limit",
            "usage buckets · today spend $1.42",
            "claude-sub",
            "14.2k",
            "2/10m aimd",
            "rate limit cooldown",
        ],
    );
}

#[test]
fn ops_screen_shows_runner_projects_resources_and_feed() {
    let mut a = app(false);
    a.set_screen(Screen::Ops);
    let s = draw(&mut a, 160, 44);
    has(
        &s,
        &[
            "Runner",
            "2/4 active",
            "Projects",
            "core-api",
            "web-ui",
            "Resources",
            "gpu",
            "0/1",
            "Feed · 3 events",
            "overseer_turn",
            "goal_created",
            "segfault in container runtime",
        ],
    );
}

#[test]
fn tab_and_number_keys_switch_five_screens() {
    let mut a = app(false);
    assert_eq!(a.screen, Screen::Overseer);
    a.on_key(KeyEvent::new(KeyCode::Tab, KeyModifiers::NONE));
    assert_eq!(a.screen, Screen::Board);
    key(&mut a, '4');
    assert_eq!(a.screen, Screen::Routes);
    a.on_key(KeyEvent::new(KeyCode::BackTab, KeyModifiers::NONE));
    assert_eq!(a.screen, Screen::Running);
    key(&mut a, '5');
    assert_eq!(a.screen, Screen::Ops);
}

#[test]
fn small_terminal_empty_snapshot_and_effects_do_not_panic() {
    let mut a = app(false);
    has(&draw(&mut a, 40, 10), &["terminal too small"]);
    let mut empty = App::new(Config::default(), Ab::new(None, None), false);
    for s in Screen::ALL {
        empty.set_screen(s);
        let out = draw(&mut empty, 120, 30);
        assert!(out.contains("connecting"), "{s:?}:\n{out}");
    }
    empty.err = Some("boom".into());
    has(&draw(&mut empty, 120, 30), &["snapshot error: boom"]);

    // tachyonfx smoke
    let mut fx_app = app(true);
    fx_app.set_screen(Screen::Board);
    let mut term = Terminal::new(TestBackend::new(160, 44)).unwrap();
    for i in 0..30 {
        if i == 3 {
            let mut snap = fx_app.snap.clone();
            if let Some(t) = snap.tasks.iter_mut().find(|t| t.id == "t_ready004") {
                t.status = "dead".into();
                t.state = "dead".into();
            }
            fx_app.on_snapshot(snap, Duration::from_millis(10));
        }
        term.draw(|f| fx_app.draw(f, Duration::from_millis(33))).unwrap();
    }
    assert!(fx_app.bell.is_some());
}

#[test]
fn usage_accepts_array_or_object_shape() {
    let mut v: serde_json::Value = serde_json::from_str(FIXTURE).unwrap();
    v["usage"] = serde_json::json!([
        {"bucket": "claude-sub", "5h": {"calls": 1, "output": 500}, "today_usd": 0.25}
    ]);
    let snap: Snapshot = serde_json::from_value(v).expect("array usage parses");
    assert_eq!(snap.usage.buckets.len(), 1);
    assert!((snap.usage.spend_today_usd() - 0.25).abs() < 1e-6);
}

#[test]
fn split_args_and_child_env_sanitization() {
    assert_eq!(split_args(r#"--priority 5 --why "not yet" 'x y'"#), vec!["--priority", "5", "--why", "not yet", "x y"]);
    let ab = Ab::new(Some("/tmp/throwaway".into()), Some("me".into()));
    let cmd = ab.command(&["sys".into(), "snapshot".into()]);
    let envs: Vec<_> = cmd
        .get_envs()
        .map(|(k, v)| (k.to_string_lossy().to_string(), v.map(|x| x.to_string_lossy().to_string())))
        .collect();
    for k in ["AB_TASK", "AB_RUN", "AB_BOARD", "AB_PROJECT", "AB_GOAL", "AB_SCOPE"] {
        assert!(envs.contains(&(k.to_string(), None)), "{k} must be removed from child env");
    }
    assert!(envs.contains(&("AB_HOME".into(), Some("/tmp/throwaway".into()))));
    assert!(envs.contains(&("AB_ACTOR".into(), Some("me".into()))));
}
