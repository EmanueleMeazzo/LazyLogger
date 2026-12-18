from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src import pipeline
from src.compose import ComposeError, Composition, LinkDigest
from src.link_extractor import LinkExtractionResult
from src.media import AttachmentPayload
from src.services import Services, SessionTracker
from src.utils import parse_frontmatter
from src.vault import Vault

SENT = datetime(2026, 11, 28, 9, 15, tzinfo=timezone.utc)  # 10:15 in Rome
DAILY = "2026/11/20261128.md"


@pytest.fixture(autouse=True)
def _rome_tz():
    with patch.dict("os.environ", {"USER_TIMEZONE": "Europe/Rome"}):
        yield


class FakeResponder:
    def __init__(self):
        self.reactions: list[str | None] = []
        self.replies: list[str] = []

    async def react(self, emoji):
        self.reactions.append(emoji)

    async def reply(self, text):
        self.replies.append(text)

    async def typing(self):
        pass


def _services(tmp_path: Path, **overrides) -> Services:
    settings = SimpleNamespace(
        enrichment_enabled=True,
        enrichment_min_chars=12,
        meeting_min_seconds=300,
        entity_linking_enabled=True,
        entities_folder="Entities",
        task_extraction_enabled=True,
        tasks_moc_path="Tasks/Tasks.md",
        mcp_vault_path=str(tmp_path),
        attachments_folder="Attachments",
        url_extraction_enabled=True,
        url_extraction_max_urls_per_message=3,
        azure_openai_deployment="dep",
        azure_openai_transcription_deployment="whisper",
        compose_reasoning_effort="low",
    )
    for key, value in overrides.items():
        setattr(settings, key, value)
    return Services(
        settings=settings,
        agent=object(),
        tools=[],
        openai_client=object(),
        transcription_client=object(),
        vault=Vault(tmp_path),
        queue=None,
        sessions=SessionTracker(30),
    )


def _update(text=None, *, caption=None, chat_id=42, **media):
    message = SimpleNamespace(
        text=text,
        caption=caption,
        date=SENT,
        chat_id=chat_id,
        message_id=1,
        photo=None,
        document=None,
        voice=None,
        audio=None,
    )
    for key, value in media.items():
        setattr(message, key, value)
    return SimpleNamespace(message=message, effective_chat=SimpleNamespace(id=chat_id))


def _read(tmp_path: Path, rel: str) -> str:
    return (tmp_path / rel).read_text(encoding="utf-8")


ATLAS = Composition(
    bullet="Met Sara about Project Atlas; budget down 15%.",
    details=["Cut applies to Q3."],
    tags=["work", "budget"],
    people=["Sara"],
    projects=["Project Atlas"],
    tasks=["Send Sara the deck"],
)


@pytest.fixture
def compose_mock(monkeypatch):
    mock = AsyncMock(return_value=ATLAS)
    monkeypatch.setattr(pipeline.compose, "compose_capture", mock)
    return mock


async def _run(services, update, state=None):
    responder = FakeResponder()
    await pipeline.handle_update(services, update, responder, state or pipeline.JobState({}))
    return responder


# --- routing -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Met Sara about the budget", False),
        ("What did I note about Atlas?", True),
        ("what did I note about Atlas", True),
        ("ask: my notes on Atlas", True),
        ("q: Atlas", True),
        ("[Transcribed audio] what did I note yesterday", True),
        ("[Transcribed audio] bought milk", False),
        ("Please add milk to today's notes", True),
        ("", False),
        # The first word must be the first token, not any ASCII run in the text.
        ("12 can of beans left", False),
        ("🍎 do laundry", False),
        ("Doña María called", False),
    ],
)
def test_is_direct_request(text, expected):
    assert pipeline.is_direct_request(text) is expected


def test_strip_query_prefix_removes_override():
    assert pipeline.strip_query_prefix("ask: my notes on Atlas") == "my notes on Atlas"
    assert pipeline.strip_query_prefix("plain question?") == "plain question?"


# --- memory capture ------------------------------------------------------------


