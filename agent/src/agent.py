from __future__ import annotations

import asyncio
import os
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
from langchain_core.messages import RemoveMessage, trim_messages
from langchain_openai import ChatOpenAI
from langchain.agents import create_agent
from langchain.agents.middleware import before_model
from langgraph.graph.message import REMOVE_ALL_MESSAGES

from .utils import daily_note_path_for, to_local

if TYPE_CHECKING:
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.tools import BaseTool
    from langgraph.checkpoint.base import BaseCheckpointSaver
    from langgraph.graph.state import CompiledStateGraph

    from .config import Settings

logger = structlog.get_logger()


def load_system_prompt(path: str) -> str:
    """Load the system prompt from a markdown file."""
    text = Path(path).read_text(encoding="utf-8")
    logger.info("Loaded system prompt", path=path, length=len(text))
    return text


def time_context(when: datetime) -> str:
    """A one-line header telling the agent what "now" and "today" are.

    Captures are written by Python and never pass through the agent's thread,
    so without this the model guesses the date (it once searched a day three
    months off) and can't find what was noted today.
    """
    local = to_local(when)
    tz_name = os.environ.get("USER_TIMEZONE", "UTC")
    return (
        f"[Context — now: {local:%Y-%m-%d %H:%M} ({local:%A}), timezone {tz_name}. "
        f"Today's daily note: {daily_note_path_for(when)}; captures are written there "
        "directly, so read it for anything noted today.]"
    )


def create_llm(settings: Settings) -> ChatOpenAI:
    """Create the Azure OpenAI LLM instance (v1 API).

    The v1 API speaks the stock OpenAI protocol, so this is ``ChatOpenAI`` with
    the resource's ``/openai/v1/`` base URL — the deployment name goes in
    ``model``. No ``temperature``: modern deployments reject it.

    Responses API, not Chat Completions: reasoning deployments (gpt-6-luna)
    reason by default and reject function tools on ``/chat/completions``
    with a 400. Message content comes back as a list of blocks, so read
    replies with ``.text``.
    """
    return ChatOpenAI(
        base_url=settings.azure_v1_base_url,
        api_key=settings.azure_openai_api_key,
        model=settings.azure_openai_deployment,
        max_tokens=settings.llm_max_tokens,
        use_responses_api=True,
    )


def build_trim_middleware(max_tokens: int) -> AgentMiddleware:
    """Cap the conversation state at ``max_tokens`` before every model call.

    A backstop only: `telegram_bot._resolve_thread_id` already scopes history to
    a short session, so this should rarely fire. ``start_on="human"`` is what
    keeps it safe — slicing between an AI message and its tool results orphans
    the tool call and the API rejects the request with a 400.
    """

    @before_model(name="TrimConversation")
    def trim_conversation(state, runtime) -> dict | None:
        messages = state["messages"]
        trimmed = trim_messages(
            messages,
            max_tokens=max_tokens,
            token_counter="approximate",
            strategy="last",
            start_on="human",
            include_system=False,  # create_agent injects the system prompt, it isn't in state
        )
        # Empty means even the latest turn blows the budget — leave state alone
        # rather than wipe the conversation and send the model nothing.
        if not trimmed or len(trimmed) == len(messages):
            return None
        logger.info(
            "Trimmed conversation", before=len(messages), after=len(trimmed)
        )
        return {"messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), *trimmed]}

    return trim_conversation


def build_agent(
    settings: Settings,
    tools: list[BaseTool],
    system_prompt: str,
    checkpointer: BaseCheckpointSaver,
) -> CompiledStateGraph:
    """Create the LangGraph ReAct agent with MCP tools and conversation memory.

    The checkpointer is created and owned by the caller (see main.async_main) so
    its connection lives for the whole process lifetime.
    """
    llm = create_llm(settings)

    # Let the LLM see tool errors and recover, instead of crashing
    for tool in tools:
        tool.handle_tool_error = True

    agent = create_agent(
        llm,
        tools=tools,
        system_prompt=system_prompt,
        checkpointer=checkpointer,
        middleware=[build_trim_middleware(settings.conversation_max_tokens)],
    )

    logger.info(
        "Agent created",
        tool_count=len(tools),
        model=settings.azure_openai_deployment,
        max_context_tokens=settings.conversation_max_tokens,
    )
    return agent


async def invoke_agent(agent: CompiledStateGraph, thread_id: str, text: str) -> str:
    """Invoke the LangGraph agent and return the response text."""
    config = {"configurable": {"thread_id": thread_id}}
    logger.debug("Agent invocation started", thread_id=thread_id, input=text)

    last_content: str = ""

    async def _stream() -> None:
        nonlocal last_content
        async for event in agent.astream(
            {"messages": [{"role": "user", "content": text}]},
            config=config,
            stream_mode="updates",
        ):
            for node_name, node_output in event.items():
                # Middleware nodes emit None when they make no state update
                # (e.g. TrimConversation when the conversation already fits).
                messages = (node_output or {}).get("messages", [])
                for msg in messages:
                    msg_type = msg.type if hasattr(msg, "type") else type(msg).__name__

                    # LLM decided to call tool(s)
                    if hasattr(msg, "tool_calls") and msg.tool_calls:
                        for tc in msg.tool_calls:
                            logger.debug(
                                "Tool call",
                                node=node_name,
                                tool=tc.get("name"),
                                args=tc.get("args"),
                            )

                    # Tool result came back
                    elif msg_type == "tool":
                        content_preview = str(msg.content)[:500]
                        logger.debug(
                            "Tool result",
                            node=node_name,
                            tool=getattr(msg, "name", "?"),
                            content=content_preview,
                        )

                    # Final AI response. `.text` not `.content`: the Responses
                    # API returns a list of reasoning/text blocks, not a string.
                    elif msg_type == "ai" and msg.text:
                        last_content = str(msg.text)
                        logger.debug(
                            "LLM response",
                            node=node_name,
                            content=last_content[:300],
                        )

    await asyncio.wait_for(_stream(), timeout=120.0)
    logger.debug("Agent invocation finished", thread_id=thread_id)
    return last_content or "I processed your request but have nothing to report."
