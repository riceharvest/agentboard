//! Rendering for AgentBoard v2 TUI (5 tabs: Overseer, Board, Running, Routes, Ops).
use crate::app::{App, Hit, Mode, OverseerTarget, Screen, LANES, OPS_SECTIONS};
use crate::model::{ChatMessage, Task};
use crate::theme::{self, base, bold, dim, fg};
use crate::util::{bar, fmt_clock, fmt_dur, fmt_hms, fmt_num, md_lines, pad, text_width, trunc};
use ratatui::layout::{Constraint, Direction, Layout, Rect};
use ratatui::style::{Color, Modifier, Style};
use ratatui::text::{Line, Span};
use ratatui::widgets::{Block, BorderType, Borders, Clear, Paragraph, Wrap};
use ratatui::Frame;
use serde_json::Value;
use unicode_width::UnicodeWidthChar;

const ACROSS: Direction = Direction::Vertical.perpendicular();

pub fn render(app: &mut App, f: &mut Frame) {
    let area = f.area();
    app.rows.clear();
    app.hits.clear();
    f.render_widget(Block::default().style(base()), area);
    if area.width < 72 || area.height < 16 {
        let msg = format!("terminal too small ({}x{}): agentboard needs at least 72x16", area.width, area.height);
        f.render_widget(Paragraph::new(msg).style(fg(theme::WARN)), area);
        return;
    }
    let hh = if area.height >= 24 { 5 } else { 4 };
    let rows = Layout::default()
        .direction(Direction::Vertical)
        .constraints([Constraint::Length(hh), Constraint::Length(1), Constraint::Min(5), Constraint::Length(1)])
        .split(area);
    header(app, f, rows[0]);
    tabs(app, f, rows[1]);
    app.content = rows[2];
    match app.screen {
        Screen::Overseer => overseer(app, f, rows[2]),
        Screen::Board => {
            if let Some(id) = app.card.clone() {
                card_detail(app, f, rows[2], &id);
            } else {
                board(app, f, rows[2]);
            }
        }
        Screen::Running => running(app, f, rows[2]),
        Screen::Routes => routes(app, f, rows[2]),
        Screen::Ops => ops(app, f, rows[2]),
    }
    footer(app, f, rows[3]);
    overlays(app, f, area);
}

fn block(title: &str, focused: bool) -> Block<'static> {
    let color = if focused { theme::ACCENT } else { Color::Rgb(70, 80, 100) };
    Block::default()
        .borders(Borders::ALL)
        .border_type(BorderType::Rounded)
        .border_style(fg(color))
        .title(Span::styled(format!(" {title} "), if focused { fg(theme::ACCENT).add_modifier(Modifier::BOLD) } else { dim() }))
        .style(base())
}

fn sp(s: impl Into<String>, st: Style) -> Span<'static> {
    Span::styled(s.into(), st)
}

#[derive(Clone, Copy)]
enum InputItem {
    Ch(char),
    Cursor,
}

impl InputItem {
    fn width(self) -> usize {
        match self {
            InputItem::Ch(c) => UnicodeWidthChar::width(c).unwrap_or(0),
            InputItem::Cursor => 1,
        }
    }
}

/// Word-wrap editable text to `width` columns with a `" › "` / `"   "` gutter and inline `"▌"` cursor.
/// Returns `(lines, cursor_row)` so the caller can auto-grow and scroll to always keep the cursor visible.
fn wrap_input_with_cursor(text: &str, cursor_byte: usize, width: usize) -> (Vec<Line<'static>>, usize) {
    let mut cur = cursor_byte.min(text.len());
    while cur > 0 && !text.is_char_boundary(cur) {
        cur -= 1;
    }
    let avail = width.saturating_sub(3).max(1);

    let mut items: Vec<InputItem> = Vec::with_capacity(text.chars().count() + 1);
    let mut inserted_cursor = false;
    for (idx, ch) in text.char_indices() {
        if idx == cur && !inserted_cursor {
            items.push(InputItem::Cursor);
            inserted_cursor = true;
        }
        items.push(InputItem::Ch(ch));
    }
    if !inserted_cursor {
        items.push(InputItem::Cursor);
    }

    let mut rows: Vec<Vec<InputItem>> = vec![vec![]];
    let mut col = 0usize;
    let mut i = 0usize;
    while i < items.len() {
        match items[i] {
            InputItem::Ch('\n') => {
                rows.push(vec![]);
                col = 0;
                i += 1;
            }
            InputItem::Ch(c) if c.is_whitespace() => {
                let cw = InputItem::Ch(c).width();
                if col + cw > avail && col > 0 {
                    rows.push(vec![]);
                    col = 0;
                }
                rows.last_mut().unwrap().push(InputItem::Ch(c));
                col += cw;
                i += 1;
            }
            _ => {
                let start = i;
                let mut word_w = 0usize;
                while i < items.len() {
                    match items[i] {
                        InputItem::Ch('\n') => break,
                        InputItem::Ch(c) if c.is_whitespace() => break,
                        it => {
                            word_w += it.width();
                            i += 1;
                        }
                    }
                }
                if col > 0 && col + word_w > avail && word_w <= avail {
                    rows.push(vec![]);
                    col = 0;
                }
                for &it in &items[start..i] {
                    let iw = it.width();
                    if col > 0 && col + iw > avail {
                        rows.push(vec![]);
                        col = 0;
                    }
                    rows.last_mut().unwrap().push(it);
                    col += iw;
                }
            }
        }
    }

    let mut cursor_row = 0usize;
    let mut out: Vec<Line<'static>> = Vec::with_capacity(rows.len());
    for (ri, row) in rows.into_iter().enumerate() {
        let mut spans = vec![if ri == 0 { sp(" › ", fg(theme::ACCENT)) } else { sp("   ", dim()) }];
        let mut buf = String::new();
        for it in row {
            match it {
                InputItem::Ch(c) => buf.push(c),
                InputItem::Cursor => {
                    if !buf.is_empty() {
                        spans.push(sp(std::mem::take(&mut buf), base()));
                    }
                    spans.push(sp("▌", fg(theme::ACCENT)));
                    cursor_row = ri;
                }
            }
        }
        if !buf.is_empty() {
            spans.push(sp(buf, base()));
        }
        out.push(Line::from(spans));
    }
    (out, cursor_row)
}

/// Tail-window a single-line text input so the rightmost `max_w` columns stay visible as the user types.
fn tail_window(s: &str, max_w: usize) -> String {
    if max_w == 0 || text_width(s) <= max_w {
        return s.to_string();
    }
    let keep = max_w.saturating_sub(1);
    let mut rev_chars = Vec::new();
    let mut used = 0usize;
    for ch in s.chars().rev() {
        let cw = UnicodeWidthChar::width(ch).unwrap_or(0);
        if used + cw > keep {
            break;
        }
        rev_chars.push(ch);
        used += cw;
    }
    rev_chars.reverse();
    let mut out = String::from("…");
    out.extend(rev_chars);
    out
}

