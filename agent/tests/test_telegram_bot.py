from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage

from src import telegram_bot


class DummySettings:
    telegram_bot_token = "token"


def _make_filter_update(message_payload):
    normalized_payload = {
        "entities": [],
        "text": None,
        "voice": None,
        "audio": None,
        "photo": None,
        "document": None,
        **message_payload,
    }
    message = SimpleNamespace(**normalized_payload)
    return SimpleNamespace(
        message=message,
        effective_message=message,
        channel_post=None,
        edited_channel_post=None,
        edited_message=None,
        business_message=None,
        edited_business_message=None,
    )


@pytest.mark.asyncio
async def test_extract_message_text_returns_prefixed_transcript(monkeypatch):
    fake_update = SimpleNamespace(
        message=SimpleNamespace(text=None),
        effective_user=SimpleNamespace(id=123),
    )
    fake_settings = SimpleNamespace(
        azure_openai_deployment="test-chat-deployment",
        azure_openai_transcription_deployment="test-whisper-deployment",
    )
    transcription_client = object()
    fake_context = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={
                "settings": fake_settings,
                "openai_client": object(),
                "transcription_client": transcription_client,
            }
        )
    )

    download_mock = AsyncMock(return_value=(b"audio-bytes", "voice.ogg", "audio/ogg"))
    transcribe_mock = AsyncMock(return_value="hello from audio")

    monkeypatch.setattr(telegram_bot, "_download_audio_for_transcription", download_mock)
    monkeypatch.setattr(telegram_bot, "_transcribe_audio_with_azure", transcribe_mock)

    text = await telegram_bot._extract_message_text(fake_update, fake_context)

    assert text == f"{telegram_bot.TRANSCRIBED_AUDIO_PREFIX}hello from audio"
    # Must be the legacy Azure client, not openai_client: the v1
    # /audio/transcriptions route 404s on Whisper deployments.
    assert transcribe_mock.await_args.kwargs["client"] is transcription_client


@pytest.mark.asyncio
async def test_extract_message_text_transcription_failure_replies_and_returns_none(monkeypatch):
    fake_update = SimpleNamespace(
        message=SimpleNamespace(text=None),
        effective_user=SimpleNamespace(id=321),
    )
    fake_context = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={
                "settings": object(),
                "openai_client": object(),
                "transcription_client": object(),
            }
        )
    )

    download_mock = AsyncMock(return_value=(b"audio-bytes", "voice.ogg", "audio/ogg"))
    transcribe_mock = AsyncMock(side_effect=RuntimeError("transcription failed"))
    reply_mock = AsyncMock()

    monkeypatch.setattr(telegram_bot, "_download_audio_for_transcription", download_mock)
    monkeypatch.setattr(telegram_bot, "_transcribe_audio_with_azure", transcribe_mock)
    monkeypatch.setattr(telegram_bot, "_reply_with_typing", reply_mock)

    text = await telegram_bot._extract_message_text(fake_update, fake_context)

    assert text is None
    reply_mock.assert_awaited_once()


def test_build_application_registers_audio_capable_message_handler(monkeypatch):
    added_handlers = []

    class DummyApplication:
        def __init__(self):
            self.bot_data = {}

        def add_handler(self, handler):
            added_handlers.append(handler)

    class DummyBuilder:
        def token(self, _token):
            return self

        def build(self):
            return DummyApplication()

    fake_message_handler = SimpleNamespace(filters=None)

    def fake_message_handler_factory(message_filter, callback):
        fake_message_handler.filters = message_filter
        fake_message_handler.callback = callback
        return fake_message_handler

    monkeypatch.setattr(telegram_bot.Application, "builder", lambda: DummyBuilder())
    monkeypatch.setattr(telegram_bot, "MessageHandler", fake_message_handler_factory)

    app = telegram_bot.build_application(DummySettings())

    assert app.bot_data["settings"].telegram_bot_token == "token"
    assert added_handlers[-1] is fake_message_handler

    for sample in (
        {"text": "hello"},
        {"voice": object()},
        {"audio": object()},
        {"photo": [SimpleNamespace(file_id="ph", file_unique_id="uph")]},
        {"document": SimpleNamespace(mime_type="audio/mpeg")},
        {"document": SimpleNamespace(mime_type="application/pdf")},
    ):
        assert fake_message_handler.filters.check_update(_make_filter_update(sample))


