from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from src import link_extractor
from src.link_extractor import LinkExtractor


class StubSettings:
    url_allow_private_nets = False
    link_notes_folder = "Links"

    def get_allowed_domains(self) -> set[str]:
        return set()

    def get_blocked_domains(self) -> set[str]:
        return set()


def test_extract_urls_deduplicates_and_strips_punctuation():
    extractor = LinkExtractor(StubSettings())
    text = (
        "Check this https://example.com/page, and again https://example.com/page "
        "and https://another.org/test!"
    )

    urls = extractor.extract_urls(text)

    assert urls == ["https://example.com/page", "https://another.org/test"]


def test_slugify_normalizes_and_limits_length():
    extractor = LinkExtractor(StubSettings())
    slug = extractor._slugify("A Very Long Title!!! with symbols ### and many words to trim")

    assert slug.startswith("a-very-long-title-with-symbols-and-many-words-to-trim")
    assert len(slug) <= 60


# --- URL normalization + duplicate-note reuse + redirect guard ---

PUBLIC_IP = "93.184.215.14"


def _vault_settings(vault: Path):
    settings = StubSettings()
    settings.mcp_vault_path = str(vault)
    return settings


def _extractor(vault: Path, final_url: str | None = None) -> LinkExtractor:
    extractor = LinkExtractor(_vault_settings(vault))
    # Deterministic: no real DNS, no real browser.
    extractor._dns_cache["example.com"] = {PUBLIC_IP}
    extractor._extract_with_crawl4ai = AsyncMock(return_value=("A Title", "body text", final_url))
    return extractor


def test_normalize_url_strips_tracking_params_and_fragment():
    url = "https://Example.COM:443/a?utm_source=x&id=5&fbclid=y#section-2"

    assert link_extractor.normalize_url(url) == "https://example.com/a?id=5"


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com",
        "https://example.com/a/b?id=5&q=two%20words",
        "http://example.com:8080/x",
    ],
)
def test_normalize_url_leaves_clean_urls_unchanged(url):
    """Already-clean URLs must hash exactly as before, so old notes are still found."""
    assert link_extractor.normalize_url(url) == url


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://youtu.be/abc?si=XYZ", "https://youtu.be/abc"),
        ("https://www.youtube.com/watch?v=abc&si=XYZ", "https://www.youtube.com/watch?v=abc"),
    ],
)
def test_normalize_url_drops_share_tracking_on_known_hosts(url, expected):
    assert link_extractor.normalize_url(url) == expected


def test_normalize_url_keeps_hash_routes():
    """`#/route` and `#!` fragments address content in single-page apps."""
    assert link_extractor.normalize_url("https://app.example.com/#/settings") == "https://app.example.com/#/settings"


@pytest.mark.asyncio
async def test_extract_reuses_existing_note_for_same_url_on_a_later_day(tmp_path):
    extractor = _extractor(tmp_path)
    first = await extractor.extract("https://example.com/post")
    assert first.note_exists is False

    # Simulate the note having been written on an earlier day under another title.
    digest_suffix = first.note_path.rsplit("-", 1)[1]
    older = tmp_path / "Links" / "2026" / "05" / f"20260501-old-title-{digest_suffix}"
    older.parent.mkdir(parents=True)
    older.write_text(
        "---\ntype: link\ncanonical_url: https://example.com/post\n---\nsynopsis\n",
        encoding="utf-8",
    )

    again = await extractor.extract("https://example.com/post?utm_source=newsletter")

    assert again.note_exists is True
    assert again.note_path == f"Links/2026/05/20260501-old-title-{digest_suffix}"


@pytest.mark.asyncio
async def test_extract_ignores_hash_match_for_a_different_url(tmp_path):
    """An 8-char digest can collide; never merge two different URLs' notes."""
    extractor = _extractor(tmp_path)
    first = await extractor.extract("https://example.com/post")
    digest_suffix = first.note_path.rsplit("-", 1)[1]
    other = tmp_path / "Links" / "2026" / "05" / f"20260501-other-{digest_suffix}"
    other.parent.mkdir(parents=True)
    other.write_text(
        "---\ntype: link\ncanonical_url: https://unrelated.org/page\n---\n", encoding="utf-8"
    )

    again = await extractor.extract("https://example.com/post")

    assert again.note_exists is False
    assert again.note_path != f"Links/2026/05/20260501-other-{digest_suffix}"


@pytest.mark.asyncio
async def test_extract_discards_content_after_redirect_to_private_network(tmp_path):
    extractor = _extractor(tmp_path, final_url="http://169.254.169.254/latest/meta-data/")

    result = await extractor.extract("https://example.com/innocent")

    assert result.success is False
    assert result.extracted_text == ""
    assert "redirect" in (result.error or "").lower()


@pytest.mark.asyncio
async def test_extract_allows_redirect_to_public_host(tmp_path):
    extractor = _extractor(tmp_path, final_url="https://example.com/final")

    result = await extractor.extract("https://example.com/short")

    assert result.success is True
    assert result.extracted_text == "body text"


# --- review findings ---


@pytest.mark.asyncio
async def test_unresolvable_host_is_a_failed_extraction_not_an_exception(tmp_path, monkeypatch):
    """Raising here made the queue retry for ~6 minutes, then log raw text."""
    import socket

    extractor = LinkExtractor(_vault_settings(tmp_path))

    def boom(hostname):
        raise socket.gaierror("Name or service not known")

    monkeypatch.setattr(extractor, "_resolve_ips", boom)

    result = await extractor.extract("https://no-such-host.invalid/x")

    assert result.success is False
    assert "resolve" in (result.error or "").lower()


@pytest.mark.asyncio
async def test_invalid_port_is_a_failed_extraction_not_an_exception(tmp_path):
    extractor = LinkExtractor(_vault_settings(tmp_path))

    result = await extractor.extract("http://example.com:99999/")

    assert result.success is False


def test_extract_urls_keeps_balanced_parentheses():
    extractor = LinkExtractor(StubSettings())
    text = (
        "see https://en.wikipedia.org/wiki/Python_(programming_language) "
        "and (https://example.com/a)"
    )

    assert extractor.extract_urls(text) == [
        "https://en.wikipedia.org/wiki/Python_(programming_language)",
        "https://example.com/a",
    ]