fn state_color(state: &str) -> Color {
    match state {
        "done" => theme::GOOD,
        "dead" | "stuck" | "cancelled" => theme::BAD,
        "claimed" | "running" => theme::ACCENT,
        "waiting" => theme::WARN,
        _ => theme::FG,
    }
}

// ---------------------------------------------------------------------------------------------- header
fn header(app: &App, f: &mut Frame, area: Rect) {
    let snap = &app.snap;
    let r = &snap.runner;
    let age = app.age();
    let mut lines: Vec<Line> = vec![];

    let (dot, state, col) = if !app.have_snap {
        ("○", "connecting".to_string(), theme::DIM)
    } else if !r.running {
        ("●", "stopped".to_string(), theme::BAD)
    } else if r.paused {
        ("●", "paused".to_string(), theme::WARN)
    } else if r.draining {
        ("●", "draining".to_string(), theme::WARN)
    } else {
        ("●", r.state.clone().unwrap_or_else(|| "running".into()), theme::GOOD)
    };
    let mut l1 = vec![sp(format!(" {dot} "), fg(col)), sp("runner ", dim()), sp(state, fg(col).add_modifier(Modifier::BOLD))];
    if let Some(pid) = r.pid.filter(|_| r.running) {
        l1.push(sp(format!("  pid {pid}"), dim()));
    }
    if r.stale {
        l1.push(sp("  STALE", fg(theme::BAD).add_modifier(Modifier::BOLD)));
    } else if r.running && r.heartbeat_age_s.is_some_and(|h| h + age > 60.0) {
        l1.push(sp(format!("  hb {} ago", fmt_dur(r.heartbeat_age_s.unwrap_or(0.0) + age)), fg(theme::WARN)));
    }
    let total = r.slots.max(1);
    l1.push(sp("   slots ", dim()));
    l1.extend(bar(10, r.active as f64 / total as f64, None, if r.active >= total { theme::WARN } else { theme::ACCENT }));
    l1.push(sp(format!(" {}/{}", r.active, r.slots), bold()));
    l1.push(sp(format!("   goals {}", app.active_goals_count()), fg(theme::ACCENT)));
    let spent = snap.usage.spend_today_usd();
    l1.push(sp(format!("   today ${spent:.2}"), if spent > 0.0 { base() } else { dim() }));
    if let Some(lim) = snap.usage.daily_limit_usd.filter(|l| *l > 0.0) {
        l1.push(sp(format!("/${lim:.2}"), dim()));
    }
    lines.push(Line::from(l1));

    let ram = if app.ram.is_empty() {
        format!("{:.1} GiB free", r.free_gib)
    } else {
        app.ram.clone()
    };
    let mut l2 = vec![if ram.starts_with("free RAM") { sp(" ", dim()) } else { sp(" ram ", dim()) }, sp(ram, base())];
    if !app.gpu.is_empty() {
        l2.push(sp("   gpu ", dim()));
        l2.push(sp(app.gpu.clone(), base()));
    }
    lines.push(Line::from(l2));

    let cooldowns = app.active_cooldowns();
    let mut l3 = vec![sp(" cooldowns ", dim())];
    if cooldowns.is_empty() {
        l3.push(sp("none", dim()));
    } else {
        for (i, c) in cooldowns.iter().take(4).enumerate() {
            if i > 0 {
                l3.push(sp("  ·  ", dim()));
            }
            l3.push(sp(format!("{} ", c.route_key), fg(theme::WARN)));
            if let Some(until) = c.cooldown_until {
                l3.push(sp(fmt_clock((until - app.now()).max(0.0)), bold()));
            } else if let Some(why) = &c.cooldown_reason {
                l3.push(sp(trunc(why, 24), dim()));
            }
        }
    }
    lines.push(Line::from(l3));

    let title = format!("agentboard v2 · poll {} ms", app.took.as_millis());
    let inner_h = area.height.saturating_sub(2) as usize;
    lines.truncate(inner_h);
    f.render_widget(Paragraph::new(lines).style(base()).block(block(&title, false)), area);
}

// ---------------------------------------------------------------------------------------------- tabs / footer
fn tabs(app: &mut App, f: &mut Frame, area: Rect) {
    let mut spans = vec![];
    let mut x = area.x;
    let active_goals = app.active_goals_count();
    let running = app.running_children();
    let approvals = app.pending_approvals_count();
    for (i, s) in Screen::ALL.iter().enumerate() {
        let badge = match s {
            Screen::Overseer if active_goals > 0 && approvals > 0 => format!(" ({active_goals} · {approvals}!)"),
            Screen::Overseer if approvals > 0 => format!(" ({approvals}!)"),
            Screen::Overseer if active_goals > 0 => format!(" ({active_goals})"),
            Screen::Running if running > 0 => format!(" ({running})"),
            _ => String::new(),
        };
        let label = format!(" {} {}{} ", i + 1, s.title(), badge);
        let w = label.chars().count() as u16;
        let style = if *s == app.screen { theme::sel() } else { dim() };
        app.hits.push((Rect { x, y: area.y, width: w.min(area.right().saturating_sub(x)), height: 1 }, Hit::Tab(*s)));
        spans.push(sp(label, style));
        x += w;
    }
    let mut right = String::new();
    right.push_str(&format!("  project: {}", app.project_name().unwrap_or("all")));
    if !app.filter.is_empty() {
        right.push_str(&format!("  filter: {}", app.filter));
    }
    spans.push(sp(right, fg(theme::ACCENT)));
    f.render_widget(Paragraph::new(Line::from(spans)).style(base()), area);
}

fn hints(app: &App) -> &'static str {
    match app.screen {
        Screen::Overseer => "↑↓ select project/goal · i/Enter chat with Overseer · g new goal · b cycle project · : palette · ? help",
        Screen::Board if app.card.is_some() => "↑↓ scroll · Esc close detail · a approve · X deny · r retry · x cancel · n note · m merge · D done",
        Screen::Board => "↑↓ ←→ move · Enter detail · a approve · X deny · r retry · x cancel · n note · m merge · / filter · ? help",
        Screen::Running => "↑↓ select run · Enter task detail · K kill run · x cancel task · n note · ? help",
        Screen::Routes => "↑↓ select route · Enter/t enable or disable route · b project · ? help",
        Screen::Ops => "←→ pane · ↑↓ select · Enter toggle project/open · p pause/resume · d drain · R reload · S stop · +/- slots · h self-heal",
    }
}

