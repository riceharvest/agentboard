use ratatui::style::{Color, Modifier, Style};

pub const BG: Color = Color::Rgb(13, 16, 23);
pub const PANEL: Color = Color::Rgb(22, 27, 38);
pub const FG: Color = Color::Rgb(222, 227, 236);
pub const DIM: Color = Color::Rgb(128, 138, 156);
pub const ACCENT: Color = Color::Rgb(90, 190, 255);
pub const GOOD: Color = Color::Rgb(90, 220, 140);
pub const WARN: Color = Color::Rgb(255, 196, 70);
pub const BAD: Color = Color::Rgb(255, 98, 98);
pub const SEL_BG: Color = Color::Rgb(44, 56, 84);

pub fn base() -> Style {
    Style::default().fg(FG).bg(BG)
}
pub fn dim() -> Style {
    Style::default().fg(DIM).bg(BG)
}
pub fn bold() -> Style {
    base().add_modifier(Modifier::BOLD)
}
pub fn sel() -> Style {
    Style::default().fg(Color::White).bg(SEL_BG).add_modifier(Modifier::BOLD)
}
pub fn fg(c: Color) -> Style {
    Style::default().fg(c).bg(BG)
}

/// Colour by v2 task `type` (`plan`, `code`, `research`, `review`, `release`, `cmd`).
pub fn kind_color(kind: &str) -> Color {
    match kind {
        "plan" => Color::Rgb(120, 180, 255),
        "code" => Color::Rgb(100, 220, 140),
        "research" => Color::Rgb(200, 140, 255),
        "review" => Color::Rgb(255, 210, 90),
        "release" => Color::Rgb(80, 220, 220),
        "cmd" => Color::Rgb(165, 175, 190),
        _ => FG,
    }
}

pub fn complexity_color(comp: &str) -> Color {
    match comp {
        "trivial" => Color::Rgb(140, 150, 165),
        "standard" => Color::Rgb(220, 225, 235),
        "hard" => Color::Rgb(255, 205, 90),
        "critical" => Color::Rgb(255, 110, 150),
        _ => FG,
    }
}

pub fn complexity_tag(comp: &str) -> &'static str {
    match comp {
        "trivial" => "T",
        "standard" => "S",
        "hard" => "H",
        "critical" => "C",
        _ => "?",
    }
}

pub fn tier_color(tier: &str) -> Color {
    match tier {
        "eco" => GOOD,
        "standard" => ACCENT,
        "strong" => WARN,
        "frontier" => Color::Rgb(255, 110, 150),
        _ => FG,
    }
}

pub fn health_color(state: &str, enabled: bool) -> Color {
    if !enabled {
        return DIM;
    }
    match state {
        "healthy" => GOOD,
        "degraded" | "cooldown" => WARN,
        "disabled" => BAD,
        _ => FG,
    }
}

pub fn event_color(kind: &str) -> Color {
    match kind {
        "goal_created" | "task_created" => Color::Rgb(100, 200, 255),
        "user_message" | "overseer_turn" | "overseer_journal" => ACCENT,
        "claimed" | "started" => Color::Rgb(120, 150, 255),
        "done" | "task_done" => GOOD,
        "dead" | "task_dead" | "review_fail" => BAD,
        "verify_failed" | "task_held" | "review_weaker" | "budget_cap" => WARN,
        "runner_reload" | "runner_start" | "runner_stop" => WARN,
        "cancelled" => Color::Rgb(200, 120, 120),
        _ => DIM,
    }
}
