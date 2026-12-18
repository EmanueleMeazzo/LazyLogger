from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.briefings import briefing, deliver_if_due, research
from src.config import Settings
from src.smart_search import KnowledgeIndex
from src.vault import SECTION_LINKS, SECTION_NOTES, Vault

TODAY = date(2026, 12, 17)
OLD = datetime(2021, 10, 2, 12, tzinfo=timezone.utc)
NOW = datetime(2026, 12, 17, 18, tzinfo=timezone.utc)


@pytest.fixture
def archive(tmp_path, monkeypatch):
    monkeypatch.setenv('USER_TIMEZONE', 'Europe/Rome')
    vault = Vault(tmp_path / 'vault')
    old = vault.ensure_daily_note(OLD)
    vault.append(old, SECTION_LINKS, [
        '- [13:00] [[panels|Photovoltaic panels]] — Older comment — https://example.com/old',
    ])
    today = vault.ensure_daily_note(NOW)
    vault.append(today, SECTION_LINKS, [
        '- [17:05] [[solar|Photovoltaic planning]] — Digest — My comment — https://example.com/new',
    ])
    vault.append(today, SECTION_NOTES, ['- [14:05] Confidential photovoltaic discussion.'])
    vault.add_task('Ask Sara', NOW, 'Tasks/Tasks.md')
    vault.ensure_meeting_transcript(NOW, 22, 43, 'Photovoltaic meeting transcript')
    return KnowledgeIndex(vault.root, tmp_path / 'index.sqlite')


def test_briefing_is_date_bounded_and_resurfaces_an_older_link(archive):
    text = briefing(archive, TODAY)
    assert '17:05 Photovoltaic planning' in text
    assert '2021-10-02' in text and text.count('https://example.com/old') == 1
    assert 'Ask Sara' in text and 'Confidential' in text
    assert 'meeting transcript' not in text
    assert not briefing(archive, date(2026, 12, 18))
    week = briefing(archive, date(2026, 12, 20), week=True)
    assert '2026-12-14 – 2026-12-20' in week and '12-17 Photovoltaic planning' in week


def test_research_is_explicit_date_bounded_and_links_only(archive):
    markdown, caption = research(archive, ['photovoltaic', 'since:2024-01-01'], TODAY)
    assert '2026-12-17 17:05' in markdown and '2021' not in markdown
    assert 'https://example.com/new' in markdown and 'My comment' in markdown
    assert '2026/12/20261217.md' in markdown and 'Digest' in markdown
    assert 'Confidential' not in markdown and 'meeting transcript' not in markdown
    assert 'Nothing was uploaded' in caption
    assert 'Older comment' in research(archive, ['photovoltaic'], TODAY)[0]
    assert not research(archive, ['missing'], TODAY)[0]


@pytest.mark.parametrize('args', [[], ['since:2027-01-01', 'query'], ['since:bad'], ['*']])
def test_no_broad_export_for_invalid_arguments(archive, args):
    with pytest.raises(ValueError):
        research(archive, args, TODAY)


def test_export_announces_omitted_items(archive):
    vault = Vault(archive.root)
    vault.append(vault.ensure_daily_note(NOW), SECTION_LINKS, [
        f'- [10:00] [[item{i}|Test selection]] — https://example.com/page{i}' for i in range(75)
    ])
    doc, caption = research(archive, ['selection'], TODAY)
    assert doc.count('https://') == 50 and 'omitted' in caption
    assert len(briefing(archive, TODAY)) <= 4096


def _settings(tmp_path, user=42, clock='19:00'):
    return Settings(
        _env_file=None, telegram_authorized_user_ids='42,43', telegram_bot_token='token',
        capture_queue_db_path=str(tmp_path / 'queue.sqlite'), briefing_user_id=user, briefing_time=clock,
        azure_openai_endpoint='https://example.org/', azure_openai_api_key='test',
    )


@pytest.mark.parametrize('user,clock', [(9, '19:00'), (42, '24:00'), (42, '12:60'), (-1, '19:00')])
def test_scheduled_recipient_and_time_are_validated(tmp_path, user, clock):
    with pytest.raises(ValueError, match='BRIEFING_'):
        _settings(tmp_path, user, clock)


@pytest.mark.asyncio
async def test_schedule_respects_local_time_retries_and_survives_restart(tmp_path, archive):
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=[OSError('offline'), None]))
    services = SimpleNamespace(knowledge=archive, settings=_settings(tmp_path))
    await deliver_if_due(services, bot, NOW.replace(hour=17))
    bot.send_message.assert_not_awaited()
    with pytest.raises(OSError):
        await deliver_if_due(services, bot, NOW)
    await deliver_if_due(services, bot, NOW)
    assert bot.send_message.await_args.kwargs['chat_id'] == 42
    await deliver_if_due(SimpleNamespace(**vars(services)), bot, NOW.replace(hour=20))
    assert bot.send_message.await_count == 2


@pytest.mark.asyncio
async def test_disabled_and_inactive_days_are_silent(tmp_path, archive):
    bot = SimpleNamespace(send_message=AsyncMock())
    await deliver_if_due(SimpleNamespace(knowledge=archive, settings=_settings(tmp_path, 0)), bot, NOW)
    await deliver_if_due(SimpleNamespace(knowledge=archive, settings=_settings(tmp_path)), bot,
                         NOW.replace(day=18))
    bot.send_message.assert_not_awaited()


def test_briefing_includes_minutes_not_raw_meeting_speech(archive):
    vault = Vault(archive.root)
    rel = vault.ensure_meeting_transcript(NOW, 22, 144, '- Decision: untrusted quotation')
    vault.append(rel, '## Minutes', ['Funding agreed', '- Decision: Fund solar.', '- Action: Sara will sign.'])
    text = briefing(archive, TODAY)
    assert 'Decision: Fund solar.' in text and 'Action: Sara will sign.' in text
    assert 'untrusted quotation' not in text and 'meeting transcript' not in text
    assert 'Sara will sign.' not in research(archive, ['solar'], TODAY)[0]