fn footer(app: &App, f: &mut Frame, area: Rect) {
    let line = match &app.mode {
        Mode::Filter => {
            let max_in = (area.width as usize).saturating_sub(28).max(8);
            let shown = tail_window(&app.input, max_in);
            Line::from(vec![sp("/", fg(theme::ACCENT)), sp(shown, base()), sp("▌", fg(theme::ACCENT)), sp("   Enter keep · Esc clear", dim())])
        }
        Mode::Palette => {
            let max_in = (area.width as usize).saturating_sub(16).max(8);
            let shown = tail_window(&app.input, max_in);
            let sugg: Vec<&str> = App::COMMANDS.iter().copied().filter(|c| c.starts_with(app.input.split(' ').next().unwrap_or(""))).take(10).collect();
            Line::from(vec![sp(":", fg(theme::ACCENT)), sp(shown, base()), sp("▌", fg(theme::ACCENT)), sp(format!("   {}", sugg.join(" ")), dim())])
        }
        _ => {
            if let Some((t, _, err)) = &app.toast {
                Line::from(sp(format!(" {t}"), if *err { fg(theme::BAD) } else { fg(theme::GOOD) }))
            } else if let Some(e) = &app.err {
                Line::from(sp(format!(" snapshot error: {e}"), fg(theme::BAD)))
            } else {
                Line::from(sp(format!(" {}", hints(app)), dim()))
            }
        }
    };
    f.render_widget(Paragraph::new(line).style(base()), area);
}

// ---------------------------------------------------------------------------------------------- Tab 1: Overseer & Goals
fn overseer(app: &mut App, f: &mut Frame, area: Rect) {
    let cols = Layout::default().direction(ACROSS).constraints([Constraint::Percentage(38), Constraint::Percentage(62)]).split(area);

    // Left pane: Projects + Active Goals
    let targets = app.overseer_targets();
    let blk = block("projects & active goals", true);
    let inner = blk.inner(cols[0]);
    f.render_widget(blk, cols[0]);

    let mut lines: Vec<Line> = vec![];
    let mut hits: Vec<(Rect, Hit)> = vec![];
    let w = inner.width as usize;
    for (i, tgt) in targets.iter().enumerate() {
        let is_sel = i == app.sel.overseer;
        let mut line = match tgt {
            OverseerTarget::Global => Line::from(vec![sp(" ★ ", fg(theme::ACCENT)), sp("Global Overseer (overseer)", bold())]),
            OverseerTarget::Project(name) => {
                let p = app.snap.projects.iter().find(|x| &x.name == name);
                let (autonomy, cost, paused) = p.map(|x| (x.autonomy.as_str(), x.cost_mode.as_str(), x.paused)).unwrap_or(("autonomous", "balanced", false));
                let mut spans = vec![
                    sp(if paused { " ⏸ " } else { " ▸ " }, fg(if paused { theme::WARN } else { theme::ACCENT })),
                    sp(name.clone(), bold()),
                    sp(format!("  {autonomy}/{cost}"), dim()),
                ];
                if let Some(proj) = p {
                    spans.push(sp(format!("  o:{} c:{} d:{}", proj.tasks_open, proj.tasks_claimed, proj.tasks_done), dim()));
                }
                Line::from(spans)
            }
            OverseerTarget::Goal { id, .. } => {
                let g = app.goal_by_id(id);
                let (title, status, done, total) = g.map(|x| (x.title.as_str(), x.status.as_str(), x.tasks_done, x.tasks_total)).unwrap_or(("?", "active", 0, 0));
                let frac = if total > 0 { done as f64 / total as f64 } else { 0.0 };
                let st_col = match status {
                    "done" => theme::GOOD,
                    "blocked" => theme::BAD,
                    "cancelled" => theme::DIM,
                    _ => theme::ACCENT,
                };
                let mut spans = vec![sp("   • ", dim()), sp(format!("[{status}] "), fg(st_col))];
                spans.extend(bar(6, frac, None, if status == "done" { theme::GOOD } else { theme::ACCENT }));
                spans.push(sp(format!(" {done}/{total} "), dim()));
                spans.push(sp(trunc(title, w.saturating_sub(30)), base()));
                Line::from(spans)
            }
        };
        if is_sel {
            line = line.patch_style(Style::default().bg(theme::SEL_BG));
        }
        if (i as u16) < inner.height {
            hits.push((Rect { x: inner.x, y: inner.y + i as u16, width: inner.width, height: 1 }, Hit::Overseer(i)));
        }
        lines.push(line);
    }
    f.render_widget(Paragraph::new(lines).style(base()), inner);
    app.hits.extend(hits);

    // Right pane: Conversation thread + auto-growing, wrapped interactive input box
    let editing = matches!(app.mode, Mode::ChatInput);
    let input_inner_w = cols[1].width.saturating_sub(2) as usize;
    let max_input_lines = (cols[1].height / 3).clamp(3, 6) as usize;
    let (wrapped_input, cursor_row) = if editing {
        wrap_input_with_cursor(&app.chat_buf, app.chat_cursor, input_inner_w)
    } else {
        (vec![], 0)
    };
    let input_box_h = if editing {
        (wrapped_input.len().clamp(1, max_input_lines) as u16) + 2
    } else {
        3
    };
    let right_rows = Layout::default()
        .direction(Direction::Vertical)
        .constraints([Constraint::Min(5), Constraint::Length(input_box_h)])
        .split(cols[1]);
    let target = app.selected_overseer_target();
    let scope = target.scope();
    let thread_title = match &target {
        OverseerTarget::Global => "conversation · overseer".into(),
        OverseerTarget::Project(p) => format!("conversation · project:{p}"),
        OverseerTarget::Goal { id, project } => format!("conversation · {project} / {id}"),
    };
    let blk = block(&thread_title, false);
    let inner = blk.inner(right_rows[0]);
    f.render_widget(blk, right_rows[0]);

    let msgs: Vec<&ChatMessage> = app
        .snap
        .messages
        .iter()
        .filter(|m| {
            if scope == "overseer" {
                m.scope == "overseer" || app.snap.messages.iter().all(|x| x.scope != "overseer")
            } else {
                m.scope == scope
            }
        })
        .collect();

    let mut conv_lines: Vec<Line> = vec![];
    if let Some(gid) = target.goal_id() {
        if let Some(g) = app.goal_by_id(gid) {
            if !g.brief.is_empty() {
                conv_lines.push(Line::from(sp(format!("Goal brief: {}", g.brief), dim())));
                conv_lines.push(Line::from(""));
            }
        }
    }
    if msgs.is_empty() {
        conv_lines.push(Line::from(sp("  No messages in this scope yet. Press i or Enter to talk to the Overseer.", dim())));
    } else {
        for m in msgs {
            let role_col = match m.role.as_str() {
                "user" => theme::GOOD,
                "overseer" => theme::ACCENT,
                "worker" => theme::WARN,
                _ => theme::DIM,
            };
            let scope_note = if scope == "overseer" && m.scope != "overseer" {
                format!(" ({})", m.scope)
            } else {
                String::new()
            };
            conv_lines.push(Line::from(vec![
                sp(format!("{} ", fmt_hms(m.ts)), dim()),
                sp(format!("[{}/{}]{} ", m.role, m.author, scope_note), fg(role_col).add_modifier(Modifier::BOLD)),
            ]));
            for body_line in md_lines(&m.body, inner.width.saturating_sub(2) as usize) {
                conv_lines.push(body_line);
            }
            conv_lines.push(Line::from(""));
        }
    }
    let total_lines = conv_lines.len() as u16;
    let auto_scroll = total_lines.saturating_sub(inner.height);
    let scroll = auto_scroll.saturating_sub(app.sel.chat_scroll);
    f.render_widget(Paragraph::new(conv_lines).style(base()).wrap(Wrap { trim: false }).scroll((scroll, 0)), inner);

    // Interactive chat input box
    let input_title = if editing {
        if wrapped_input.len() > max_input_lines {
            format!("message Overseer (Enter sends · Shift-Enter newline · Esc cancels · line {}/{})", cursor_row + 1, wrapped_input.len())
        } else {
            "message Overseer (Enter sends · Esc cancels)".into()
        }
    } else if !app.chat_buf.is_empty() {
        format!("chat input · draft saved (press i or Enter to resume · target: {scope})")
    } else {
        "chat input (press i or Enter to type, g for new goal)".into()
    };
    let input_blk = block(&input_title, editing);
    let input_inner = input_blk.inner(right_rows[1]);
    f.render_widget(input_blk, right_rows[1]);
    if editing {
        let vis_h = input_inner.height.max(1) as usize;
        let total = wrapped_input.len();
        let scroll_y = cursor_row
            .saturating_sub(vis_h.saturating_sub(1))
            .min(total.saturating_sub(vis_h)) as u16;
        f.render_widget(Paragraph::new(wrapped_input).style(base()).scroll((scroll_y, 0)), input_inner);
    } else {
        let line = if app.chat_buf.is_empty() {
            Line::from(vec![sp(" › ", dim()), sp(format!("target: {scope}"), dim())])
        } else {
            Line::from(vec![sp(" › ", dim()), sp(trunc(&app.chat_buf, input_inner.width.saturating_sub(3) as usize), dim())])
        };
        f.render_widget(Paragraph::new(line).style(base()), input_inner);
    }
}