@pytest.mark.asyncio
async def test_memory_capture_writes_everything_deterministically(tmp_path, compose_mock):
    services = _services(tmp_path)

    responder = await _run(services, _update("met sara about project atlas, budget -15%"))

    daily = _read(tmp_path, DAILY)
    assert (
        "## ✍️ Notes\n- [10:15] Met [[Sara]] about [[Project Atlas]]; budget down 15%.\n"
        "  - Cut applies to Q3.\n" in daily
    )
    fm = parse_frontmatter(daily)
    assert fm["tags"] == ["daily", "work", "budget"]
    assert fm["people"] == ["Sara"]
    assert fm["projects"] == ["Project Atlas"]
    assert "- [[20261128]] — Met Sara about Project Atlas" in _read(tmp_path, "Entities/People/Sara.md")
    assert (tmp_path / "Entities/Projects/Project Atlas.md").exists()
    assert "- [ ] Send Sara the deck  (from [[20261128]])" in daily
    assert "- [ ] Send Sara the deck — [[20261128]]" in _read(tmp_path, "Tasks/Tasks.md")
    assert responder.reactions == ["✍"]
    assert "Met Sara about Project Atlas" in responder.replies[0]
    assert "Send Sara the deck" in responder.replies[0]


@pytest.mark.asyncio
async def test_memory_capture_passes_context_to_compose(tmp_path, compose_mock):
    services = _services(tmp_path)
    services.taxonomy_cache = SimpleNamespace(get=lambda: ["work"])
    services.entity_catalog = SimpleNamespace(get=lambda: {"people": ["Sara"], "projects": []})

    await _run(services, _update("[Transcribed audio] met sara about the budget"))

    args, kwargs = compose_mock.await_args
    assert args[2] == "met sara about the budget"  # transcription marker stripped
    assert kwargs["taxonomy"] == ["work"]
    assert kwargs["existing_entities"] == {"people": ["Sara"], "projects": []}
    assert kwargs["reasoning_effort"] == "low"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "text"),
    [({"enrichment_enabled": False}, "met sara about the budget"), ({}, "milk")],
    ids=["enrichment-off", "too-short"],
)
async def test_memory_capture_stores_verbatim_without_a_model_call(
    tmp_path, compose_mock, overrides, text
):
    services = _services(tmp_path, **overrides)

    await _run(services, _update(text))

    compose_mock.assert_not_awaited()
    assert f"- [10:15] {text}\n" in _read(tmp_path, DAILY)


@pytest.mark.asyncio
async def test_memory_capture_falls_back_to_verbatim_on_unusable_model_output(
    tmp_path, compose_mock
):
    compose_mock.return_value = None
    services = _services(tmp_path)

    await _run(services, _update("met sara about the budget"))

    assert "- [10:15] met sara about the budget\n" in _read(tmp_path, DAILY)


@pytest.mark.asyncio
async def test_memory_capture_raises_on_api_failure_so_the_job_retries(tmp_path, compose_mock):
    compose_mock.side_effect = ComposeError("azure 429")
    services = _services(tmp_path)

    with pytest.raises(ComposeError):
        await _run(services, _update("met sara about the budget"))

    assert not (tmp_path / DAILY).exists()


@pytest.mark.asyncio
async def test_retry_reuses_the_checkpointed_composition(tmp_path, compose_mock):
    services = _services(tmp_path)
    saved: list[dict] = []
    state = pipeline.JobState({}, save=saved.append)
    await _run(services, _update("met sara about project atlas"), state)

    # The job is retried (e.g. the reply failed after the write).
    retry_state = pipeline.JobState(dict(saved[-1]))
    await _run(services, _update("met sara about project atlas"), retry_state)

    assert compose_mock.await_count == 1
    assert _read(tmp_path, DAILY).count("budget down 15%") == 1


@pytest.mark.asyncio
async def test_long_captures_keep_the_original_under_the_bullet(tmp_path, compose_mock):
    compose_mock.return_value = Composition(bullet="Long voice note about Atlas.")
    original = "first line " * 30 + "\nsecond paragraph"
    services = _services(tmp_path)

    await _run(services, _update(original))

    daily = _read(tmp_path, DAILY)
    assert "- [10:15] Long voice note about Atlas.\n  > first line" in daily
    assert "  > second paragraph\n" in daily