@pytest.mark.asyncio
async def test_download_non_audio_document_returns_attachment_payload():
    fake_download = AsyncMock(return_value=bytearray(b"pdf-bytes"))
    fake_telegram_file = SimpleNamespace(download_as_bytearray=fake_download)
    fake_get_file = AsyncMock(return_value=fake_telegram_file)

    fake_document = SimpleNamespace(
        file_id="doc-id",
        file_unique_id="unique-id",
        file_name="Report",
        mime_type="application/pdf",
        file_size=10,
    )
    fake_message = SimpleNamespace(
        document=fake_document,
        date=datetime(2026, 3, 14, 10, 30, 0, tzinfo=UTC),
        caption="Quarterly update",
        get_bot=lambda: SimpleNamespace(get_file=fake_get_file),
    )
    fake_update = SimpleNamespace(message=fake_message)

    payload = await telegram_bot._download_non_audio_document(fake_update)

    assert payload is not None
    assert payload.file_name == "Report.pdf"
    assert payload.mime_type == "application/pdf"
    assert payload.file_size == 10
    assert payload.file_bytes == b"pdf-bytes"
    assert payload.caption == "Quarterly update"


@pytest.mark.asyncio
async def test_download_non_audio_document_ignores_audio_mime():
    fake_document = SimpleNamespace(
        file_id="doc-id",
        file_unique_id="unique-id",
        file_name="voice.ogg",
        mime_type="audio/ogg",
        file_size=10,
    )
    fake_message = SimpleNamespace(document=fake_document)
    fake_update = SimpleNamespace(message=fake_message)

    payload = await telegram_bot._download_non_audio_document(fake_update)

    assert payload is None


@pytest.mark.asyncio
async def test_download_photo_attachment_returns_payload():
    fake_download = AsyncMock(return_value=bytearray(b"image-bytes"))
    fake_telegram_file = SimpleNamespace(download_as_bytearray=fake_download)
    fake_get_file = AsyncMock(return_value=fake_telegram_file)

    fake_photo = SimpleNamespace(
        file_id="photo-id",
        file_unique_id="photo-unique",
        file_size=11,
    )
    fake_message = SimpleNamespace(
        photo=[SimpleNamespace(file_id="small", file_unique_id="small", file_size=5), fake_photo],
        date=datetime(2026, 3, 14, 11, 45, 0, tzinfo=UTC),
        caption="Whiteboard",
        get_bot=lambda: SimpleNamespace(get_file=fake_get_file),
    )
    fake_update = SimpleNamespace(message=fake_message)

    payload = await telegram_bot._download_photo_attachment(fake_update)

    assert payload is not None
    assert payload.file_name == "photo_photo-unique.jpg"
    assert payload.mime_type == "image/jpeg"
    assert payload.file_size == 11
    assert payload.file_bytes == b"image-bytes"
    assert payload.caption == "Whiteboard"


def test_persist_attachment_to_vault_writes_bytes(tmp_path):
    settings = SimpleNamespace(
        attachments_folder="Attachments",
        mcp_vault_path=str(tmp_path),
    )
    payload = telegram_bot.AttachmentPayload(
        file_name="My Report.pdf",
        file_unique_id="abc-123",
        mime_type="application/pdf",
        file_size=12,
        file_bytes=b"hello world!",
        captured_at=datetime(2026, 3, 14, 12, 0, 0, tzinfo=UTC),
        caption=None,
    )

    relative_path = telegram_bot._persist_attachment_to_vault(settings, payload)

    assert relative_path.startswith("Attachments/2026/03/")
    output_path = Path(tmp_path, *relative_path.split("/"))
    assert output_path.exists()
    assert output_path.read_bytes() == b"hello world!"


@pytest.mark.asyncio
async def test_analyze_photo_with_azure_returns_text():
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="- Whiteboard with sprint tasks"))]
    )
    create_mock = AsyncMock(return_value=response)
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
    )

    text = await telegram_bot._analyze_photo_with_azure(
        client=fake_client,
        deployment="gpt-5",
        photo_bytes=b"image-bytes",
        mime_type="image/jpeg",
        caption="Sprint board",
    )

    assert "Whiteboard" in text
    create_mock.assert_awaited_once()
    kwargs = create_mock.await_args.kwargs
    # gpt-5 deployments reject max_tokens/temperature — pin the SDK contract.
    # Reasoning deployments spend part of the cap thinking; leave headroom.
    assert kwargs["max_completion_tokens"] >= 1000
    assert "max_tokens" not in kwargs
    assert "temperature" not in kwargs