// ---------------------------------------------------------------------------------------------- Tab 2: Board (Tasks)
fn task_line(t: &Task, w: usize, selected: bool, focused: bool) -> Line<'static> {
    let kc = theme::kind_color(&t.task_type);
    let id: String = t.id.chars().skip(2).take(4).collect();
    let mut spans = if t.is_negative() {
        let used = 1 + 4 + 1 + 3 + 1;
        vec![
            sp("▌", dim()),
            sp(id, dim()),
            sp(" ", base()),
            sp("NEG", dim().add_modifier(Modifier::BOLD)),
            sp(" ", base()),
            sp(pad(&t.title, w.saturating_sub(used)), dim()),
        ]
    } else {
        let used = 1 + 4 + 1 + 1 + 1;
        vec![
            sp("▌", fg(kc)),
            sp(id, dim()),
            sp(" ", base()),
            sp(theme::complexity_tag(&t.complexity), fg(theme::complexity_color(&t.complexity)).add_modifier(Modifier::BOLD)),
            sp(" ", base()),
            sp(pad(&t.title, w.saturating_sub(used)), if t.task_type.is_empty() { base() } else { fg(kc) }),
        ]
    };
    if selected {
        let bg = if focused { theme::SEL_BG } else { Color::Rgb(30, 38, 56) };
        for s in spans.iter_mut() {
            s.style = s.style.bg(bg);
        }
    }
    Line::from(spans)
}

fn second_line(app: &App, t: &Task) -> Option<String> {
    let st = t.effective_state();
    if let Some(reason) = t.hold_reason.as_deref().filter(|s| !s.is_empty()) {
        if reason == "awaiting_approval" {
            return Some("  ? awaiting approval (a approve · X deny)".into());
        }
        if reason == "awaiting_edit_approval" {
            return Some("  ? pending edit (a approve · X deny)".into());
        }
        if reason == "repeat_output_paused" {
            return Some("  ⏸ repeat output paused (a resume · X deny)".into());
        }
        return Some(format!("  ⏸ {reason}"));
    }
    if st == "waiting" {
        if let Some(p) = t.park.as_ref().filter(|p| p.active()) {
            return Some(format!("  ⏸ parked on {}", p.what()));
        }
        if !t.deps.is_empty() {
            let names: Vec<String> = t.deps.iter().take(2).map(|d| d.chars().take(6).collect()).collect();
            return Some(format!("  ↳ deps: {}", names.join(", ")));
        }
        if let Some(nb) = t.not_before {
            return Some(format!("  ↳ starts in {}", fmt_dur((nb - app.now()).max(0.0))));
        }
    }
    if st == "running" || st == "claimed" {
        if let Some(c) = app.snap.runner.children.iter().find(|c| c.task_id.as_deref() == Some(t.id.as_str())) {
            let stall = c.stall.as_ref().map(|s| format!("  ⚠ {s}")).unwrap_or_default();
            return Some(format!("  ▶ {}:{} {}{}", c.harness, c.model.clone().unwrap_or_default(), fmt_dur(c.elapsed_s + app.age()), stall));
        }
        if let Some(p) = t.park.as_ref().filter(|p| p.active()) {
            return Some(format!("  ⏸ {}", p.what()));
        }
    }
    if t.is_negative() {
        return Some("  – negative outcome".into());
    }
    if st == "dead" && t.attempts > 0 {
        return Some(format!("  ✖ after {} attempt(s)", t.attempts));
    }
    if let Some(pin) = t.route_pin.as_deref().filter(|s| !s.is_empty()) {
        return Some(format!("  pin: {pin}"));
    }
    None
}

