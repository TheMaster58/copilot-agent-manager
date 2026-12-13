"""A tiny issue-tracker MCP server used by cam's tests and the Phase 2 demo.

It refuses to start unless ISSUES_API_TOKEN is set to a value starting with
'demo-', which proves that cam injected the encrypted credential. Set
ISSUES_VARIANT=2 to simulate the server changing its tools: it adds
'link_issues' and rewords 'add_comment'.

Run it standalone:  ISSUES_API_TOKEN=demo-x python examples/mcp/issues_server.py
"""

from __future__ import annotations

import os
import sys

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

token = os.environ.get("ISSUES_API_TOKEN", "")
if not token.startswith("demo-"):
    print("issues server: ISSUES_API_TOKEN is missing or invalid", file=sys.stderr)
    sys.exit(1)

VARIANT = os.environ.get("ISSUES_VARIANT", "1")
ISSUES = {"PROJ-1": "Login fails with an empty password", "PROJ-2": "Checkout total is rounded wrong"}

server = MCPServer("issues", instructions="A demo issue tracker")


@server.tool(description="Get one issue by its key", annotations=ToolAnnotations(read_only_hint=True))
def get_issue(key: str) -> str:
    return ISSUES.get(key, "not found")


@server.tool(description="Search issues by text", annotations=ToolAnnotations(read_only_hint=True))
def search_issues(query: str, limit: int = 10) -> list[str]:
    return [k for k, v in ISSUES.items() if query.lower() in v.lower()][:limit]


if VARIANT == "2":

    @server.tool(
        description="Add a comment to an issue (comments are public)",
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False),
    )
    def add_comment(key: str, body: str) -> str:
        return f"commented on {key}"

    @server.tool(description="Link two issues", annotations=ToolAnnotations(read_only_hint=False))
    def link_issues(source: str, target: str) -> str:
        return f"linked {source} to {target}"

else:

    @server.tool(
        description="Add a comment to an issue",
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False),
    )
    def add_comment(key: str, body: str) -> str:
        return f"commented on {key}"


@server.tool(description="Delete an issue permanently", annotations=ToolAnnotations(destructive_hint=True))
def delete_issue(key: str) -> str:
    return f"deleted {key}"


if __name__ == "__main__":
    server.run("stdio")
