"""The capture pipeline: one queued Telegram message → vault writes + a reply.

Every message flows through the same steps — extract (download, transcribe,
crawl) → route → compose (one model call) → write (``vault.py``, no model) →
confirm. Questions and explicit requests still go to the agent.

The worker calls ``process_job``; anything raised is retried by the queue.
Intermediate results that are expensive or non-deterministic (transcript,
composition, which links are done) are checkpointed in the job state, so a
retry after a partial write reuses them and the idempotent appends don't
duplicate. ``salvage`` is the no-model last resort after the final retry.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Callable, Protocol

import structlog
from telegram import Update
from telegram.constants import ChatAction

from . import compose, media
from .agent import invoke_agent, time_context
from .compose import Composition, LinkDigest, one_line
from .enrichment import ResolvedEntity, resolve_entities
from .utils import daily_note_path_for, format_local_time, split_message
from .vault import SECTION_ATTACHMENTS, SECTION_LINKS, SECTION_NOTES

if TYPE_CHECKING:
    from telegram import Bot, Message

    from .capture_queue import Job
    from .link_extractor import LinkExtractionResult
    from .services import Services

logger = structlog.get_logger()

TELEGRAM_AUDIO_MAX_BYTES = 20 * 1024 * 1024
_MEETING_PREFIX = re.compile(r"^#(?:meeting|riunione)(?:[\s:]+|$)", re.IGNORECASE)
TRANSCRIBED_AUDIO_PREFIX = "[Transcribed audio] "
# Explicit "this is a question/command, not a memory" overrides for routing.
QUERY_OVERRIDE_PREFIXES = ("ask:", "q:", "search:", "find:")
REQUEST_PREFIXES = {
    "add", "append", "create", "search", "read", "show", "find", "summarize",
    "summarise", "update", "organize", "organise", "what", "when", "where", "why",
    "how", "can", "could", "should", "would", "do", "does", "did", "is", "are",
    "was", "were", "please",
}
# Anchored at the start and Unicode-aware: "12 can of beans" or "Doña María"
# must not match a request word found further along.
_FIRST_WORD_RE = re.compile(r"\s*([^\W\d_]+)")
_EXISTING_LINK_RE = re.compile(r"\[\[.*?\]\]")

# Above this, the composed bullet is a summary — keep the original words too.
LONG_CAPTURE_CHARS = 280
MENTION_CONTEXT_CHARS = 120
TROUBLE_REPLY = "I'm having trouble right now. Please try again in a moment."


# --- routing ---------------------------------------------------------------------


def strip_transcribed_prefix(text: str) -> str:
    """Strip the `[Transcribed audio]` marker so routing/compose see real content."""
    stripped = text.strip()
    if stripped.startswith(TRANSCRIBED_AUDIO_PREFIX):
        return stripped[len(TRANSCRIBED_AUDIO_PREFIX):].strip()
    return stripped


def is_direct_request(text: str) -> bool:
    stripped = strip_transcribed_prefix(text)
    if not stripped:
        return False
    lowered = stripped.lower()
    if lowered.startswith("?") or any(lowered.startswith(p) for p in QUERY_OVERRIDE_PREFIXES):
        return True
    if stripped.endswith("?"):
        return True
    first_word = _FIRST_WORD_RE.match(stripped)
    return bool(first_word) and first_word.group(1).lower() in REQUEST_PREFIXES


def strip_query_prefix(text: str) -> str:
    """Remove an explicit query-override prefix before sending to the agent."""
    stripped = strip_transcribed_prefix(text)
    lowered = stripped.lower()
    for prefix in QUERY_OVERRIDE_PREFIXES:
        if lowered.startswith(prefix):
            return stripped[len(prefix):].strip()
    return stripped


# --- plumbing ----------------------------------------------------------------------


class Responder(Protocol):
    async def react(self, emoji: str | None) -> None: ...
    async def reply(self, text: str) -> None: ...
    async def typing(self) -> None: ...


class TelegramResponder:
    """Replies/reactions on the original message. Reactions are best-effort."""

    def __init__(self, message: Message) -> None:
        self._message = message

    async def react(self, emoji: str | None) -> None:
        try:
            await self._message.set_reaction(emoji)
        except Exception:
            logger.debug("Could not set reaction", emoji=emoji, exc_info=True)

    async def reply(self, text: str) -> None:
        for chunk in split_message(text):
            await self._message.reply_text(chunk)

    async def typing(self) -> None:
        try:
            await self._message.chat.send_action(ChatAction.TYPING)
        except Exception:
            logger.debug("Could not send typing action", exc_info=True)


class JobState:
    """Per-job checkpoint dict, persisted after every ``put`` (when ``save`` is set)."""

    def __init__(self, data: dict, save: Callable[[dict], None] | None = None) -> None:
        self.data = data  # same object as Job.state, so salvage sees the latest
        self._save = save

    def get(self, key: str, default=None):
        return self.data.get(key, default)

    async def put(self, key: str, value) -> None:
        self.data[key] = value
        if self._save is not None:
            await asyncio.to_thread(self._save, json.loads(json.dumps(self.data)))


def _local_date(dt: datetime) -> str:
    stem = daily_note_path_for(dt).rsplit("/", 1)[1][:-3]
    return f"{stem[:4]}-{stem[4:6]}-{stem[6:]}"


def link_entities(text: str, entities: list[ResolvedEntity]) -> str:
    """Wikilink the first mention of each entity; keep the user's casing as alias.

    Done in Python, not by the model, so links only ever point at notes we
    actually resolved. Longest names first so "Project Atlas" wins over "Atlas".
    """
    for entity in sorted(entities, key=lambda e: len(e.name), reverse=True):
        pattern = re.compile(rf"(?<![\w\[|]){re.escape(entity.name)}(?![\w\]])", re.IGNORECASE)
        taken = [m.span() for m in _EXISTING_LINK_RE.finditer(text)]
        for match in pattern.finditer(text):
            start, end = match.span()
            if any(s <= start < e for s, e in taken):
                continue
            found = match.group(0)
            link = f"[[{entity.name}]]" if found == entity.name else f"[[{entity.name}|{found}]]"
            text = text[:start] + link + text[end:]
            break
    return text


# --- writing (sync, runs in a worker thread) ------------------------------------------


def _write_capture(
    services: Services,
    composition: Composition,
    entities: list[ResolvedEntity],
    tasks: list[str],
    captured_at: datetime,
    *,
    prefix: str = "",
    original: str | None = None,
    dedupe: bool = False,
) -> None:
    vault = services.vault
    daily = vault.ensure_daily_note(captured_at)
    lines = [
        f"- [{format_local_time(captured_at)}] {prefix}{link_entities(composition.bullet, entities)}"
    ]
    lines += [f"  - {detail}" for detail in composition.details]
    if (
        original
        and len(original) > LONG_CAPTURE_CHARS
        and " ".join(original.split()) != composition.bullet
    ):
        lines += [f"  > {line.rstrip()}" if line.strip() else "  >" for line in original.strip().splitlines()]
    vault.append(daily, SECTION_NOTES, lines, dedupe=dedupe)

    vault.merge_frontmatter(daily, "tags", composition.tags)
    vault.merge_frontmatter(daily, "people", [e.name for e in entities if e.entity_type == "person"])
    vault.merge_frontmatter(daily, "projects", [e.name for e in entities if e.entity_type == "project"])
    context = composition.bullet
    if len(context) > MENTION_CONTEXT_CHARS:
        context = context[: MENTION_CONTEXT_CHARS - 1].rstrip() + "…"
    for entity in entities:
        vault.add_entity_mention(entity, captured_at, context)
    for task in tasks:
        vault.add_task(task, captured_at, services.settings.tasks_moc_path)


def _confirmation(head: str, composition: Composition, entities: list, tasks: list[str]) -> str:
    meta = []
    if composition.tags:
        meta.append("🏷 " + ", ".join(composition.tags))
    people = [e.name for e in entities if e.entity_type == "person"]
    projects = [e.name for e in entities if e.entity_type == "project"]
    if people:
        meta.append("👤 " + ", ".join(people))
    if projects:
        meta.append("📁 " + ", ".join(projects))
    lines = [head]
    if meta:
        lines.append(" · ".join(meta))
    if tasks:
        lines.append("☑️ " + "; ".join(tasks))
    return "\n".join(lines)


async def _write_once(state: JobState, write: Callable[[bool], None]) -> None:
    """Run a job's vault writes at most once.

    ``written`` is checkpointed after a complete write, so a retry caused by a
    later step (e.g. the Telegram reply) doesn't write again. If a previous
    attempt died mid-write, ``write`` is called with ``dedupe=True`` so lines
    that already landed are skipped; on a first attempt it is ``False`` —
    two separate messages may legitimately produce the same line.
    """
    if state.get("written"):
        return
    resuming = bool(state.get("write_started"))
    await state.put("write_started", True)
    await asyncio.to_thread(write, resuming)
    await state.put("written", True)


# --- flows -------------------------------------------------------------------------------


async def _context(services: Services) -> tuple[list[str], dict | None]:
    taxonomy = (
        await asyncio.to_thread(services.taxonomy_cache.get) if services.taxonomy_cache else []
    )
    entities = (
        await asyncio.to_thread(services.entity_catalog.get) if services.entity_catalog else None
    )
    return taxonomy, entities


def _extras(services: Services, composition: Composition) -> tuple[list[ResolvedEntity], list[str]]:
    settings = services.settings
    if not settings.enrichment_enabled:
        return [], []
    entities = (
        resolve_entities(composition, settings.entities_folder, settings.mcp_vault_path)
        if settings.entity_linking_enabled
        else []
    )
    tasks = composition.tasks if settings.task_extraction_enabled else []
    return entities, tasks


async def _composition(
    services: Services,
    state: JobState,
    text: str,
    *,
    image: tuple[bytes, str] | None = None,
) -> Composition:
    """Checkpointed compose: reuse a saved result; verbatim when the model can't help."""
    saved = state.get("composition")
    if saved is not None:
        return Composition(**saved)

    settings = services.settings
    use_model = image is not None or (
        settings.enrichment_enabled and len(text) >= settings.enrichment_min_chars
    )
    result = None
    if use_model:
        taxonomy, known = await _context(services)
        result = await compose.compose_capture(
            services.openai_client,
            settings.azure_openai_deployment,
            text,
            taxonomy=taxonomy,
            existing_entities=known,
            reasoning_effort=settings.compose_reasoning_effort,
            image=image,
        )
    if result is None:
        result = Composition.verbatim(text or "Photo")
    elif not settings.enrichment_enabled:
        # Photos are always described, but metadata is enrichment's job.
        result = Composition(bullet=result.bullet, details=result.details)
    await state.put("composition", asdict(result))
    return result