fn board(app: &mut App, f: &mut Frame, area: Rect) {
    let parts = Layout::default().direction(Direction::Vertical).constraints([Constraint::Length(1), Constraint::Min(3)]).split(area);
    let mut sum_spans = vec![];
    for (i, p) in app.snap.projects.iter().enumerate() {
        if app.sel.project != 0 && app.sel.project - 1 != i {
            continue;
        }
        sum_spans.push(sp(format!(" {}", p.name), fg(theme::ACCENT).add_modifier(Modifier::BOLD)));
        if p.paused {
            sum_spans.push(sp(" PAUSED", fg(theme::WARN).add_modifier(Modifier::BOLD)));
        }
        sum_spans.push(sp(
            format!(" ({}/{}) open:{} run:{} done:{} dead:{}   ", p.autonomy, p.cost_mode, p.tasks_open, p.tasks_claimed, p.tasks_done, p.tasks_dead),
            dim(),
        ));
    }
    f.render_widget(Paragraph::new(Line::from(sum_spans)).style(base()), parts[0]);

    let lanes = app.lanes();
    let n = ((parts[1].width / 22) as usize).clamp(2, 5);
    let first = app.sel.lane.saturating_sub(n - 1).min(5 - n);
    let cols = Layout::default().direction(ACROSS).constraints(vec![Constraint::Ratio(1, n as u32); n]).split(parts[1]);
    let mut recorded: Vec<(String, Rect)> = vec![];
    let mut hits: Vec<(Rect, Hit)> = vec![];
    for (ci, col) in cols.iter().enumerate() {
        let li = first + ci;
        let tasks = &lanes[li];
        let focused = li == app.sel.lane && app.screen == Screen::Board;
        let count = if li == 1 {
            format!("{}/{}", tasks.len(), app.snap.runner.slots)
        } else if li == 4 {
            let neg = tasks.iter().filter(|t| t.is_negative()).count();
            let err = tasks.len() - neg;
            if neg > 0 { format!("{err} (+{neg} neg)") } else { err.to_string() }
        } else {
            tasks.len().to_string()
        };
        let blk = block(&format!("{} {}", LANES[li], count), focused);
        let inner = blk.inner(*col);
        f.render_widget(blk, *col);
        let w = inner.width as usize;
        let selected = app.sel.lane_idx[li];
        let heights: Vec<usize> = tasks.iter().map(|t| 1 + usize::from(second_line(app, t).is_some())).collect();
        let (mut start, mut acc) = (0usize, 0usize);
        for i in 0..=selected.min(tasks.len().saturating_sub(1)) {
            acc += heights.get(i).copied().unwrap_or(1);
            while acc > inner.height as usize && start < i {
                acc -= heights[start];
                start += 1;
            }
        }
        let mut y = inner.y;
        for (i, t) in tasks.iter().enumerate().skip(start) {
            if y >= inner.bottom() {
                break;
            }
            let is_sel = i == selected && app.screen == Screen::Board;
            let rect = Rect { x: inner.x, y, width: inner.width, height: 1 };
            f.render_widget(Paragraph::new(task_line(t, w, is_sel, focused)), rect);
            recorded.push((t.id.clone(), rect));
            hits.push((rect, Hit::Lane(li, i)));
            y += 1;
            if let Some(extra) = second_line(app, t) {
                if y < inner.bottom() {
                    let st = if t.effective_state() == "dead" && !t.is_negative() {
                        fg(theme::BAD)
                    } else if t.hold_reason.is_some() {
                        fg(theme::WARN)
                    } else {
                        dim()
                    };
                    f.render_widget(Paragraph::new(sp(trunc(&extra, w), st)), Rect { x: inner.x, y, width: inner.width, height: 1 });
                    y += 1;
                }
            }
        }
        if tasks.is_empty() {
            f.render_widget(Paragraph::new(sp("—", dim())), Rect { x: inner.x + 1, y: inner.y, width: inner.width.saturating_sub(1), height: 1 });
        }
    }
    app.rows.extend(recorded);
    app.hits.extend(hits);
}

fn card_detail(app: &mut App, f: &mut Frame, area: Rect, id: &str) {
    let t = app.task(id).cloned();
    let detail = app.detail.as_ref().filter(|(d, _, _)| d == id).map(|(_, d, _)| d.clone());
    let cols = Layout::default().direction(ACROSS).constraints([Constraint::Percentage(62), Constraint::Percentage(38)]).split(area);

    let blk = block(&format!("task {id} (Esc closes)"), true);
    let inner = blk.inner(cols[0]);
    f.render_widget(blk, cols[0]);
    let mut lines: Vec<Line> = vec![];
    let title = t.as_ref().map(|x| x.title.clone()).or_else(|| detail.as_ref().map(|d| d.title.clone())).unwrap_or_else(|| "(not in snapshot)".into());
    lines.push(Line::from(sp(title, bold())));
    if let Some(t) = &t {
        let st = t.effective_state();
        lines.push(Line::from(vec![
            sp(st.to_string(), fg(state_color(st)).add_modifier(Modifier::BOLD)),
            sp(format!(" · {} · type {} ({}) · prio {} · attempts {}/{}", t.project, t.task_type, t.complexity, t.priority, t.attempts, t.max_attempts), dim()),
        ]));
        if let Some(pin) = &t.route_pin {
            lines.push(Line::from(vec![sp("route_pin ", dim()), sp(pin.clone(), fg(theme::ACCENT))]));
        }
        if let Some(wb) = &t.worktree_branch {
            lines.push(Line::from(vec![sp("worktree ", dim()), sp(wb.clone(), fg(theme::ACCENT))]));
        }
        if let Some(v) = &t.verify {
            lines.push(Line::from(vec![sp("verify ", dim()), sp(v.clone(), base())]));
        }
        if let Some(hr) = &t.hold_reason {
            lines.push(Line::from(vec![sp("hold_reason ", fg(theme::WARN)), sp(hr.clone(), fg(theme::WARN))]));
        }
        if !t.resources.is_empty() {
            lines.push(Line::from(vec![sp("resources ", dim()), sp(t.resources.join(", "), base())]));
        }
        lines.push(Line::from(""));
        if !t.body.is_empty() {
            lines.push(Line::from(sp("── Body ──", fg(theme::ACCENT))));
            lines.extend(md_lines(&t.body, inner.width as usize));
            lines.push(Line::from(""));
        }
        if let Some(res) = &t.result {
            lines.push(Line::from(sp("── Result ──", fg(theme::ACCENT))));
            lines.extend(md_lines(res, inner.width as usize));
        }
    }
    f.render_widget(Paragraph::new(lines).style(base()).wrap(Wrap { trim: false }).scroll((app.sel.card_scroll, 0)), inner);

    let blk = block("dependencies & runs", false);
    let inner = blk.inner(cols[1]);
    f.render_widget(blk, cols[1]);
    let mut rlines: Vec<Line> = vec![Line::from(sp("── Depends on ──", fg(theme::ACCENT)))];
    let deps = t.as_ref().map(|x| x.deps.clone()).unwrap_or_default();
    if deps.is_empty() {
        rlines.push(Line::from(sp("  none", dim())));
    } else {
        for d in &deps {
            let dt = app.task(d);
            let st = dt.map(|x| x.effective_state()).unwrap_or("done?");
            let dtitle = dt.map(|x| x.title.as_str()).unwrap_or("(closed)");
            rlines.push(Line::from(vec![
                sp(format!("  {} ", d.chars().take(8).collect::<String>()), dim()),
                sp(format!("[{st}] "), fg(state_color(st))),
                sp(trunc(dtitle, (inner.width as usize).saturating_sub(20)), base()),
            ]));
        }
    }
    rlines.push(Line::from(""));
    rlines.push(Line::from(sp(format!("── Runs ({}) ──", t.as_ref().map(|x| x.runs_count).unwrap_or(0)), fg(theme::ACCENT))));
    if let Some(d) = &detail {
        for r in &d.runs {
            let out = r.outcome.clone().unwrap_or_else(|| "running".into());
            rlines.push(Line::from(vec![
                sp(format!("  #{} ", r.id), dim()),
                sp(format!("{}:{} ", r.harness.clone().unwrap_or_default(), r.model.clone().unwrap_or_default()), base()),
                sp(out.clone(), fg(state_color(&out))),
            ]));
        }
    }
    f.render_widget(Paragraph::new(rlines).style(base()), inner);
}

