from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import re
import socket
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import ParseResult, parse_qsl, urlencode, urlparse, urlunparse

import structlog

from .utils import parse_frontmatter, slugify

if TYPE_CHECKING:
    from .config import Settings

logger = structlog.get_logger()

# Parentheses are allowed inside a URL (Wikipedia: `/wiki/Python_(language)`);
# `_trim_url` drops a trailing `)` only when it is unbalanced, e.g. "(see URL)".
URL_PATTERN = re.compile(r"https?://[^\s<>\[\]{}\"']+", re.IGNORECASE)
_TRAILING_PUNCT = ".,;:!?\"'"

# Query parameters that identify the click, not the page. Dropping them makes
# the same article shared from two places resolve to one link note.
_TRACKING_PARAMS = frozenset(
    {
        "fbclid", "gclid", "dclid", "gbraid", "wbraid", "msclkid", "yclid",
        "igshid", "mc_cid", "mc_eid", "_hsenc", "_hsmi", "mkt_tok",
    }
)
_TRACKING_PREFIXES = ("utm_",)
# `si` is share-tracking on these hosts but may be meaningful elsewhere.
_HOST_TRACKING_PARAMS = {
    "youtube.com": frozenset({"si", "feature"}),
    "youtu.be": frozenset({"si", "feature"}),
    "spotify.com": frozenset({"si"}),
}
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _trim_url(url: str) -> str:
    """Drop trailing sentence punctuation and unbalanced closing parentheses."""
    while True:
        trimmed = url.rstrip(_TRAILING_PUNCT)
        if trimmed.endswith(")") and trimmed.count(")") > trimmed.count("("):
            trimmed = trimmed[:-1]
        if trimmed == url:
            return url
        url = trimmed


def _host_tracking_params(hostname: str) -> frozenset[str]:
    for domain, params in _HOST_TRACKING_PARAMS.items():
        if hostname == domain or hostname.endswith(f".{domain}"):
            return params
    return frozenset()


def normalize_url(url: str) -> str:
    """Canonical form of a URL for de-duplicating link notes.

    Lowercases scheme and host, drops a default port, tracking parameters, and
    plain in-page fragments (``#/route`` and ``#!`` SPA routes are kept). A URL
    that needs none of that comes back byte-for-byte unchanged, so notes saved
    before normalization existed still hash to the same path.
    """
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        return url

    host = f"[{hostname}]" if ":" in hostname else hostname
    try:
        port = parsed.port
    except ValueError:  # out of range / not a number — extract() rejects it
        return url
    netloc = host if port is None or port == _DEFAULT_PORTS.get(scheme) else f"{host}:{port}"

    query = parsed.query
    if query:
        host_params = _host_tracking_params(hostname)
        pairs = parse_qsl(query, keep_blank_values=True)
        kept = [
            (key, value)
            for key, value in pairs
            if key.lower() not in _TRACKING_PARAMS
            and not key.lower().startswith(_TRACKING_PREFIXES)
            and key.lower() not in host_params
        ]
        # Re-encode only when something was removed, so untouched queries keep
        # their original encoding (and therefore their hash).
        if len(kept) != len(pairs):
            query = urlencode(kept)

    fragment = parsed.fragment if parsed.fragment.startswith(("/", "!")) else ""
    return urlunparse((scheme, netloc, parsed.path, parsed.params, query, fragment))


@dataclass
class LinkExtractionResult:
    url: str
    canonical_url: str
    title: str
    extracted_text: str
    captured_at: str
    domain: str
    note_path: str
    success: bool
    error: str | None = None
    # True when a note for this URL already exists (captured on an earlier
    # day); ``note_path`` then points at it so the agent updates, not duplicates.
    note_exists: bool = False