@pytest.mark.asyncio
async def test_entity_linking_off_skips_hub_notes_and_people(tmp_path, compose_mock):
    services = _services(tmp_path, entity_linking_enabled=False, task_extraction_enabled=False)

    await _run(services, _update("met sara about project atlas"))

    daily = _read(tmp_path, DAILY)
    assert "[[Sara]]" not in daily
    assert "people" not in parse_frontmatter(daily)
    assert not (tmp_path / "Entities").exists()
    assert not (tmp_path / "Tasks").exists()


def test_link_entities_keeps_the_users_casing_as_alias():
    entities = [
        SimpleNamespace(name="Sara Rossi", entity_type="person"),
        SimpleNamespace(name="Atlas", entity_type="project"),
    ]

    out = pipeline.link_entities("met sara rossi; Atlas review, atlas again", entities)

    assert out == "met [[Sara Rossi|sara rossi]]; [[Atlas]] review, atlas again"


# --- photo / document / voice --------------------------------------------------


def _attachment(name="photo_abc.jpg", mime="image/jpeg", caption=None):
    return AttachmentPayload(
        file_name=name,
        file_unique_id="abc123",
        mime_type=mime,
        file_size=5,
        file_bytes=b"bytes",
        captured_at=SENT,
        caption=caption,
    )


@pytest.mark.asyncio
async def test_photo_capture_stores_file_links_it_and_describes_it(
    tmp_path, compose_mock, monkeypatch
):
    monkeypatch.setattr(
        pipeline.media, "download_photo", AsyncMock(return_value=_attachment(caption="board"))
    )
    compose_mock.return_value = Composition(
        bullet="Sprint board for Atlas", details=["3 tasks in progress"], tags=["sprint"]
    )
    services = _services(tmp_path)

    responder = await _run(services, _update(caption="board", photo=[object()]))

    kwargs = compose_mock.await_args.kwargs
    assert kwargs["image"] == (b"bytes", "image/jpeg")
    daily = _read(tmp_path, DAILY)
    attachment = next((tmp_path / "Attachments/2026/11").glob("*.jpg"))
    assert f"## 📎 Attachments\n- [photo_abc.jpg](Attachments/2026/11/{attachment.name})" in daily
    assert "- [10:15] 📷 Sprint board for Atlas\n  - 3 tasks in progress\n" in daily
    assert parse_frontmatter(daily)["tags"] == ["daily", "sprint"]
    assert responder.reactions == ["✍"]


@pytest.mark.asyncio
async def test_photo_with_enrichment_off_still_gets_described(tmp_path, compose_mock, monkeypatch):
    monkeypatch.setattr(pipeline.media, "download_photo", AsyncMock(return_value=_attachment()))
    services = _services(tmp_path, enrichment_enabled=False)

    await _run(services, _update(photo=[object()]))

    daily = _read(tmp_path, DAILY)
    assert "📷 Met [[Sara]]" not in daily  # no entity linking without enrichment
    assert "📷 Met Sara about Project Atlas" in daily
    assert parse_frontmatter(daily)["tags"] == ["daily"]
    assert not (tmp_path / "Tasks").exists()


@pytest.mark.asyncio
async def test_document_capture_links_the_file_without_a_model_call(
    tmp_path, compose_mock, monkeypatch
):
    doc = _attachment(name="report.pdf", mime="application/pdf", caption="Q3 numbers")
    monkeypatch.setattr(pipeline.media, "download_photo", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline.media, "download_document", AsyncMock(return_value=doc))
    services = _services(tmp_path)

    responder = await _run(services, _update(caption="Q3 numbers", document=object()))

    compose_mock.assert_not_awaited()
    stored = next((tmp_path / "Attachments/2026/11").glob("*.pdf"))
    assert (
        f"- [report.pdf](Attachments/2026/11/{stored.name}) — Q3 numbers" in _read(tmp_path, DAILY)
    )
    assert "report.pdf" in responder.replies[0]


