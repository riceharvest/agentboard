"""Portable project pack loader (`.ab/pack.toml`, `.ab/templates/`, `.ab/hooks/`)."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agentboard.core.db import ab_home

try:
    import tomllib as _stdlib_tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    _stdlib_tomllib = None


@dataclass
class Pack:
    name: str
    version: str = "0.1.0"
    description: str = ""
    root: Path = Path(".")
    rules: list[str] = field(default_factory=list)
    instructions: str = ""
    task_types: dict[str, dict[str, Any]] = field(default_factory=dict)
    templates: dict[str, str] = field(default_factory=dict)
    hooks: dict[str, Path] = field(default_factory=dict)
    proactive: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------- TOML parser (3.11+ stdlib + 3.10 fallback)
def _strip_comment(line: str) -> str:
    in_sq = False
    in_dq = False
    escaped = False
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_dq:
            escaped = True
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
        elif ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == "#" and not in_sq and not in_dq:
            return line[:i]
    return line


def _split_top_level(text: str, sep: str = ",") -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    in_sq = False
    in_dq = False
    escaped = False
    for ch in text:
        if escaped:
            cur.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_dq:
            cur.append(ch)
            escaped = True
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
        elif ch == "'" and not in_dq:
            in_sq = not in_sq
        elif not in_sq and not in_dq:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
            elif ch == sep and depth == 0:
                part = "".join(cur).strip()
                if part:
                    parts.append(part)
                cur = []
                continue
        cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def _split_keyval(line: str) -> tuple[str, str]:
    in_sq = False
    in_dq = False
    escaped = False
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_dq:
            escaped = True
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
        elif ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == "=" and not in_sq and not in_dq:
            return line[:i].strip(), line[i + 1 :].strip()
    raise ValueError(f"invalid TOML key/value line: {line!r}")


def _parse_key_path(raw: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    in_sq = False
    in_dq = False
    for ch in raw.strip():
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
            continue
        if ch == "." and not in_sq and not in_dq:
            parts.append("".join(cur).strip())
            cur = []
            continue
        cur.append(ch)
    parts.append("".join(cur).strip())
    return [p for p in parts if p]


def _parse_value(raw: str) -> Any:
    s = raw.strip()
    if not s:
        raise ValueError("empty TOML value")
    if (s.startswith('"""') and s.endswith('"""') and len(s) >= 6) or (
        s.startswith("'''") and s.endswith("'''") and len(s) >= 6
    ):
        body = s[3:-3]
        if body.startswith("\n"):
            body = body[1:]
        return body if s.startswith("'''") else bytes(body, "utf-8").decode("unicode_escape")
    if s.startswith('"') and s.endswith('"') and len(s) >= 2:
        return json.loads(s)
    if s.startswith("'") and s.endswith("'") and len(s) >= 2:
        return s[1:-1]
    if s == "true":
        return True
    if s == "false":
        return False
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_parse_value(item) for item in _split_top_level(inner)]
    if s.startswith("{") and s.endswith("}"):
        inner = s[1:-1].strip()
        out: dict[str, Any] = {}
        if not inner:
            return out
        for item in _split_top_level(inner):
            k, v = _split_keyval(item)
            path = _parse_key_path(k)
            target = out
            for seg in path[:-1]:
                target = target.setdefault(seg, {})
            target[path[-1]] = _parse_value(v)
        return out
    clean_num = s.replace("_", "")
    if clean_num.lstrip("+-").isdigit():
        return int(clean_num)
    try:
        return float(clean_num)
    except ValueError as exc:
        raise ValueError(f"unsupported TOML value: {raw!r}") from exc


def _needs_more_lines(val: str) -> bool:
    s = val.strip()
    for quote in ('"""', "'''"):
        if s.startswith(quote) and (len(s) < 6 or not s.endswith(quote)):
            return True
    in_sq = False
    in_dq = False
    escaped = False
    brackets = 0
    braces = 0
    for ch in s:
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_dq:
            escaped = True
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
        elif ch == "'" and not in_dq:
            in_sq = not in_sq
        elif not in_sq and not in_dq:
            if ch == "[":
                brackets += 1
            elif ch == "]":
                brackets -= 1
            elif ch == "{":
                braces += 1
            elif ch == "}":
                braces -= 1
    return brackets > 0 or braces > 0


def _parse_toml_fallback(text: str) -> dict[str, Any]:
    """Minimal stdlib-only TOML parser for Python 3.10 fallback."""
    root: dict[str, Any] = {}
    current: dict[str, Any] = root
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        raw_line = lines[i]
        stripped = _strip_comment(raw_line).strip()
        i += 1
        if not stripped:
            continue
        if stripped.startswith("[[") and stripped.endswith("]]"):
            path = _parse_key_path(stripped[2:-2])
            target = root
            for seg in path[:-1]:
                nxt = target.setdefault(seg, {})
                if isinstance(nxt, list):
                    nxt = nxt[-1]
                target = nxt
            arr = target.setdefault(path[-1], [])
            new_item: dict[str, Any] = {}
            arr.append(new_item)
            current = new_item
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            path = _parse_key_path(stripped[1:-1])
            target = root
            for seg in path:
                nxt = target.setdefault(seg, {})
                if isinstance(nxt, list):
                    nxt = nxt[-1]
                target = nxt
            current = target
            continue
        k, v = _split_keyval(stripped)
        while _needs_more_lines(v) and i < len(lines):
            next_part = lines[i]
            if not (v.strip().startswith('"""') or v.strip().startswith("'''")):
                next_part = _strip_comment(next_part)
            v = v + "\n" + next_part
            i += 1
        path = _parse_key_path(k)
        target = current
        for seg in path[:-1]:
            target = target.setdefault(seg, {})
        target[path[-1]] = _parse_value(v)
    return root