@pytest.mark.asyncio
async def test_analyze_photo_with_azure_names_the_token_cap_when_truncated():
    """A cut-off response should say why it's empty, not just 'empty text'."""
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=""), finish_reason="length")]
    )
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=response)))
    )

    with pytest.raises(ValueError, match="token"):
        await telegram_bot._analyze_photo_with_azure(
            client=fake_client,
            deployment="gpt-5",
            photo_bytes=b"image-bytes",
            mime_type="image/jpeg",
        )

def test_build_photo_capture_prompt_includes_core_info():
    payload = telegram_bot.AttachmentPayload(
        file_name="photo_u.jpg",
        file_unique_id="u",
        mime_type="image/jpeg",
        file_size=10,
        file_bytes=b"img",
        captured_at=datetime(2026, 3, 14, 13, 0, 0, tzinfo=UTC),
        caption="planning",
    )

    prompt = telegram_bot._build_photo_capture_prompt(
        vault_relative_path="Attachments/2026/03/photo_u.jpg",
        attachment=payload,
        core_info="- Whiteboard mentions launch blockers",
    )

    assert "Core info extracted from the image" in prompt
    assert "launch blockers" in prompt
    assert telegram_bot.SECTION_NOTES in prompt


def test_build_photo_capture_prompt_includes_suggested_tags():
    payload = telegram_bot.AttachmentPayload(
        file_name="photo_u.jpg",
        file_unique_id="u",
        mime_type="image/jpeg",
        file_size=10,
        file_bytes=b"img",
        captured_at=datetime(2026, 3, 14, 13, 0, 0, tzinfo=UTC),
        caption=None,
    )

    prompt = telegram_bot._build_photo_capture_prompt(
        vault_relative_path="Attachments/2026/03/photo_u.jpg",
        attachment=payload,
        core_info="- Whiteboard",
        suggested_tags=["planning", "roadmap"],
    )

    assert "planning, roadmap" in prompt


def test_build_photo_capture_prompt_includes_capture_time(monkeypatch):
    monkeypatch.setenv("USER_TIMEZONE", "UTC")
    payload = telegram_bot.AttachmentPayload(
        file_name="photo_u.jpg",
        file_unique_id="u",
        mime_type="image/jpeg",
        file_size=10,
        file_bytes=b"img",
        captured_at=datetime(2026, 6, 6, 9, 30, tzinfo=UTC),
        caption=None,
    )

    prompt = telegram_bot._build_photo_capture_prompt(
        vault_relative_path="Attachments/2026/06/photo_u.jpg",
        attachment=payload,
        core_info="- Whiteboard",
    )

    assert "Capture time" in prompt
    assert "09:30" in prompt


def test_build_memory_capture_prompt_includes_suggested_tags():
    prompt = telegram_bot._build_memory_capture_prompt("met Sara", ["people", "work"])
    assert telegram_bot.SECTION_NOTES in prompt
    assert "people, work" in prompt
    # Without tags, no tag-merge instruction is added.
    assert "update_frontmatter" not in telegram_bot._build_memory_capture_prompt("hi", [])


def _resolved_entity(name, entity_type, path, is_new):
    from src.enrichment import ResolvedEntity

    return ResolvedEntity(name=name, entity_type=entity_type, path=path, is_new=is_new)


def test_merge_tag_suggestions_folds_topics_lowercased_deduped():
    assert telegram_bot._merge_tag_suggestions(["Work"], ["work", "Launch"]) == [
        "work",
        "launch",
    ]


def test_format_entities_emits_paths_and_wikilinks():
    entities = [
        _resolved_entity("Sara", "person", "Entities/People/Sara.md", True),
        _resolved_entity("Atlas", "project", "Entities/Projects/Atlas.md", False),
    ]
    block = telegram_bot._format_entities(entities, "20260606")
    assert "Entities/People/Sara.md" in block
    assert "Entities/Projects/Atlas.md" in block
    assert "[[Sara]]" in block and "[[Atlas]]" in block
    assert "[[20260606]]" in block
    # is_new must drive the create-vs-open instruction, scoped per entity line so
    # an always-create / always-open / swapped-branch regression is caught.
    lines = {ln for ln in block.splitlines() if ln.startswith("- ")}
    sara_line = next(ln for ln in lines if '"Sara"' in ln)
    atlas_line = next(ln for ln in lines if '"Atlas"' in ln)
    assert "create the entity note" in sara_line
    assert "open the existing entity note" in atlas_line
    assert "open the existing entity note" not in sara_line
    assert "create the entity note" not in atlas_line
    assert telegram_bot._format_entities([], "20260606") == ""