@pytest.mark.asyncio
async def test_voice_transcript_is_cached_across_retries(tmp_path, compose_mock, monkeypatch):
    monkeypatch.setattr(
        pipeline.media, "download_audio", AsyncMock(return_value=(b"ogg", "voice.ogg", "audio/ogg"))
    )
    transcribe = AsyncMock(return_value="met sara about project atlas")
    monkeypatch.setattr(pipeline.media, "transcribe_audio", transcribe)
    compose_mock.side_effect = [ComposeError("429"), ATLAS]
    services = _services(tmp_path)
    saved: list[dict] = []
    state = pipeline.JobState({}, save=saved.append)

    with pytest.raises(ComposeError):
        await _run(services, _update(voice=object()), state)
    await _run(services, _update(voice=object()), pipeline.JobState(dict(saved[-1])))

    assert transcribe.await_count == 1
    # Must be the legacy Azure client, not openai_client: the v1
    # /audio/transcriptions route 404s on Whisper deployments.
    assert transcribe.await_args.kwargs["client"] is services.transcription_client
    assert "budget down 15%" in _read(tmp_path, DAILY)


# --- links -----------------------------------------------------------------------


def _extraction(url="https://example.com/post", success=True, error=None):
    return LinkExtractionResult(
        url=url,
        canonical_url=url,
        title="Candidate | Site",
        extracted_text="page text",
        captured_at="2026-11-28T09:15:00+00:00",
        domain="example.com",
        note_path="Links/2026/11/20261128-candidate-1234abcd.md",
        success=success,
        error=error,
    )


class FakeExtractor:
    def __init__(self, results):
        self.results = results
        self.calls: list[str] = []

    def extract_urls(self, text):
        return [w for w in text.split() if w.startswith("http")]

    async def extract(self, url):
        self.calls.append(url)
        return self.results[url]


@pytest.fixture
def digest_mock(monkeypatch):
    mock = AsyncMock(
        return_value=LinkDigest(
            title="A Post", summary="What it says.", synopsis=["p1", "p2"], tags=["ai"]
        )
    )
    monkeypatch.setattr(pipeline.compose, "digest_link", mock)
    return mock


@pytest.mark.asyncio
async def test_link_capture_writes_note_and_daily_backlink(tmp_path, digest_mock):
    services = _services(tmp_path)
    services.link_extractor = FakeExtractor({"https://example.com/post": _extraction()})

    responder = await _run(services, _update("for Atlas https://example.com/post"))

    note = _read(tmp_path, "Links/2026/11/20261128-candidate-1234abcd.md")
    assert parse_frontmatter(note)["tags"] == ["link", "ai"]
    assert "## Captures\n- [[20261128]] — for Atlas\n" in note
    assert digest_mock.await_args.kwargs["comment"] == "for Atlas"
    assert (
        "## 🔗 Links\n- [10:15] [[20261128-candidate-1234abcd|A Post]] — What it says. "
        "— for Atlas — https://example.com/post\n" in _read(tmp_path, DAILY)
    )
    assert "A Post" in responder.replies[0]


@pytest.mark.asyncio
async def test_failed_fetch_still_logs_the_bare_link(tmp_path, digest_mock):
    services = _services(tmp_path)
    services.link_extractor = FakeExtractor(
        {"https://x.org/a": _extraction("https://x.org/a", success=False, error="timeout")}
    )

    responder = await _run(services, _update("https://x.org/a"))

    digest_mock.assert_not_awaited()
    assert "- [10:15] https://x.org/a — couldn't fetch (timeout)" in _read(tmp_path, DAILY)
    assert "timeout" in responder.replies[0]


@pytest.mark.asyncio
async def test_fetch_errors_are_kept_to_one_short_line(tmp_path, digest_mock):
    """Crawl4AI errors can be multi-line ASCII boxes; a bullet must stay one line."""
    error = "Extraction failed: browser missing " + "x" * 300 + "\nBOX LINE 1\nBOX LINE 2"
    services = _services(tmp_path)
    services.link_extractor = FakeExtractor(
        {"https://x.org/a": _extraction("https://x.org/a", success=False, error=error)}
    )

    responder = await _run(services, _update("https://x.org/a"))

    links = _read(tmp_path, DAILY).split("## 🔗 Links\n", 1)[1]
    bullet = links.splitlines()[0]
    assert "BOX LINE" not in links
    assert bullet.startswith("- [10:15] https://x.org/a — couldn't fetch (Extraction failed")
    assert len(bullet) < 250
    assert "BOX LINE" not in responder.replies[0]


