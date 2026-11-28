//! Integration tests driving every v2 TUI control and the poller through a mock `ab` executable
//! in a throwaway AB_HOME, verifying exact v2 CLI verbs (`sys snapshot`, `chat`, `goal`, `task ...`,
//! `route ...`, `sys runner ...`, `projects set`, `sys selfheal`).
use ab_tui::ab::Ab;
use ab_tui::app::{App, Mode, Screen};
use ab_tui::config::Config;
use ab_tui::model::Snapshot;
use ab_tui::workers::{spawn_poller, Msg, PollCmd};
use ratatui::crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::sync::mpsc::{channel, Receiver};
use std::time::Duration;

const FIXTURE: &str = include_str!("fixtures/snapshot.json");

struct Env {
    ab: Ab,
    app: App,
    rx: Receiver<Msg>,
    home: PathBuf,
    log_path: PathBuf,
}

impl Env {
    fn new() -> Env {
        let home = std::env::temp_dir().join(format!(
            "ab-tui-v2-controls-{}-{}",
            std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_nanos()
        ));
        std::fs::create_dir_all(&home).unwrap();
        let snap_path = home.join("snap.json");
        let log_path = home.join("calls.log");
        let bin_path = home.join("ab-mock");
        std::fs::write(&snap_path, FIXTURE).unwrap();

        let script = r#"#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

home = Path(os.environ["AB_HOME"])
snap_file = home / "snap.json"
log_file = home / "calls.log"
args = sys.argv[1:]
with log_file.open("a", encoding="utf-8") as f:
    f.write(json.dumps(args) + "\n")

data = json.loads(snap_file.read_text(encoding="utf-8"))
clean = []
i = 0
while i < len(args):
    a = args[i]
    if a in ("--json",):
        i += 1
    elif a in ("-p", "--project", "--as", "--home"):
        i += 2
    else:
        clean = args[i:]
        break

if clean[:2] == ["sys", "snapshot"]:
    after = 0
    if "--events-after" in clean:
        after = int(clean[clean.index("--events-after") + 1])
    out = dict(data)
    out["events"] = [e for e in data["events"] if e["id"] > after]
    out["events_cursor"] = max([e["id"] for e in data["events"]], default=after)
    print(json.dumps(out))
elif clean[:2] == ["task", "show"]:
    tid = clean[2]
    task = next((t for t in data["tasks"] if t["id"] == tid), {"id": tid, "title": tid})
    print(json.dumps({**task, "runs": []}))
elif clean[:1] == ["chat"]:
    data["messages"].append({"id": len(data["messages"]) + 1, "scope": "overseer", "role": "user", "author": "user", "body": clean[1], "ts": 1795422900.0})
    snap_file.write_text(json.dumps(data), encoding="utf-8")
    print("ok")
elif clean[:1] == ["goal"]:
    data["goals"].append({"id": "g_new0001", "project": "core-api", "title": clean[1], "brief": "", "status": "active", "priority": 0, "summary": "", "tasks_total": 0, "tasks_done": 0, "tasks_open": 0, "tasks_claimed": 0, "tasks_dead": 0, "created_at": 1795422900.0, "updated_at": 1795422900.0})
    snap_file.write_text(json.dumps(data), encoding="utf-8")
    print("g_new0001")
elif clean[:2] == ["sys", "runner"]:
    verb = clean[2] if len(clean) > 2 else ""
    if verb == "pause":
        data["runner"]["paused"] = True
    elif verb == "resume":
        data["runner"]["paused"] = False
    elif verb == "slots" and len(clean) > 3:
        data["runner"]["slots"] = int(clean[3])
    snap_file.write_text(json.dumps(data), encoding="utf-8")
    print("ok")
elif clean[:2] == ["projects", "set"]:
    pname = clean[2]
    for p in data["projects"]:
        if p["name"] == pname:
            if "--paused" in clean:
                val = clean[clean.index("--paused") + 1].lower()
                p["paused"] = val in ("true", "1", "yes", "on")
    snap_file.write_text(json.dumps(data), encoding="utf-8")
    print("ok")
elif clean[:1] == ["route"] and len(clean) >= 3:
    verb, rkey = clean[1], clean[2]
    for r in data["routes"]:
        if r["route_key"] == rkey:
            r["enabled"] = (verb == "enable")
    snap_file.write_text(json.dumps(data), encoding="utf-8")
    print("ok")
else:
    print("ok")
"#;
        std::fs::write(&bin_path, script).unwrap();
        let mut perms = std::fs::metadata(&bin_path).unwrap().permissions();
        perms.set_mode(0o755);
        std::fs::set_permissions(&bin_path, perms).unwrap();

        let mut ab = Ab::new(Some(home.clone()), Some("tui-test".into()));
        ab.bin = bin_path.to_string_lossy().into_owned();
        let mut app = App::new(Config::default(), ab.clone(), false);
        let (tx, rx) = channel();
        app.tx_msg = Some(tx);
        let mut env = Env { ab, app, rx, home, log_path };
        env.snap();
        env
    }

