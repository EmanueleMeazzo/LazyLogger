"""Prepare Drive copies from a *private staging copy* of /vault, never /data.

No Docker, network, third-party packages or application settings here.  The same
file selection is used for the readable tree and portable recovery ZIP.
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
from datetime import date, timedelta
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

DAILY = re.compile(r'\d{4}/\d{2}/(\d{8})\.md$')
# Never include app state or configuration, even if misplaced under Attachments.
PRIVATE = re.compile(
    r'(?:^|\.)(?:env|key|pem|p12|pfx|kdbx|conf|ini|sqlite3?|db)(?:-wal|-shm)?$', re.I
)
SOURCES = ('Recent Reading', 'Recent Notes', 'Weekly Review', 'Open Tasks', 'Meeting Minutes')
MAX_CHARS = 180_000
MAX_ENTRIES = 500


def select(vault: Path, readable: Path, attachments: str) -> dict[str, Path]:
    """Hard-link selected regular files within one temporary filesystem.

    Preserve the original layout in the ZIP. Only the browsing copy groups the
    numeric year folders under Daily Notes. No link is made to the live volume.
    """
    selected = {}
    destinations = set()
    for root, dirs, files in vault.walk(on_error=_raise):
        dirs[:] = [d for d in dirs if not d.startswith('.')]
        for name in sorted(files):
            if name.startswith('.') or PRIVATE.search(name):
                continue
            path = root / name
            rel = path.relative_to(vault).as_posix()
            if not (name.lower().endswith('.md') or rel.startswith(attachments + '/')):
                continue
            if not stat.S_ISREG(path.lstat().st_mode):
                continue
            if '\\' in rel or ':' in rel or any(ord(c) < 32 for c in rel):
                raise RuntimeError('Unsafe archive filename; review the staging copy')
            dest = 'Daily Notes/' + rel if DAILY.fullmatch(rel) else rel
            if dest.partition('/')[0].casefold() == 'knowledge':
                dest = 'Other/' + dest
            if dest.casefold() in destinations:
                raise RuntimeError('Ambiguous archive paths; refusing to overwrite')
            destinations.add(dest.casefold())
            out = readable / dest
            out.parent.mkdir(parents=True, exist_ok=True)
            os.link(path, out, follow_symlinks=False)
            selected[rel] = out
    if not any(name.lower().endswith('.md') and not name.startswith(attachments + '/')
               for name in selected):
        raise RuntimeError('Refusing to publish an empty archive')
    return selected


def _raise(exc: OSError) -> None:
    raise exc


def make_zip(files: dict[str, Path], target: Path) -> None:
    """Standard unencrypted ZIP64. Verify uncompressed bytes against the originals."""
    with ZipFile(target, 'x', compression=ZIP_DEFLATED, compresslevel=4, strict_timestamps=False) as out:
        for rel, path in sorted(files.items()):
            out.write(path, 'vault/' + rel)
    with ZipFile(target) as archive:
        for rel, path in files.items():
            with archive.open('vault/' + rel) as restored, path.open('rb') as original:
                if hashlib.file_digest(restored, 'sha256').digest() != hashlib.file_digest(original, 'sha256').digest():
                    raise RuntimeError('ZIP verification failed')


def _plain(line: str) -> str:
    return re.sub(r'\[\[([^\]|]+)(?:\|([^\]]+))?\]\]', lambda m: m[2] or m[1], line).strip()


def _day(stem: str) -> date | None:
    try:
        return date.fromisoformat(stem[:8])
    except ValueError:
        return None


def documents(files: dict[str, Path], today: date, tasks_path: str) -> dict[str, str]:
    """Bounded rolling sources. Use the share day, not a link's first save date."""
    recent, week = today - timedelta(days=29), today - timedelta(days=6)
    groups = {name: [] for name in SOURCES}
    used = dict.fromkeys(groups, 0)
    shortened = set()

    def add(name: str, entry: str) -> None:
        room = MAX_CHARS - used[name]
        if room < 100 or len(groups[name]) >= MAX_ENTRIES:
            shortened.add(name)
            return
        if len(entry) + 2 > room:
            entry = entry[:room - 3] + '…'
            shortened.add(name)
        groups[name].append(entry)
        used[name] += len(entry) + 2

    for rel, path in sorted(files.items(), reverse=True):
        if rel == tasks_path:
            for line in reversed(path.read_text(errors='replace', encoding='utf-8').splitlines()):
                if line.startswith('- [ ] ') and line[6:].strip():
                    add('Open Tasks', _plain(line[6:]))
            continue
        daily = DAILY.fullmatch(rel)
        if not daily and not (rel.startswith('Meetings/') and rel.endswith('.md')):
            continue
        day = _day(path.name)
        if day is None or not recent <= day <= today:
            continue
        text = path.read_text(errors='replace', encoding='utf-8')
        if not daily:
            # Accept only the canonical pair of boundaries, never a transcript
            # (even if it contains a spoken heading or a checkbox).
            minutes = text.partition('\n## Minutes\n')[2]
            body, marker, _ = minutes.partition('\n## Transcript\n')
            if marker and body.strip():
                add('Meeting Minutes', f'{day} · {rel}\n{body.strip()}')
            continue
        section = ''
        # Top-level daily bullets are already summarized. Don't move original
        # quotes, nested details, metadata or full linked documents into Docs.
        items = []
        for line in text.splitlines():
            if line.startswith('#'):
                section = ' '.join(re.findall(r'[a-z]+', line.lower()))
            elif line.startswith('- ') and section in {'links', 'notes', 'ideas', 'tasks'}:
                if line.strip() != '- [ ]':
                    items.append((section, f'{day} · {section.title()} · {_plain(line[2:])}'))
        for section, entry in reversed(items):
            if section == 'links':
                add('Recent Reading', entry)
            elif section in {'notes', 'ideas'}:
                add('Recent Notes', entry)
            if day >= week:
                add('Weekly Review', entry)

    result = {}
    for title, entries in groups.items():
        window = 'Current open checkboxes' if title == 'Open Tasks' else (
            f'{week if title == "Weekly Review" else recent} to {today} · newest first'
        )
        header = f'LazyLogger — {title}\n{window}\nGenerated from the archive. Changes here are not saved back.'
        if title == 'Recent Reading':
            header += '\nDated saved links, summaries and comments; not article text.'
        if title in shortened:
            header += '\nLimited selection. See the dated files for the complete history.'
        result[title] = header + '\n\n' + ('\n\n'.join(entries) or 'No matching entries.') + '\n'
    return result