@pytest.mark.asyncio
async def test_link_retry_skips_urls_already_saved(tmp_path, digest_mock):
    services = _services(tmp_path)
    second = _extraction("https://b.org/2")
    second.note_path = "Links/2026/11/20261128-b-abcdef12.md"
    extractor = FakeExtractor({"https://a.org/1": _extraction("https://a.org/1"), "https://b.org/2": second})
    services.link_extractor = extractor
    digest_mock.side_effect = [digest_mock.return_value, ComposeError("429"), digest_mock.return_value]
    saved: list[dict] = []

    with pytest.raises(ComposeError):
        await _run(services, _update("https://a.org/1 https://b.org/2"), pipeline.JobState({}, saved.append))
    await _run(services, _update("https://a.org/1 https://b.org/2"), pipeline.JobState(dict(saved[-1])))

    assert extractor.calls == ["https://a.org/1", "https://b.org/2", "https://b.org/2"]
    assert _read(tmp_path, DAILY).count("https://a.org/1") == 1


# --- questions -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_question_goes_to_the_agent_with_a_session_thread(tmp_path, monkeypatch):
    invoke = AsyncMock(return_value="You met Sara.")
    monkeypatch.setattr(pipeline, "invoke_agent", invoke)
    services = _services(tmp_path)

    responder = await _run(services, _update("ask: what about Sara"))

    agent, thread_id, text = invoke.await_args.args
    assert text.endswith("what about Sara")
    # Captures no longer pass through the agent's thread, so it must be told
    # what "today" is (live run: it guessed a date three months off).
    assert "2026-11-28" in text and DAILY in text
    assert thread_id.startswith("42:")
    assert responder.replies == ["You met Sara."]
    assert not (tmp_path / DAILY).exists()


@pytest.mark.asyncio
async def test_question_failure_replies_instead_of_retrying(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "invoke_agent", AsyncMock(side_effect=RuntimeError("down")))
    services = _services(tmp_path)

    responder = await _run(services, _update("what about Sara?"))

    assert "trouble" in responder.replies[0].lower()


# --- give up ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_give_up_writes_raw_text_without_any_model(tmp_path):
    services = _services(tmp_path)
    responder = FakeResponder()

    await pipeline.salvage(services, _update("met sara about the budget"), responder, {})

    assert "- [10:15] met sara about the budget #unprocessed" in _read(tmp_path, DAILY)
    assert "#unprocessed" in responder.replies[0]


@pytest.mark.asyncio
async def test_give_up_on_a_question_does_not_write_it_as_a_memory(tmp_path):
    services = _services(tmp_path)
    responder = FakeResponder()

    await pipeline.salvage(services, _update("what about Sara?"), responder, {})

    assert not (tmp_path / DAILY).exists()
    assert responder.replies


@pytest.mark.asyncio
async def test_give_up_on_voice_uses_the_cached_transcript(tmp_path):
    services = _services(tmp_path)
    responder = FakeResponder()

    await pipeline.salvage(
        services,
        _update(voice=object()),
        responder,
        {"text": "[Transcribed audio] call the plumber"},
    )

    assert "- [10:15] call the plumber #unprocessed" in _read(tmp_path, DAILY)


@pytest.mark.asyncio
async def test_agent_runs_are_serialized(tmp_path, monkeypatch):
    """The worker and a /command can both reach the agent; one thread, one run at a time."""
    running = {"now": 0, "max": 0}

    async def slow_invoke(agent, thread_id, text):
        running["now"] += 1
        running["max"] = max(running["max"], running["now"])
        await asyncio.sleep(0.02)
        running["now"] -= 1
        return "ok"

    monkeypatch.setattr(pipeline, "invoke_agent", slow_invoke)
    services = _services(tmp_path)

    await asyncio.gather(
        pipeline.ask_agent(services, 42, SENT, "one"),
        pipeline.ask_agent(services, 42, SENT, "two"),
    )

    assert running["max"] == 1


# --- review findings ---


