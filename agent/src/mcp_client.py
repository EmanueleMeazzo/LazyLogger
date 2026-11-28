from __future__ import annotations

import asyncio
import shutil
from typing import TYPE_CHECKING

import structlog
from langchain_mcp_adapters.client import MultiServerMCPClient

from .config import Settings

if TYPE_CHECKING:
    from langchain_core.tools import BaseTool
    from mcp import ClientSession

logger = structlog.get_logger()

MCP_SERVER_NAME = "obsidian"
# Keep in sync with the Dockerfile's `npm install -g` (a test enforces it).
MCP_OBSIDIAN_PACKAGE = "@mauricio.wolff/mcp-obsidian@0.8.2"
MCP_OBSIDIAN_BIN = "mcp-obsidian"

# The only MCP tools the agent gets. Allowlist rather than denylist: the agent
# also reads untrusted web content (link capture), so a tool a future server
# release adds stays off until someone opts it in here. Deliberately absent:
# delete_note, move_note, move_file — the system prompt forbids them anyway,
# and a prompt is not a guard.
ALLOWED_MCP_TOOLS = frozenset(
    {
        "read_note",
        "write_note",
        "patch_note",
        "update_frontmatter",
        "get_frontmatter",
        "manage_tags",
        "search_notes",
        "list_directory",
        "read_multiple_notes",
        "get_notes_info",
        "get_vault_stats",
    }
)


def server_connection(vault_path: str) -> dict:
    """Stdio connection for the Obsidian MCP server.

    Prefers the globally installed binary (the Docker image installs the pinned
    version) so startup never hits the npm registry; falls back to ``npx`` with
    the same pinned spec for local development.
    """
    binary = shutil.which(MCP_OBSIDIAN_BIN)
    if binary:
        return {"command": binary, "args": [vault_path], "transport": "stdio"}
    return {
        "command": "npx",
        "args": ["-y", MCP_OBSIDIAN_PACKAGE, vault_path],
        "transport": "stdio",
    }


def create_mcp_client(settings: Settings) -> MultiServerMCPClient:
    """Create a MultiServerMCPClient configured for the Obsidian MCP server."""
    logger.info(
        "Configuring MCP client",
        vault_path=settings.mcp_vault_path,
    )
    return MultiServerMCPClient(
        {MCP_SERVER_NAME: server_connection(settings.mcp_vault_path)}
    )


def filter_tools(tools: list[BaseTool]) -> list[BaseTool]:
    """Keep only allowlisted MCP tools; log what was dropped or is missing."""
    kept = [tool for tool in tools if tool.name in ALLOWED_MCP_TOOLS]
    dropped = sorted(tool.name for tool in tools if tool.name not in ALLOWED_MCP_TOOLS)
    missing = sorted(ALLOWED_MCP_TOOLS - {tool.name for tool in tools})
    if dropped:
        logger.info("MCP tools withheld from the agent", tools=dropped)
    if missing:
        logger.warning("Allowlisted MCP tools not offered by the server", tools=missing)
    return kept


async def watch_session(
    session: ClientSession,
    stop: asyncio.Event,
    interval: float = 60.0,
    timeout: float = 10.0,
) -> bool:
    """Ping the long-lived MCP session until ``stop`` is set.

    The agent holds one stdio session for its whole lifetime, so if the server
    process dies every vault tool fails until a restart. On a failed ping this
    sets ``stop`` (the container's restart policy brings the agent back) and
    returns True; on a normal shutdown it returns False.
    """
    while True:
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
            return False
        except TimeoutError:
            pass
        try:
            await asyncio.wait_for(session.send_ping(), timeout=timeout)
        except Exception:
            logger.error(
                "MCP server stopped responding; shutting down so the container restarts",
                exc_info=True,
            )
            stop.set()
            return True