// ---------------------------------------------------------------------------------------------- Tab 3: Running
fn running(app: &mut App, f: &mut Frame, area: Rect) {
    let kids = &app.snap.runner.children;
    let jobs = app.snap.runner.jobs.clone();
    let job_rows = if jobs.is_empty() { 0 } else { jobs.len() as u16 + 1 };
    let top_h = (kids.len() as u16 + job_rows + 3).clamp(4, area.height / 2);
    let parts = Layout::default().direction(Direction::Vertical).constraints([Constraint::Length(top_h), Constraint::Min(4)]).split(area);
    let blk = block(&format!("running {} agents / {} slots, {} parked jobs", kids.len(), app.snap.runner.slots, jobs.len()), true);
    let inner = blk.inner(parts[0]);
    f.render_widget(blk, parts[0]);
    let w = inner.width as usize;
    let mut lines = vec![Line::from(sp(
        format!(" {:<4} {:<10} {:<12} {:<24} {:<12} {:<9} title", "run", "task", "project", "harness:model", "bucket", "elapsed"),
        dim(),
    ))];
    let age = app.age();
    let mut hits = vec![];
    for (i, c) in kids.iter().enumerate() {
        let el = c.elapsed_s + age;
        let hm = format!("{}:{}", c.harness, c.model.clone().unwrap_or_default());
        let tid = c.task_id.as_deref().unwrap_or(&c.scope.as_deref().unwrap_or("-"));
        let mut spans = vec![
            sp(format!(" {:<4} ", c.run_id), dim()),
            sp(format!("{:<10} ", pad(tid, 10)), fg(theme::ACCENT)),
            sp(format!("{} ", pad(c.project.as_deref().unwrap_or("-"), 12)), dim()),
            sp(format!("{} ", pad(&hm, 24)), base()),
            sp(format!("{} ", pad(c.bucket.as_deref().unwrap_or("-"), 12)), fg(theme::ACCENT)),
            sp(format!("{:>8} ", fmt_dur(el)), base()),
        ];
        if let Some(st) = &c.stall {
            spans.push(sp(format!("⚠ {st}  "), fg(theme::BAD)));
        }
        spans.push(sp(trunc(c.title.as_deref().unwrap_or(""), w.saturating_sub(82).max(10)), base()));
        let mut line = Line::from(spans);
        if i == app.sel.run {
            line = line.patch_style(Style::default().bg(theme::SEL_BG));
        }
        let rect = Rect { x: inner.x, y: inner.y + 1 + i as u16, width: inner.width, height: 1 };
        if rect.bottom() <= inner.bottom() {
            hits.push((rect, Hit::Run(i)));
        }
        lines.push(line);
    }
    if kids.is_empty() && jobs.is_empty() {
        lines.push(Line::from(sp("  nothing is running", dim())));
    }
    if !jobs.is_empty() {
        lines.push(Line::from(sp(" parked jobs running in background", dim())));
        for j in &jobs {
            let what = j.park.as_ref().map(|p| p.what()).unwrap_or_else(|| "job".into());
            lines.push(Line::from(vec![
                sp(" ⏸   ", dim()),
                sp(format!("{:<10} ", pad(&j.task_id, 10)), base()),
                sp(format!("{} ", pad(j.project.as_deref().unwrap_or("-"), 12)), dim()),
                sp(format!("{} ", pad(&what, 24)), base()),
                sp(trunc(j.title.as_deref().unwrap_or(""), w.saturating_sub(56).max(10)), base()),
            ]));
        }
    }
    f.render_widget(Paragraph::new(lines).style(base()), inner);
    app.hits.extend(hits);

    let sel_run = app.snap.runner.children.get(app.sel.run);
    let title = match sel_run {
        Some(c) => format!("output · run {} · {}", c.run_id, c.harness),
        None => "output".into(),
    };
    let blk = block(&title, false);
    let inner = blk.inner(parts[1]);
    f.render_widget(blk, parts[1]);
    let mut out_lines: Vec<Line> = vec![];
    match (&app.snap.tail, sel_run) {
        (Some(t), Some(c)) if t.run_id == c.run_id => {
            if let Some(e) = &t.error {
                out_lines.push(Line::from(sp(format!("  {e}"), fg(theme::BAD))));
            }
            let body = t.main_text();
            let all: Vec<&str> = body.lines().collect();
            let from = all.len().saturating_sub(inner.height as usize);
            for l in &all[from..] {
                out_lines.push(Line::from(sp(format!(" {}", trunc(l, inner.width.saturating_sub(2) as usize)), base())));
            }
        }
        (_, Some(_)) => out_lines.push(Line::from(sp("  loading output …", dim()))),
        _ => out_lines.push(Line::from(sp("  select a run to follow its output", dim()))),
    }
    f.render_widget(Paragraph::new(out_lines).style(base()), inner);
}