def test_format_tasks_targets_section_and_moc():
    block = telegram_bot._format_tasks(["send the deck"], "20260606", "Tasks/Tasks.md")
    assert "send the deck" in block
    assert telegram_bot.SECTION_TASKS in block
    assert "Tasks/Tasks.md" in block
    assert "## Open" in block
    assert telegram_bot._format_tasks([], "20260606", "Tasks/Tasks.md") == ""


def test_build_memory_capture_prompt_includes_entities_and_tasks():
    entities = [_resolved_entity("Sara", "person", "Entities/People/Sara.md", True)]
    prompt = telegram_bot._build_memory_capture_prompt(
        "met Sara", ["work"], entities, ["send the deck"], "Tasks/Tasks.md"
    )
    assert "[[Sara]]" in prompt
    assert "Entities/People/Sara.md" in prompt
    assert "send the deck" in prompt
    assert "Tasks/Tasks.md" in prompt


def test_build_memory_capture_prompt_includes_capture_time(monkeypatch):
    monkeypatch.setenv("USER_TIMEZONE", "UTC")
    captured_at = datetime(2026, 6, 6, 9, 30, tzinfo=UTC)
    prompt = telegram_bot._build_memory_capture_prompt("hi there", captured_at=captured_at)
    assert "Capture time" in prompt
    assert "09:30" in prompt


def _capture_context(settings):
    return SimpleNamespace(application=SimpleNamespace(bot_data={"settings": settings}))


def test_resolve_capture_extras_flags_off_drops_entities_and_tasks(monkeypatch):
    from src.enrichment import EnrichmentResult

    def _boom(*args, **kwargs):
        raise AssertionError("resolve_entities should not be called when disabled")

    monkeypatch.setattr(telegram_bot, "resolve_entities", _boom)
    settings = SimpleNamespace(
        entity_linking_enabled=False,
        task_extraction_enabled=False,
        entities_folder="Entities",
        mcp_vault_path="/vault",
    )
    result = EnrichmentResult(
        tags=["Work"], topics=["launch"], people=["Sara"], tasks=["send the deck"]
    )

    tags, entities, tasks = telegram_bot._resolve_capture_extras(
        _capture_context(settings), result
    )

    assert tags == ["work", "launch"]
    assert entities == []
    assert tasks == []


def test_resolve_capture_extras_flags_on_passes_entities_and_tasks(monkeypatch):
    from src.enrichment import EnrichmentResult

    sentinel = [_resolved_entity("Sara", "person", "Entities/People/Sara.md", True)]
    captured = {}

    def _fake_resolve(result, entities_folder, vault_path):
        captured["args"] = (entities_folder, vault_path)
        return sentinel

    monkeypatch.setattr(telegram_bot, "resolve_entities", _fake_resolve)
    settings = SimpleNamespace(
        entity_linking_enabled=True,
        task_extraction_enabled=True,
        entities_folder="Entities",
        mcp_vault_path="/vault",
    )
    result = EnrichmentResult(
        tags=["Work"], topics=["launch"], people=["Sara"], tasks=["send the deck"]
    )

    tags, entities, tasks = telegram_bot._resolve_capture_extras(
        _capture_context(settings), result
    )

    assert tags == ["work", "launch"]
    assert entities is sentinel
    assert tasks == ["send the deck"]
    assert captured["args"] == ("Entities", "/vault")


@pytest.mark.parametrize(
    "text, expected",
    [
        ("what did I do today?", True),
        ("Search the vault for SOFIA", True),
        ("met Sara about the launch", False),
        ("[Transcribed audio] what is my plan?", True),
        ("[Transcribed audio] remember to call the bank", False),
        ("ask: my notes on SOFIA", True),
        ("q: lookup", True),
        ("search: notes", True),
        ("find: SOFIA", True),
        ("? quick lookup", True),
        ("", False),
    ],
)
def test_is_direct_request_routing(text, expected):
    assert telegram_bot._is_direct_request(text) is expected


def test_strip_query_prefix_removes_override():
    assert telegram_bot._strip_query_prefix("ask: my notes on SOFIA") == "my notes on SOFIA"
    assert telegram_bot._strip_query_prefix("q: lookup") == "lookup"
    assert telegram_bot._strip_query_prefix("search: notes") == "notes"
    assert telegram_bot._strip_query_prefix("find: SOFIA") == "SOFIA"
    assert telegram_bot._strip_query_prefix("plain text") == "plain text"