async def _capture_memory(
    services: Services, text: str, captured_at: datetime, responder: Responder, state: JobState
) -> None:
    cleaned = strip_transcribed_prefix(text)
    composition = await _composition(services, state, cleaned)
    entities, tasks = _extras(services, composition)
    await _write_once(
        state,
        lambda dedupe: _write_capture(
            services, composition, entities, tasks, captured_at, original=cleaned, dedupe=dedupe
        ),
    )
    await responder.react("✍")
    await responder.reply(
        _confirmation(
            f"✍️ Saved to {_local_date(captured_at)}: {composition.bullet}", composition, entities, tasks
        )
    )


def _attachment_line(attachment: media.AttachmentPayload, rel: str) -> str:
    name = attachment.file_name.replace("[", "(").replace("]", ")")
    line = f"- [{name}]({rel})"
    if attachment.caption and attachment.caption.strip():
        line += f" — {one_line(attachment.caption)}"
    return line


async def _capture_photo(
    services: Services, photo: media.AttachmentPayload, responder: Responder, state: JobState
) -> None:
    rel = await asyncio.to_thread(media.persist_attachment, services.settings, photo)
    caption = (photo.caption or "").strip()
    composition = await _composition(
        services, state, caption, image=(photo.file_bytes, photo.mime_type)
    )
    entities, tasks = _extras(services, composition)

    def write(dedupe: bool) -> None:
        daily = services.vault.ensure_daily_note(photo.captured_at)
        name = photo.file_name.replace("[", "(").replace("]", ")")
        services.vault.append(daily, SECTION_ATTACHMENTS, [f"- [{name}]({rel})"], dedupe=dedupe)
        _write_capture(
            services, composition, entities, tasks, photo.captured_at, prefix="📷 ", dedupe=dedupe
        )

    await _write_once(state, write)
    await responder.react("✍")
    await responder.reply(
        _confirmation(
            f"📷 Saved photo to {_local_date(photo.captured_at)}: {composition.bullet}",
            composition,
            entities,
            tasks,
        )
    )


