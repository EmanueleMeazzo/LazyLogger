"""Read-only summaries and explicit, links-only NotebookLM selections.

Use dated capture bullets, not the creation dates of canonical link notes.
Nothing here sends vault text to a model or grants the agent a publishing tool.
"""
from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from .utils import to_local

if TYPE_CHECKING:
    from telegram import Bot

    from .services import Services
    from .smart_search import KnowledgeIndex

logger = structlog.get_logger()

_WIKILINK = re.compile(r'\[\[([^\]|]+)(?:\|([^\]]+))?\]\]')
_PREFIX = re.compile(r'^- (?:\[\d\d:\d\d\] |\[ \] )?')
_URL = re.compile(r'https?://\S+')
RESEARCH_ITEMS = 50
RESEARCH_CHARS = 80_000


def _plain(body: str) -> str:
    return _WIKILINK.sub(lambda m: m[2] or m[1], _PREFIX.sub('', body))


def _short(text: str, budget: int) -> str:
    return text if len(text) <= budget else text[:budget - 1] + '…'


def _related(index: KnowledgeIndex, entries: list[dict], start: date) -> str:
    # Prefer concrete repeated topic words. Don't match URL hosts or the
    # common suffix of a Telegram capture, or resurface today's own link.
    topics, current = set(), set()
    for entry in entries:
        body = entry['body'].splitlines()[0]
        current.update(_URL.findall(body))
        title = _plain(body).split(' — ')[0]
        topics.update(re.findall(r'\b[^\W\d_]{6,}\b', _URL.sub('', title).casefold()))
    if not topics:
        return ''
    rows = index.captures('', (start - timedelta(days=1)).isoformat(), section='links',
                          query=' '.join(sorted(topics)[:32]), limit=10)
    for row in rows:
        link = _URL.search(row['body'])
        if not link or link[0] in current or not row['reference']:
            continue
        title = _plain(row['body']).split(' — ')[0]
        if topics.intersection(re.findall(r'\w+', title.casefold())) and len(link[0]) <= 280:
            return f"\n\n↩ Revisit · {row['date']}\n{_short(title, 100)}\n{link[0]}"
    return ''


def briefing(index: KnowledgeIndex, end: date, *, week: bool = False) -> str:
    """A bounded, factual recap, using summaries already generated at capture."""
    start = end - timedelta(days=6) if week else end
    rows = index.captures(start.isoformat(), end.isoformat(), limit=501, include_minutes=True)
    period = f'{start} – {end}' if week else str(end)
    sections = {
        'tasks': '☑ Tasks recorded', 'minutes': '🎙 Meeting decisions & actions',
        'notes': '✍ Highlights', 'ideas': '💡 Ideas', 'links': '🔗 Reading',
        'attachments': '📎 Attachments',
    }
    groups = {key: [] for key in sections}
    for row in rows:
        prefix = row['date'][5:] if week else row['clock']
        if row['section'] == 'minutes':
            for line in row['body'].splitlines():
                if line.startswith(('- Decision: ', '- Action: ')):
                    groups['minutes'].append(f"• {prefix + ' ' if prefix else ''}{_short(line[2:], 140)}")
            continue
        if row['section'] not in groups or not row['body'].startswith('- '):
            continue
        first = _plain(row['body'].splitlines()[0])
        if row['section'] == 'links' and row['reference']:
            first = first.split(' — ')[0]
        groups[row['section']].append(f"• {prefix + ' ' if prefix else ''}{_short(first, 140)}")
    if not any(groups.values()):
        return ''
    parts = [f'📅 {period}']
    for key, entries in groups.items():
        if entries:
            parts.append(f'{sections[key]} ({len(entries)})\n' + '\n'.join(entries[:3]))
    if len(rows) == 501:
        parts.append('Busy period: only the latest 501 entries were considered.')
    return '\n\n'.join(parts) + _related(index, rows, start)


def research(index: KnowledgeIndex, args: list[str], end: date) -> tuple[str, str]:
    """Return a Markdown attachment and caption. Never export meeting or personal notes."""
    start, terms = date.min, []
    for arg in args:
        if arg.startswith('since:'):
            start = date.fromisoformat(arg.removeprefix('since:'))
        else:
            terms.append(arg)
    query = ' '.join(terms)
    if not re.search(r'\w', query) or start > end:
        raise ValueError('Missing query or invalid date range')
    rows = index.captures(start.isoformat(), end.isoformat(), section='links', query=query,
                          limit=RESEARCH_ITEMS + 1)
    document = '# LazyLogger — saved link digests, not full articles\n'
    count = 0
    for row in rows[:RESEARCH_ITEMS]:
        body = _plain(row['body'])
        item = (f"\n## {row['date']} {row['clock']}\n\n"
                + '\n'.join('> ' + line for line in body.splitlines())
                + f"\n\nArchive: `{row['path']}`\n")
        if len(document) + len(item) > RESEARCH_CHARS:
            break
        document += item
        count += 1
    more = ' Some matches were omitted; narrow your query.' if count < len(rows) else ''
    if not count:
        return '', 'No matching links fit the selection.' + more
    return document, (f'{count} saved links, including your comments.{more} '
                      'Review before sharing. Nothing was uploaded to Google.')


async def deliver_if_due(services: Services, bot: Bot, now: datetime) -> None:
    settings = services.settings
    user = settings.briefing_user_id
    local = to_local(now)
    if not user or local.strftime('%H:%M') < settings.briefing_time:
        return
    today = local.date()
    marker = Path(settings.capture_queue_db_path).with_name(f'briefing-{user}.date')
    if marker.exists() and marker.read_text().strip() >= today.isoformat():
        return
    text = await asyncio.to_thread(briefing, services.knowledge, today, week=today.weekday() == 6)
    if text:
        await bot.send_message(chat_id=user, text=text, disable_web_page_preview=True)
    pending = marker.with_suffix('.tmp')
    pending.write_text(today.isoformat())
    pending.replace(marker)


async def run_briefings(services: Services, bot: Bot, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await deliver_if_due(services, bot, datetime.now(timezone.utc))
        except Exception:
            logger.exception('Evening briefing failed; retrying later')
        try:
            await asyncio.wait_for(stop.wait(), timeout=300)
        except TimeoutError:
            pass
