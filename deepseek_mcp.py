#!/usr/bin/env python3
"""Compatibility launcher for existing CrewForeman MCP installations."""

from crewforeman_mcp import SERVER_NAME, SERVER_VERSION, __version__
from crewforeman_mcp import __path__ as __path__

if __name__ == "__main__":
    from crewforeman_mcp.server import main

    raise SystemExit(main())
