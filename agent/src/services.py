"""Everything the Telegram handlers and the capture worker share."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from .utils import local_date_stem

if TYPE_CHECKING:
    from langchain_core.tools import BaseTool
    from langgraph.graph.state import CompiledStateGraph
    from openai import AsyncAzureOpenAI, AsyncOpenAI

    from .capture_queue import CaptureQueue, CaptureWorker
    from .config import Settings
    from .enrichment import EntityCatalog, TaxonomyCache
    from .link_extractor import LinkExtractor
    from .smart_search import KnowledgeIndex
    from .vault import Vault


class SessionTracker:
    """Conversation thread ids, one short session per chat.

    A session rolls when the chat has been idle for ``idle_minutes`` or the
    local date changes; that is what keeps the checkpointed history — and the
    context sent to the LLM — bounded. In memory only: a restart starts a
    fresh session. Lives here (not in ``chat_data``) because the capture worker
    answers questions outside any handler context.
    """

    def __init__(self, idle_minutes: int) -> None:
        self._idle = timedelta(minutes=idle_minutes)
        self._sessions: dict[int, dict] = {}

    def thread_id(self, chat_id: int, when: datetime | None) -> str:
        now = when or datetime.now(timezone.utc)
        session = self._sessions.get(chat_id)
        if (
            session is None
            or session["date"] != local_date_stem(now)
            or now - session["last_seen"] > self._idle
        ):
            session = {"id": now.strftime("%Y%m%d-%H%M%S"), "date": local_date_stem(now), "last_seen": now}
        # Only forward: a retried older job must not rewind the idle clock.
        session["last_seen"] = max(session["last_seen"], now)
        self._sessions[chat_id] = session
        return f"{chat_id}:{session['id']}"


@dataclass
class Services:
    settings: Settings
    agent: CompiledStateGraph
    tools: list[BaseTool]
    openai_client: AsyncOpenAI
    transcription_client: AsyncAzureOpenAI
    vault: Vault
    queue: CaptureQueue
    sessions: SessionTracker
    link_extractor: LinkExtractor | None = None
    taxonomy_cache: TaxonomyCache | None = None
    entity_catalog: EntityCatalog | None = None
    worker: CaptureWorker | None = None
    knowledge: KnowledgeIndex | None = None
    # One agent run at a time: the worker (questions) and /commands can both
    # reach the agent, and two concurrent runs on one conversation thread can
    # interleave checkpoints and orphan a tool call (the API then 400s).
    agent_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
