"""CrewForeman MCP server package.

Public entry point: ``crewforeman_mcp.py`` in the repository root, or
``python -m crewforeman_mcp``. Standard library only.
"""

from .config import SERVER_NAME, SERVER_VERSION

__all__ = ["SERVER_NAME", "SERVER_VERSION"]
__version__ = SERVER_VERSION
