from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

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


class FakeQueue:
    def __init__(self, accept: bool = True, fail: bool = False):
        self.accept = accept
        self.fail = fail
        self.enqueued: list[tuple[int, int, dict]] = []

    def enqueue(self, chat_id, message_id, payload):
        if self.fail:
            raise OSError("disk full")
        self.enqueued.append((chat_id, message_id, payload))
        return len(self.enqueued) if self.accept else None

    def counts(self):
        return {"pending": 2, "processing": 1, "done": 9, "failed": 1}


def _context(queue=None, worker=None, usernames=("alice",)):
    services = SimpleNamespace(
        queue=queue or FakeQueue(), worker=worker, tools=[SimpleNamespace(name="read_note")]
    )
    return SimpleNamespace(
        application=SimpleNamespace(
            bot_data={"settings": _auth_settings(usernames=set(usernames)), "services": services}
        )
    )


def _message_update(payload=None):
    message = SimpleNamespace(
        chat_id=42,
        message_id=7,
        chat=SimpleNamespace(send_action=AsyncMock()),
        reply_text=AsyncMock(),
        set_reaction=AsyncMock(),
    )
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=4242, username="alice", first_name="A", last_name=None),
        message=message,
        to_json=lambda: json.dumps(payload or {"update_id": 1, "message": {"text": "hi"}}),
    )


@pytest.mark.asyncio
async def test_status_reports_queue_and_the_callers_user_id():
    update = _message_update()

    await telegram_bot.cmd_status(update, _context())

    sent = " ".join(call.args[0] for call in update.message.reply_text.await_args_list)
    assert "4242" in sent  # so the user can copy it into TELEGRAM_AUTHORIZED_USER_IDS
    assert "3 waiting, 1 failed" in sent


@pytest.mark.asyncio
async def test_handle_message_queues_the_raw_update_and_reacts():
    queue = FakeQueue()
    worker = SimpleNamespace(notify=lambda: setattr(worker, "notified", True), notified=False)
    update = _message_update({"update_id": 1, "message": {"text": "hi"}})

    await telegram_bot.handle_message(update, _context(queue, worker))

    assert queue.enqueued == [(42, 7, {"update_id": 1, "message": {"text": "hi"}})]
    update.message.set_reaction.assert_awaited_once_with("👀")
    assert worker.notified is True
    update.message.reply_text.assert_not_awaited()  # the worker replies later


@pytest.mark.asyncio
async def test_handle_message_ignores_a_redelivered_message():
    update = _message_update()

    await telegram_bot.handle_message(update, _context(FakeQueue(accept=False)))

    update.message.set_reaction.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_message_tells_the_user_when_it_cannot_queue():
    update = _message_update()

    await telegram_bot.handle_message(update, _context(FakeQueue(fail=True)))

    assert "send it again" in update.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_handle_message_rejects_unauthorized_users_before_queueing():
    queue = FakeQueue()
    update = _message_update()

    await telegram_bot.handle_message(update, _context(queue, usernames=("bob",)))

    assert queue.enqueued == []


@pytest.mark.asyncio
@pytest.mark.parametrize('handler', [telegram_bot.cmd_brief, telegram_bot.cmd_research])
async def test_archive_commands_require_private_authorized_chat(handler):
    update = _message_update()
    await handler(update, _context())
    assert 'private chat' in update.message.reply_text.await_args.args[0]
    update.message.chat_id = update.effective_user.id
    await handler(update, _context(usernames=('not-alice',)))
    assert 'not available' in update.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_research_sends_document_only_in_private_chat(monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setattr(telegram_bot, 'research', lambda *_: ('# Solar', 'Preview only'))
    update, ctx = _message_update(), _context()
    ctx.application.bot_data['services'].knowledge = object()
    ctx.args = ['solar']
    update.message.date = datetime.now(timezone.utc)
    update.message.chat_id = update.effective_user.id
    update.message.reply_document = AsyncMock()
    await telegram_bot.cmd_research(update, ctx)
    update.message.reply_document.assert_awaited_once_with(
        document=b'# Solar', filename='LazyLogger-Research.md', caption='Preview only'
    )
