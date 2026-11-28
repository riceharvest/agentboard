"""Zero-dependency stdlib Web UI and live SSE server for AgentBoard v2."""
from __future__ import annotations

from .server import AgentBoardWebServer, create_server, serve_web

__all__ = ["AgentBoardWebServer", "create_server", "serve_web"]
