"""Console entry point for `ab` / `agentboard`: check checkout sanity before importing the CLI.

Nothing from subpackages is imported at module level so `--version` and conflict diagnostics work even if
a worker leaves unresolved merge-conflict markers or a SyntaxError in the checkout.
"""
from __future__ import annotations

import sys
from pathlib import Path

PKG = Path(__file__).resolve().parent


def _first_line(exc: BaseException) -> str:
    lines = str(exc).strip().splitlines()
    return f"{type(exc).__name__}: {lines[0] if lines else ''}".strip()


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    first = args[0] if args else ""
    from . import _sanity

    if len(args) == 1 and first in ("--version", "-V"):
        print(f"ab {_sanity.version_string()}")
        return 0

    report = _sanity.conflict_report(PKG)
    if report:
        print(report, file=sys.stderr)
        return 2

    try:
        from .api.cli import main as cli_main
    except Exception as exc:
        print(f"checkout_unloadable: {_first_line(exc)}", file=sys.stderr)
        return 2
    return int(cli_main(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