def test_section_constants_match_system_prompt():
    """SECTION_* constants and shared MOC/entity headings must match the template."""
    prompt_path = Path(__file__).resolve().parent.parent / "system_prompt.md"
    content = prompt_path.read_text(encoding="utf-8")
    for section in (
        telegram_bot.SECTION_NOTES,
        telegram_bot.SECTION_LINKS,
        telegram_bot.SECTION_ATTACHMENTS,
        telegram_bot.SECTION_TASKS,
        # Literals emitted by _format_tasks / _format_entities that must also
        # match the headings the system prompt tells the agent to maintain.
        "## Open",
        "## Mentions",
    ):
        assert section in content, f"{section!r} missing from system_prompt.md"


def _thread_id_context(idle_minutes: int = 30):
    """Context stub with the two pieces _resolve_thread_id touches."""
    settings = SimpleNamespace(conversation_idle_minutes=idle_minutes)
    return SimpleNamespace(
        application=SimpleNamespace(bot_data={"settings": settings}),
        chat_data={},
    )


def _thread_id_update(sent_at: datetime, chat_id: int = 42):
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        message=SimpleNamespace(date=sent_at),
    )


def test_resolve_thread_id_keeps_session_within_idle_window():
    """Messages in quick succession share one thread, so the agent has context."""
    context = _thread_id_context()
    first = datetime(2026, 8, 14, 10, 0, tzinfo=UTC)

    a = telegram_bot._resolve_thread_id(_thread_id_update(first), context)
    b = telegram_bot._resolve_thread_id(
        _thread_id_update(first + timedelta(minutes=29)), context
    )

    assert a == b
    assert a.startswith("42:")


def test_resolve_thread_id_rolls_after_idle_gap():
    context = _thread_id_context()
    first = datetime(2026, 8, 14, 10, 0, tzinfo=UTC)

    a = telegram_bot._resolve_thread_id(_thread_id_update(first), context)
    b = telegram_bot._resolve_thread_id(
        _thread_id_update(first + timedelta(minutes=31)), context
    )

    assert a != b


def test_resolve_thread_id_idle_window_slides_with_each_message():
    """The gap is measured from the last message, not the session start."""
    context = _thread_id_context()
    start = datetime(2026, 8, 14, 10, 0, tzinfo=UTC)

    a = telegram_bot._resolve_thread_id(_thread_id_update(start), context)
    for step in range(1, 5):
        current = telegram_bot._resolve_thread_id(
            _thread_id_update(start + timedelta(minutes=20 * step)), context
        )

    assert current == a


def test_resolve_thread_id_rolls_on_local_date_change(monkeypatch):
    """A new day starts a new session even inside the idle window."""
    monkeypatch.setenv("USER_TIMEZONE", "Europe/Rome")
    context = _thread_id_context()
    # 23:50 and 00:05 Rome time — 15 minutes apart, but different local dates.
    before_midnight = datetime(2026, 8, 14, 21, 50, tzinfo=UTC)
    after_midnight = datetime(2026, 8, 14, 22, 5, tzinfo=UTC)

    a = telegram_bot._resolve_thread_id(_thread_id_update(before_midnight), context)
    b = telegram_bot._resolve_thread_id(_thread_id_update(after_midnight), context)

    assert a != b


def test_resolve_thread_id_separates_chats():
    """chat_data is per-chat in production; the id still carries the chat."""
    now = datetime(2026, 8, 14, 10, 0, tzinfo=UTC)

    a = telegram_bot._resolve_thread_id(
        _thread_id_update(now, chat_id=1), _thread_id_context()
    )
    b = telegram_bot._resolve_thread_id(
        _thread_id_update(now, chat_id=2), _thread_id_context()
    )

    assert a != b
    assert a.startswith("1:") and b.startswith("2:")


@pytest.mark.asyncio
async def test_invoke_agent_tolerates_middleware_no_op_updates():
    """A middleware node that makes no state change streams ``None``.

    ``TrimConversation`` returns None whenever the conversation already fits,
    so ``stream_mode="updates"`` yields ``{"TrimConversation": None}``. Calling
    ``.get()`` on that raised AttributeError and broke every message.
    """

    class FakeAgent:
        async def astream(self, _input, config, stream_mode):
            yield {"TrimConversation": None}
            yield {"model": {"messages": [AIMessage(content="done")]}}

    result = await telegram_bot._invoke_agent(FakeAgent(), "7:20260814-100000", "hi")

    assert result == "done"