async def _capture_document(
    services: Services, document: media.AttachmentPayload, responder: Responder, state: JobState
) -> None:
    def write(dedupe: bool) -> None:
        rel = media.persist_attachment(services.settings, document)
        daily = services.vault.ensure_daily_note(document.captured_at)
        services.vault.append(
            daily, SECTION_ATTACHMENTS, [_attachment_line(document, rel)], dedupe=dedupe
        )

    await _write_once(state, write)
    await responder.react("✍")
    await responder.reply(
        f"📎 Saved {document.file_name} to {_local_date(document.captured_at)} attachments."
    )


def _short_error(error: str | None, limit: int = 160) -> str:
    """First line of an error, capped — crawler errors can be multi-line boxes."""
    first = next((line for line in (error or "").splitlines() if line.strip()), "unknown error")
    first = " ".join(first.split())
    return first if len(first) <= limit else first[: limit - 1].rstrip() + "…"


def _link_alias(title: str) -> str:
    return " ".join(re.sub(r"[\[\]|]", " ", title).split()) or "link"


async def _capture_links(
    services: Services,
    text: str,
    urls: list[str],
    captured_at: datetime,
    responder: Responder,
    state: JobState,
) -> None:
    settings = services.settings
    comment = strip_transcribed_prefix(text)
    for url in urls:
        comment = comment.replace(url, " ")
    comment = " ".join(comment.split())
    urls = urls[: settings.url_extraction_max_urls_per_message]
    done: list[str] = list(state.get("links_done", []))
    report: dict[str, str] = dict(state.get("links_report", {}))
    digests: dict[str, dict] = dict(state.get("link_digests", {}))
    time = format_local_time(captured_at)
    suffix = f" — {comment}" if comment else ""

    for url in urls:
        if url in done:
            continue
        extraction: LinkExtractionResult = await services.link_extractor.extract(url)
        if extraction.success:
            if url in digests:
                # Checkpointed before a write that may have landed: reuse it so the
                # retried lines are identical and the append dedupes them.
                digest = LinkDigest(**digests[url])
            else:
                taxonomy, _ = await _context(services)
                digest = await compose.digest_link(
                    services.openai_client,
                    settings.azure_openai_deployment,
                    title=extraction.title,
                    url=extraction.canonical_url,
                    text=extraction.extracted_text,
                    comment=comment,
                    taxonomy=taxonomy,
                    reasoning_effort=settings.compose_reasoning_effort,
                ) or LinkDigest(title=one_line(extraction.title), summary="")
                digests[url] = asdict(digest)
                await state.put("link_digests", digests)
            stem = extraction.note_path.rsplit("/", 1)[-1].removesuffix(".md")
            summary = f" — {digest.summary}" if digest.summary else ""
            line = f"- [{time}] [[{stem}|{_link_alias(digest.title)}]]{summary}{suffix} — {extraction.url}"

            def write(extraction=extraction, digest=digest, line=line) -> bool:
                created = services.vault.save_link_note(
                    extraction.note_path,
                    fields={
                        "url": extraction.url,
                        "canonical_url": extraction.canonical_url,
                        "domain": extraction.domain,
                    },
                    title=digest.title,
                    summary=digest.summary,
                    synopsis=digest.synopsis,
                    tags=digest.tags,
                    dt=captured_at,
                    comment=comment,
                )
                daily = services.vault.ensure_daily_note(captured_at)
                services.vault.append(daily, SECTION_LINKS, [line])
                return created

            created = await asyncio.to_thread(write)
            report[url] = f"🔗 {'Saved' if created else 'Updated'}: {digest.title} → {extraction.note_path}"
        else:
            error = _short_error(extraction.error)
            line = f"- [{time}] {url} — couldn't fetch ({error}){suffix}"

            def write_bare(line=line) -> None:
                daily = services.vault.ensure_daily_note(captured_at)
                services.vault.append(daily, SECTION_LINKS, [line])

            await asyncio.to_thread(write_bare)
            report[url] = f"⚠️ Couldn't fetch {url} ({error}); logged the bare link."
        done.append(url)
        await state.put("links_report", report)
        await state.put("links_done", done)

    await responder.react("✍")
    await responder.reply("\n".join(report[url] for url in urls if url in report))