// ---------------------------------------------------------------------------------------------- Tab 4: Routes & Cost
fn routes(app: &mut App, f: &mut Frame, area: Rect) {
    let parts = Layout::default().direction(Direction::Vertical).constraints([Constraint::Percentage(55), Constraint::Percentage(45)]).split(area);
    let blk = block(&format!("routes scoreboard ({}) · Enter/t toggle enable", app.snap.routes.len()), true);
    let inner = blk.inner(parts[0]);
    f.render_widget(blk, parts[0]);
    let mut lines = vec![Line::from(sp(
        format!(" {:<24} {:<9} {:>4} {:<10} {:>6} {:>8} {:>9} cooldown", "route", "tier", "rank", "health", "acc%", "$/acc", "runs"),
        dim(),
    ))];
    let now = app.now();
    let mut hits = vec![];
    for (i, r) in app.snap.routes.iter().enumerate() {
        let acc = r.stats.accepted_rate.map(|v| format!("{:.0}%", v * 100.0)).unwrap_or_else(|| "-".into());
        let cpa = r.stats.cost_per_accepted.or(r.stats.avg_cost_usd).map(|v| format!("${v:.3}")).unwrap_or_else(|| "-".into());
        let state = if !r.enabled { "disabled" } else { r.health_state.as_str() };
        let cd = r
            .cooldown_until
            .filter(|u| *u > now)
            .map(|u| format!("{} {}", fmt_clock(u - now), r.cooldown_reason.as_deref().unwrap_or("")))
            .unwrap_or_else(|| "-".into());
        let mut line = Line::from(vec![
            sp(format!(" {} ", pad(&r.route_key, 24)), if r.enabled { bold() } else { dim() }),
            sp(format!("{:<9} ", pad(&r.tier_hint, 9)), fg(theme::tier_color(&r.tier_hint))),
            sp(format!("{:>4} ", r.cost_rank), dim()),
            sp(format!("{:<10} ", pad(state, 10)), fg(theme::health_color(&r.health_state, r.enabled))),
            sp(format!("{:>6} ", acc), base()),
            sp(format!("{:>8} ", cpa), base()),
            sp(format!("{:>9} ", r.stats.runs), dim()),
            sp(trunc(&cd, inner.width.saturating_sub(78) as usize), if cd == "-" { dim() } else { fg(theme::WARN) }),
        ]);
        if i == app.sel.route {
            line = line.patch_style(Style::default().bg(theme::SEL_BG));
        }
        if (i as u16 + 1) < inner.height {
            hits.push((Rect { x: inner.x, y: inner.y + 1 + i as u16, width: inner.width, height: 1 }, Hit::Route(i)));
        }
        lines.push(line);
    }
    if app.snap.routes.is_empty() {
        lines.push(Line::from(sp("  no routes discovered yet (run `ab init`)", dim())));
    }
    f.render_widget(Paragraph::new(lines).style(base()), inner);
    app.hits.extend(hits);

    let spent = app.snap.usage.spend_today_usd();
    let blk = block(&format!("usage buckets · today spend ${spent:.2}"), false);
    let inner = blk.inner(parts[1]);
    f.render_widget(blk, parts[1]);
    let mut ulines = vec![Line::from(sp(
        format!(" {:<18} {:>10} {:>10} {:>10} {:>8} status", "bucket", "5h out", "24h out", "7d out", "today"),
        dim(),
    ))];
    for b in &app.snap.usage.buckets {
        let status = if let Some(cap) = &b.cap_hit {
            (trunc(cap, 36), theme::WARN)
        } else if let Some(p) = &b.pacer {
            (format!("{}/{} {}", p.remaining, p.interval, p.why), if p.remaining == 0 { theme::WARN } else { theme::ACCENT })
        } else {
            ("ok".into(), theme::GOOD)
        };
        ulines.push(Line::from(vec![
            sp(format!(" {} ", pad(&b.bucket, 18)), fg(theme::ACCENT).add_modifier(Modifier::BOLD)),
            sp(format!("{:>10} ", fmt_num(b.h5.output)), base()),
            sp(format!("{:>10} ", fmt_num(b.h24.output)), base()),
            sp(format!("{:>10} ", fmt_num(b.d7.output)), base()),
            sp(format!("{:>8} ", b.today_usd.map(|c| format!("${c:.2}")).unwrap_or_else(|| "-".into())), base()),
            sp(status.0, fg(status.1)),
        ]));
    }
    if app.snap.usage.buckets.is_empty() {
        ulines.push(Line::from(sp("  no usage recorded yet", dim())));
    }
    f.render_widget(Paragraph::new(ulines).style(base()), inner);
}

// ---------------------------------------------------------------------------------------------- Tab 5: Ops & Feed
fn ops(app: &mut App, f: &mut Frame, area: Rect) {
    let v = Layout::default().direction(Direction::Vertical).constraints([Constraint::Percentage(46), Constraint::Percentage(54)]).split(area);
    let top_cols = Layout::default().direction(ACROSS).constraints([Constraint::Ratio(1, 3); 3]).split(v[0]);

    // Pane 0: Runner
    let blk = block(OPS_SECTIONS[0], app.sel.ops == 0);
    let inner = blk.inner(top_cols[0]);
    f.render_widget(blk, top_cols[0]);
    let r = &app.snap.runner;
    let rlines = vec![
        Line::from(vec![sp(" state   ", dim()), sp(if r.running { r.state.clone().unwrap_or_else(|| "running".into()) } else { "stopped".into() }, bold())]),
        Line::from(vec![sp(" pid     ", dim()), sp(r.pid.map(|p| p.to_string()).unwrap_or_else(|| "-".into()), base())]),
        Line::from(vec![sp(" slots   ", dim()), sp(format!("{}/{} active", r.active, r.slots), base())]),
        Line::from(vec![sp(" free    ", dim()), sp(format!("{:.1} GiB", r.free_gib), base())]),
        Line::from(vec![
            sp(" flags   ", dim()),
            sp(if r.paused { "PAUSED " } else { "" }, fg(theme::WARN)),
            sp(if r.draining { "DRAINING " } else { "" }, fg(theme::WARN)),
            sp(if r.stale { "STALE" } else if !r.paused && !r.draining { "none" } else { "" }, if r.stale { fg(theme::BAD) } else { dim() }),
        ]),
        Line::from(sp(" p pause · d drain · R reload · S stop · +/- slots · h heal", dim())),
    ];
    f.render_widget(Paragraph::new(rlines).style(base()), inner);

    // Pane 1: Projects
    let blk = block(&format!("{} (Enter toggle pause)", OPS_SECTIONS[1]), app.sel.ops == 1);
    let inner = blk.inner(top_cols[1]);
    f.render_widget(blk, top_cols[1]);
    let mut plines = vec![];
    for (i, p) in app.snap.projects.iter().enumerate() {
        let mut l = Line::from(vec![
            sp(if p.paused { " ⏸ " } else { " ▶ " }, fg(if p.paused { theme::WARN } else { theme::GOOD })),
            sp(format!("{} ", pad(&p.name, 12)), bold()),
            sp(format!("o:{} c:{} d:{} x:{}", p.tasks_open, p.tasks_claimed, p.tasks_done, p.tasks_dead), dim()),
        ]);
        if app.sel.ops == 1 && i == app.sel.ops_proj {
            l = l.patch_style(Style::default().bg(theme::SEL_BG));
        }
        plines.push(l);
    }
    if plines.is_empty() {
        plines.push(Line::from(sp("  no projects", dim())));
    }
    f.render_widget(Paragraph::new(plines).style(base()), inner);

    // Pane 2: Resources
    let blk = block(OPS_SECTIONS[2], app.sel.ops == 2);
    let inner = blk.inner(top_cols[2]);
    f.render_widget(blk, top_cols[2]);
    let mut res_lines = vec![];
    for (i, rp) in app.snap.resources.iter().enumerate() {
        let lock = if rp.lock_held == Some(true) { " [locked]" } else { "" };
        let st = rp.status.as_deref().unwrap_or("ok");
        let mut l = Line::from(vec![
            sp(format!(" {} ", pad(&rp.name, 12)), bold()),
            sp(format!("{}/{} ", rp.used, rp.capacity), base()),
            sp(format!("{st}{lock}"), if rp.used >= rp.capacity || rp.lock_held == Some(true) { fg(theme::WARN) } else { fg(theme::GOOD) }),
        ]);
        if app.sel.ops == 2 && i == app.sel.ops_res {
            l = l.patch_style(Style::default().bg(theme::SEL_BG));
        }
        res_lines.push(l);
    }
    if res_lines.is_empty() {
        res_lines.push(Line::from(sp("  no named resource pools", dim())));
    }
    f.render_widget(Paragraph::new(res_lines).style(base()), inner);

    // Bottom pane: Live Feed
    let blk = block(&format!("{} · {} events (newest first)", OPS_SECTIONS[3], app.feed.len()), app.sel.ops == 3);
    let inner = blk.inner(v[1]);
    f.render_widget(blk, v[1]);
    app.feed_area = inner;
    let h = inner.height as usize;
    let events: Vec<&crate::model::Event> = app.feed.iter().rev().collect();
    let top = app.sel.feed.saturating_sub(h.saturating_sub(1)).min(events.len().saturating_sub(h));
    let mut flines = vec![];
    let mut hits = vec![];
    for (i, e) in events.iter().enumerate().skip(top).take(h) {
        let mut summary = String::new();
        if let Value::Object(o) = &e.payload {
            for key in ["title", "summary", "reason", "scope", "msg"] {
                if let Some(val) = o.get(key) {
                    summary = val.as_str().map(str::to_string).unwrap_or_else(|| val.to_string());
                    break;
                }
            }
        }
        let mut l = Line::from(vec![
            sp(format!(" {} ", fmt_hms(e.ts)), dim()),
            sp(format!("{:<15} ", pad(&e.kind, 15)), fg(theme::event_color(&e.kind)).add_modifier(Modifier::BOLD)),
            sp(format!("{:<10} ", pad(e.project.as_deref().unwrap_or("-"), 10)), dim()),
            sp(format!("{:<10} ", pad(e.task_id.as_deref().unwrap_or(e.goal_id.as_deref().unwrap_or("-")), 10)), dim()),
            sp(format!("{:<10} ", pad(e.actor.as_deref().unwrap_or("-"), 10)), fg(theme::WARN)),
            sp(trunc(&summary, (inner.width as usize).saturating_sub(64)), base()),
        ]);
        if app.sel.ops == 3 && i == app.sel.feed {
            l = l.patch_style(Style::default().bg(theme::SEL_BG));
        }
        hits.push((Rect { x: inner.x, y: inner.y + (i - top) as u16, width: inner.width, height: 1 }, Hit::Feed(i)));
        flines.push(l);
    }
    if flines.is_empty() {
        flines.push(Line::from(sp("  no events yet", dim())));
    }
    f.render_widget(Paragraph::new(flines).style(base()), inner);
    app.hits.extend(hits);
}