@pytest.mark.asyncio
async def test_invoke_agent_returns_plain_text_from_responses_api_blocks():
    """The Responses API yields list content (reasoning + text blocks).

    Replying with ``msg.content`` would hand Telegram a list of dicts; only the
    text blocks belong in the reply.
    """

    class FakeAgent:
        async def astream(self, _input, config, stream_mode):
            yield {
                "model": {
                    "messages": [
                        AIMessage(
                            content=[
                                {"type": "reasoning", "id": "rs_1", "summary": []},
                                {"type": "text", "text": "Logged to today's note.", "id": "msg_1"},
                            ],
                            response_metadata={"model_provider": "openai"},
                        )
                    ]
                }
            }

    result = await telegram_bot._invoke_agent(FakeAgent(), "7:20261128-100000", "hi")

    assert result == "Logged to today's note."


@pytest.mark.asyncio
async def test_invoke_agent_skips_reasoning_only_ai_message():
    """A reasoning-only AI turn has non-empty content but no text to reply with."""

    class FakeAgent:
        async def astream(self, _input, config, stream_mode):
            yield {"model": {"messages": [AIMessage(content="Saved.")]}}
            yield {
                "model": {
                    "messages": [
                        AIMessage(
                            content=[{"type": "reasoning", "id": "rs_2", "summary": []}],
                            response_metadata={"model_provider": "openai"},
                        )
                    ]
                }
            }

    result = await telegram_bot._invoke_agent(FakeAgent(), "7:20261128-100000", "hi")

    assert result == "Saved."


def _link_result(note_exists: bool):
    from src.link_extractor import LinkExtractionResult

    return LinkExtractionResult(
        url="https://example.com/post?utm_source=x",
        canonical_url="https://example.com/post",
        title="A Post",
        extracted_text="body",
        captured_at="2026-11-28T10:00:00+00:00",
        domain="example.com",
        note_path="Links/2026/05/20260501-a-post-1234abcd.md",
        success=True,
        note_exists=note_exists,
    )


def test_build_link_capture_prompt_creates_a_new_note():
    prompt = telegram_bot._build_link_capture_prompt(_link_result(note_exists=False))

    assert "write_note" in prompt
    assert "already exists" not in prompt


def test_build_link_capture_prompt_updates_an_existing_note_in_place():
    """A re-shared URL must not overwrite the earlier note (or its `created`)."""
    prompt = telegram_bot._build_link_capture_prompt(_link_result(note_exists=True))

    assert "already exists" in prompt
    assert "read_note" in prompt
    assert "merge: true" in prompt
    assert "Use `write_note`" not in prompt


def _auth_settings(user_ids=(), usernames=()):
    return SimpleNamespace(
        get_authorized_user_ids=lambda: set(user_ids),
        get_authorized_users=lambda: set(usernames),
    )


def _auth_update(user_id: int, username: str | None):
    user = SimpleNamespace(id=user_id, username=username, first_name="x", last_name=None)
    return SimpleNamespace(effective_user=user)


def test_check_authorized_accepts_listed_user_id():
    settings = _auth_settings(user_ids={123})

    assert telegram_bot._check_authorized(_auth_update(123, None), settings) is True


def test_check_authorized_ignores_usernames_once_ids_are_configured():
    """A re-claimed username must not get in when IDs are the allowlist."""
    settings = _auth_settings(user_ids={123}, usernames={"alice"})

    assert telegram_bot._check_authorized(_auth_update(999, "alice"), settings) is False


def test_check_authorized_falls_back_to_usernames_without_ids():
    settings = _auth_settings(usernames={"alice"})

    assert telegram_bot._check_authorized(_auth_update(999, "Alice"), settings) is True
    assert telegram_bot._check_authorized(_auth_update(999, None), settings) is False


@pytest.mark.asyncio
async def test_status_reports_the_callers_user_id():
    """So the user can copy it into TELEGRAM_AUTHORIZED_USER_IDS."""
    reply = AsyncMock()
    message = SimpleNamespace(
        chat=SimpleNamespace(send_action=AsyncMock()), reply_text=reply
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=4242, username="alice", first_name="A", last_name=None),
        message=message,
    )
    context = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={"settings": _auth_settings(usernames={"alice"}), "tools": []}
        )
    )

    await telegram_bot.cmd_status(update, context)

    sent = " ".join(call.args[0] for call in reply.await_args_list)
    assert "4242" in sent