async def ask_agent(services: Services, chat_id: int, when: datetime, text: str) -> str:
    """Run the agent on this chat's session thread, one run at a time.

    Prepends ``time_context``: captures never pass through the agent's thread,
    so it must be told what "now" and "today" are.
    """
    async with services.agent_lock:
        thread_id = services.sessions.thread_id(chat_id, when)
        return await invoke_agent(services.agent, thread_id, f"{time_context(when)}\n\n{text}")


async def _answer(
    services: Services, update, text: str, responder: Responder, state: JobState
) -> None:
    """Questions/explicit requests → the agent, at most once per message.

    An agent failure is answered, not retried (a late answer is worse). The
    answer is checkpointed before replying: the agent may have edited the vault
    ("add to today's notes: …"), so a retry caused by a failed Telegram reply
    must resend it, not run the agent again.
    """
    response = state.get("answer")
    if response is None:
        await responder.typing()
        message = update.message
        try:
            response = await ask_agent(
                services, message.chat_id, message.date, strip_query_prefix(text)
            )
        except Exception:
            logger.exception("Error invoking agent")
            response = TROUBLE_REPLY
        await state.put("answer", response)
    await responder.react(None)
    await responder.reply(response)


async def _message_text(services: Services, update, state: JobState) -> str | None:
    message = update.message
    if message.text:
        return message.text
    cached = state.get("text")
    if cached:
        return cached
    audio = await media.download_audio(update)
    if not audio:
        return None
    audio_bytes, filename, mime_type = audio
    # Whisper is the one route that can't use the v1 client — see main.async_main.
    transcript = await media.transcribe_audio(
        client=services.transcription_client,
        deployment=services.settings.azure_openai_transcription_deployment,
        audio_bytes=audio_bytes,
        filename=filename,
        mime_type=mime_type,
    )
    text = f"{TRANSCRIBED_AUDIO_PREFIX}{transcript}"
    await state.put("text", text)
    return text