class LinkExtractor:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._blocked_domains = settings.get_blocked_domains()
        self._allowed_domains = settings.get_allowed_domains()
        self._dns_cache: dict[str, set[str]] = {}

    def extract_urls(self, text: str) -> list[str]:
        seen: set[str] = set()
        urls: list[str] = []
        for match in URL_PATTERN.findall(text):
            url = _trim_url(match)
            if url not in seen:
                seen.add(url)
                urls.append(url)
        return urls

    async def extract(self, url: str) -> LinkExtractionResult:
        parsed = urlparse(url)
        domain = (parsed.hostname or "").lower()
        canonical_url = normalize_url(url)
        captured_at = datetime.now(tz=timezone.utc).isoformat()

        try:
            allowed, error = await self._is_allowed_url(parsed)
        except Exception as exc:
            allowed, error = False, f"Invalid link: {exc}"
        if not allowed:
            return self._make_result(
                url, canonical_url, domain, captured_at,
                success=False, error=error,
            )

        try:
            title, text, final_url = await self._extract_with_crawl4ai(canonical_url)
        except Exception as exc:
            return self._make_result(
                url, canonical_url, domain, captured_at,
                success=False, error=f"Extraction failed: {exc}",
            )

        # The pre-flight check only vetted the first hop; the browser follows
        # redirects. The request has already happened by now, but content from a
        # private address must not land in the vault (or in the LLM's context).
        if final_url and urlparse(final_url).hostname != parsed.hostname:
            allowed, error = await self._is_allowed_url(urlparse(final_url))
            if not allowed:
                logger.warning(
                    "Discarded link content after a disallowed redirect",
                    url=url,
                    final_url=final_url,
                    reason=error,
                )
                return self._make_result(
                    url, canonical_url, domain, captured_at,
                    success=False,
                    error=f"Link redirected to a disallowed address ({error})",
                )

        return self._make_result(
            url, canonical_url, domain, captured_at,
            success=True, title=title, extracted_text=text,
        )

    def _make_result(
        self,
        url: str,
        canonical_url: str,
        domain: str,
        captured_at: str,
        *,
        success: bool,
        title: str | None = None,
        extracted_text: str = "",
        error: str | None = None,
    ) -> LinkExtractionResult:
        existing = self._find_existing_note(canonical_url)
        return LinkExtractionResult(
            url=url,
            canonical_url=canonical_url,
            title=title or domain or "link",
            extracted_text=extracted_text,
            captured_at=captured_at,
            domain=domain,
            note_path=existing
            or self._build_note_path(domain, captured_at, canonical_url, title),
            success=success,
            error=error,
            note_exists=existing is not None,
        )

    async def _is_allowed_url(self, parsed: ParseResult) -> tuple[bool, str | None]:
        if parsed.scheme not in {"http", "https"}:
            return False, "Only http/https links are supported"

        if not parsed.hostname:
            return False, "Invalid URL hostname"

        try:
            parsed.port
        except ValueError:
            return False, "Invalid port"

        hostname = parsed.hostname.lower()

        if self._matches_domain_list(hostname, self._blocked_domains):
            return False, "Domain is blocked"

        if self._allowed_domains and not self._matches_domain_list(hostname, self._allowed_domains):
            return False, "Domain is not in allowed list"

        if self.settings.url_allow_private_nets:
            return True, None

        if hostname in self._dns_cache:
            resolved_ips = self._dns_cache[hostname]
        else:
            try:
                resolved_ips = await asyncio.to_thread(self._resolve_ips, hostname)
            except (OSError, UnicodeError):  # socket.gaierror is an OSError
                return False, "Could not resolve host"
            if not resolved_ips:
                return False, "Could not resolve host"
            self._dns_cache[hostname] = resolved_ips

        for ip in resolved_ips:
            if self._is_private_or_local_ip(ip):
                return False, "URL points to a private or local network"

        return True, None

    def _resolve_ips(self, hostname: str) -> set[str]:
        addresses: set[str] = set()
        for entry in socket.getaddrinfo(hostname, None):
            sockaddr = entry[4]
            if sockaddr:
                addresses.add(sockaddr[0])
        return addresses

    def _matches_domain_list(self, hostname: str, domains: set[str]) -> bool:
        for domain in domains:
            if hostname == domain or hostname.endswith(f".{domain}"):
                return True
        return False

    def _is_private_or_local_ip(self, raw_ip: str) -> bool:
        ip = ipaddress.ip_address(raw_ip)
        return (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
        )

    async def _extract_with_crawl4ai(self, url: str) -> tuple[str, str, str | None]:
        """Fetch ``url``; return ``(title, text, final_url_after_redirects)``."""
        try:
            from crawl4ai import AsyncWebCrawler
        except ImportError as exc:
            raise RuntimeError(
                "Crawl4AI is not installed in this environment"
            ) from exc

        async with AsyncWebCrawler() as crawler:
            result = await crawler.arun(
                url=url,
                page_timeout=self.settings.url_fetch_timeout_seconds * 1000,
            )

        success = bool(getattr(result, "success", False))
        if not success:
            error_message = getattr(result, "error_message", "unknown error")
            raise RuntimeError(str(error_message))

        title = self._pick_first_text(
            self._extract_nested(result, "metadata", "title"),
            getattr(result, "title", None),
            urlparse(url).hostname,
            "untitled",
        )
        extracted_text = self._pick_first_text(
            getattr(result, "markdown", None),
            getattr(result, "cleaned_html", None),
            getattr(result, "html", None),
            getattr(result, "extracted_content", None),
            "",
        )

        clipped_text = extracted_text[: self.settings.url_fetch_max_chars]
        if not clipped_text.strip():
            raise RuntimeError("No extractable text content")

        return title, clipped_text, getattr(result, "redirected_url", None)

    def _extract_nested(self, obj: object, attr: str, key: str) -> str | None:
        nested = getattr(obj, attr, None)
        if isinstance(nested, dict):
            value = nested.get(key)
            return str(value) if value else None
        return None

    def _pick_first_text(self, *values: object) -> str:
        for value in values:
            if value is None:
                continue
            text = str(value).strip()
            if text:
                return text
        return ""

    @staticmethod
    def _url_digest(canonical_url: str) -> str:
        return hashlib.sha1(canonical_url.encode("utf-8")).hexdigest()[:8]

    def _find_existing_note(self, canonical_url: str) -> str | None:
        """Vault-relative path of an earlier note for this URL, if any.

        Note filenames end in ``-{digest}.md`` regardless of capture date or
        title. Eight hex chars can collide, so a candidate only counts when its
        frontmatter URL (if it has one) normalizes to the same canonical URL.
        """
        root = Path(self.settings.mcp_vault_path)
        folder = root.joinpath(*self.settings.link_notes_folder.split("/"))
        if not folder.is_dir():
            return None
        pattern = f"*-{self._url_digest(canonical_url)}.md"
        for candidate in sorted(folder.rglob(pattern)):
            try:
                text = candidate.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            frontmatter = parse_frontmatter(text)
            recorded = [
                str(frontmatter[key])
                for key in ("canonical_url", "url")
                if frontmatter.get(key)
            ]
            if recorded and canonical_url not in {normalize_url(u) for u in recorded}:
                continue
            return candidate.relative_to(root).as_posix()
        return None

    def _build_note_path(
        self,
        domain: str,
        captured_at: str,
        canonical_url: str,
        title: str | None = None,
    ) -> str:
        now = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
        slug_seed = title or domain or canonical_url
        slug = self._slugify(slug_seed)
        digest = self._url_digest(canonical_url)
        file_name = f"{now.year}{now.month:02d}{now.day:02d}-{slug}-{digest}.md"
        return f"{self.settings.link_notes_folder}/{now.year}/{now.month:02d}/{file_name}"

    def _slugify(self, text: str) -> str:
        return slugify(text, fallback="link")
