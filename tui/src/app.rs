//! Application state, key handling, and diff logic for alerts/effects.
//! No board logic lives here: every action is an `ab` verb run by `workers::run_action`.
use crate::ab::Ab;
use crate::config::Config;
use crate::fx::Fx;
use crate::model::{Detail, Event, Goal, RouteInfo, Snapshot, Task};
use crate::workers::{self, Msg, PollCmd};
use ratatui::crossterm::event::{KeyCode, KeyEvent, KeyModifiers, MouseButton, MouseEvent, MouseEventKind};
use ratatui::layout::Rect;
use ratatui::Frame;
use std::collections::{HashMap, VecDeque};
use std::sync::mpsc::Sender;
use std::time::{Duration, Instant};

pub const LANES: [&str; 5] = ["ready", "running", "waiting", "done", "dead"];
pub const FEED_MAX: usize = 1500;
pub const OPS_SECTIONS: [&str; 4] = ["Runner", "Projects", "Resources", "Feed"];

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Screen {
    Overseer,
    Board,
    Running,
    Routes,
    Ops,
}

impl Screen {
    pub const ALL: [Screen; 5] = [Screen::Overseer, Screen::Board, Screen::Running, Screen::Routes, Screen::Ops];
    pub fn title(self) -> &'static str {
        match self {
            Screen::Overseer => "Overseer",
            Screen::Board => "Board",
            Screen::Running => "Running",
            Screen::Routes => "Routes",
            Screen::Ops => "Ops",
        }
    }
    pub fn index(self) -> usize {
        Screen::ALL.iter().position(|s| *s == self).unwrap_or(0)
    }
    pub fn from_name(n: &str) -> Option<Screen> {
        match n.to_ascii_lowercase().as_str() {
            "overseer" | "goals" | "chat" => Some(Screen::Overseer),
            "board" | "tasks" => Some(Screen::Board),
            "running" | "runs" => Some(Screen::Running),
            "routes" | "cost" | "usage" => Some(Screen::Routes),
            "ops" | "feed" => Some(Screen::Ops),
            _ => None,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum OverseerTarget {
    Global,
    Project(String),
    Goal { id: String, project: String },
}

impl OverseerTarget {
    pub fn scope(&self) -> String {
        match self {
            OverseerTarget::Global => "overseer".into(),
            OverseerTarget::Project(p) => format!("project:{p}"),
            OverseerTarget::Goal { id, .. } => format!("goal:{id}"),
        }
    }

    pub fn project(&self) -> Option<&str> {
        match self {
            OverseerTarget::Global => None,
            OverseerTarget::Project(p) => Some(p.as_str()),
            OverseerTarget::Goal { project, .. } => Some(project.as_str()),
        }
    }

    pub fn goal_id(&self) -> Option<&str> {
        match self {
            OverseerTarget::Goal { id, .. } => Some(id.as_str()),
            _ => None,
        }
    }
}

#[derive(Clone, Debug)]
pub enum PromptKind {
    Goal(Option<String>),
    Note(String),
    Priority(String),
    Edit(String),
    Raw,
}

#[derive(Clone, Debug)]
pub struct Prompt {
    pub title: String,
    pub hint: String,
    pub buf: String,
    pub kind: PromptKind,
}

#[derive(Clone, Debug)]
pub struct Confirm {
    pub text: String,
    pub label: String,
    pub args: Vec<String>,
}

#[derive(Clone, Debug)]
pub enum Mode {
    Normal,
    ChatInput,
    Filter,
    Palette,
    Prompt(Prompt),
    Confirm(Confirm),
    Help,
}

#[derive(Clone, Debug)]
pub enum Hit {
    Tab(Screen),
    Overseer(usize),
    Lane(usize, usize),
    Run(usize),
    Route(usize),
    Feed(usize),
}

#[derive(Clone, Copy, Debug)]
enum PendingKind {
    Done,
    Dead,
}

#[derive(Default, Clone, Debug)]
pub struct Sel {
    pub project: usize,
    pub overseer: usize,
    pub chat_scroll: u16,
    pub lane: usize,
    pub lane_idx: [usize; 5],
    pub run: usize,
    pub route: usize,
    pub ops: usize,
    pub ops_proj: usize,
    pub ops_res: usize,
    pub feed: usize,
    pub card_scroll: u16,
}

pub struct App {
    pub snap: Snapshot,
    pub have_snap: bool,
    pub err: Option<String>,
    pub took: Duration,
    pub cfg: Config,
    pub ab: Ab,
    pub screen: Screen,
    pub sel: Sel,
    pub mode: Mode,
    pub input: String,
    pub chat_buf: String,
    pub chat_cursor: usize,
    pub filter: String,
    pub card: Option<String>,
    pub detail: Option<(String, Detail, Instant)>,
    pub detail_err: Option<String>,
    detail_wanted: Option<(String, Instant)>,
    pub feed: VecDeque<Event>,
    pub feed_last: i64,
    pub toast: Option<(String, Instant, bool)>,
    pub ram: String,
    pub gpu: String,
    pub fx: Fx,
    pub clock: Option<f64>,
    pub quit: bool,
    pub bell: Option<String>,
    pub tx_poll: Option<Sender<PollCmd>>,
    pub tx_msg: Option<Sender<Msg>>,
    tail_sent: Option<i64>,
    pub rows: HashMap<String, Rect>,
    pub hits: Vec<(Rect, Hit)>,
    pub content: Rect,
    pub feed_area: Rect,
    pending: Vec<(PendingKind, String, Instant)>,
    transition_pending: bool,
    startup_pending: bool,
    feed_fresh: usize,
    pub frame_ms: VecDeque<f64>,
}

impl App {
    pub fn new(cfg: Config, ab: Ab, fx_on: bool) -> App {
        App {
            snap: Snapshot::default(),
            have_snap: false,
            err: None,
            took: Duration::ZERO,
            ab,
            screen: Screen::Overseer,
            sel: Sel::default(),
            mode: Mode::Normal,
            input: String::new(),
            chat_buf: String::new(),
            chat_cursor: 0,
            filter: String::new(),
            card: None,
            detail: None,
            detail_err: None,
            detail_wanted: None,
            feed: VecDeque::new(),
            feed_last: 0,
            toast: None,
            ram: String::new(),
            gpu: String::new(),
            fx: Fx::new(fx_on && cfg.fx),
            clock: None,
            quit: false,
            bell: None,
            tx_poll: None,
            tx_msg: None,
            tail_sent: None,
            rows: HashMap::new(),
            hits: vec![],
            content: Rect::default(),
            feed_area: Rect::default(),
            pending: vec![],
            transition_pending: false,
            startup_pending: true,
            feed_fresh: 0,
            frame_ms: VecDeque::new(),
            cfg,
        }
    }

    pub fn now(&self) -> f64 {
        self.clock
            .unwrap_or_else(|| std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0))
    }

    pub fn age(&self) -> f64 {
        if self.snap.ts > 0.0 {
            (self.now() - self.snap.ts).max(0.0)
        } else {
            0.0
        }
    }

    pub fn toast(&mut self, text: impl Into<String>, err: bool) {
        self.toast = Some((text.into(), Instant::now(), err));
    }

    // ------------------------------------------------------------------ data views
    pub fn project_name(&self) -> Option<&str> {
        if self.sel.project == 0 {
            None
        } else {
            self.snap.projects.get(self.sel.project - 1).map(|p| p.name.as_str())
        }
    }

    pub fn overseer_targets(&self) -> Vec<OverseerTarget> {
        let mut out = vec![OverseerTarget::Global];
        for p in &self.snap.projects {
            out.push(OverseerTarget::Project(p.name.clone()));
            for g in self.snap.goals.iter().filter(|g| g.project == p.name) {
                out.push(OverseerTarget::Goal { id: g.id.clone(), project: g.project.clone() });
            }
        }
        // Any goals whose project wasn't in `projects` list
        for g in &self.snap.goals {
            if !self.snap.projects.iter().any(|p| p.name == g.project) {
                out.push(OverseerTarget::Goal { id: g.id.clone(), project: g.project.clone() });
            }
        }
        out
    }

    pub fn selected_overseer_target(&self) -> OverseerTarget {
        let targets = self.overseer_targets();
        targets.get(self.sel.overseer).cloned().unwrap_or(OverseerTarget::Global)
    }

    pub fn goal_by_id(&self, id: &str) -> Option<&Goal> {
        self.snap.goals.iter().find(|g| g.id == id)
    }

    pub fn active_goals_count(&self) -> usize {
        self.snap.goals.iter().filter(|g| g.status == "active" || g.status == "blocked").count()
    }

    pub fn pending_approvals_count(&self) -> usize {
        self.snap
            .inbox
            .iter()
            .filter(|it| matches!(it.kind.as_str(), "approval" | "edit_approval" | "repeat_paused"))
            .count()
    }

    pub fn active_cooldowns(&self) -> Vec<&RouteInfo> {
        let now = self.now();
        self.snap
            .routes
            .iter()
            .filter(|r| r.health_state == "cooldown" || r.cooldown_until.is_some_and(|u| u > now))
            .collect()
    }

    pub fn matches_filter(&self, t: &Task) -> bool {
        if self.filter.is_empty() {
            return true;
        }
        let f = self.filter.to_lowercase();
        let hay = format!(
            "{} {} {} {} {} {} {}",
            t.id,
            t.title,
            t.task_type,
            t.complexity,
            t.effective_state(),
            t.route_pin.as_deref().unwrap_or(""),
            t.hold_reason.as_deref().unwrap_or("")
        )
        .to_lowercase();
        f.split_whitespace().all(|w| hay.contains(w))
    }

    pub fn lane_of(t: &Task) -> usize {
        match t.effective_state() {
            "ready" => 0,
            "claimed" | "running" => 1,
            "done" => 3,
            "dead" | "cancelled" => 4,
            _ => 2,
        }
    }

    pub fn lanes(&self) -> [Vec<&Task>; 5] {
        let mut lanes: [Vec<&Task>; 5] = Default::default();
        let proj_filter = self.project_name();
        let goal_filter = if self.screen == Screen::Board { None } else { self.selected_overseer_target().goal_id().map(str::to_string) };
        let _ = goal_filter;
        for t in &self.snap.tasks {
            if proj_filter.is_some_and(|p| p != t.project) || !self.matches_filter(t) {
                continue;
            }
            lanes[Self::lane_of(t)].push(t);
        }
        lanes[2].sort_by(|a, b| {
            let key = |t: &Task| {
                if !t.deps.is_empty() {
                    (0u8, t.created_at)
                } else if let Some(nb) = t.not_before {
                    (1, nb)
                } else {
                    (2, t.created_at)
                }
            };
            key(a).partial_cmp(&key(b)).unwrap_or(std::cmp::Ordering::Equal)
        });
        for l in [3, 4] {
            lanes[l].sort_by(|a, b| b.updated_at.partial_cmp(&a.updated_at).unwrap_or(std::cmp::Ordering::Equal));
        }
        lanes
    }

    pub fn task(&self, id: &str) -> Option<&Task> {
        self.snap.tasks.iter().find(|t| t.id == id)
    }

    pub fn selected_id(&self) -> Option<String> {
        if let Some(id) = &self.card {
            return Some(id.clone());
        }
        match self.screen {
            Screen::Board => self.lanes()[self.sel.lane].get(self.sel.lane_idx[self.sel.lane]).map(|t| t.id.clone()),
            Screen::Running => self.snap.runner.children.get(self.sel.run).and_then(|c| c.task_id.clone()),
            Screen::Ops if self.sel.ops == 3 => self.feed.iter().rev().nth(self.sel.feed).and_then(|e| e.task_id.clone()),
            _ => None,
        }
    }

    fn project_of_task(&self, id: &str) -> Option<String> {
        self.task(id).map(|t| t.project.clone())
    }

    pub fn running_children(&self) -> usize {
        self.snap.runner.children.len() + self.snap.runner.jobs.len()
    }

    // ------------------------------------------------------------------ messages from workers
    pub fn on_msg(&mut self, m: Msg) {
        match m {
            Msg::Snapshot(s, took) => self.on_snapshot(*s, took),
            Msg::SnapshotErr(e) => self.err = Some(e),
            Msg::Detail(id, r) => match r {
                Ok(d) => {
                    self.detail_err = None;
                    self.detail = Some((id, *d, Instant::now()));
                }
                Err(e) => self.detail_err = Some(e),
            },
            Msg::Action(label, r) => {
                match r {
                    Ok(s) => self.toast(format!("{label}: {}", if s.is_empty() { "ok" } else { &s }), false),
                    Err(e) => self.toast(format!("{label} failed: {e}"), true),
                }
                self.refresh();
                self.detail_wanted = None;
                self.detail = None;
            }
            Msg::Ram(s) => self.ram = s,
            Msg::Gpu(s) => self.gpu = s,
            Msg::Panel(_, _) => {}
        }
    }

    pub fn on_snapshot(&mut self, mut s: Snapshot, took: Duration) {
        self.err = None;
        self.took = took;
        let first = !self.have_snap;
        let events = std::mem::take(&mut s.events);
        let old: HashMap<String, String> = self.snap.tasks.iter().map(|t| (t.id.clone(), t.status.clone())).collect();
        let gen = s.ts;
        if !first {
            for t in &s.tasks {
                let recent = t.updated_at > gen - 15.0;
                let changed = match old.get(&t.id) {
                    Some(prev) => *prev != t.status,
                    None => recent,
                };
                if !changed {
                    continue;
                }
                match t.status.as_str() {
                    "done" => self.pending.push((PendingKind::Done, t.id.clone(), Instant::now())),
                    "dead" if !t.is_negative() => {
                        self.pending.push((PendingKind::Dead, t.id.clone(), Instant::now()));
                        self.ring(format!("dead: {}", t.title));
                    }
                    _ => {}
                }
            }
        }
        self.snap = s;
        self.have_snap = true;
        let mut fresh = 0;
        for e in events {
            if e.id > self.feed_last {
                self.feed_last = e.id;
                self.feed.push_back(e);
                fresh += 1;
            }
        }
        while self.feed.len() > FEED_MAX {
            self.feed.pop_front();
        }
        if !first && fresh > 0 {
            self.feed_fresh = fresh.min(12);
        }
        self.clamp_selection();
    }

    fn ring(&mut self, text: String) {
        if self.cfg.bell {
            self.bell = Some(text);
        }
    }

    pub fn clamp_selection(&mut self) {
        let targets_len = self.overseer_targets().len();
        self.sel.overseer = self.sel.overseer.min(targets_len.saturating_sub(1));
        self.sel.project = self.sel.project.min(self.snap.projects.len());
        let lens: Vec<usize> = self.lanes().iter().map(Vec::len).collect();
        for (i, n) in lens.into_iter().enumerate() {
            self.sel.lane_idx[i] = self.sel.lane_idx[i].min(n.saturating_sub(1));
        }
        self.sel.run = self.sel.run.min(self.snap.runner.children.len().saturating_sub(1));
        self.sel.route = self.sel.route.min(self.snap.routes.len().saturating_sub(1));
        self.sel.ops_proj = self.sel.ops_proj.min(self.snap.projects.len().saturating_sub(1));
        self.sel.ops_res = self.sel.ops_res.min(self.snap.resources.len().saturating_sub(1));
        self.sel.feed = self.sel.feed.min(self.feed.len().saturating_sub(1));
    }

    // ------------------------------------------------------------------ talking to workers
    pub fn refresh(&mut self) {
        if let Some(t) = &self.tx_poll {
            let _ = t.send(PollCmd::Refresh);
        }
    }

    pub fn set_screen(&mut self, s: Screen) {
        if s != self.screen {
            self.screen = s;
            self.transition_pending = true;
            if s != Screen::Board {
                self.card = None;
            }
        }
        self.after_navigation();
    }

    pub fn open_card(&mut self, id: String) {
        self.card = Some(id);
        self.sel.card_scroll = 0;
        self.detail = None;
        self.set_screen(Screen::Board);
    }

    pub fn after_navigation(&mut self) {
        if let Some(id) = self.card.clone() {
            let have = self.detail.as_ref().is_some_and(|(d, _, at)| *d == id && at.elapsed() < Duration::from_secs(6));
            let asked = self.detail_wanted.as_ref().is_some_and(|(d, at)| *d == id && at.elapsed() < Duration::from_secs(6));
            if !have && !asked {
                if let Some(tx) = self.tx_msg.clone() {
                    let p = self.project_of_task(&id);
                    workers::fetch_detail(self.ab.clone(), id.clone(), p, tx);
                }
                self.detail_wanted = Some((id, Instant::now()));
            }
        }
        let tail = if self.screen == Screen::Running {
            self.snap.runner.children.get(self.sel.run).map(|c| c.run_id)
        } else {
            None
        };
        if tail != self.tail_sent {
            self.tail_sent = tail;
            if let Some(t) = &self.tx_poll {
                let _ = t.send(PollCmd::Tail(tail));
            }
        }
    }

    pub fn tick(&mut self) {
        if let Some((_, at, _)) = &self.toast {
            if at.elapsed() > Duration::from_secs(6) {
                self.toast = None;
            }
        }
        self.after_navigation();
    }

    pub fn act(&mut self, label: impl Into<String>, args: Vec<String>) {
        let label = label.into();
        match self.tx_msg.clone() {
            Some(tx) => {
                self.toast(format!("{label} …"), false);
                workers::run_action(self.ab.clone(), label, args, tx);
            }
            None => self.toast(format!("{label}: not connected"), true),
        }
    }

    pub fn ask(&mut self, text: impl Into<String>, label: impl Into<String>, args: Vec<String>) {
        self.mode = Mode::Confirm(Confirm { text: text.into(), label: label.into(), args });
    }

    fn short(id: &str) -> String {
        id.chars().take(8).collect()
    }

    fn prompt(&mut self, title: &str, hint: &str, buf: &str, kind: PromptKind) {
        self.mode = Mode::Prompt(Prompt { title: title.into(), hint: hint.into(), buf: buf.into(), kind });
    }

    // ------------------------------------------------------------------ Overseer actions
    pub fn send_chat(&mut self, text: &str) {
        let msg = text.trim();
        if msg.is_empty() {
            return;
        }
        let target = self.selected_overseer_target();
        let proj = target.project().map(str::to_string).or_else(|| self.project_name().map(str::to_string));
        let mut args = vec!["chat".into(), msg.to_string()];
        if let Some(p) = proj {
            args.push("-p".into());
            args.push(p);
        }
        self.act("chat", args);
    }

    pub fn open_goal_prompt(&mut self) {
        let proj = self
            .selected_overseer_target()
            .project()
            .map(str::to_string)
            .or_else(|| self.project_name().map(str::to_string));
        let hint = match &proj {
            Some(p) => format!("project: {p} · Enter to create goal"),
            None => "Enter to create goal in default project".into(),
        };
        self.prompt("New Goal for Overseer", &hint, "", PromptKind::Goal(proj));
    }

    // ------------------------------------------------------------------ Task & Run actions
    fn need_card(&mut self) -> Option<String> {
        let id = self.selected_id();
        if id.is_none() {
            self.toast("no task selected", true);
        }
        id
    }

    pub fn do_retry(&mut self) {
        if let Some(id) = self.need_card() {
            let args = vec!["task".into(), "retry".into(), id.clone()];
            self.ask(format!("Retry {} (reopen with fresh attempts)?", Self::short(&id)), format!("retry {}", Self::short(&id)), args);
        }
    }

    pub fn do_cancel(&mut self) {
        if let Some(id) = self.need_card() {
            let args = vec!["task".into(), "cancel".into(), id.clone()];
            self.ask(format!("Cancel {}? A running agent is killed.", Self::short(&id)), format!("cancel {}", Self::short(&id)), args);
        }
    }

    pub fn do_merge(&mut self) {
        if let Some(id) = self.need_card() {
            let args = vec!["task".into(), "merge".into(), id.clone()];
            self.ask(format!("Merge worktree branch of {}?", Self::short(&id)), format!("merge {}", Self::short(&id)), args);
        }
    }

    pub fn do_done(&mut self) {
        if let Some(id) = self.need_card() {
            let args = vec!["task".into(), "done".into(), id.clone()];
            self.ask(format!("Mark {} done?", Self::short(&id)), format!("done {}", Self::short(&id)), args);
        }
    }

    pub fn do_approve(&mut self, always: bool) {
        if let Some(id) = self.need_card() {
            let mut args = vec!["task".into(), "approve".into(), id.clone()];
            if always {
                args.push("--always".into());
            }
            let msg = if always {
                format!("Approve {} and always allow future proposals in its project?", Self::short(&id))
            } else {
                format!("Approve proposal/edit on {}?", Self::short(&id))
            };
            self.ask(msg, format!("approve {}", Self::short(&id)), args);
        }
    }

    pub fn do_deny(&mut self) {
        if let Some(id) = self.need_card() {
            let args = vec!["task".into(), "deny".into(), id.clone()];
            self.ask(format!("Deny proposal/edit on {} and remember preference?", Self::short(&id)), format!("deny {}", Self::short(&id)), args);
        }
    }

    pub fn do_kill(&mut self) {
        let run = self.snap.runner.children.get(self.sel.run).map(|c| c.run_id);
        match run {
            Some(r) => self.ask(
                format!("Kill run {r}?"),
                format!("kill run {r}"),
                vec!["sys".into(), "runner".into(), "kill".into(), r.to_string()],
            ),
            None => self.toast("no live run selected", true),
        }
    }

    pub fn do_prompt(&mut self, which: char) {
        let Some(id) = self.need_card() else { return };
        let cur = self.task(&id).cloned();
        match which {
            'n' => self.prompt(&format!("Note on {}", Self::short(&id)), "Enter to post, Esc to cancel", "", PromptKind::Note(id)),
            'P' => {
                let v = cur.map(|t| t.priority.to_string()).unwrap_or_default();
                self.prompt(&format!("Priority of {}", Self::short(&id)), "integer, higher runs first", &v, PromptKind::Priority(id));
            }
            'E' => {
                self.prompt(
                    &format!("Edit {}", Self::short(&id)),
                    "flags e.g. --priority 5 --complexity hard --route-pin claude:sonnet",
                    "",
                    PromptKind::Edit(id),
                );
            }
            _ => {}
        }
    }

    pub fn submit_prompt(&mut self, p: Prompt) {
        let text = p.buf.trim().to_string();
        if text.is_empty() {
            return;
        }
        match p.kind {
            PromptKind::Goal(proj) => {
                let mut args = vec!["goal".into(), text.clone()];
                if let Some(pr) = proj {
                    args.push("-p".into());
                    args.push(pr);
                }
                self.act(format!("goal {}", Self::short(&text)), args);
            }
            PromptKind::Note(id) => {
                self.act(format!("note {}", Self::short(&id)), vec!["task".into(), "note".into(), id, text]);
            }
            PromptKind::Priority(id) => {
                self.act(format!("priority {}", Self::short(&id)), vec!["task".into(), "edit".into(), id, "--priority".into(), text]);
            }
            PromptKind::Edit(id) => {
                let mut args = vec!["task".into(), "edit".into(), id.clone()];
                args.extend(split_args(&text));
                self.act(format!("edit {}", Self::short(&id)), args);
            }
            PromptKind::Raw => {
                let a = split_args(&text);
                self.act(format!("ab {}", text.chars().take(24).collect::<String>()), a);
            }
        }
    }

    // ------------------------------------------------------------------ Route / Ops actions
    pub fn toggle_route(&mut self) {
        let Some(r) = self.snap.routes.get(self.sel.route).cloned() else { return };
        let verb = if r.enabled { "disable" } else { "enable" };
        self.act(format!("{verb} {}", r.route_key), vec!["route".into(), verb.into(), r.route_key]);
    }

    pub fn runner_verb(&mut self, verb: &str) {
        match verb {
            "start" | "up" => self.act("runner start", vec!["up".into()]),
            "pause" | "resume" => self.act(format!("runner {verb}"), vec!["sys".into(), "runner".into(), verb.into()]),
            "drain" | "reload" | "stop" => {
                let text = match verb {
                    "drain" => "Drain the runner? It starts nothing new and stops when running agents finish.",
                    "reload" => "Reload the runner? It re-executes with the code on disk and keeps running agents.",
                    _ => "Stop the runner after running agents finish?",
                };
                self.ask(text, format!("runner {verb}"), vec!["sys".into(), "runner".into(), verb.into()]);
            }
            _ => {}
        }
    }

    pub fn slots_delta(&mut self, d: i64) {
        let n = (self.snap.runner.slots + d).max(1);
        self.act(format!("slots {n}"), vec!["sys".into(), "runner".into(), "slots".into(), n.to_string()]);
    }

    pub fn ops_enter(&mut self) {
        match self.sel.ops {
            1 => {
                if let Some(p) = self.snap.projects.get(self.sel.ops_proj).cloned() {
                    let next_paused = if p.paused { "false" } else { "true" };
                    let args = vec!["projects".into(), "set".into(), p.name.clone(), "--paused".into(), next_paused.into()];
                    if p.paused {
                        self.act(format!("resume {}", p.name), args);
                    } else {
                        self.ask(format!("Pause project {}? Nothing on it starts until resumed.", p.name), format!("pause {}", p.name), args);
                    }
                }
            }
            3 => {
                if let Some(id) = self.selected_id() {
                    self.open_card(id);
                }
            }
            _ => {}
        }
    }

    pub fn select_project(&mut self, idx: usize) {
        self.sel.project = idx.min(self.snap.projects.len());
        let name = self.project_name().map(String::from);
        if let Some(t) = &self.tx_poll {
            let _ = t.send(PollCmd::Project(name));
        }
        self.clamp_selection();
    }

    // ------------------------------------------------------------------ palette
    pub const COMMANDS: [&'static str; 26] = [
        "overseer",
        "board",
        "running",
        "routes",
        "ops",
        "chat",
        "goal",
        "pause",
        "resume",
        "drain",
        "reload",
        "stop",
        "slots",
        "selfheal",
        "approve",
        "deny",
        "retry",
        "cancel",
        "done",
        "merge",
        "note",
        "refresh",
        "fx",
        "bell",
        "ab",
        "quit",
    ];

    pub fn palette_exec(&mut self, line: &str) {
        let line = line.trim();
        let (cmd, rest) = line.split_once(' ').map(|(a, b)| (a, b.trim())).unwrap_or((line, ""));
        if cmd.is_empty() {
            return;
        }
        if let Some(s) = Screen::from_name(cmd) {
            if s == Screen::Board && !rest.is_empty() {
                let idx = if rest == "all" {
                    Some(0)
                } else {
                    self.snap.projects.iter().position(|p| p.name == rest).map(|i| i + 1)
                };
                match idx {
                    Some(i) => self.select_project(i),
                    None => self.toast(format!("no project {rest}"), true),
                }
            }
            self.set_screen(s);
            return;
        }
        match cmd {
            "chat" => {
                if rest.is_empty() {
                    self.set_screen(Screen::Overseer);
                    self.mode = Mode::ChatInput;
                } else {
                    self.send_chat(rest);
                }
            }
            "goal" => {
                if rest.is_empty() {
                    self.open_goal_prompt();
                } else {
                    let proj = self.project_name().map(str::to_string);
                    let mut args = vec!["goal".into(), rest.to_string()];
                    if let Some(p) = proj {
                        args.push("-p".into());
                        args.push(p);
                    }
                    self.act("goal", args);
                }
            }
            "pause" | "resume" | "start" | "up" | "drain" | "reload" | "stop" => self.runner_verb(cmd),
            "slots" => match rest {
                "+" => self.slots_delta(1),
                "-" => self.slots_delta(-1),
                n if n.parse::<u32>().is_ok() => self.act(format!("slots {n}"), vec!["sys".into(), "runner".into(), "slots".into(), n.into()]),
                _ => self.toast("usage: slots N | slots + | slots -", true),
            },
            "selfheal" => self.act("selfheal", vec!["sys".into(), "selfheal".into()]),
            "approve" => self.do_approve(rest == "always"),
            "deny" => self.do_deny(),
            "retry" => self.do_retry(),
            "cancel" => self.do_cancel(),
            "done" => self.do_done(),
            "merge" => self.do_merge(),
            "kill" => self.do_kill(),
            "note" => {
                self.do_prompt('n');
                if !rest.is_empty() {
                    if let Mode::Prompt(mut p) = std::mem::replace(&mut self.mode, Mode::Normal) {
                        p.buf = rest.to_string();
                        self.submit_prompt(p);
                    }
                }
            }
            "refresh" => self.refresh(),
            "fx" => {
                let on = rest != "off";
                if on {
                    self.fx.enabled = true;
                } else {
                    self.fx.disable();
                }
                self.toast(format!("effects {}", if on { "on" } else { "off" }), false);
            }
            "bell" => {
                self.cfg.bell = rest != "off";
                self.toast(format!("bell {}", if self.cfg.bell { "on" } else { "off" }), false);
            }
            "ab" => {
                if rest.is_empty() {
                    self.toast("usage: ab VERB ARGS...", true);
                } else {
                    self.act(format!("ab {}", rest.chars().take(24).collect::<String>()), split_args(rest));
                }
            }
            "help" | "?" => self.mode = Mode::Help,
            "quit" | "q" => self.quit = true,
            _ => self.toast(format!("unknown command: {cmd} (try ?)"), true),
        }
    }

    // ------------------------------------------------------------------ keys
    pub fn on_key(&mut self, k: KeyEvent) {
        if k.modifiers.contains(KeyModifiers::CONTROL) && k.code == KeyCode::Char('c') {
            self.quit = true;
            return;
        }
        match self.mode.clone() {
            Mode::Help => {
                if matches!(k.code, KeyCode::Esc | KeyCode::Char('?') | KeyCode::Char('q') | KeyCode::Enter) {
                    self.mode = Mode::Normal;
                }
            }
            Mode::Confirm(c) => match k.code {
                KeyCode::Char('y') | KeyCode::Char('Y') | KeyCode::Enter => {
                    self.mode = Mode::Normal;
                    self.act(c.label, c.args);
                }
                _ => self.mode = Mode::Normal,
            },
            Mode::ChatInput => self.chat_input_key(k),
            Mode::Prompt(mut p) => match k.code {
                KeyCode::Esc => self.mode = Mode::Normal,
                KeyCode::Enter => {
                    self.mode = Mode::Normal;
                    self.submit_prompt(p);
                }
                KeyCode::Backspace => {
                    p.buf.pop();
                    self.mode = Mode::Prompt(p);
                }
                KeyCode::Char(c) if !k.modifiers.contains(KeyModifiers::CONTROL) => {
                    p.buf.push(c);
                    self.mode = Mode::Prompt(p);
                }
                _ => {}
            },
            Mode::Filter | Mode::Palette => {
                let palette = matches!(self.mode, Mode::Palette);
                match k.code {
                    KeyCode::Esc => {
                        if !palette {
                            self.filter.clear();
                        }
                        self.input.clear();
                        self.mode = Mode::Normal;
                        self.clamp_selection();
                    }
                    KeyCode::Enter => {
                        let line = std::mem::take(&mut self.input);
                        self.mode = Mode::Normal;
                        if palette {
                            self.palette_exec(&line);
                        }
                    }
                    KeyCode::Tab if palette => {
                        if let Some(c) = Self::COMMANDS.iter().find(|c| c.starts_with(self.input.as_str()) && !self.input.contains(' ')) {
                            self.input = format!("{c} ");
                        }
                    }
                    KeyCode::Backspace => {
                        self.input.pop();
                        if !palette {
                            self.filter = self.input.clone();
                            self.clamp_selection();
                        }
                    }
                    KeyCode::Char(c) if !k.modifiers.contains(KeyModifiers::CONTROL) => {
                        self.input.push(c);
                        if !palette {
                            self.filter = self.input.clone();
                            self.clamp_selection();
                        }
                    }
                    _ => {}
                }
            }
            Mode::Normal => self.normal_key(k),
        }
    }

    fn clamp_chat_cursor(&mut self) {
        let mut idx = self.chat_cursor.min(self.chat_buf.len());
        while idx > 0 && !self.chat_buf.is_char_boundary(idx) {
            idx -= 1;
        }
        self.chat_cursor = idx;
    }

    fn chat_input_key(&mut self, k: KeyEvent) {
        self.clamp_chat_cursor();
        let ctrl = k.modifiers.contains(KeyModifiers::CONTROL);
        let shift_or_alt = k.modifiers.contains(KeyModifiers::SHIFT) || k.modifiers.contains(KeyModifiers::ALT);
        match k.code {
            KeyCode::Esc => self.mode = Mode::Normal,
            KeyCode::Enter if shift_or_alt => {
                self.chat_buf.insert(self.chat_cursor, '\n');
                self.chat_cursor += 1;
            }
            KeyCode::Enter => {
                let msg = std::mem::take(&mut self.chat_buf);
                self.chat_cursor = 0;
                self.mode = Mode::Normal;
                self.send_chat(&msg);
            }
            KeyCode::Left => {
                if let Some((prev, _)) = self.chat_buf[..self.chat_cursor].char_indices().next_back() {
                    self.chat_cursor = prev;
                }
            }
            KeyCode::Right => {
                if let Some(ch) = self.chat_buf[self.chat_cursor..].chars().next() {
                    self.chat_cursor += ch.len_utf8();
                }
            }
            KeyCode::Home => self.chat_cursor = 0,
            KeyCode::End => self.chat_cursor = self.chat_buf.len(),
            KeyCode::Char('a') if ctrl => self.chat_cursor = 0,
            KeyCode::Char('e') if ctrl => self.chat_cursor = self.chat_buf.len(),
            KeyCode::Char('u') if ctrl => {
                self.chat_buf.drain(..self.chat_cursor);
                self.chat_cursor = 0;
            }
            KeyCode::Char('w') if ctrl => {
                let before = &self.chat_buf[..self.chat_cursor];
                let trimmed = before.trim_end_matches(|c: char| c.is_whitespace());
                let cut = trimmed
                    .rfind(|c: char| c.is_whitespace())
                    .map(|i| i + trimmed[i..].chars().next().map_or(1, char::len_utf8))
                    .unwrap_or(0);
                self.chat_buf.drain(cut..self.chat_cursor);
                self.chat_cursor = cut;
            }
            KeyCode::Backspace => {
                if let Some((prev, _)) = self.chat_buf[..self.chat_cursor].char_indices().next_back() {
                    self.chat_buf.drain(prev..self.chat_cursor);
                    self.chat_cursor = prev;
                }
            }
            KeyCode::Delete => {
                if let Some(ch) = self.chat_buf[self.chat_cursor..].chars().next() {
                    self.chat_buf.drain(self.chat_cursor..self.chat_cursor + ch.len_utf8());
                }
            }
            KeyCode::Char(c) if !ctrl => {
                self.chat_buf.insert(self.chat_cursor, c);
                self.chat_cursor += c.len_utf8();
            }
            _ => {}
        }
    }

    fn normal_key(&mut self, k: KeyEvent) {
        let shift = k.modifiers.contains(KeyModifiers::SHIFT);
        match k.code {
            KeyCode::Char('q') => self.quit = true,
            KeyCode::Char('?') => self.mode = Mode::Help,
            KeyCode::Char(':') => {
                self.input.clear();
                self.mode = Mode::Palette;
            }
            KeyCode::Char('/') => {
                self.input = self.filter.clone();
                self.mode = Mode::Filter;
            }
            KeyCode::Esc => {
                if self.card.is_some() {
                    self.card = None;
                } else {
                    self.filter.clear();
                    self.clamp_selection();
                }
            }
            KeyCode::Tab => self.set_screen(Screen::ALL[(self.screen.index() + 1) % Screen::ALL.len()]),
            KeyCode::BackTab => self.set_screen(Screen::ALL[(self.screen.index() + Screen::ALL.len() - 1) % Screen::ALL.len()]),
            KeyCode::Char(c @ '1'..='5') => self.set_screen(Screen::ALL[c as usize - '1' as usize]),
            KeyCode::F(5) => self.refresh(),
            KeyCode::Char('b') if self.screen != Screen::Ops => {
                let n = self.snap.projects.len() + 1;
                self.select_project((self.sel.project + 1) % n);
            }
            KeyCode::Char('j') | KeyCode::Down => self.move_sel(1),
            KeyCode::Char('k') | KeyCode::Up if !shift => self.move_sel(-1),
            KeyCode::Char('g') if self.screen == Screen::Overseer => self.open_goal_prompt(),
            KeyCode::Char('g') | KeyCode::Home if self.screen != Screen::Ops => self.move_to(0),
            KeyCode::Char('G') | KeyCode::End => self.move_to(usize::MAX),
            KeyCode::PageDown => self.move_sel(10),
            KeyCode::PageUp => self.move_sel(-10),
            KeyCode::Char('h') if self.screen == Screen::Ops => self.act("selfheal", vec!["sys".into(), "selfheal".into()]),
            KeyCode::Char('h') | KeyCode::Left => self.move_lane(-1),
            KeyCode::Char('l') | KeyCode::Right => self.move_lane(1),
            _ => self.screen_key(k),
        }
        self.after_navigation();
    }

    fn screen_key(&mut self, k: KeyEvent) {
        let c = match k.code {
            KeyCode::Char(c) => c,
            KeyCode::Enter => '\n',
            _ => return,
        };
        match self.screen {
            Screen::Overseer => match c {
                'i' | '\n' => self.mode = Mode::ChatInput,
                'g' => self.open_goal_prompt(),
                _ => {}
            },
            Screen::Board => match c {
                '\n' => {
                    if self.card.is_none() {
                        if let Some(id) = self.selected_id() {
                            self.open_card(id);
                        }
                    }
                }
                'r' => self.do_retry(),
                'a' => self.do_approve(false),
                'A' => self.do_approve(true),
                'X' => self.do_deny(),
                'x' => self.do_cancel(),
                'n' => self.do_prompt('n'),
                'm' => self.do_merge(),
                'D' => self.do_done(),
                'P' => self.do_prompt('P'),
                'E' => self.do_prompt('E'),
                _ => {}
            },
            Screen::Running => match c {
                '\n' => {
                    if let Some(id) = self.selected_id() {
                        self.open_card(id);
                    }
                }
                'K' => self.do_kill(),
                'x' => self.do_cancel(),
                'n' => self.do_prompt('n'),
                _ => {}
            },
            Screen::Routes => match c {
                '\n' | 't' => self.toggle_route(),
                _ => {}
            },
            Screen::Ops => match c {
                '\n' | ' ' => self.ops_enter(),
                'p' => {
                    let verb = if self.snap.runner.paused { "resume" } else { "pause" };
                    self.runner_verb(verb);
                }
                'd' => self.runner_verb("drain"),
                'R' => self.runner_verb("reload"),
                'S' => self.runner_verb("stop"),
                '+' | '=' => self.slots_delta(1),
                '-' => self.slots_delta(-1),
                'h' => self.act("selfheal", vec!["sys".into(), "selfheal".into()]),
                _ => {}
            },
        }
    }

    fn move_lane(&mut self, d: i64) {
        match self.screen {
            Screen::Board if self.card.is_none() => self.sel.lane = (self.sel.lane as i64 + d).clamp(0, 4) as usize,
            Screen::Ops => self.sel.ops = (self.sel.ops as i64 + d).clamp(0, 3) as usize,
            _ => {}
        }
    }

    pub fn move_sel(&mut self, d: i64) {
        let step = |cur: usize, len: usize| -> usize { (cur as i64 + d).clamp(0, len.saturating_sub(1) as i64) as usize };
        if self.screen == Screen::Board && self.card.is_some() {
            self.sel.card_scroll = (self.sel.card_scroll as i64 + d).max(0) as u16;
            return;
        }
        match self.screen {
            Screen::Overseer => {
                let len = self.overseer_targets().len();
                self.sel.overseer = step(self.sel.overseer, len);
                self.sel.chat_scroll = 0;
            }
            Screen::Board => {
                let lens: Vec<usize> = self.lanes().iter().map(Vec::len).collect();
                let l = self.sel.lane;
                self.sel.lane_idx[l] = step(self.sel.lane_idx[l], lens[l]);
            }
            Screen::Running => self.sel.run = step(self.sel.run, self.snap.runner.children.len()),
            Screen::Routes => self.sel.route = step(self.sel.route, self.snap.routes.len()),
            Screen::Ops => match self.sel.ops {
                1 => self.sel.ops_proj = step(self.sel.ops_proj, self.snap.projects.len()),
                2 => self.sel.ops_res = step(self.sel.ops_res, self.snap.resources.len()),
                3 => self.sel.feed = step(self.sel.feed, self.feed.len()),
                _ => {}
            },
        }
    }

    fn move_to(&mut self, pos: usize) {
        let d = if pos == 0 { -100000 } else { 100000 };
        self.move_sel(d);
    }

    pub fn on_mouse(&mut self, m: MouseEvent) {
        match m.kind {
            MouseEventKind::ScrollDown => self.move_sel(1),
            MouseEventKind::ScrollUp => self.move_sel(-1),
            MouseEventKind::Down(MouseButton::Left) => {
                let hit = self
                    .hits
                    .iter()
                    .rev()
                    .find(|(r, _)| m.column >= r.x && m.column < r.x + r.width && m.row >= r.y && m.row < r.y + r.height)
                    .map(|(_, h)| h.clone());
                match hit {
                    Some(Hit::Tab(s)) => self.set_screen(s),
                    Some(Hit::Overseer(i)) => {
                        self.sel.overseer = i;
                        self.sel.chat_scroll = 0;
                    }
                    Some(Hit::Lane(l, i)) => {
                        self.sel.lane = l;
                        self.sel.lane_idx[l] = i;
                    }
                    Some(Hit::Run(i)) => self.sel.run = i,
                    Some(Hit::Route(i)) => self.sel.route = i,
                    Some(Hit::Feed(i)) => self.sel.feed = i,
                    None => {}
                }
                self.after_navigation();
            }
            _ => {}
        }
    }

    // ------------------------------------------------------------------ drawing with effects
    pub fn draw(&mut self, f: &mut Frame, dt: Duration) {
        crate::ui::render(self, f);
        if !self.fx.enabled {
            self.pending.clear();
            return;
        }
        let full = f.area();
        if self.startup_pending {
            self.startup_pending = false;
            self.fx.startup(full);
        }
        if self.transition_pending {
            self.transition_pending = false;
            self.fx.transition(self.content);
        }
        if self.feed_fresh > 0 {
            let n = self.feed_fresh as u16;
            self.feed_fresh = 0;
            if self.screen == Screen::Ops && self.feed_area.height > 0 {
                let a = Rect { height: n.min(self.feed_area.height), ..self.feed_area };
                self.fx.feed_in(a);
            }
        }
        let mut keep = vec![];
        for (kind, id, at) in std::mem::take(&mut self.pending) {
            match self.rows.get(&id) {
                Some(r) => match kind {
                    PendingKind::Done => self.fx.flash_done(&id, *r),
                    PendingKind::Dead => self.fx.glitch_dead(&id, *r),
                },
                None if at.elapsed() < Duration::from_secs(3) => keep.push((kind, id, at)),
                None => {}
            }
        }
        self.pending = keep;
        self.fx.process(dt, f.buffer_mut(), full);
    }

    pub fn note_frame(&mut self, ms: f64) {
        if self.fx.running() {
            self.frame_ms.push_back(ms);
            if self.frame_ms.len() > 24 {
                self.frame_ms.pop_front();
            }
            if self.frame_ms.len() >= 24 && self.frame_ms.iter().sum::<f64>() / 24.0 > 45.0 {
                self.fx.disable();
                self.frame_ms.clear();
                self.toast("terminal is slow: effects switched off (:fx on to retry)", true);
            }
        }
    }
}

/// Split a command line into words, honouring simple "double" and 'single' quotes.
pub fn split_args(s: &str) -> Vec<String> {
    let mut out = vec![];
    let mut cur = String::new();
    let mut q: Option<char> = None;
    let mut any = false;
    for c in s.chars() {
        match (q, c) {
            (Some(x), c) if c == x => q = None,
            (Some(_), c) => cur.push(c),
            (None, '"') | (None, '\'') => {
                q = Some(c);
                any = true;
            }
            (None, c) if c.is_whitespace() => {
                if !cur.is_empty() || any {
                    out.push(std::mem::take(&mut cur));
                    any = false;
                }
            }
            (None, c) => cur.push(c),
        }
    }
    if !cur.is_empty() || any {
        out.push(cur);
    }
    out
}