def _audio_source(message: Message):
    if message.voice or message.audio:
        return message.voice or message.audio
    if message.document and (message.document.mime_type or "").startswith(media.SUPPORTED_AUDIO_MIME_PREFIX):
        return message.document
    return None


def _is_meeting(services: Services, message: Message) -> bool:
    source = _audio_source(message)
    if not source:
        return False
    if _MEETING_PREFIX.match((message.caption or "").strip()):
        return True
    seconds = getattr(source, "duration", 0) or 0
    if isinstance(seconds, timedelta):
        seconds = seconds.total_seconds()
    threshold = services.settings.meeting_min_seconds
    return threshold > 0 and seconds >= threshold


async def _capture_meeting(
    services: Services,
    message: Message,
    text: str,
    responder: Responder,
    state: JobState,
    *,
    salvage_only: bool = False,
) -> None:
    """Never execute a meeting's words as an agent request or a URL share."""
    vault, settings = services.vault, services.settings
    transcript = strip_transcribed_prefix(text)
    title = one_line(_MEETING_PREFIX.sub("", (message.caption or "").strip()))
    rel = await asyncio.to_thread(
        vault.ensure_meeting_transcript, message.date, message.chat_id, message.message_id,
        transcript, title,
    )
    if "minutes" not in state.data and not salvage_only:
        digest = None
        if settings.enrichment_enabled and len(transcript) >= settings.enrichment_min_chars:
            digest = await compose.digest_meeting(
                services.openai_client,
                settings.azure_openai_deployment,
                transcript,
                reasoning_effort=settings.compose_reasoning_effort,
            )
        # None is also a completed call; don't generate different minutes after a retry.
        await state.put("minutes", asdict(digest) if digest else None)

    saved = state.get("minutes")
    minutes = compose.MeetingDigest(**saved) if saved else None
    summary = minutes.summary if minutes else title or "Transcript saved"
    if salvage_only and not minutes:
        summary += " #unprocessed"
    lines = []
    if minutes:
        for label, items in (("Decision", minutes.decisions), ("Action", minutes.actions),
                             ("Open question", minutes.questions)):
            lines.extend(f"- {label}: {item}" for item in items)

    def write(dedupe: bool) -> None:
        if minutes:
            vault.append(rel, "## Minutes", [summary, *lines])
        daily = vault.ensure_daily_note(message.date)
        ref = f"[[{rel.removesuffix('.md')}|Meeting]]"
        bullet = f"- [{format_local_time(message.date)}] 🎙 {ref} — {summary}"
        vault.append(daily, SECTION_NOTES, [bullet], dedupe=dedupe)
        vault.merge_frontmatter(daily, "tags", ["meeting"])

    await _write_once(state, write)
    await responder.react("✍")
    await responder.reply("\n".join([f"🎙 Meeting: {summary}", *lines, f"Transcript: {rel}"]))


