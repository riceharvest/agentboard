"""Typed dataclasses and serializers for AgentBoard v2 domain entities."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any, Mapping

AUTONOMY_MODES = ("autonomous", "balanced", "supervised")
PROACTIVE_MODES = ("off", "propose", "auto")
COST_MODES = ("eco", "balanced", "quality")
GOAL_STATUSES = ("active", "blocked", "done", "cancelled")
TASK_KINDS = ("agent", "cmd")
TASK_TYPES = ("plan", "code", "research", "review", "release", "cmd")
TASK_COMPLEXITIES = ("trivial", "standard", "hard", "critical")
TASK_STATUSES = ("open", "claimed", "done", "dead", "cancelled")
MSG_ROLES = ("user", "overseer", "worker", "system")
HEALTH_STATES = ("healthy", "degraded", "cooldown", "disabled")
TIER_HINTS = ("eco", "standard", "strong", "frontier")


def _load_json(val: Any, default: Any) -> Any:
    if val is None or val == "":
        return default() if callable(default) else default
    if isinstance(val, (dict, list)):
        return val
    try:
        parsed = json.loads(val)
        return parsed if parsed is not None else (default() if callable(default) else default)
    except (TypeError, ValueError):
        return default() if callable(default) else default


class _ModelMixin:
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)  # type: ignore[arg-type]


@dataclass
class Project(_ModelMixin):
    name: str
    workdir: str = ""
    description: str = ""
    autonomy: str = "autonomous"
    cost_mode: str = "balanced"
    budget_usd: float | None = None
    max_slots: int | None = None
    allowed_routes: list[str] = field(default_factory=list)
    pack_path: str = ""
    paused: bool = False
    instructions: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Project:
        return cls(
            name=row["name"],
            workdir=row["workdir"] or "",
            description=row["description"] or "",
            autonomy=row["autonomy"] or "autonomous",
            cost_mode=row["cost_mode"] or "balanced",
            budget_usd=row["budget_usd"],
            max_slots=row["max_slots"],
            allowed_routes=list(_load_json(row["allowed_routes"], list)),
            pack_path=row["pack_path"] or "",
            paused=bool(row["paused"]),
            instructions=row["instructions"] or "",
            created_at=float(row["created_at"] or 0.0),
            updated_at=float(row["updated_at"] or 0.0),
        )


@dataclass
class Goal(_ModelMixin):
    id: str
    project: str
    title: str
    brief: str = ""
    status: str = "active"
    priority: int = 0
    created_by: str = "user"
    summary: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Goal:
        return cls(
            id=row["id"],
            project=row["project"],
            title=row["title"],
            brief=row["brief"] or "",
            status=row["status"] or "active",
            priority=int(row["priority"] or 0),
            created_by=row["created_by"] or "user",
            summary=row["summary"] or "",
            created_at=float(row["created_at"] or 0.0),
            updated_at=float(row["updated_at"] or 0.0),
        )


@dataclass
class Task(_ModelMixin):
    id: str
    project: str
    title: str
    goal_id: str | None = None
    key: str | None = None
    kind: str = "agent"
    type: str = "code"
    complexity: str = "standard"
    body: str = ""
    status: str = "open"
    runnable: bool = True
    hold_reason: str | None = None
    priority: int = 0
    route_pin: str | None = None
    workdir: str | None = None
    worktree_branch: str | None = None
    cmd: str | None = None
    verify: str | None = None
    resources: list[str] = field(default_factory=list)
    recur_every: str | None = None
    attempts: int = 0
    max_attempts: int = 3
    owner: str | None = None
    lease_until: float | None = None
    not_before: float | None = None
    park: dict[str, Any] | None = None
    result: str | None = None
    outcome_tag: str | None = None
    labels: dict[str, Any] = field(default_factory=dict)
    created_by: str = "user"
    created_at: float = 0.0
    updated_at: float = 0.0
    deps: list[str] = field(default_factory=list)

    @classmethod
    def from_row(cls, row: Mapping[str, Any], deps: list[str] | None = None) -> Task:
        park_raw = row["park"]
        return cls(
            id=row["id"],
            project=row["project"],
            goal_id=row["goal_id"],
            key=row["key"],
            kind=row["kind"] or ("cmd" if row["cmd"] else "agent"),
            type=row["type"] or "code",
            complexity=row["complexity"] or "standard",
            title=row["title"],
            body=row["body"] or "",
            status=row["status"] or "open",
            runnable=bool(row["runnable"]),
            hold_reason=row["hold_reason"],
            priority=int(row["priority"] or 0),
            route_pin=row["route_pin"],
            workdir=row["workdir"],
            worktree_branch=row["worktree_branch"],
            cmd=row["cmd"],
            verify=row["verify"],
            resources=list(_load_json(row["resources"], list)),
            recur_every=row["recur_every"],
            attempts=int(row["attempts"] or 0),
            max_attempts=int(row["max_attempts"] if row["max_attempts"] is not None else 3),
            owner=row["owner"],
            lease_until=row["lease_until"],
            not_before=row["not_before"],
            park=_load_json(park_raw, None) if park_raw else None,
            result=row["result"],
            outcome_tag=row["outcome_tag"],
            labels=dict(_load_json(row["labels"], dict)),
            created_by=row["created_by"] or "user",
            created_at=float(row["created_at"] or 0.0),
            updated_at=float(row["updated_at"] or 0.0),
            deps=list(deps) if deps is not None else [],
        )


@dataclass
class Run(_ModelMixin):
    id: int | None
    task_id: str | None = None
    scope: str = "worker"
    harness: str = ""
    provider: str | None = None
    endpoint: str | None = None
    model: str | None = None
    effort: str | None = None
    bucket: str | None = None
    route_key: str | None = None
    pid: int | None = None
    pid_start: str | None = None
    started_at: float = 0.0
    ended_at: float | None = None
    exit_code: int | None = None
    outcome: str | None = None
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    reasoning: int = 0
    cost_usd: float | None = None
    detail: str | None = None
    out_path: str | None = None
    err_path: str | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Run:
        return cls(
            id=row["id"],
            task_id=row["task_id"],
            scope=row["scope"] or "worker",
            harness=row["harness"] or "",
            provider=row["provider"],
            endpoint=row["endpoint"],
            model=row["model"],
            effort=row["effort"],
            bucket=row["bucket"],
            route_key=row["route_key"],
            pid=row["pid"],
            pid_start=row["pid_start"],
            started_at=float(row["started_at"] or 0.0),
            ended_at=row["ended_at"],
            exit_code=row["exit_code"],
            outcome=row["outcome"],
            input=int(row["input"] or 0),
            output=int(row["output"] or 0),
            cache_read=int(row["cache_read"] or 0),
            cache_write=int(row["cache_write"] or 0),
            reasoning=int(row["reasoning"] or 0),
            cost_usd=row["cost_usd"],
            detail=row["detail"],
            out_path=row["out_path"],
            err_path=row["err_path"],
        )


@dataclass
class Message(_ModelMixin):
    id: int | None
    scope: str
    role: str
    author: str
    body: str
    attachments: list[Any] = field(default_factory=list)
    ts: float = 0.0

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Message:
        return cls(
            id=row["id"],
            scope=row["scope"],
            role=row["role"],
            author=row["author"],
            body=row["body"],
            attachments=list(_load_json(row["attachments"], list)),
            ts=float(row["ts"] or 0.0),
        )


@dataclass
class Route(_ModelMixin):
    route_key: str
    harness: str
    model: str = ""
    bucket: str = ""
    tier_hint: str = "standard"
    cost_rank: int = 50
    enabled: bool = True
    auto_discovered: bool = True
    health_state: str = "healthy"
    cooldown_until: float | None = None
    cooldown_reason: str | None = None
    stats_json: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Route:
        return cls(
            route_key=row["route_key"],
            harness=row["harness"],
            model=row["model"] or "",
            bucket=row["bucket"] or "",
            tier_hint=row["tier_hint"] or "standard",
            cost_rank=int(row["cost_rank"] if row["cost_rank"] is not None else 50),
            enabled=bool(row["enabled"]),
            auto_discovered=bool(row["auto_discovered"]),
            health_state=row["health_state"] or "healthy",
            cooldown_until=row["cooldown_until"],
            cooldown_reason=row["cooldown_reason"],
            stats_json=dict(_load_json(row["stats_json"], dict)),
        )
