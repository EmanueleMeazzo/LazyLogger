from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from src import vault
from src.enrichment import ResolvedEntity
from src.utils import parse_frontmatter

# 09:15 UTC == 10:15 in Rome; every test pins the timezone so paths are stable.
SENT = datetime(2026, 11, 28, 9, 15, tzinfo=timezone.utc)
DAILY = "2026/11/20261128.md"


@pytest.fixture(autouse=True)
def _rome_tz():
    with patch.dict("os.environ", {"USER_TIMEZONE": "Europe/Rome"}):
        yield


def _read(root: Path, rel: str) -> str:
    return (root / rel).read_text(encoding="utf-8")


# --- append_to_section -------------------------------------------------------

NOTE = """---
type: daily
---

# Day

## ✍️ Notes
- first

## 🔗 Links
- a link
"""


def test_append_to_section_inserts_at_the_end_of_that_section():
    out = vault.append_to_section(NOTE, vault.SECTION_NOTES, ["- second"])

    assert "- first\n- second\n\n## 🔗 Links\n- a link\n" in out


def test_append_to_section_is_idempotent():
    once = vault.append_to_section(NOTE, vault.SECTION_NOTES, ["- second"])
    twice = vault.append_to_section(once, vault.SECTION_NOTES, ["- second"])

    assert twice == once


def test_append_to_section_into_the_last_section():
    out = vault.append_to_section(NOTE, vault.SECTION_LINKS, ["- another"])

    assert out.endswith("- a link\n- another\n")


def test_append_to_section_matches_headings_without_emoji():
    """Older notes may say `## Notes`; don't spawn a second Notes section."""
    text = "# Day\n\n## Notes\n- old\n"

    out = vault.append_to_section(text, vault.SECTION_NOTES, ["- new"])

    assert out == "# Day\n\n## Notes\n- old\n- new\n"


def test_append_to_section_creates_a_missing_section_at_the_end():
    out = vault.append_to_section("# Day\n", vault.SECTION_TASKS, ["- [ ] do it"])

    assert out == "# Day\n\n## ✅ Tasks\n- [ ] do it\n"


def test_append_to_section_keeps_subheadings_inside_the_section():
    text = "## ✍️ Notes\n- a\n### Sub\n- b\n## 🔗 Links\n"

    out = vault.append_to_section(text, vault.SECTION_NOTES, ["- c"])

    assert out == "## ✍️ Notes\n- a\n### Sub\n- b\n- c\n## 🔗 Links\n"


def test_append_to_section_into_an_empty_heading():
    text = "## ✍️ Notes\n## 🔗 Links\n"

    out = vault.append_to_section(text, vault.SECTION_NOTES, ["- a"])

    assert out == "## ✍️ Notes\n- a\n## 🔗 Links\n"


def test_append_to_section_keeps_multiline_entries_together():
    """A bullet with sub-lines is one entry: skip it only if the whole block exists."""
    first = vault.append_to_section(NOTE, vault.SECTION_NOTES, ["- x", "  - detail"])
    again = vault.append_to_section(first, vault.SECTION_NOTES, ["- y", "  - detail"])

    assert "- x\n  - detail\n- y\n  - detail\n" in again


# --- merge_frontmatter_list --------------------------------------------------


def test_merge_frontmatter_list_extends_an_inline_list_case_insensitively():
    text = "---\ntype: daily\ntags: [daily]\n---\nbody\n"

    out = vault.merge_frontmatter_list(text, "tags", ["work", "Daily"])

    assert out == "---\ntype: daily\ntags: [daily, work]\n---\nbody\n"


def test_merge_frontmatter_list_extends_a_block_list():
    text = "---\ntags:\n  - daily\ntype: daily\n---\nbody\n"

    out = vault.merge_frontmatter_list(text, "tags", ["work"])

    assert out == "---\ntags:\n  - daily\n  - work\ntype: daily\n---\nbody\n"


