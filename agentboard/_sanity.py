"""Checkout sanity checks: recursive conflict-marker and SyntaxError scanner.

Stdlib-only; imports nothing from the rest of `agentboard` so `_entry` can diagnose broken checkouts safely.
"""
from __future__ import annotations

import re
from pathlib import Path

MARKER = re.compile(r"^(<{7}|={7}|>{7})(\s|$)")
PACKAGE = Path(__file__).resolve().parent


def checkout_root(package_dir: Path | str | None = None) -> Path:
    """Return the checkout root containing the `agentboard` package."""
    pkg = Path(package_dir or PACKAGE).resolve()
    return pkg.parent if pkg.name == "agentboard" else pkg


def _scan_files(package_dir: Path | str | None = None) -> tuple[Path, list[Path]]:
    pkg = Path(package_dir or PACKAGE).resolve()
    root = checkout_root(pkg)
    files = sorted(set(pkg.rglob("*.py")) | set(root.glob("*.py")))
    return root, files


def _rel(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def conflicted_modules(package_dir: Path | str | None = None) -> list[tuple[Path, int, str]]:
    """Return [(path, lineno, line)] for merge-conflict markers in `agentboard/**/*.py` and root `*.py`."""
    _, files = _scan_files(package_dir)
    out: list[tuple[Path, int, str]] = []
    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if MARKER.match(line):
                out.append((f, lineno, line.strip()))
    return out


def conflict_report(package_dir: Path | str | None = None) -> str | None:
    """Return a multi-line error message if any module contains merge-conflict markers, else None."""
    root, _ = _scan_files(package_dir)
    conflicts = conflicted_modules(package_dir)
    if not conflicts:
        return None
    lines = [f"ab: checkout at {root} has unresolved merge-conflict markers:"]
    lines.extend(f"  {_rel(f, root)}:{n}  {line}" for f, n, line in conflicts)
    lines.append("ab: resolve the merge (git status, git checkout --ours/--theirs, git merge --abort) and retry.")
    return "\n".join(lines)


def syntax_problem(package_dir: Path | str | None = None) -> str | None:
    """Return None when every scanned module compiles, else one line naming the first SyntaxError."""
    root, files = _scan_files(package_dir)
    for f in files:
        try:
            compile(f.read_text(encoding="utf-8", errors="replace"), str(f), "exec")
        except SyntaxError as exc:
            return f"SyntaxError: {exc.msg} ({_rel(f, root)}, line {exc.lineno})"
        except (OSError, ValueError):
            continue
    return None


def unloadable_reason(package_dir: Path | str | None = None) -> str | None:
    """Return None when the checkout is loadable, else one line explaining why."""
    root, _ = _scan_files(package_dir)
    for f, n, line in conflicted_modules(package_dir):
        return f"unresolved merge-conflict markers in {_rel(f, root)}:{n} ({line})"
    return syntax_problem(package_dir)


def version_string() -> str:
    """Return the package version without importing subpackages."""
    try:
        import agentboard
        ver = getattr(agentboard, "__version__", None)
        if ver:
            return str(ver)
    except Exception:
        pass
    try:
        from importlib.metadata import version
        return version("agentboard")
    except Exception:
        return "unknown"
