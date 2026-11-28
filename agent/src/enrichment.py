"""Vault context for capture enrichment: the tag taxonomy and entity catalog
(fed to the compose call so it reuses existing tags and names), and entity
resolution — mapping extracted people/projects to their hub-note paths.

The model call itself lives in ``compose.py``.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Generic, TypeVar

import structlog

from .utils import sanitize_note_name, split_frontmatter

if TYPE_CHECKING:
    from .compose import Composition

logger = structlog.get_logger()

_T = TypeVar("_T")

# A leading `#tag` (not a markdown heading like `## Notes`, which is `#` + `#` + space).
_INLINE_TAG_RE = re.compile(r"(?:^|\s)#([A-Za-z0-9][\w/-]*)")
# A top-level `# Heading` (single hash + space) — used to read an entity note's name.
_H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)

# Entity kinds: (singular entity_type, Composition attribute / catalog key, vault subfolder).
_ENTITY_KINDS = (
    ("person", "people", "People"),
    ("project", "projects", "Projects"),
)


@dataclass
class ResolvedEntity:
    """An extracted person/project mapped to its singleton vault note path.

    Paths are computed in Python (never by the LLM); ``is_new`` tells the agent
    whether to create the note or append a mention to an existing one.
    """

    name: str
    entity_type: str  # "person" | "project"
    path: str  # vault-relative, e.g. "Entities/People/sara.md"
    is_new: bool


def _extract_tags_from_markdown(text: str) -> list[str]:
    """Collect frontmatter `tags:` plus inline `#tags` from one note's text."""
    frontmatter, body = split_frontmatter(text)
    tags = _fm_list(frontmatter, "tags")
    tags.extend(_INLINE_TAG_RE.findall(body))
    return [t.strip().lower() for t in tags if t.strip()]


def _split_inline_list(raw: str) -> list[str]:
    return [item.strip().strip("\"'") for item in raw.split(",") if item.strip()]


def _fm_list(frontmatter: str, key: str) -> list[str]:
    """Read a YAML list (`key: [a, b]` or a `- ` block) from raw frontmatter text."""
    inline = re.search(rf"^{key}:\s*\[(.*?)\]\s*$", frontmatter, re.MULTILINE)
    if inline:
        return _split_inline_list(inline.group(1))
    block = re.search(rf"^{key}:\s*\n((?:\s*-\s*.+\n?)+)", frontmatter, re.MULTILINE)
    if not block:
        return []
    items: list[str] = []
    for line in block.group(1).splitlines():
        item = line.strip().lstrip("-").strip().strip("\"'")
        if item:
            items.append(item)
    return items


def scan_taxonomy(vault_path: str, limit: int = 60) -> list[str]:
    """Return the most frequent tags across the vault's markdown notes."""
    root = Path(vault_path)
    if not root.exists():
        return []

    counter: Counter[str] = Counter()
    for md in root.rglob("*.md"):
        try:
            text = md.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        counter.update(_extract_tags_from_markdown(text))

    return [tag for tag, _ in counter.most_common(limit)]


class _TTLCache(Generic[_T]):
    """In-memory, TTL-bounded cache around a loader callable."""

    def __init__(
        self,
        loader: Callable[[], _T],
        ttl_seconds: int,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._loader = loader
        self._ttl = ttl_seconds
        self._time_fn = time_fn
        self._cache: _T | None = None
        self._loaded_at = 0.0

    def get(self) -> _T:
        now = self._time_fn()
        if self._cache is None or (now - self._loaded_at) > self._ttl:
            self._cache = self._loader()
            self._loaded_at = now
            logger.debug("Cache refreshed", cache=type(self).__name__)
        return self._cache


class TaxonomyCache(_TTLCache[list[str]]):
    """TTL-bounded cache of the vault's tag taxonomy."""

    def __init__(
        self,
        vault_path: str,
        limit: int,
        ttl_seconds: int,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(lambda: scan_taxonomy(vault_path, limit), ttl_seconds, time_fn)


def resolve_entities(
    result: Composition,
    entities_folder: str,
    vault_path: str,
) -> list[ResolvedEntity]:
    """Map a composition's people/projects to their singleton entity-note paths.

    Pure Python — the LLM never invents a path. ``is_new`` reflects whether the
    note already exists on disk so the agent knows to create it vs append a mention.
    """
    resolved: list[ResolvedEntity] = []
    seen: set[str] = set()
    for entity_type, attr, subfolder in _ENTITY_KINDS:
        for raw_name in getattr(result, attr):
            name = sanitize_note_name(raw_name, fallback="")
            if not name:
                continue
            path = f"{entities_folder}/{subfolder}/{name}.md"
            # Dedup case-insensitively so case variants of one name don't spawn
            # colliding hub notes (matches scan_entities' name.lower() dedup and
            # case-insensitive filesystems). Key on the full path, not the bare
            # name, so a person and a project sharing a name stay distinct.
            key = path.lower()
            if key in seen:
                continue
            seen.add(key)
            is_new = not Path(vault_path, *path.split("/")).exists()
            resolved.append(ResolvedEntity(name, entity_type, path, is_new))
    return resolved


def _entity_names(text: str) -> list[str]:
    """Canonical name (first `# ` H1) plus frontmatter `aliases` for one entity note."""
    frontmatter, body = split_frontmatter(text)
    names: list[str] = []
    h1 = _H1_RE.search(body)
    if h1:
        names.append(h1.group(1))
    names.extend(_fm_list(frontmatter, "aliases"))
    return [n.strip() for n in names if n.strip()]


def scan_entities(vault_path: str, entities_folder: str) -> dict[str, list[str]]:
    """Collect existing entity display names (H1 + aliases) per kind, deduped."""
    catalog: dict[str, list[str]] = {attr: [] for _, attr, _ in _ENTITY_KINDS}
    for _entity_type, attr, subfolder in _ENTITY_KINDS:
        folder = Path(vault_path, *entities_folder.split("/"), subfolder)
        if not folder.exists():
            continue
        names: list[str] = []
        seen: set[str] = set()
        for md in folder.glob("*.md"):
            try:
                text = md.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for name in _entity_names(text):
                key = name.lower()
                if key not in seen:
                    seen.add(key)
                    names.append(name)
        catalog[attr] = names
    return catalog


class EntityCatalog(_TTLCache[dict[str, list[str]]]):
    """TTL-bounded cache of existing People/Project names for dedup + normalization."""

    def __init__(
        self,
        vault_path: str,
        entities_folder: str,
        ttl_seconds: int,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(
            lambda: scan_entities(vault_path, entities_folder), ttl_seconds, time_fn
        )