async def handle_update(services: Services, update, responder: Responder, state: JobState) -> None:
    """Route one message through the pipeline. Raises → the job is retried."""
    photo = await media.download_photo(update)
    if photo:
        await _capture_photo(services, photo, responder, state)
        return

    document = await media.download_document(update)
    if document:
        await _capture_document(services, document, responder, state)
        return

    source = _audio_source(update.message)
    if not state.get("text") and (getattr(source, "file_size", None) or 0) > TELEGRAM_AUDIO_MAX_BYTES:
        await responder.react("🤷")
        await responder.reply(
            "Not saved: Telegram bots cannot download recordings over 20 MB. "
            "Please compress it or send smaller parts, each captioned #meeting."
        )
        return

    text = await _message_text(services, update, state)
    if not text:
        return
    captured_at = update.message.date
    if _is_meeting(services, update.message):
        await _capture_meeting(services, update.message, text, responder, state)
        return

    extractor = services.link_extractor
    if services.settings.url_extraction_enabled and extractor:
        urls = extractor.extract_urls(text)
        if urls:
            await _capture_links(services, text, urls, captured_at, responder, state)
            return

    if is_direct_request(text):
        await _answer(services, update, text, responder, state)
        return

    await _capture_memory(services, text, captured_at, responder, state)


async def salvage(services: Services, update, responder: Responder, state: dict) -> None:
    """After the last retry: store what we can with no model at all."""
    message = update.message
    captured_at = message.date
    if state.get("written") or state.get("answer") is not None:
        # The vault work finished; only the confirmation kept failing.
        await responder.react("✍")
        await responder.reply("Saved — sorry for the delay, I couldn't confirm it earlier.")
        return
    if _is_meeting(services, message):
        if state.get("text"):
            await _capture_meeting(
                services, message, state["text"], responder, JobState(state), salvage_only=True
            )
        else:
            await responder.react("🤷")
            await responder.reply("I couldn't transcribe this meeting. Not saved; please resend the audio.")
        return
    saved: list[str] = []

    try:
        attachment = await media.download_photo(update) or await media.download_document(update)
        if attachment:
            def write_file() -> None:
                rel = media.persist_attachment(services.settings, attachment)
                daily = services.vault.ensure_daily_note(captured_at)
                services.vault.append(daily, SECTION_ATTACHMENTS, [_attachment_line(attachment, rel)])

            await asyncio.to_thread(write_file)
            saved.append("the file")
    except Exception:
        logger.exception("Salvage: could not store the attachment")

    text = message.text or state.get("text") or (None if saved else message.caption)
    if text and not is_direct_request(text):
        raw = one_line(strip_transcribed_prefix(text))
        line = f"- [{format_local_time(captured_at)}] {raw} #unprocessed"

        def write_text() -> None:
            daily = services.vault.ensure_daily_note(captured_at)
            services.vault.append(daily, SECTION_NOTES, [line])

        await asyncio.to_thread(write_text)
        saved.append("the raw text (tagged #unprocessed)")

    await responder.react("🤷")
    if saved:
        await responder.reply(
            "I couldn't fully process this after several tries, so I saved "
            + " and ".join(saved)
            + " to today's note."
        )
    else:
        await responder.reply("I couldn't process this after several tries. Please send it again.")


# --- worker entry points ---------------------------------------------------------------------


async def process_job(services: Services, bot: Bot, job: Job) -> None:
    update = Update.de_json(job.payload, bot)
    if update is None or update.message is None:
        return
    state = JobState(job.state, save=lambda data: services.queue.save_state(job.id, data))
    await handle_update(services, update, TelegramResponder(update.message), state)


async def give_up(services: Services, bot: Bot, job: Job, exc: BaseException) -> None:
    update = Update.de_json(job.payload, bot)
    if update is None or update.message is None:
        return
    await salvage(services, update, TelegramResponder(update.message), job.state)
