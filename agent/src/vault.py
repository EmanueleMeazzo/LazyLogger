"""Deterministic vault writes.

The capture pipeline decides *what* to write with one model call; this module
decides *how*: targeted, idempotent edits (append a line inside a section,
merge a frontmatter list) written atomically. Nothing here rewrites a whole
existing note or reformats frontmatter keys it isn't merging.

Pure text functions (``append_to_section``, ``merge_frontmatter_list``,
``render_*``) are separate from the filesystem-facing ``Vault`` so they can be
tested without a vault.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

from .utils import daily_note_path_for, daily_note_stem_for, local_isoformat, to_local

if TYPE_CHECKING:
    from .enrichment import ResolvedEntity

# Daily-note sections — identical to the template in system_prompt.md (a test
# enforces it), because the agent still creates daily notes for /today.
SECTION_NOTES = "## ✍️ Notes"
SECTION_LINKS = "## 🔗 Links"
SECTION_ATTACHMENTS = "## 📎 Attachments"
SECTION_TASKS = "## ✅ Tasks"
SECTION_IDEAS = "## 💡 Ideas"
DAILY_SECTIONS = (SECTION_NOTES, SECTION_LINKS, SECTION_ATTACHMENTS, SECTION_TASKS, SECTION_IDEAS)

SECTION_OPEN = "## Open"  # Tasks MOC
SECTION_MENTIONS = "## Mentions"  # entity hub notes
SECTION_CAPTURES = "## Captures"  # link notes: one line per share

# Group 1 is None for an empty block (`---\n---`), which Obsidian leaves behind
# when every property is removed.
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\n(?:(.*?)\n)?---[ \t]*(?:\n|\Z)", re.DOTALL)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2})?([+-]\d{2}:\d{2}|Z)?)?$")
# Conservative plain-scalar check: no YAML indicator characters at all.
_PLAIN_RE = re.compile(r"^[^\s\-?:,\[\]{}#&*!|>'\"%@`][^:#,\[\]{}\"]*$")
_OPEN_TASK_LINE_RE = re.compile(r"^\s*- \[ \]\s+(.*)$")
_TASK_SUFFIX_RE = re.compile(r"\s+(?:\(from \[\[[^\]]*\]\]\)|— \[\[[^\]]*\]\])\s*$")


# --- pure text helpers --------------------------------------------------------


def normalize_heading(text: str) -> str:
    """``"## ✍️ Notes"`` and ``"## Notes"`` both → ``"notes"`` (emoji/case-insensitive)."""
    stripped = text.lstrip("#").strip()
    kept = "".join(ch for ch in stripped if ch.isalnum() or ch.isspace())
    return " ".join(kept.split()).casefold()


def _is_heading_boundary(line: str) -> bool:
    """A line that ends the current H2 section (`### ` subheadings stay inside)."""
    return line.startswith("## ") or line.startswith("# ")


def _contains_block(section: list[str], block: list[str]) -> bool:
    size = len(block)
    return any(section[i:i + size] == block for i in range(len(section) - size + 1))


def append_to_section(text: str, heading: str, lines: list[str], dedupe: bool = True) -> str:
    """Append ``lines`` at the end of the ``heading`` section (created if absent).

    With ``dedupe`` (default), an exact block already in that section makes this
    a no-op. Pass ``dedupe=False`` for a capture's first write: two separate
    messages can legitimately produce the same line ("buy milk" twice in a
    minute). Lines go after the section's last non-blank line, so the blank
    line separating it from the next heading is preserved.
    """
    if not lines:
        return text
    text = text.replace("\r\n", "\n")
    doc = text.split("\n")
    target = normalize_heading(heading)

    start = next(
        (i for i, line in enumerate(doc) if line.startswith("## ") and normalize_heading(line) == target),
        None,
    )
    if start is None:
        body = text.rstrip("\n")
        separator = "\n\n" if body else ""
        return f"{body}{separator}{heading}\n" + "\n".join(lines) + "\n"

    end = next((j for j in range(start + 1, len(doc)) if _is_heading_boundary(doc[j])), len(doc))
    if dedupe and _contains_block(doc[start + 1:end], lines):
        return text

    insert_at = start + 1
    for k in range(end - 1, start, -1):
        if doc[k].strip():
            insert_at = k + 1
            break
    result = "\n".join(doc[:insert_at] + list(lines) + doc[insert_at:])
    return result if result.endswith("\n") else result + "\n"


def yaml_scalar(value: str) -> str:
    """Render a string as a YAML scalar: plain when unambiguous, else double-quoted.

    Plain only if YAML would read it back as the same string (so "2026", "true"
    or "null" get quoted). JSON string syntax is valid YAML double-quoted style.
    """
    if value and _PLAIN_RE.match(value) and value == value.strip():
        try:
            if yaml.safe_load(value) == value:
                return value
        except yaml.YAMLError:
            pass
    return json.dumps(value, ensure_ascii=False)


def _frontmatter_value(value: object) -> str:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    text = str(value)
    # Keep dates/timestamps unquoted so Obsidian types them as dates.
    if _ISO_DATE_RE.match(text):
        return text
    return yaml_scalar(text)


def render_frontmatter(fields: dict) -> str:
    """A ``---`` block for a NEW note (lists in block style, like Obsidian writes)."""
    out = ["---"]
    for key, value in fields.items():
        if isinstance(value, (list, tuple)):
            if not value:
                out.append(f"{key}: []")
            else:
                out.append(f"{key}:")
                out.extend(f"  - {yaml_scalar(str(item))}" for item in value)
        else:
            out.append(f"{key}: {_frontmatter_value(value)}")
    out.append("---")
    return "\n".join(out) + "\n"


def _dedupe(values: list[str], existing: list[str] | None = None) -> list[str]:
    seen = {v.casefold() for v in existing or []}
    out: list[str] = []
    for value in values:
        cleaned = value.strip()
        if cleaned and cleaned.casefold() not in seen:
            seen.add(cleaned.casefold())
            out.append(cleaned)
    return out


def _load_list(raw: str) -> list[str]:
    try:
        loaded = yaml.safe_load(raw)
    except yaml.YAMLError:
        return []
    if loaded is None:
        return []
    if isinstance(loaded, list):
        return [str(item) for item in loaded if item is not None]
    return [str(loaded)]


def merge_frontmatter_list(text: str, key: str, values: list[str]) -> str:
    """Merge ``values`` into the list at ``key``, touching only that key's lines.

    Handles inline (``key: [a, b]``), block (``key:`` + ``- a`` lines), scalar
    (``key: a``) and absent keys; dedupes case-insensitively; creates the
    frontmatter block if the note has none. Unchanged input → same string.
    """
    text = text.replace("\r\n", "\n")
    match = _FRONTMATTER_RE.match(text)
    if not match or match.group(1) is None:
        new = _dedupe(values)
        if not new:
            return text
        # No block, or an empty `---\n---` one: replace it rather than stack a second.
        return render_frontmatter({key: new}) + (text[match.end():] if match else text)

    lines = match.group(1).split("\n")
    key_re = re.compile(rf"^{re.escape(key)}:(.*)$")
    index = next((i for i, line in enumerate(lines) if key_re.match(line)), None)

    if index is None:
        new = _dedupe(values)
        if not new:
            return text
        lines += [f"{key}:"] + [f"  - {yaml_scalar(v)}" for v in new]
    else:
        rest = key_re.match(lines[index]).group(1).strip()
        item_end = index + 1
        while item_end < len(lines) and re.match(r"^\s*-\s", lines[item_end]):
            item_end += 1
        block_items = lines[index + 1:item_end]

        if rest.startswith("[") and not rest.endswith("]"):
            # A flow list spanning several lines: rewriting just this line would
            # leave the continuation behind as invalid YAML. Leave the note alone.
            return text
        if rest.startswith("["):
            existing = _load_list(rest)
            new = _dedupe(values, existing)
            if not new:
                return text
            rendered = ", ".join(yaml_scalar(v) for v in existing + new)
            lines[index] = f"{key}: [{rendered}]"
        elif not rest and block_items:
            existing = _load_list("\n".join(block_items))
            new = _dedupe(values, existing)
            if not new:
                return text
            indent = re.match(r"^(\s*)-", block_items[0]).group(1)
            lines[item_end:item_end] = [f"{indent}- {yaml_scalar(v)}" for v in new]
        else:
            existing = _load_list(rest) if rest else []
            new = _dedupe(values, existing)
            if not new:
                return text
            lines[index:item_end] = [f"{key}:"] + [
                f"  - {yaml_scalar(v)}" for v in existing + new
            ]

    return text[: match.start(1)] + "\n".join(lines) + text[match.end(1):]


def render_daily_note(dt: datetime) -> str:
    """A new daily note for ``dt``'s local date (same template as system_prompt.md).

    The template's empty ``- [ ]`` placeholder is deliberately omitted: Obsidian
    Tasks would count it as a real open task.
    """
    stem_date = daily_note_path_for(dt).rsplit("/", 1)[1][:-3]
    iso_date = f"{stem_date[:4]}-{stem_date[4:6]}-{stem_date[6:]}"
    day = date.fromisoformat(iso_date).strftime("%A")
    frontmatter = render_frontmatter(
        {
            "type": "daily",
            "created": local_isoformat(dt),
            "source": "telegram",
            "date": iso_date,
            "day": day,
            "tags": ["daily"],
        }
    )
    sections = "\n\n".join(DAILY_SECTIONS)
    return (
        f"{frontmatter}\n"
        f"# 🌿 Daily Note — {iso_date} ({day})\n\n"
        "> [!summary] Focus\n"
        "> One-line summary of the day.\n\n"
        f"{sections}\n"
    )


def clean_tag(tag: str) -> str:
    """``"#Machine Learning"`` → ``"machine-learning"``."""
    return "-".join(tag.strip().lstrip("#").lower().split())


def _open_task_text(line: str) -> str | None:
    match = _OPEN_TASK_LINE_RE.match(line)
    if not match:
        return None
    return _TASK_SUFFIX_RE.sub("", match.group(1)).strip().casefold()


def has_open_task(text: str, task: str) -> bool:
    """True if an OPEN checkbox already carries this task text.

    Done items don't count: a recurring to-do ("buy milk") captured again must
    reappear under Open.
    """
    wanted = task.strip().casefold()
    return any(_open_task_text(line) == wanted for line in text.splitlines())


# --- filesystem ---------------------------------------------------------------


class Vault:
    """Atomic, vault-root-confined reads and writes on vault-relative paths."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def _abs(self, rel: str) -> Path:
        root = self.root.resolve()
        path = (root / rel).resolve()
        if path != root and root not in path.parents:
            raise ValueError(f"Path escapes the vault: {rel!r}")
        return path

    def read(self, rel: str) -> str | None:
        """Note text with ``\\n`` newlines. Undecodable bytes survive a later
        ``write`` unchanged (surrogateescape) instead of becoming U+FFFD."""
        path = self._abs(rel)
        if not path.exists():
            return None
        return path.read_bytes().decode("utf-8", errors="surrogateescape").replace("\r\n", "\n")

    def write(self, rel: str, text: str) -> None:
        """Write via a hidden temp file + ``os.replace``: readers (Obsidian Sync)
        see the old or the new file, never a torn one. An existing file that
        uses CRLF keeps CRLF, so an append doesn't rewrite every line ending."""
        path = self._abs(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and b"\r\n" in path.read_bytes():
            text = text.replace("\n", "\r\n")
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_bytes(text.encode("utf-8", errors="surrogateescape"))
        os.replace(tmp, path)

    def _update(self, rel: str, transform) -> None:
        before = self.read(rel) or ""
        after = transform(before)
        if after != before:
            self.write(rel, after)

    def ensure_daily_note(self, dt: datetime) -> str:
        rel = daily_note_path_for(dt)
        if self.read(rel) is None:
            self.write(rel, render_daily_note(dt))
        return rel

    def append(self, rel: str, heading: str, lines: list[str], dedupe: bool = True) -> None:
        self._update(rel, lambda text: append_to_section(text, heading, lines, dedupe))

    def merge_frontmatter(self, rel: str, key: str, values: list[str]) -> None:
        if values:
            self._update(rel, lambda text: merge_frontmatter_list(text, key, values))

    def add_entity_mention(self, entity: ResolvedEntity, dt: datetime, context: str) -> None:
        stem = daily_note_stem_for(dt)
        text = self.read(entity.path)
        if text is None:
            text = (
                render_frontmatter(
                    {
                        "type": "entity",
                        "entity_type": entity.entity_type,
                        "created": local_isoformat(dt),
                        "source": "telegram",
                        "aliases": [],
                        "tags": [],
                    }
                )
                + f"\n# {entity.name}\n\n{SECTION_MENTIONS}\n"
            )
        line = f"- [[{stem}]] — {context}" if context else f"- [[{stem}]]"
        updated = append_to_section(text, SECTION_MENTIONS, [line])
        if updated != self.read(entity.path):
            self.write(entity.path, updated)

    def add_task(self, task: str, dt: datetime, moc_path: str) -> None:
        stem = daily_note_stem_for(dt)
        daily = self.ensure_daily_note(dt)
        if not has_open_task(self.read(daily) or "", task):
            self.append(daily, SECTION_TASKS, [f"- [ ] {task}  (from [[{stem}]])"])

        moc = self.read(moc_path)
        if moc is None:
            moc = f"# Tasks\n\n{SECTION_OPEN}\n"
        if not has_open_task(moc, task):
            self.write(moc_path, append_to_section(moc, SECTION_OPEN, [f"- [ ] {task} — [[{stem}]]"]))

    def ensure_meeting_transcript(
        self, dt: datetime, chat_id: int, message_id: int, transcript: str, title: str = ""
    ) -> str:
        """Archive the full transcript before the optional minutes call.

        Use the Telegram identity, not a generated title or wall-clock time. A
        replay must leave existing minutes and any later human edits untouched.
        """
        local = to_local(dt)
        key = hashlib.sha256(f"{chat_id}:{message_id}".encode()).hexdigest()[:16]
        rel = f"Meetings/{local:%Y/%m/%Y%m%d-%H%M}-meeting-{key}.md"
        if self.read(rel) is None:
            fields = {
                "type": "meeting",
                "created": local_isoformat(dt),
                "date": local.date(),
                "source": "telegram",
                "tags": ["meeting"],
            }
            heading = title or f"Meeting — {local:%Y-%m-%d %H:%M}"
            # Quote each line so a spoken heading cannot become a real section.
            quoted = "\n".join(f"> {line}" for line in transcript.splitlines())
            self.write(
                rel,
                render_frontmatter(fields)
                + f"\n# {heading}\n\n## Minutes\n\n## Transcript\n{quoted}\n",
            )
        return rel

    def save_link_note(
        self,
        rel: str,
        *,
        fields: dict,
        title: str,
        summary: str,
        synopsis: list[str],
        tags: list[str],
        dt: datetime,
        comment: str,
    ) -> bool:
        """Create the link note, or update an existing one in place.

        Returns True when created. An existing note keeps its body and
        ``created``; it only gains new tags and a ``## Captures`` line.
        """
        stem = daily_note_stem_for(dt)
        capture = f"- [[{stem}]] — {comment}" if comment else f"- [[{stem}]]"
        text = self.read(rel)
        if text is None:
            frontmatter = render_frontmatter(
                {
                    "type": "link",
                    "created": local_isoformat(dt),
                    "source": "telegram",
                    **fields,
                    "title": title,
                    "tags": _dedupe(["link", *tags]),
                }
            )
            body = f"# {title}\n\n"
            if summary:
                body += f"{summary}\n\n"
            if synopsis:
                body += "\n".join(f"- {point}" for point in synopsis) + "\n"
            self.write(rel, f"{frontmatter}\n{body}\n{SECTION_CAPTURES}\n{capture}\n")
            return True

        updated = merge_frontmatter_list(text, "tags", tags)
        updated = append_to_section(updated, SECTION_CAPTURES, [capture])
        if updated != text:
            self.write(rel, updated)
        return False