    fn snap(&mut self) -> Snapshot {
        let args: Vec<String> = ["--json", "sys", "snapshot", "--closed", "40", "--events-after", "0", "--events-limit", "200"]
            .into_iter()
            .map(String::from)
            .collect();
        let s: Snapshot = serde_json::from_str(&self.ab.run(&args, Duration::from_secs(10)).unwrap()).unwrap();
        self.app.on_snapshot(s.clone(), Duration::from_millis(1));
        s
    }

    fn key(&mut self, c: char) {
        self.app.on_key(KeyEvent::new(KeyCode::Char(c), KeyModifiers::NONE));
    }

    fn code(&mut self, k: KeyCode) {
        self.app.on_key(KeyEvent::new(k, KeyModifiers::NONE));
    }

    fn type_text(&mut self, s: &str) {
        for c in s.chars() {
            self.key(c);
        }
    }

    fn finish(&mut self) -> String {
        loop {
            match self.rx.recv_timeout(Duration::from_secs(15)).expect("action must complete") {
                Msg::Action(label, r) => {
                    let ok = r.is_ok();
                    self.app.on_msg(Msg::Action(label.clone(), r.clone()));
                    assert!(ok, "{label} failed: {r:?}");
                    return label;
                }
                other => self.app.on_msg(other),
            }
        }
    }

    fn calls(&self) -> Vec<Vec<String>> {
        let text = std::fs::read_to_string(&self.log_path).unwrap_or_default();
        text.lines().filter_map(|l| serde_json::from_str::<Vec<String>>(l).ok()).collect()
    }
}

impl Drop for Env {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.home);
    }
}

