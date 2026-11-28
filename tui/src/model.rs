//! Serde mirrors of `ab --json sys snapshot` (v2 schema) and `ab --json task show`.
//! Everything is tolerant: missing keys default, unknown keys are ignored.
use serde::{Deserialize, Deserializer};
use serde_json::Value;
use std::collections::BTreeMap;

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Snapshot {
    pub schema_version: i64,
    pub ts: f64,
    pub runner: Runner,
    pub projects: Vec<Project>,
    pub goals: Vec<Goal>,
    pub tasks: Vec<Task>,
    pub messages: Vec<ChatMessage>,
    pub routes: Vec<RouteInfo>,
    #[serde(deserialize_with = "de_usage_summary")]
    pub usage: UsageSummary,
    pub resources: Vec<ResourcePool>,
    pub inbox: Vec<InboxItem>,
    pub events: Vec<Event>,
    pub events_cursor: i64,
    pub tail: Option<Tail>,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Project {
    pub name: String,
    pub workdir: String,
    pub description: String,
    pub autonomy: String,
    pub cost_mode: String,
    pub budget_usd: Option<f64>,
    pub max_slots: Option<i64>,
    pub paused: bool,
    pub goals_active: i64,
    pub tasks_open: i64,
    pub tasks_claimed: i64,
    pub tasks_done: i64,
    pub tasks_dead: i64,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Goal {
    pub id: String,
    pub project: String,
    pub title: String,
    pub brief: String,
    pub status: String,
    pub priority: i64,
    pub summary: String,
    pub tasks_total: i64,
    pub tasks_done: i64,
    pub tasks_open: i64,
    pub tasks_claimed: i64,
    pub tasks_dead: i64,
    pub created_at: f64,
    pub updated_at: f64,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Task {
    pub id: String,
    pub project: String,
    pub goal_id: Option<String>,
    pub key: Option<String>,
    pub kind: String,
    #[serde(rename = "type")]
    pub task_type: String,
    pub complexity: String,
    pub title: String,
    pub body: String,
    pub status: String,
    pub state: String,
    pub runnable: bool,
    pub hold_reason: Option<String>,
    pub priority: i64,
    pub route_pin: Option<String>,
    pub workdir: Option<String>,
    pub worktree_branch: Option<String>,
    pub cmd: Option<String>,
    pub verify: Option<String>,
    pub resources: Vec<String>,
    pub recur_every: Option<String>,
    pub attempts: i64,
    pub max_attempts: i64,
    pub owner: Option<String>,
    pub not_before: Option<f64>,
    pub park: Option<Park>,
    pub deps: Vec<String>,
    pub result: Option<String>,
    pub outcome_tag: Option<String>,
    pub labels: BTreeMap<String, Value>,
    pub runs_count: i64,
    pub created_at: f64,
    pub updated_at: f64,
}

impl Task {
    pub fn is_negative(&self) -> bool {
        self.status == "dead" && self.outcome_tag.as_deref() == Some("negative")
    }

    pub fn effective_state(&self) -> &str {
        if !self.state.is_empty() {
            return &self.state;
        }
        match self.status.as_str() {
            "claimed" => "running",
            "done" => "done",
            "dead" | "cancelled" => "dead",
            _ if self.park.as_ref().is_some_and(Park::active) => "running",
            _ if !self.runnable || self.hold_reason.is_some() || !self.deps.is_empty() || self.not_before.is_some() => "waiting",
            _ => "ready",
        }
    }
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Park {
    pub pid: Option<i64>,
    #[serde(alias = "path")]
    pub file: Option<String>,
    pub until: Option<f64>,
    pub grace_s: Option<f64>,
    pub note: Option<String>,
    pub run: Option<i64>,
    pub at: Option<f64>,
    pub woken_at: Option<f64>,
    pub woke: Option<String>,
}

impl Park {
    pub fn active(&self) -> bool {
        self.woken_at.is_none()
    }

    pub fn what(&self) -> String {
        if let Some(pid) = self.pid {
            format!("pid {pid}")
        } else if let Some(f) = &self.file {
            format!("file {}", f.rsplit('/').next().unwrap_or(f))
        } else if self.until.is_some() {
            "timer".into()
        } else {
            "a job".into()
        }
    }
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Child {
    #[serde(alias = "run")]
    pub run_id: i64,
    pub task_id: Option<String>,
    pub project: Option<String>,
    pub scope: Option<String>,
    pub title: Option<String>,
    pub harness: String,
    pub model: Option<String>,
    pub bucket: Option<String>,
    pub pid: Option<i64>,
    pub started_at: f64,
    pub elapsed_s: f64,
    pub stall: Option<String>,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Job {
    pub task_id: String,
    pub project: Option<String>,
    pub title: Option<String>,
    pub park: Option<Park>,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Runner {
    pub running: bool,
    pub state: Option<String>,
    pub pid: Option<i64>,
    pub slots: i64,
    pub active: i64,
    pub paused: bool,
    pub draining: bool,
    pub free_gib: f64,
    pub heartbeat_age_s: Option<f64>,
    pub stale: bool,
    pub children: Vec<Child>,
    pub jobs: Vec<Job>,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct ChatMessage {
    pub id: i64,
    pub scope: String,
    pub role: String,
    pub author: String,
    pub body: String,
    pub ts: f64,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct RouteStats {
    pub runs: i64,
    pub accepted_rate: Option<f64>,
    pub avg_cost_usd: Option<f64>,
    pub cost_per_accepted: Option<f64>,
    pub infra_fail_rate: Option<f64>,
    pub median_s: Option<f64>,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct RouteInfo {
    pub route_key: String,
    pub harness: String,
    pub model: String,
    pub bucket: String,
    pub tier_hint: String,
    pub cost_rank: i64,
    pub enabled: bool,
    pub health_state: String,
    pub cooldown_until: Option<f64>,
    pub cooldown_reason: Option<String>,
    #[serde(alias = "stats_json")]
    pub stats: RouteStats,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct WindowUsage {
    pub calls: i64,
    pub input: i64,
    pub output: i64,
    pub fresh_in: i64,
    pub cache_read: i64,
    pub cost_usd: f64,
    pub runs: i64,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct PacerInfo {
    pub budget: i64,
    pub why: String,
    pub interval: String,
    pub interval_s: f64,
    pub used_in_interval: i64,
    pub remaining: i64,
    pub detail: String,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct BucketUsage {
    pub bucket: String,
    #[serde(rename = "5h", default)]
    pub h5: WindowUsage,
    #[serde(rename = "24h", default)]
    pub h24: WindowUsage,
    #[serde(rename = "7d", default)]
    pub d7: WindowUsage,
    pub today_usd: Option<f64>,
    pub cap_hit: Option<String>,
    pub launch_budget: Option<i64>,
    pub budget_why: Option<String>,
    pub pacer: Option<PacerInfo>,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct UsageSummary {
    pub buckets: Vec<BucketUsage>,
    #[serde(alias = "spent_today_usd")]
    pub today_usd: Option<f64>,
    pub daily_limit_usd: Option<f64>,
}

impl UsageSummary {
    pub fn spend_today_usd(&self) -> f64 {
        if let Some(v) = self.today_usd {
            return v;
        }
        self.buckets.iter().filter_map(|b| b.today_usd).sum()
    }
}

fn de_usage_summary<'de, D>(de: D) -> Result<UsageSummary, D::Error>
where
    D: Deserializer<'de>,
{
    let val = Value::deserialize(de)?;
    match val {
        Value::Null => Ok(UsageSummary::default()),
        Value::Array(_) => {
            let buckets: Vec<BucketUsage> = serde_json::from_value(val).unwrap_or_default();
            Ok(UsageSummary { buckets, today_usd: None, daily_limit_usd: None })
        }
        Value::Object(mut map) => {
            if !map.contains_key("buckets") && map.contains_key("by_bucket") {
                if let Some(v) = map.remove("by_bucket") {
                    map.insert("buckets".into(), v);
                }
            }
            Ok(serde_json::from_value(Value::Object(map)).unwrap_or_default())
        }
        _ => Ok(UsageSummary::default()),
    }
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct InboxItem {
    pub kind: String,
    pub id: String,
    pub project: String,
    pub goal_id: Option<String>,
    pub title: String,
    pub detail: String,
    pub recur_every: Option<String>,
    pub watch_cmd: Option<String>,
    pub ts: f64,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct ResourcePool {
    pub name: String,
    pub capacity: i64,
    pub used: i64,
    pub available: i64,
    pub status: Option<String>,
    pub lock_held: Option<bool>,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Event {
    pub id: i64,
    pub ts: f64,
    pub project: Option<String>,
    pub goal_id: Option<String>,
    pub task_id: Option<String>,
    pub actor: Option<String>,
    pub kind: String,
    pub payload: Value,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Tail {
    #[serde(alias = "run")]
    pub run_id: i64,
    pub text: String,
    pub out: String,
    pub err: String,
    pub error: Option<String>,
}

impl Tail {
    pub fn main_text(&self) -> &str {
        if !self.text.is_empty() {
            &self.text
        } else {
            &self.out
        }
    }
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct RunRow {
    pub id: i64,
    pub harness: Option<String>,
    pub model: Option<String>,
    pub bucket: Option<String>,
    pub started_at: Option<f64>,
    pub ended_at: Option<f64>,
    pub outcome: Option<String>,
    pub exit_code: Option<i64>,
    pub input: Option<i64>,
    pub output: Option<i64>,
    pub cache_read: Option<i64>,
    pub cost_usd: Option<f64>,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Detail {
    pub id: String,
    pub title: String,
    pub body: String,
    pub status: String,
    pub state: String,
    pub result: Option<String>,
    pub deps: Vec<Value>,
    pub runs: Vec<RunRow>,
    pub park: Option<Park>,
}

pub fn value_id(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Object(o) => o.get("id").and_then(Value::as_str).unwrap_or("?").to_string(),
        other => other.to_string(),
    }
}
