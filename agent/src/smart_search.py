"""Structured, incremental full-text search of the Markdown archive."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import stat
import threading
from contextlib import closing, contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from langchain_core.tools import tool

from .utils import parse_frontmatter, split_frontmatter
from .vault import normalize_heading as _normalize_heading

if TYPE_CHECKING:
    from langchain_core.tools import BaseTool

    from .config import Settings


# Snippet window is a presentation detail with no reason to be runtime-tunable.
SNIPPET_CHARS = 240
_H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


def _as_list(value: object) -> list[str]:
    """Coerce a parsed frontmatter value to a list of strings (``None`` -> ``[]``)."""
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v) for v in value]
    return [str(value)]


def _norm_set(items: list[str]) -> set[str]:
    """Casefolded, stripped, non-empty set — for case-insensitive filter matching."""
    return {s.strip().casefold() for s in items if str(s).strip()}


def _normalize_date(value: object) -> str | None:
    """Coerce a date-ish value to a zero-padded ``YYYY-MM-DD`` string, else ``None``.

    Handles every shape PyYAML and the LLM produce: ``datetime``/``date`` objects
    (unquoted timestamps), and ``str`` (quoted or tz-offset). A bare ``[:10]``
    slice would misalign on non-zero-padded input like ``2026-6-6``; parsing via
    :meth:`date.fromisoformat` and re-formatting guarantees lexical comparison
    matches chronological order.
    """
    if isinstance(value, datetime):  # check before date — datetime subclasses date
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, str):
        candidate = value.strip()
        for attempt in (candidate, candidate[:10]):
            try:
                return date.fromisoformat(attempt).strftime("%Y-%m-%d")
            except ValueError:
                continue
    return None


def _tokenize(text: str) -> list[str]:
    """Lowercase word tokens for BM25 (Unicode-aware, drops punctuation/markdown)."""
    return _TOKEN_RE.findall(text.lower())


def _snippet(text: str, query_tokens: list[str], max_chars: int) -> str:
    """A whitespace-collapsed window around the first query hit (or the head)."""
    collapsed = " ".join(text.split())
    if not collapsed:
        return ""
    if query_tokens:
        lowered = collapsed.lower()
        hits = [pos for tok in query_tokens if (pos := lowered.find(tok)) >= 0]
        if hits:
            start = max(0, min(hits) - max_chars // 3)
            window = collapsed[start:start + max_chars].strip()
            prefix = "…" if start > 0 else ""
            suffix = "…" if start + max_chars < len(collapsed) else ""
            return f"{prefix}{window}{suffix}"
    head = collapsed[:max_chars].strip()
    return f"{head}…" if len(collapsed) > max_chars else head


_H2 = re.compile(r'^## (.+)$', re.MULTILINE)
_BULLET = re.compile(r'(?=^- )', re.MULTILINE)
_CLOCK = re.compile(r'^- \[(\d\d:\d\d)\]')
_LINK = re.compile(r'\[\[([^\]|]+)(?:\|[^\]]+)?\]\]')


def _entries(body: str, daily: bool):
    """Keep each dated bullet with its details; don't split quoted transcripts."""
    headings = list(_H2.finditer(body))
    intro = body[:headings[0].start()] if headings else body
    yield '', intro.strip()
    for i, heading in enumerate(headings):
        name = _normalize_heading(heading[1])
        end = headings[i + 1].start() if i + 1 < len(headings) else len(body)
        text = body[heading.end():end].strip()
        for entry in _BULLET.split(text) if daily else [text]:
            if entry.strip():
                yield name, entry.strip()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY, mtime INTEGER, ctime INTEGER, size INTEGER,
    type TEXT, created TEXT, tags TEXT, people TEXT, projects TEXT
);
CREATE INDEX IF NOT EXISTS files_dates ON files(created, type);
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY, path TEXT REFERENCES files(path) ON DELETE CASCADE,
    section TEXT, clock TEXT, reference TEXT
);
CREATE INDEX IF NOT EXISTS by_file ON entries(path, section);
CREATE VIRTUAL TABLE IF NOT EXISTS words USING fts5(title, tags, body);
CREATE TRIGGER IF NOT EXISTS remove_words AFTER DELETE ON entries BEGIN
    DELETE FROM words WHERE rowid = old.id;