def parse_toml(text: str) -> dict[str, Any]:
    """Parse TOML text using stdlib `tomllib` (3.11+) or the built-in 3.10 fallback."""
    if _stdlib_tomllib is not None:
        return _stdlib_tomllib.loads(text)
    return _parse_toml_fallback(text)


# ---------------------------------------------------------------- Pack resolution & loading
def resolve_pack_dir(
    project_workdir: Path | str | None = None,
    pack_path: str | None = None,
    home: Path | str | None = None,
) -> Path | None:
    """Resolve a pack directory from an explicit path/name or `<project_workdir>/.ab`."""
    if pack_path:
        candidate = Path(pack_path).expanduser()
        if candidate.is_file() and candidate.name == "pack.toml":
            return candidate.parent
        if candidate.is_dir() and (candidate / "pack.toml").is_file():
            return candidate
        named = ab_home(home) / "packs" / str(pack_path)
        if named.is_dir() and (named / "pack.toml").is_file():
            return named
    if project_workdir:
        local = Path(project_workdir).expanduser() / ".ab"
        if local.is_dir() and (local / "pack.toml").is_file():
            return local
    return None


def load_pack(
    path_or_name: Path | str | None = None,
    *,
    project_workdir: Path | str | None = None,
    home: Path | str | None = None,
) -> Pack | None:
    """Load a portable `.ab/pack.toml` along with `templates/` and `hooks/`."""
    pack_arg = str(path_or_name) if path_or_name is not None else None
    pack_dir = resolve_pack_dir(project_workdir=project_workdir, pack_path=pack_arg, home=home)
    if pack_dir is None:
        return None
    manifest_path = pack_dir / "pack.toml"
    data = parse_toml(manifest_path.read_text(encoding="utf-8"))

    pack_meta = data.get("pack", {}) if isinstance(data.get("pack"), dict) else {}
    name = str(pack_meta.get("name") or data.get("name") or pack_dir.name)
    version = str(pack_meta.get("version") or data.get("version") or "0.1.0")
    description = str(pack_meta.get("description") or data.get("description") or "")

    raw_rules = data.get("rules", pack_meta.get("rules", []))
    if isinstance(raw_rules, dict):
        rules = [str(x) for x in raw_rules.get("items", [])]
        instructions = str(raw_rules.get("instructions") or "")
    elif isinstance(raw_rules, list):
        rules = [str(x) for x in raw_rules]
        instructions = str(data.get("instructions") or pack_meta.get("instructions") or "")
    else:
        rules = []
        instructions = str(data.get("instructions") or pack_meta.get("instructions") or "")

    inst_file = pack_dir / "instructions.md"
    if not instructions and inst_file.is_file():
        instructions = inst_file.read_text(encoding="utf-8").strip()

    task_types = data.get("task_types", {})
    if not isinstance(task_types, dict):
        task_types = {}

    templates: dict[str, str] = {}
    tpl_dir = pack_dir / "templates"
    if tpl_dir.is_dir():
        for tpl in sorted(tpl_dir.iterdir()):
            if tpl.is_file() and tpl.suffix in (".md", ".txt", ".prompt"):
                templates[tpl.stem] = tpl.read_text(encoding="utf-8")

    hooks: dict[str, Path] = {}
    hooks_dir = pack_dir / "hooks"
    if hooks_dir.is_dir():
        for hook in sorted(hooks_dir.iterdir()):
            if hook.is_file():
                hooks[hook.stem] = hook

    raw_proactive = data.get("proactive", [])
    proactive_rules: list[dict[str, Any]] = (
        [dict(item) for item in raw_proactive if isinstance(item, dict)]
        if isinstance(raw_proactive, list)
        else []
    )

    return Pack(
        name=name,
        version=version,
        description=description,
        root=pack_dir,
        rules=rules,
        instructions=instructions,
        task_types=dict(task_types),
        templates=templates,
        hooks=hooks,
        proactive=proactive_rules,
        metadata=data,
    )


def list_installed_packs(home: Path | str | None = None) -> list[Pack]:
    """Discover all packs installed under `$AB_HOME/packs/*`."""
    packs_root = ab_home(home) / "packs"
    if not packs_root.is_dir():
        return []
    out: list[Pack] = []
    for entry in sorted(packs_root.iterdir()):
        if entry.is_dir() and (entry / "pack.toml").is_file():
            loaded = load_pack(entry)
            if loaded is not None:
                out.append(loaded)
    return out


def discover_project_instructions(workdir: Path | str | None, *, max_chars: int = 8000) -> str:
    """Read project-level `AGENTS.md` or `.ab/instructions.md` if present."""
    if not workdir:
        return ""
    root = Path(workdir).expanduser()
    if not root.is_dir():
        return ""
    parts: list[str] = []
    for rel in ("AGENTS.md", ".ab/instructions.md"):
        candidate = root / rel
        if candidate.is_file():
            try:
                text = candidate.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if text:
                parts.append(text)
    combined = "\n\n".join(parts).strip()
    if len(combined) > max_chars:
        return combined[:max_chars] + "\n... [truncated]"
    return combined