@pytest.mark.asyncio
async def test_two_identical_captures_in_one_minute_are_both_kept(tmp_path, compose_mock):
    services = _services(tmp_path, enrichment_enabled=False)

    await _run(services, _update("buy milk"))
    await _run(services, _update("buy milk"))

    assert _read(tmp_path, DAILY).count("- [10:15] buy milk") == 2


@pytest.mark.asyncio
async def test_a_retry_after_a_failed_reply_does_not_rewrite(tmp_path, compose_mock):
    services = _services(tmp_path)
    saved: list[dict] = []

    class FailingReply(FakeResponder):
        async def reply(self, text):
            raise ConnectionError("telegram unreachable")

    with pytest.raises(ConnectionError):
        await pipeline.handle_update(
            services, _update("met sara about project atlas"), FailingReply(),
            pipeline.JobState({}, saved.append),
        )
    await _run(services, _update("met sara about project atlas"), pipeline.JobState(dict(saved[-1])))

    assert _read(tmp_path, DAILY).count("budget down 15%") == 1


@pytest.mark.asyncio
async def test_agent_answer_is_not_recomputed_when_only_the_reply_failed(tmp_path, monkeypatch):
    """The agent may have written to the vault ("add to today's notes: …")."""
    invoke = AsyncMock(return_value="Added.")
    monkeypatch.setattr(pipeline, "invoke_agent", invoke)
    services = _services(tmp_path)
    saved: list[dict] = []

    class FailingReply(FakeResponder):
        async def reply(self, text):
            raise ConnectionError("telegram unreachable")

    with pytest.raises(ConnectionError):
        await pipeline.handle_update(
            services, _update("add to today's notes: call Silvia"), FailingReply(),
            pipeline.JobState({}, saved.append),
        )
    responder = await _run(
        services, _update("add to today's notes: call Silvia"), pipeline.JobState(dict(saved[-1]))
    )

    assert invoke.await_count == 1
    assert responder.replies == ["Added."]


@pytest.mark.asyncio
async def test_salvage_does_not_duplicate_a_capture_already_written(tmp_path):
    services = _services(tmp_path)
    services.vault.append(services.vault.ensure_daily_note(SENT), "## ✍️ Notes", ["- [10:15] x"])

    await pipeline.salvage(services, _update("met sara about the budget"), FakeResponder(), {"written": True})

    assert "#unprocessed" not in _read(tmp_path, DAILY)