END;
"""


class KnowledgeIndex:
    """Rebuildable SQLite cache, separate from the queue and synced files.

    A new connection per operation lets us close the DB cleanly between calls.
    Reads reconcile changes, including files written by Sync/MCP outside Python.
    Only changed Markdown is reopened and parsed. No capture waits on this lock.
    """

    def __init__(self, root: str | Path, db_path: str | Path | None = None):
        self.root = Path(root).resolve()
        self.db_path = Path(db_path).resolve() if db_path else None
        if self.db_path and self.db_path.is_relative_to(self.root):
            raise ValueError('Keep the knowledge database outside the archive')
        self._lock = threading.Lock()

    @contextmanager
    def _open(self):
        with self._lock:
            if self.db_path:
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.db_path or ':memory:')) as db:
                db.row_factory = sqlite3.Row
                db.create_function('casefold', 1, lambda value: str(value).strip().casefold())
                db.execute('PRAGMA foreign_keys = ON')
                db.executescript(_SCHEMA)
                with db:
                    self._refresh(db)
                yield db

    @staticmethod
    def _add(db: sqlite3.Connection, path: str, stat: os.stat_result, raw: str) -> None:
        fm = parse_frontmatter(raw)
        body = split_frontmatter(raw)[1]
        kind = str(fm.get('type') or '').strip().casefold()
        created = _normalize_date(fm.get('date')) or _normalize_date(fm.get('created'))
        tags = _as_list(fm.get('tags'))
        heading = _H1_RE.search(body)
        title = str(fm.get('title') or (heading[1] if heading else ''))
        db.execute('DELETE FROM files WHERE path=?', (path,))
        db.execute('INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?)', (
            path, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, kind, created,
            json.dumps(tags), json.dumps(_as_list(fm.get('people'))),
            json.dumps(_as_list(fm.get('projects'))),
        ))
        for section, text in _entries(body, kind == 'daily'):
            clock = _CLOCK.match(text)
            link = _LINK.search(text) if section == 'links' else None
            entry = db.execute(
                'INSERT INTO entries(path,section,clock,reference) VALUES (?,?,?,?)',
                (path, section, clock[1] if clock else '', link[1] if link else ''),
            )
            db.execute('INSERT INTO words(rowid,title,tags,body) VALUES (?,?,?,?)',
                       (entry.lastrowid, title, ' '.join(tags), text))

    def _refresh(self, db: sqlite3.Connection) -> None:
        existing = {row[0]: tuple(row)[1:] for row in db.execute(
            'SELECT path,mtime,ctime,size FROM files'
        )}
        if not self.root.is_dir():
            if existing:
                raise FileNotFoundError('Archive unavailable; refusing to clear the index')
            return

        def on_error(exc: OSError) -> None:
            raise exc  # don't treat an unreadable subtree as a mass deletion

        for parent, dirs, files in self.root.walk(on_error=on_error):
            dirs[:] = [d for d in dirs if not d.startswith('.')]
            for name in files:
                if name.startswith('.') or not name.endswith('.md'):
                    continue
                path = parent / name
                rel = path.relative_to(self.root).as_posix()
                try:
                    info = path.stat(follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    old = existing.pop(rel, None)
                    if old == (info.st_mtime_ns, info.st_ctime_ns, info.st_size):
                        continue
                    raw = path.read_text(encoding='utf-8', errors='replace')
                except FileNotFoundError:
                    # A concurrent rename; the next reconciliation will catch it.
                    continue
                self._add(db, rel, info, raw)
        db.executemany('DELETE FROM files WHERE path=?', ((path,) for path in existing))

    def refresh(self) -> int:
        with self._open() as db:
            return db.execute('SELECT count(*) FROM files').fetchone()[0]

    def search(
        self, *, query: str = '', note_type: str | None = None, tags: list[str] | None = None,
        people: list[str] | None = None, projects: list[str] | None = None,
        date_from: str | None = None, date_to: str | None = None, section: str | None = None,
        limit: int | None = None, max_results: int = 5,
    ) -> dict:
        predicates, args = [], []
        if note_type:
            predicates.append('f.type=?')
            args.append(note_type.strip().casefold())
        for field, values in [('tags', tags), ('people', people), ('projects', projects)]:
            for value in sorted(_norm_set(values or [])):
                predicates.append(f'? IN (SELECT casefold(value) FROM json_each(f.{field}))')
                args.append(value)
        for operator, value in [('>=', date_from), ('<=', date_to)]:
            bound = _normalize_date(value)
            if bound:
                predicates.append(f'f.created {operator} ?')
                args.append(bound)
        if section is not None:
            normalized = _normalize_heading(section)
            if not normalized:
                return {'query': query, 'total_matches': 0, 'hits': []}
            predicates.append('e.section=?')
            args.append(normalized)
        where = ' AND '.join(predicates) or '1'
        join = 'FROM entries e JOIN files f ON f.path=e.path'
        tokens = _tokenize(query)[:64]
        with self._open() as db:
            # Preserve the tool contract: total_matches is the pre-ranking filter count.
            total = db.execute(f'SELECT count(DISTINCT f.path) {join} WHERE {where}', args).fetchone()[0]
            if tokens:
                where += ' AND words MATCH ?'
                # Never interpret free text as FTS operators or column names.
                args.append(' OR '.join(f'"{word}"' for word in tokens))
            rank = 'rank' if tokens else '0.0'
            rows = db.execute(
                f'SELECT f.path,f.type,f.created,f.tags,e.section,words.body,{rank} AS relevance '
                f'{join} JOIN words ON words.rowid=e.id WHERE {where} '
                'ORDER BY relevance, f.created DESC, f.path, e.id', args,
            )
            cap = min(limit if limit and limit > 0 else max_results, max_results)
            hits = {}
            for row in rows:
                if row['path'] in hits:
                    continue
                hits[row['path']] = {
                    'path': row['path'], 'type': row['type'], 'date': row['created'],
                    'section': section, 'tags': json.loads(row['tags']),
                    'score': -float(row['relevance']), 'snippet': _snippet(row['body'], tokens, SNIPPET_CHARS),
                }
                if len(hits) == cap:
                    break
        return {'query': query, 'total_matches': total, 'hits': list(hits.values())}

    def captures(
        self, start: str, end: str, *, section: str = '', query: str = '', limit: int = 100,
        include_minutes: bool = False,
    ) -> list[dict]:
        """Dated daily bullets, optionally with separate minutes but never transcripts."""
        source = "f.type='daily' AND e.section != ''"
        if include_minutes:
            source = f"({source}) OR (f.type='meeting' AND e.section='minutes')"
        where = f"({source}) AND f.created BETWEEN ? AND ?"
        args = [start, end]
        if section:
            where += ' AND e.section=?'
            args.append(_normalize_heading(section))
        if query:
            tokens = _tokenize(query)[:32]
            if not tokens:
                return []
            where += ' AND words MATCH ?'
            args.append('body: (' + ' OR '.join(f'"{word}"' for word in tokens) + ')')
        order = 'rank,' if query else ''
        with self._open() as db:
            rows = db.execute(
                'SELECT f.created AS date,f.path,e.section,e.clock,e.reference,words.body '
                'FROM entries e JOIN files f ON f.path=e.path JOIN words ON words.rowid=e.id '
                f'WHERE {where} ORDER BY {order} f.created DESC, e.clock DESC, f.path, e.id LIMIT ?',
                [*args, limit],
            )
            return [dict(row) for row in rows]


def build_smart_search_tool(settings: Settings, index: KnowledgeIndex | None = None) -> BaseTool:
    """Build the ``smart_vault_search`` tool, closing over the vault path + limits."""
    index = index or KnowledgeIndex(settings.mcp_vault_path)
    max_results = settings.smart_search_max_results

    @tool
    async def smart_vault_search(
        query: str = "",
        note_type: str | None = None,
        tags: list[str] | None = None,
        people: list[str] | None = None,
        projects: list[str] | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        section: str | None = None,
        limit: int | None = None,
    ) -> str:
        """Structured search over the Obsidian vault — filter, then rank by relevance.

        Prefer this over `search_notes` whenever the request implies a filter.
        Combine any of the arguments (they are ANDed together):
        - query: free text for relevance ranking (BM25). Omit for a pure filter.
        - note_type: one of "daily", "link", "meeting", "attachment", "entity".
        - tags / people / projects: lists; a note must contain ALL requested
          values (case-insensitive). people/projects live on daily notes.
        - date_from / date_to: inclusive "YYYY-MM-DD" bounds on the note's date
          (daily `date`, else the date part of `created`).
        - section: a daily-note section name ("notes", "links", "attachments",
          "tasks", "ideas"), "minutes"/"transcript" for a meeting, or "mentions"/"open".
          To find URLs shared within a date range use note_type="daily", section="links";
          canonical link notes keep their original creation dates across re-shares.
        - limit: max hits to return.

        Examples:
        - "notes about Project Atlas" -> query="Project Atlas", projects=["Atlas"]
        - "links I tagged work this month" -> note_type="link", tags=["work"],
          date_from="2026-06-01"
        - "what did I capture about Sara" -> query="Sara", people=["Sara"]

        Returns a JSON object {query, total_matches, hits:[{path, type, date, score,
        section, snippet, tags}]}. read_note the top paths before answering;
        never invent a path.
        """
        result = await asyncio.to_thread(
            index.search,
            query=query or "",
            note_type=note_type,
            tags=tags,
            people=people,
            projects=projects,
            date_from=date_from,
            date_to=date_to,
            section=section,
            limit=limit,
            max_results=max_results,
        )
        return json.dumps(result, ensure_ascii=False)

    return smart_vault_search