def test_merge_frontmatter_list_adds_a_missing_key():
    text = "---\ntype: daily\n---\nbody\n"

    out = vault.merge_frontmatter_list(text, "people", ["Sara Rossi"])

    assert parse_frontmatter(out)["people"] == ["Sara Rossi"]
    assert out.startswith("---\ntype: daily\n")
    assert out.endswith("---\nbody\n")


def test_merge_frontmatter_list_creates_frontmatter_when_absent():
    out = vault.merge_frontmatter_list("# Note\n", "tags", ["x"])

    assert parse_frontmatter(out) == {"tags": ["x"]}
    assert out.endswith("# Note\n")


def test_merge_frontmatter_list_fills_an_empty_inline_list():
    text = "---\naliases: []\n---\n"

    out = vault.merge_frontmatter_list(text, "aliases", ["Sara"])

    assert parse_frontmatter(out)["aliases"] == ["Sara"]


def test_merge_frontmatter_list_upgrades_a_scalar_to_a_list():
    text = "---\ntags: daily\n---\n"

    out = vault.merge_frontmatter_list(text, "tags", ["work"])

    assert parse_frontmatter(out)["tags"] == ["daily", "work"]


def test_merge_frontmatter_list_quotes_values_that_need_it():
    text = "---\nprojects: [Atlas]\n---\n"

    out = vault.merge_frontmatter_list(text, "projects", ["R&D: phase 2, part 1"])

    assert parse_frontmatter(out)["projects"] == ["Atlas", "R&D: phase 2, part 1"]


def test_merge_frontmatter_list_leaves_other_keys_byte_identical():
    text = "---\ncreated: 2026-11-28T10:15:00+01:00\ntitle: 'A: b'\ntags: [x]\n---\n"

    out = vault.merge_frontmatter_list(text, "tags", ["y"])

    assert out.startswith("---\ncreated: 2026-11-28T10:15:00+01:00\ntitle: 'A: b'\n")


def test_merge_frontmatter_list_noop_when_nothing_new():
    text = "---\ntags: [a, b]\n---\n"

    assert vault.merge_frontmatter_list(text, "tags", ["A"]) == text


# --- render_frontmatter / daily template -------------------------------------


def test_render_frontmatter_round_trips_through_yaml():
    fields = {
        "type": "link",
        "created": "2026-11-28T10:15:00+01:00",
        "title": 'He said: "hi" #1',
        "tags": ["link", "ai"],
        "aliases": [],
    }

    block = vault.render_frontmatter(fields)

    assert block.startswith("---\n") and block.endswith("---\n")
    loaded = yaml.safe_load(block.strip().strip("-"))
    assert loaded["title"] == 'He said: "hi" #1'
    assert loaded["tags"] == ["link", "ai"]
    assert loaded["aliases"] == []
    # Timestamps stay unquoted so Obsidian treats them as dates.
    assert "created: 2026-11-28T10:15:00+01:00\n" in block


def test_render_daily_note_matches_the_template():
    text = vault.render_daily_note(SENT)

    fm = parse_frontmatter(text)
    assert fm["type"] == "daily"
    assert fm["source"] == "telegram"
    assert str(fm["date"]) == "2026-11-28"
    assert fm["day"] == "Saturday"
    assert fm["tags"] == ["daily"]
    assert "# 🌿 Daily Note — 2026-11-28 (Saturday)" in text
    positions = [text.index(h) for h in vault.DAILY_SECTIONS]
    assert positions == sorted(positions)
    # The template's empty `- [ ]` placeholder would count as a real open task.
    assert "- [ ]" not in text


def test_daily_sections_match_the_system_prompt_template():
    """The agent still creates daily notes for /today and explicit requests."""
    prompt = (Path(__file__).resolve().parent.parent / "system_prompt.md").read_text(
        encoding="utf-8"
    )
    for heading in (*vault.DAILY_SECTIONS, vault.SECTION_OPEN, vault.SECTION_MENTIONS):
        assert heading in prompt