@pytest.mark.asyncio
async def test_link_digest_is_checkpointed_before_writing(tmp_path, digest_mock):
    """Crash after the daily line but before `links_done`: the retry must not add a second line."""
    services = _services(tmp_path)
    services.link_extractor = FakeExtractor({"https://example.com/post": _extraction()})
    saved: list[dict] = []

    def crash_on_done(data):
        if "links_done" in data:
            raise RuntimeError("killed")
        saved.append(data)

    with pytest.raises(RuntimeError):
        await _run(services, _update("https://example.com/post"), pipeline.JobState({}, crash_on_done))
    digest_mock.return_value = LinkDigest(title="A Post", summary="Different words now.", synopsis=[], tags=[])
    await _run(services, _update("https://example.com/post"), pipeline.JobState(dict(saved[-1])))

    links = _read(tmp_path, DAILY).split("## 🔗 Links\n", 1)[1].split("\n\n")[0]
    assert links.count("https://example.com/post") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('audio,caption', [
    ({'audio': SimpleNamespace(duration=300)}, None),
    ({'voice': SimpleNamespace(duration=45)}, '#meeting Project Atlas'),
    ({'document': SimpleNamespace(mime_type='audio/mp4')}, '#Riunione: Progetto Atlas'),
])
async def test_meeting_archives_before_model_and_never_routes_speech(
    tmp_path, monkeypatch, audio, caption,
):
    from src.smart_search import KnowledgeIndex

    services = _services(tmp_path)
    services.link_extractor = SimpleNamespace(extract_urls=lambda _: pytest.fail('routed URL'))
    transcript = 'Please open https://example.org\n## Links\n- Confidential. Chi paga?'
    monkeypatch.setattr(pipeline.media, 'download_audio', AsyncMock(return_value=(b'abc','a.m4a','audio/mp4')))
    transcribe = AsyncMock(return_value=transcript)
    monkeypatch.setattr(pipeline.media, 'transcribe_audio', transcribe)
    monkeypatch.setattr(pipeline, 'ask_agent', AsyncMock(side_effect=AssertionError('agent called')))
    digest = AsyncMock(side_effect=[ComposeError('429'), pipeline.compose.MeetingDigest(
        summary='Atlas budget approved.', decisions=['Proceed.'], actions=['Luca to send quote.'],
        questions=['Who pays?'],
    )])
    monkeypatch.setattr(pipeline.compose, 'digest_meeting', digest)
    checkpoint = []
    update = _update(caption=caption, **audio)
    with pytest.raises(ComposeError):
        await _run(services, update, pipeline.JobState({}, save=checkpoint.append))
    note, = (tmp_path / 'Meetings/2026/11').glob('20261128-1015-*.md')
    assert '> Please open https://example.org\n> ## Links\n> - Confidential. Chi paga?' in note.read_text()
    responder = await _run(services, update, pipeline.JobState(checkpoint[-1], save=checkpoint.append))
    assert 'Luca to send quote' in responder.replies[0]
    assert 'Open question: Who pays?' in responder.replies[0]
    assert 'Decision: Proceed.' in note.read_text()
    assert 'type: meeting' in note.read_text()
    # Simulate a process kill between writes and the 'written' checkpoint.
    state = next(s for s in reversed(checkpoint) if s.get('write_started') and not s.get('written'))
    await _run(services, update, pipeline.JobState(state))
    assert digest.await_count == 2 and transcribe.await_count == 1
    assert note.read_text().count('## Minutes') == note.read_text().count('Atlas budget approved.') == 1
    daily = _read(tmp_path, DAILY)
    assert daily.count('Atlas budget approved.') == daily.count(note.stem) == 1
    assert 'Confidential' not in daily
    assert not (tmp_path / 'Tasks/Tasks.md').exists()  # other speakers' actions aren't personal tasks
    index = KnowledgeIndex(tmp_path)
    assert index.search(query='Confidential', note_type='meeting')['hits'][0]['date'] == '2026-11-28'
    assert not index.captures('2026-01-01', '2026-12-31', section='links')


@pytest.mark.asyncio
async def test_meeting_salvage_does_not_lose_question_or_reinvoke_model(tmp_path):
    services = _services(tmp_path)
    update = _update(caption='#meeting', voice=object())
    state = {'text': '[Transcribed audio] Who will follow up?'}
    responder = FakeResponder()
    await pipeline.salvage(services, update, responder, state)
    assert '#unprocessed' in _read(tmp_path, DAILY)
    assert 'Who will follow up?' in next((tmp_path / 'Meetings').rglob('*.md')).read_text()
    assert 'Transcript:' in responder.replies[0]


@pytest.mark.asyncio
async def test_untranscribed_meeting_is_not_saved_as_its_caption(tmp_path):
    responder = FakeResponder()
    await pipeline.salvage(_services(tmp_path), _update(caption='#meeting', voice=object()), responder, {})
    assert 'Not saved' in responder.replies[0]
    assert not list(tmp_path.rglob('*.md'))


@pytest.mark.asyncio
async def test_oversized_meeting_does_not_attempt_impossible_download(tmp_path):
    update = _update(audio=SimpleNamespace(file_size=21_000_000, duration=420))
    responder = await _run(_services(tmp_path), update)
    assert '20 MB' in responder.replies[0] and 'Not saved' in responder.replies[0]
    assert not list(tmp_path.rglob('*.md'))


@pytest.mark.asyncio
async def test_meeting_without_enrichment_still_archives_transcript(tmp_path):
    state = pipeline.JobState({'text': '[Transcribed audio] Come facciamo a inviare il documento?'})
    update = _update(voice=object(), caption='#meeting Piano', message_id=92)
    await _run(_services(tmp_path, enrichment_enabled=False), update, state)
    assert 'Piano' in _read(tmp_path, DAILY)
    assert 'Come facciamo' in next((tmp_path / 'Meetings').rglob('*.md')).read_text()
