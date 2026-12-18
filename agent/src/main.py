"""LazyLogger Agent — entry point.

Starts the Telegram bot, MCP client, LangChain agent, and health server.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from contextlib import AsyncExitStack, suppress
from functools import partial
from pathlib import Path

import structlog
from aiohttp import web
from langchain_mcp_adapters.tools import load_mcp_tools
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from openai import AsyncAzureOpenAI, AsyncOpenAI

from .agent import build_agent, load_system_prompt
from .briefings import run_briefings
from .capture_queue import CaptureQueue, CaptureWorker
from .config import Settings
from .enrichment import EntityCatalog, TaxonomyCache
from .link_extractor import LinkExtractor
from .mcp_client import MCP_SERVER_NAME, create_mcp_client, filter_tools, watch_session
from .pipeline import give_up, process_job
from .services import Services, SessionTracker
from .smart_search import KnowledgeIndex, build_smart_search_tool
from .telegram_bot import build_application
from .vault import Vault

logger = structlog.get_logger()

# Finished capture jobs are kept a week for debugging, then pruned at startup.
DONE_JOB_RETENTION_SECONDS = 7 * 24 * 3600
# Must stay under the compose stop_grace_period (30s) for the agent service.
WORKER_SHUTDOWN_GRACE_SECONDS = 20


def setup_logging(log_level: str) -> None:
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.StackInfoRenderer(),
            structlog.dev.ConsoleRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, log_level.upper(), logging.INFO)
        ),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )


async def health_handler(request: web.Request) -> web.Response:
    return web.json_response({"status": "ok"})


async def start_health_server(port: int) -> web.AppRunner:
    app = web.Application()
    app.router.add_get("/health", health_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("Health server started", port=port)
    return runner


async def warm_index(knowledge: KnowledgeIndex) -> None:
    # A cold rebuild must not delay polling or prevent captures if the cache fails.
    try:
        count = await asyncio.to_thread(knowledge.refresh)
        logger.info("Archive search ready", notes=count)
    except Exception:
        logger.exception("Could not index archive; will retry on next search")


async def async_main() -> None:
    settings = Settings()
    # utils.* resolve the timezone from os.environ, but pydantic-settings does not
    # export .env keys to the process env. Publish the validated value so local
    # `uv run` (USER_TIMEZONE only in .env) gets correct daily-note paths and
    # [HH:MM] capture-time prefixes. No-op in Docker, where compose injects it.
    os.environ["USER_TIMEZONE"] = settings.user_timezone
    setup_logging(settings.log_level)
    logger.info("Starting LazyLogger agent...")

    # Load system prompt
    system_prompt = load_system_prompt(settings.system_prompt_path)

    if not settings.get_authorized_user_ids():
        logger.warning(
            "Authorizing by Telegram username only. Usernames can be changed and "
            "re-claimed; set TELEGRAM_AUTHORIZED_USER_IDS (see /status for your ID)."
        )

    # Initialize MCP client and open ONE long-lived session. `get_tools()` without
    # a session starts a fresh stdio session — i.e. spawns a new Node process —
    # for every single tool call; a capture makes several. The exit stack owns
    # the session (entered and exited in this task, as anyio requires).
    logger.info("Connecting to MCP server...")
    exit_stack = AsyncExitStack()
    mcp_client = create_mcp_client(settings)
    mcp_session = await exit_stack.enter_async_context(
        mcp_client.session(MCP_SERVER_NAME)
    )
    tools = filter_tools(await load_mcp_tools(mcp_session))
    # Local structured-retrieval tool, alongside the MCP tools. build_agent's
    # loop sets handle_tool_error=True on it too (it's a StructuredTool).
    knowledge = KnowledgeIndex(
        settings.mcp_vault_path, Path(settings.capture_queue_db_path).with_name("knowledge.sqlite")
    )
    tools.append(build_smart_search_tool(settings, knowledge))
    logger.info("Tools loaded", tool_count=len(tools), tools=[t.name for t in tools])

    # Persistent conversation memory: a SQLite-backed checkpointer that survives
    # restarts. The connection is an async context manager owned here for the
    # whole process lifetime (closed in the finally block, alongside the MCP client).
    db_path = settings.checkpointer_db_path
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    checkpointer_cm = AsyncSqliteSaver.from_conn_string(db_path)
    checkpointer = await checkpointer_cm.__aenter__()
    await checkpointer.setup()
    logger.info("Conversation checkpointer ready", path=db_path)

    # Create the LangChain agent
    agent = build_agent(settings, tools, system_prompt, checkpointer)

    # Durable capture queue: requeue jobs a crash/deploy interrupted, drop old
    # finished ones. Lives on the agent-data volume next to the checkpointer.
    queue = CaptureQueue(settings.capture_queue_db_path)
    recovered = queue.recover()
    pruned = queue.prune(DONE_JOB_RETENTION_SECONDS)
    logger.info(
        "Capture queue ready",
        path=settings.capture_queue_db_path,
        recovered=recovered,
        pruned=pruned,
        **queue.counts(),
    )

    # Build Telegram application
    telegram_app = build_application(settings)
    services = Services(
        settings=settings,
        agent=agent,
        tools=tools,
        # Azure v1 API: the stock OpenAI client against the resource's /openai/v1/
        # base URL. Callers pass the deployment name as `model=` per request.
        openai_client=AsyncOpenAI(
            api_key=settings.azure_openai_api_key,
            base_url=settings.azure_v1_base_url,
        ),
        # Whisper is the exception: the v1 /audio/transcriptions route 404s on
        # Whisper deployments (it only resolves the newer transcribe models), so
        # transcription keeps the legacy deployment-scoped client. Verified against
        # the resource — swapping this to the v1 client silently breaks voice notes.
        transcription_client=AsyncAzureOpenAI(
            api_key=settings.azure_openai_api_key,
            azure_endpoint=settings.azure_openai_endpoint,
            api_version=settings.azure_openai_api_version,
        ),
        vault=Vault(settings.mcp_vault_path),
        queue=queue,
        knowledge=knowledge,
        sessions=SessionTracker(settings.conversation_idle_minutes),
        link_extractor=LinkExtractor(settings),
        taxonomy_cache=TaxonomyCache(
            settings.mcp_vault_path,
            settings.taxonomy_scan_limit,
            settings.taxonomy_cache_ttl_seconds,
        ),
        entity_catalog=EntityCatalog(
            settings.mcp_vault_path,
            settings.entities_folder,
            settings.entity_cache_ttl_seconds,
        ),
    )
    bot = telegram_app.bot
    services.worker = CaptureWorker(
        queue,
        partial(process_job, services, bot),
        partial(give_up, services, bot),
    )
    telegram_app.bot_data["services"] = services

    # Start health server
    health_runner = await start_health_server(settings.health_port)

    # Start Telegram bot (manual lifecycle for async control)
    await telegram_app.initialize()
    await telegram_app.start()
    await telegram_app.updater.start_polling(allowed_updates=["message"])

    logger.info("LazyLogger agent is running. Waiting for messages...")

    # Wait for shutdown signal
    stop = asyncio.Event()

    if sys.platform != "win32":
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)

    # If the MCP server dies, every vault tool fails; the watchdog sets `stop`
    # so the process exits and the container restart policy recovers it.
    watchdog = asyncio.create_task(watch_session(mcp_session, stop))
    mcp_failed = False
    # The capture worker drains the queue (including anything recovered above).
    worker_task = asyncio.create_task(services.worker.run(stop))
    indexing = asyncio.create_task(warm_index(knowledge))
    digest = None
    if settings.briefing_user_id:
        digest = asyncio.create_task(run_briefings(services, bot, stop))

    try:
        await stop.wait()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        # Graceful shutdown
        logger.info("Shutting down...")
        stop.set()
        # Stop taking new messages, then let the worker finish its current job
        # (it still needs the bot to reply). An unfinished job stays queued and
        # is recovered on the next start.
        await telegram_app.updater.stop()
        try:
            await asyncio.wait_for(worker_task, timeout=WORKER_SHUTDOWN_GRACE_SECONDS)
        except TimeoutError:
            logger.warning("Capture worker still busy at shutdown; job will resume next start")
            worker_task.cancel()
            with suppress(asyncio.CancelledError):
                await worker_task
        if digest:
            digest.cancel()
            with suppress(asyncio.CancelledError):
                await digest
        await indexing
        await telegram_app.stop()
        await telegram_app.shutdown()
        await health_runner.cleanup()
        # Close OpenAI clients and the queue
        await services.openai_client.close()
        await services.transcription_client.close()
        queue.close()
        # Stop the watchdog, then close the MCP session (terminates the server
        # subprocess). MultiServerMCPClient itself is NOT an async context
        # manager — only the session it hands out is.
        mcp_failed = await watchdog
        await exit_stack.aclose()
        # Close the persistent checkpointer connection
        await checkpointer_cm.__aexit__(None, None, None)
        logger.info("Shutdown complete.")

    if mcp_failed:
        # Non-zero so the failure is visible in `docker compose ps` / local runs.
        raise SystemExit(1)


def main() -> None:
    try:
        asyncio.run(async_main())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
