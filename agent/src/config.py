from __future__ import annotations

import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Azure OpenAI
    azure_openai_endpoint: str
    azure_openai_api_key: str
    azure_openai_deployment: str = "gpt-5.6-terra"
    azure_openai_transcription_deployment: str = "whisper-1"
    # Audio transcription only. Azure's v1 API serves chat/vision but its
    # /audio/transcriptions route does not resolve Whisper deployments (they
    # 404 as DeploymentNotFound), so that one call keeps the dated api-version
    # and the deployment-scoped legacy URL. Everything else uses v1.
    azure_openai_api_version: str = "2025-04-01-preview"

    # Telegram. Authorize by numeric user ID (stable) when set; usernames are a
    # fallback only, since a username can be changed and re-claimed by someone
    # else. When IDs are configured, usernames are ignored. /status shows your ID.
    telegram_bot_token: str
    telegram_authorized_user_ids: str = ""  # comma-separated numeric IDs
    telegram_authorized_users: str = ""  # comma-separated usernames (fallback)

    # Optional evening Telegram recap, private chat with one authorized user only.
    briefing_user_id: int = 0
    briefing_time: str = "19:00"

    # When Telegram supplies a duration, long recordings are meetings. A
    # caption starting with #meeting or #riunione always forces that mode.
    meeting_min_seconds: int = Field(default=300, ge=0)

    # MCP
    mcp_vault_path: str = "/vault"

    # Agent
    system_prompt_path: str = "/app/system_prompt.md"
    llm_max_tokens: int = 4096
    log_level: str = "INFO"
    # Persistent conversation memory (kept off the synced vault on purpose).
    checkpointer_db_path: str = "/data/checkpoints.sqlite"
    # Conversation scope: a session rolls after this idle gap or on a local date
    # change; the token ceiling is a backstop enforced by the trim middleware.
    conversation_idle_minutes: int = 30
    conversation_max_tokens: int = 60000

    # Durable capture queue (SQLite). Kept off the synced vault, like the checkpointer.
    capture_queue_db_path: str = "/data/captures.sqlite"
    # reasoning_effort sent with the per-capture compose call. "low" keeps it fast
    # on reasoning deployments; set empty for deployments that reject the parameter.
    compose_reasoning_effort: str = "low"

    # Capture enrichment master switch. On: one compose call writes the bullet AND
    # yields tags + the people/projects/tasks consumed by the two flags below.
    # Off: text captures are stored verbatim with no model call (photos are
    # still described, without metadata).
    enrichment_enabled: bool = True
    taxonomy_scan_limit: int = 60
    taxonomy_cache_ttl_seconds: int = 1800
    enrichment_min_chars: int = 12

    # Entity linking (people/projects → hub notes; topics fold into tags)
    entity_linking_enabled: bool = True
    entities_folder: str = "Entities"
    entity_cache_ttl_seconds: int = 1800

    # Task extraction (daily `## ✅ Tasks` section + central MOC)
    task_extraction_enabled: bool = True
    tasks_moc_path: str = "Tasks/Tasks.md"

    # Smart vault search (structured retrieval tool)
    smart_search_max_results: int = 5
    # Accepted for old .env files only. The SQLite index has no scan cap.
    smart_search_scan_limit: int = 5000

    # URL extraction
    url_extraction_enabled: bool = True
    url_extractor_backend: str = "crawl4ai"
    url_extraction_max_urls_per_message: int = 3
    url_fetch_timeout_seconds: int = 25
    url_fetch_max_chars: int = 12000
    url_allow_private_nets: bool = False
    url_allowed_domains: str = ""
    url_blocked_domains: str = ""
    link_notes_folder: str = "Links"
    attachments_folder: str = "Attachments"

    # Timezone
    user_timezone: str = "UTC"

    # Health server
    health_port: int = 8080

    @field_validator("telegram_authorized_user_ids", mode="after")
    @classmethod
    def validate_authorized_user_ids(cls, v: str) -> str:
        for part in (p.strip() for p in v.split(",")):
            if part and not part.lstrip("-").isdigit():
                raise ValueError(
                    "TELEGRAM_AUTHORIZED_USER_IDS must be comma-separated numeric "
                    f"Telegram user IDs (got {part!r})"
                )
        return v

    @field_validator("compose_reasoning_effort", mode="after")
    @classmethod
    def normalize_reasoning_effort(cls, v: str) -> str:
        return v.strip().lower()

    @model_validator(mode="after")
    def validate_authorization(self) -> Settings:
        if not self.get_authorized_user_ids() and not self.get_authorized_users():
            raise ValueError(
                "Set TELEGRAM_AUTHORIZED_USER_IDS (recommended) or "
                "TELEGRAM_AUTHORIZED_USERS — otherwise nobody can use the bot"
            )
        return self

    @field_validator("briefing_time")
    @classmethod
    def validate_briefing_time(cls, value: str) -> str:
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
            raise ValueError("BRIEFING_TIME must be HH:MM in local time")
        return value

    @model_validator(mode="after")
    def validate_briefing_user(self) -> Settings:
        uid = self.briefing_user_id
        if uid and (uid < 0 or uid not in self.get_authorized_user_ids()):
            raise ValueError("BRIEFING_USER_ID must be an authorized, positive numeric user ID")
        return self

    @field_validator("user_timezone", mode="after")
    @classmethod
    def validate_timezone(cls, v: str) -> str:
        normalized = v.strip()
        if normalized.upper() == "UTC":
            return "UTC"
        try:
            ZoneInfo(normalized)
        except (ZoneInfoNotFoundError, KeyError):
            raise ValueError(
                f"Invalid USER_TIMEZONE: {normalized!r}. "
                "Use IANA timezone names (e.g. 'Europe/Rome', 'UTC')."
            )
        return normalized

    @field_validator("url_extractor_backend", mode="after")
    @classmethod
    def validate_url_extractor_backend(cls, v: str) -> str:
        allowed = {"crawl4ai"}
        normalized = v.strip().lower()
        if normalized not in allowed:
            raise ValueError("URL_EXTRACTOR_BACKEND must be one of: crawl4ai")
        return normalized

    @field_validator(
        "link_notes_folder",
        "attachments_folder",
        "entities_folder",
        "tasks_moc_path",
        mode="after",
    )
    @classmethod
    def validate_vault_relative_folder(cls, v: str) -> str:
        normalized = v.strip().replace("\\", "/").strip("/")
        if not normalized:
            raise ValueError("Folder path cannot be empty")
        parts = [part for part in normalized.split("/") if part]
        if any(part == ".." for part in parts):
            raise ValueError("Folder path cannot contain '..'")
        return "/".join(parts)

    @field_validator(
        "url_extraction_max_urls_per_message",
        "url_fetch_timeout_seconds",
        "url_fetch_max_chars",
        "taxonomy_scan_limit",
        "taxonomy_cache_ttl_seconds",
        "entity_cache_ttl_seconds",
        "smart_search_max_results",
        "smart_search_scan_limit",
        "conversation_idle_minutes",
        "conversation_max_tokens",
        mode="after",
    )
    @classmethod
    def validate_positive_ints(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("Value must be a positive integer")
        return v

    @property
    def azure_v1_base_url(self) -> str:
        """Azure OpenAI v1 API base URL.

        The v1 API is served by the stock OpenAI client (not ``AzureOpenAI``):
        the resource endpoint becomes ``base_url`` with ``/openai/v1`` appended,
        and no ``api-version`` query parameter is required.
        """
        return f"{self.azure_openai_endpoint.rstrip('/')}/openai/v1/"

    def get_authorized_user_ids(self) -> set[int]:
        """Parse comma-separated numeric Telegram user IDs into a set."""
        return {
            int(part.strip())
            for part in self.telegram_authorized_user_ids.split(",")
            if part.strip()
        }

    def get_authorized_users(self) -> set[str]:
        """Parse comma-separated usernames into a normalized set."""
        return {
            u.strip().lower().lstrip("@")
            for u in self.telegram_authorized_users.split(",")
            if u.strip()
        }

    def get_allowed_domains(self) -> set[str]:
        return {
            d.strip().lower()
            for d in self.url_allowed_domains.split(",")
            if d.strip()
        }

    def get_blocked_domains(self) -> set[str]:
        return {
            d.strip().lower()
            for d in self.url_blocked_domains.split(",")
            if d.strip()
        }

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}
