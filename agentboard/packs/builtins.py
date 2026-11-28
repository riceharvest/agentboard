"""Built-in generic task types for AgentBoard v2."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TaskTypeSpec:
    name: str
    kind: str  # "agent" | "cmd"
    default_complexity: str  # "trivial" | "standard" | "hard" | "critical"
    verify_recommended: bool
    review_recommended: bool
    verify_hint: str
    description: str
    instructions: str


BUILTIN_TYPES: dict[str, TaskTypeSpec] = {
    "plan": TaskTypeSpec(
        name="plan",
        kind="agent",
        default_complexity="hard",
        verify_recommended=False,
        review_recommended=False,
        verify_hint="",
        description="Analyze requirements, inspect the codebase, and produce an actionable design or task DAG.",
        instructions=(
            "Focus on architecture, file ownership boundaries, edge cases, and concrete verification steps. "
            "Produce a concise, actionable plan without making speculative code edits."
        ),
    ),
    "code": TaskTypeSpec(
        name="code",
        kind="agent",
        default_complexity="standard",
        verify_recommended=True,
        review_recommended=True,
        verify_hint="Run relevant unit/integration tests or build checks before completing.",
        description="Implement features, fixes, or refactors cleanly within assigned file scope.",
        instructions=(
            "Edit only the files required by this task. Run tests, linters, or build checks before finishing, "
            "commit clean changes in your worktree, and report exact verified paths and command outputs."
        ),
    ),
    "research": TaskTypeSpec(
        name="research",
        kind="agent",
        default_complexity="standard",
        verify_recommended=False,
        review_recommended=False,
        verify_hint="",
        description="Investigate a question, benchmark, codebase behavior, or external documentation.",
        instructions=(
            "Cite exact file paths, line numbers, symbols, or command outputs you directly observed. "
            "Separate verified facts from hypotheses."
        ),
    ),
    "review": TaskTypeSpec(
        name="review",
        kind="agent",
        default_complexity="hard",
        verify_recommended=False,
        review_recommended=False,
        verify_hint="",
        description="Independent cross-family verification of completed work against requirements and tests.",
        instructions=(
            "Do NOT edit author files. Inspect the diff, read changed code, run real verification commands, "
            "and begin your result with PASS, WEAKER, or FAIL followed by concrete evidence."
        ),
    ),
    "release": TaskTypeSpec(
        name="release",
        kind="agent",
        default_complexity="standard",
        verify_recommended=True,
        review_recommended=False,
        verify_hint="Run full release checks, version/changelog checks, and clean git status verification.",
        description="Prepare, merge, package, or publish a verified release.",
        instructions=(
            "Confirm all prerequisite tasks and tests pass before merging or tagging. "
            "Never force-push or bypass hygiene checks."
        ),
    ),
    "cmd": TaskTypeSpec(
        name="cmd",
        kind="cmd",
        default_complexity="trivial",
        verify_recommended=False,
        review_recommended=False,
        verify_hint="",
        description="Deterministic shell command executed directly by the runner without spawning an LLM.",
        instructions="Deterministic command execution; exit 0 indicates success.",
    ),
}


def get_task_type(name: str) -> TaskTypeSpec:
    """Return the built-in TaskTypeSpec for `name` (raises KeyError if unknown)."""
    if name not in BUILTIN_TYPES:
        raise KeyError(f"unknown task type: {name!r}; expected one of {tuple(BUILTIN_TYPES)}")
    return BUILTIN_TYPES[name]


def list_task_types() -> list[TaskTypeSpec]:
    """Return all built-in TaskTypeSpec definitions in canonical order."""
    return list(BUILTIN_TYPES.values())
