"""Token-efficient, read-first MCP server for Paessler PRTG Network Monitor.

Design (shared with the rest of the node804 suite):
  1. Problems-first composite tools (``get_health_summary``) instead of one
     tool per API call.
  2. An error is never an empty list: transport/auth failures surface as
     ``{"error": ...}`` and partial rollups say what they could not check.
  3. Default-deny RBAC and verify-by-default TLS via node804-mcp-toolkit.
     ``read`` registers inspection tools only; ``standard`` adds pause /
     resume / acknowledge. Nothing above ``standard`` is registered.
"""

from __future__ import annotations

__version__ = "2.0.0"