# --- Vault (filesystem) -------------------------------------------------------


def test_ensure_daily_note_creates_once(tmp_path):
    v = vault.Vault(tmp_path)

    rel = v.ensure_daily_note(SENT)
    (tmp_path / rel).write_text("custom", encoding="utf-8")
    again = v.ensure_daily_note(SENT)

    assert rel == again == DAILY
    assert _read(tmp_path, rel) == "custom"


def test_writes_use_unix_newlines(tmp_path):
    v = vault.Vault(tmp_path)
    rel = v.ensure_daily_note(SENT)

    assert b"\r\n" not in (tmp_path / rel).read_bytes()


def test_paths_outside_the_vault_are_rejected(tmp_path):
    v = vault.Vault(tmp_path / "vault")

    with pytest.raises(ValueError):
        v.write("../escape.md", "x")


def test_add_entity_mention_creates_a_new_hub_note(tmp_path):
    v = vault.Vault(tmp_path)
    entity = ResolvedEntity("Sara Rossi", "person", "Entities/People/Sara Rossi.md", True)

    v.add_entity_mention(entity, SENT, "Met about Atlas")

    text = _read(tmp_path, entity.path)
    fm = parse_frontmatter(text)
    assert fm["type"] == "entity"
    assert fm["entity_type"] == "person"
    assert fm["aliases"] == []
    assert "# Sara Rossi\n" in text
    assert "## Mentions\n- [[20261128]] — Met about Atlas\n" in text


def test_add_entity_mention_appends_once_to_an_existing_note(tmp_path):
    v = vault.Vault(tmp_path)
    entity = ResolvedEntity("Sara", "person", "Entities/People/Sara.md", True)
    v.add_entity_mention(entity, SENT, "first")
    existing = ResolvedEntity("Sara", "person", "Entities/People/Sara.md", False)

    v.add_entity_mention(existing, SENT, "second")
    v.add_entity_mention(existing, SENT, "second")

    text = _read(tmp_path, entity.path)
    assert text.count("- [[20261128]] — second") == 1
    assert "- [[20261128]] — first\n- [[20261128]] — second\n" in text


def test_add_task_writes_daily_and_moc_once(tmp_path):
    v = vault.Vault(tmp_path)

    v.add_task("Send Sara the deck", SENT, "Tasks/Tasks.md")
    v.add_task("send sara the deck", SENT, "Tasks/Tasks.md")

    daily = _read(tmp_path, DAILY)
    moc = _read(tmp_path, "Tasks/Tasks.md")
    assert daily.count("Send Sara the deck") == 1
    assert "## ✅ Tasks\n- [ ] Send Sara the deck  (from [[20261128]])" in daily
    assert moc.startswith("# Tasks\n")
    assert "## Open\n- [ ] Send Sara the deck — [[20261128]]\n" in moc
    assert moc.lower().count("send sara the deck") == 1


def test_add_task_reopens_a_task_that_was_completed_before(tmp_path):
    """Recurring to-dos ("buy milk") must reappear under Open, not be swallowed."""
    v = vault.Vault(tmp_path)
    (tmp_path / "Tasks").mkdir()
    (tmp_path / "Tasks/Tasks.md").write_text(
        "# Tasks\n\n## Open\n- [x] Buy milk — [[20261101]]\n", encoding="utf-8"
    )

    v.add_task("Buy milk", SENT, "Tasks/Tasks.md")

    moc = _read(tmp_path, "Tasks/Tasks.md")
    assert "- [x] Buy milk — [[20261101]]" in moc
    assert "- [ ] Buy milk — [[20261128]]" in moc


