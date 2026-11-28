from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import mcp_client


def _tools(*names):
    return [SimpleNamespace(name=name) for name in names]


def test_filter_tools_drops_destructive_tools():
    """delete/move tools never reach the agent, which also reads untrusted web text."""
    tools = _tools("read_note", "delete_note", "move_note", "move_file", "write_note")

    kept = mcp_client.filter_tools(tools)

    assert [t.name for t in kept] == ["read_note", "write_note"]


def test_filter_tools_drops_tools_not_on_the_allowlist():
    """A tool added by a future server release stays off until someone opts it in."""
    kept = mcp_client.filter_tools(_tools("read_note", "purge_vault"))

    assert [t.name for t in kept] == ["read_note"]


def test_server_connection_prefers_installed_binary(monkeypatch):
    monkeypatch.setattr(mcp_client.shutil, "which", lambda name: "/usr/bin/mcp-obsidian")

    conn = mcp_client.server_connection("/vault")

    assert conn["command"] == "/usr/bin/mcp-obsidian"
    assert conn["args"] == ["/vault"]
    assert conn["transport"] == "stdio"


def test_server_connection_falls_back_to_pinned_npx(monkeypatch):
    monkeypatch.setattr(mcp_client.shutil, "which", lambda name: None)

    conn = mcp_client.server_connection("/vault")

    assert conn["command"] == "npx"
    assert conn["args"] == ["-y", mcp_client.MCP_OBSIDIAN_PACKAGE, "/vault"]
    # Pinned: an unversioned spec would float to whatever npm serves today.
    assert "@" in mcp_client.MCP_OBSIDIAN_PACKAGE.lstrip("@")


def test_dockerfile_installs_the_pinned_server_version():
    dockerfile = Path(__file__).resolve().parent.parent / "Dockerfile"
    content = dockerfile.read_text(encoding="utf-8")

    assert f"npm install -g {mcp_client.MCP_OBSIDIAN_PACKAGE}" in content


class _PingSession:
    def __init__(self, fail_on: int | None = None) -> None:
        self.pings = 0
        self._fail_on = fail_on

    async def send_ping(self):
        self.pings += 1
        if self._fail_on is not None and self.pings >= self._fail_on:
            raise ConnectionError("server gone")


@pytest.mark.asyncio
async def test_watchdog_requests_shutdown_when_server_stops_answering():
    session = _PingSession(fail_on=2)
    stop = asyncio.Event()

    failed = await asyncio.wait_for(
        mcp_client.watch_session(session, stop, interval=0.01), timeout=2
    )

    assert failed is True
    assert stop.is_set()
    assert session.pings == 2


@pytest.mark.asyncio
async def test_watchdog_exits_quietly_on_normal_shutdown():
    session = _PingSession()
    stop = asyncio.Event()

    task = asyncio.create_task(mcp_client.watch_session(session, stop, interval=0.01))
    while session.pings < 2:
        await asyncio.sleep(0.005)
    stop.set()
    failed = await asyncio.wait_for(task, timeout=2)

    assert failed is False