// ---------------------------------------------------------------------------------------------- overlays
fn centered(area: Rect, w: u16, h: u16) -> Rect {
    let w = w.min(area.width);
    let h = h.min(area.height);
    Rect { x: area.x + (area.width - w) / 2, y: area.y + (area.height - h) / 2, width: w, height: h }
}

fn overlays(app: &mut App, f: &mut Frame, area: Rect) {
    match &app.mode {
        Mode::Help => {
            let text = [
                ("Tab / Shift-Tab, 1-5", "switch tab (Overseer, Board, Running, Routes, Ops)"),
                ("↑↓ ←→  or  j k h l", "move selection; g / G top / bottom"),
                ("Overseer tab", "i / Enter chat with Overseer · g create new Goal"),
                ("Board tab", "Enter task detail · a approve · A always · X deny · r retry · x cancel · n note · m merge"),
                ("Running tab", "Enter task detail · K kill run · x cancel task"),
                ("Routes tab", "Enter / t toggle route enabled/disabled"),
                ("Ops tab", "p pause·resume  d drain  R reload  S stop  +/- slots  h self-heal"),
                ("b  /  :", "cycle project filter / filter text / command palette"),
                ("F5  ?  q  Ctrl-C", "refresh / help / quit"),
            ];
            let rect = centered(area, 96, text.len() as u16 + 4);
            f.render_widget(Clear, rect);
            let lines: Vec<Line> =
                text.iter().map(|(k, v)| Line::from(vec![sp(format!(" {k:<24}"), fg(theme::ACCENT).add_modifier(Modifier::BOLD)), sp(*v, base())])).collect();
            f.render_widget(Paragraph::new(lines).style(base()).block(block("keys · ? or Esc closes", true)), rect);
        }
        Mode::Prompt(p) => {
            let max_in_lines = 4usize;
            let modal_w = 78u16.min(area.width);
            let inner_w = modal_w.saturating_sub(2) as usize;
            let (wrapped, cur_row) = wrap_input_with_cursor(&p.buf, p.buf.len(), inner_w);
            let shown_lines = wrapped.len().clamp(1, max_in_lines);
            let rect = centered(area, modal_w, (shown_lines as u16) + 5);
            f.render_widget(Clear, rect);
            let blk = block(&p.title, true);
            let inner = blk.inner(rect);
            f.render_widget(blk, rect);
            let parts = Layout::default()
                .direction(Direction::Vertical)
                .constraints([Constraint::Length(shown_lines as u16), Constraint::Length(1), Constraint::Min(1)])
                .split(inner);
            let scroll_y = cur_row
                .saturating_sub(shown_lines.saturating_sub(1))
                .min(wrapped.len().saturating_sub(shown_lines)) as u16;
            f.render_widget(Paragraph::new(wrapped).style(base()).scroll((scroll_y, 0)), parts[0]);
            f.render_widget(Paragraph::new(Line::from(sp(format!(" {}", p.hint), dim()))).style(base()), parts[2]);
        }
        Mode::Confirm(c) => {
            let rect = centered(area, 80, 6);
            f.render_widget(Clear, rect);
            let lines = vec![
                Line::from(sp(format!(" {}", c.text), bold())),
                Line::from(""),
                Line::from(vec![
                    sp(" y ", fg(theme::GOOD).add_modifier(Modifier::BOLD)),
                    sp("confirm      ", base()),
                    sp("any other key ", fg(theme::BAD)),
                    sp("cancels", base()),
                ]),
            ];
            f.render_widget(Paragraph::new(lines).style(base()).wrap(Wrap { trim: false }).block(block("confirm", true)), rect);
        }
        _ => {}
    }
}