def test_save_link_note_creates_a_full_note(tmp_path):
    v = vault.Vault(tmp_path)
    rel = "Links/2026/11/20261128-a-post-1234abcd.md"

    created = v.save_link_note(
        rel,
        fields={
            "url": "https://example.com/post?utm_source=x",
            "canonical_url": "https://example.com/post",
            "domain": "example.com",
        },
        title="A Post",
        summary="What the post says.",
        synopsis=["point one", "point two"],
        tags=["ai"],
        dt=SENT,
        comment="for Atlas",
    )

    text = _read(tmp_path, rel)
    fm = parse_frontmatter(text)
    assert created is True
    assert fm["type"] == "link"
    assert fm["title"] == "A Post"
    assert fm["tags"] == ["link", "ai"]
    assert fm["canonical_url"] == "https://example.com/post"
    assert "# A Post\n\nWhat the post says.\n\n- point one\n- point two\n" in text
    assert "## Captures\n- [[20261128]] — for Atlas\n" in text


def test_save_link_note_updates_an_existing_note_in_place(tmp_path):
    v = vault.Vault(tmp_path)
    rel = "Links/2026/05/20260501-a-post-1234abcd.md"
    original = (
        "---\ntype: link\ncreated: 2026-05-01T09:00:00+02:00\ntags: [link, ai]\n---\n"
        "# A Post\n\n- old synopsis\n"
    )
    (tmp_path / "Links/2026/05").mkdir(parents=True)
    (tmp_path / rel).write_text(original, encoding="utf-8")

    created = v.save_link_note(
        rel,
        fields={"url": "u", "canonical_url": "u", "domain": "d"},
        title="New Title",
        summary="new summary",
        synopsis=["new point"],
        tags=["research"],
        dt=SENT,
        comment="",
    )

    text = _read(tmp_path, rel)
    assert created is False
    assert "created: 2026-05-01T09:00:00+02:00" in text
    assert parse_frontmatter(text)["tags"] == ["link", "ai", "research"]
    assert "- old synopsis" in text
    assert "new point" not in text
    assert "## Captures\n- [[20261128]]\n" in text


# --- review findings ---


def test_merge_frontmatter_list_fills_an_empty_frontmatter_block():
    """Obsidian leaves `---\n---` behind when all properties are removed."""
    out = vault.merge_frontmatter_list("---\n---\n# Note\n", "tags", ["x"])

    assert out.count("---") == 2
    assert parse_frontmatter(out) == {"tags": ["x"]}
    assert out.endswith("# Note\n")


def test_merge_frontmatter_list_leaves_a_multiline_inline_list_alone():
    """Rewriting only the first line of `[a,\n  b]` would leave invalid YAML."""
    text = "---\ntags: [a,\n  b]\n---\nbody\n"

    assert vault.merge_frontmatter_list(text, "tags", ["c"]) == text


def test_append_to_section_can_skip_deduplication():
    """Two genuinely separate captures may produce the same line."""
    text = "## ✍️ Notes\n- [10:15] buy milk\n"

    out = vault.append_to_section(text, vault.SECTION_NOTES, ["- [10:15] buy milk"], dedupe=False)

    assert out.count("buy milk") == 2


def test_appending_keeps_crlf_line_endings(tmp_path):
    v = vault.Vault(tmp_path)
    (tmp_path / "note.md").write_bytes(b"## \xe2\x9c\x8d\xef\xb8\x8f Notes\r\n- a\r\n")

    v.append("note.md", vault.SECTION_NOTES, ["- b"])

    assert (tmp_path / "note.md").read_bytes() == "## ✍️ Notes\r\n- a\r\n- b\r\n".encode()


def test_appending_preserves_undecodable_bytes(tmp_path):
    v = vault.Vault(tmp_path)
    (tmp_path / "note.md").write_bytes(b"## Notes\n- caf\xe9\n")

    v.append("note.md", vault.SECTION_NOTES, ["- b"])

    assert (tmp_path / "note.md").read_bytes() == b"## Notes\n- caf\xe9\n- b\n"