#[test]
fn all_v2_controls_emit_expected_ab_verbs() {
    let mut e = Env::new();

    // Tab 1 (Overseer): chat & goal
    assert_eq!(e.app.screen, Screen::Overseer);
    e.key('j'); // core-api
    e.key('i');
    assert!(matches!(e.app.mode, Mode::ChatInput));
    e.type_text("status update?");
    e.code(KeyCode::Enter);
    e.finish();

    e.key('g');
    assert!(matches!(e.app.mode, Mode::Prompt(_)));
    e.type_text("Ship v2 TUI");
    e.code(KeyCode::Enter);
    e.finish();

    // Tab 2 (Board): note, retry, cancel, merge, done
    e.app.set_screen(Screen::Board);
    e.key('n');
    e.type_text("check logs");
    e.code(KeyCode::Enter);
    e.finish();

    e.key('r');
    assert!(matches!(e.app.mode, Mode::Confirm(_)));
    e.key('y');
    e.finish();

    e.key('x');
    e.key('n'); // decline
    assert!(matches!(e.app.mode, Mode::Normal));

    e.key('m');
    e.key('y');
    e.finish();

    // Tab 3 (Running): kill run
    e.app.set_screen(Screen::Running);
    e.key('K');
    e.key('y');
    e.finish();

    // Tab 4 (Routes): toggle route disable/enable
    e.app.set_screen(Screen::Routes);
    e.code(KeyCode::Enter);
    e.finish();
    assert!(!e.snap().routes[0].enabled);
    e.code(KeyCode::Enter);
    e.finish();
    assert!(e.snap().routes[0].enabled);

    // Tab 5 (Ops): runner pause/resume, slots +, selfheal, project resume
    e.app.set_screen(Screen::Ops);
    e.key('p');
    e.finish();
    assert!(e.snap().runner.paused);
    e.key('p');
    e.finish();
    assert!(!e.snap().runner.paused);
    e.key('+');
    e.finish();
    assert_eq!(e.snap().runner.slots, 5);
    e.key('h');
    e.finish();

    // Toggle project web-ui (paused -> resume)
    e.key('l'); // focus Projects
    e.key('j'); // select web-ui
    e.code(KeyCode::Enter);
    e.finish();
    assert!(!e.snap().projects[1].paused);

    // Palette :start emits `ab up`
    e.key(':');
    e.type_text("start");
    e.code(KeyCode::Enter);
    e.finish();

    let calls = e.calls();
    assert!(calls.contains(&vec!["chat".into(), "status update?".into(), "-p".into(), "core-api".into()]));
    assert!(calls.contains(&vec!["goal".into(), "Ship v2 TUI".into(), "-p".into(), "core-api".into()]));
    assert!(calls.contains(&vec!["task".into(), "note".into(), "t_ready004".into(), "check logs".into()]));
    assert!(calls.contains(&vec!["task".into(), "retry".into(), "t_ready004".into()]));
    assert!(calls.contains(&vec!["task".into(), "merge".into(), "t_ready004".into()]));
    assert!(calls.contains(&vec!["sys".into(), "runner".into(), "kill".into(), "11".into()]));
    assert!(calls.contains(&vec!["route".into(), "disable".into(), "claude:sonnet".into()]));
    assert!(calls.contains(&vec!["route".into(), "enable".into(), "claude:sonnet".into()]));
    assert!(calls.contains(&vec!["sys".into(), "runner".into(), "pause".into()]));
    assert!(calls.contains(&vec!["sys".into(), "runner".into(), "slots".into(), "5".into()]));
    assert!(calls.contains(&vec!["sys".into(), "selfheal".into()]));
    assert!(calls.contains(&vec!["projects".into(), "set".into(), "web-ui".into(), "--paused".into(), "false".into()]));
    assert!(calls.contains(&vec!["up".into()]));
}

#[test]
fn poller_calls_v2_sys_snapshot_and_tracks_events_cursor() {
    let e = Env::new();
    let (tx, rx) = channel();
    let (ctx, crx) = channel();
    let cfg = Config { poll_ms: 200, ..Config::default() };
    spawn_poller(e.ab.clone(), cfg, tx, crx);

    let first = loop {
        match rx.recv_timeout(Duration::from_secs(10)).unwrap() {
            Msg::Snapshot(s, _) => break s,
            _ => continue,
        }
    };
    assert_eq!(first.schema_version, 2);
    assert_eq!(first.events_cursor, 103);
    assert_eq!(first.events.len(), 3);

    // Next poll should pass --events-after 103
    ctx.send(PollCmd::Refresh).unwrap();
    let second = loop {
        match rx.recv_timeout(Duration::from_secs(10)).unwrap() {
            Msg::Snapshot(s, _) => break s,
            _ => continue,
        }
    };
    assert!(second.events.is_empty());
    ctx.send(PollCmd::Stop).unwrap();

    let calls = e.calls();
    assert!(calls.iter().any(|c| c.starts_with(&["--json".into(), "sys".into(), "snapshot".into(), "--closed".into(), "40".into(), "--events-after".into(), "0".into()])));
    assert!(calls.iter().any(|c| c.starts_with(&["--json".into(), "sys".into(), "snapshot".into(), "--closed".into(), "40".into(), "--events-after".into(), "103".into()])));
}
