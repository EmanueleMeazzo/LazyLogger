import os
from unittest.mock import patch

import pytest

from src.config import Settings


class TestSettings:
    BASE_ENV = {
        "AZURE_OPENAI_ENDPOINT": "https://test.openai.azure.com/",
        "AZURE_OPENAI_API_KEY": "test-key",
        "TELEGRAM_BOT_TOKEN": "test-token",
    }

    def test_requires_user_ids_or_usernames(self):
        """With neither allowlist set, nobody could use the bot — fail at startup."""
        with patch.dict(os.environ, self.BASE_ENV, clear=True):
            with pytest.raises(ValueError, match="TELEGRAM_AUTHORIZED_USER_IDS"):
                Settings(_env_file=None)

    def test_user_ids_alone_are_enough(self):
        env = {**self.BASE_ENV, "TELEGRAM_AUTHORIZED_USER_IDS": "123, 456"}
        with patch.dict(os.environ, env, clear=True):
            s = Settings(_env_file=None)
            assert s.get_authorized_user_ids() == {123, 456}
            assert s.get_authorized_users() == set()

    def test_user_ids_must_be_numeric(self):
        env = {**self.BASE_ENV, "TELEGRAM_AUTHORIZED_USER_IDS": "123,alice"}
        with patch.dict(os.environ, env, clear=True):
            with pytest.raises(ValueError, match="numeric"):
                Settings(_env_file=None)

    def test_get_authorized_users_parses_and_normalizes(self):
        """get_authorized_users strips @, lowercases, and splits."""
        env = {
            "AZURE_OPENAI_ENDPOINT": "https://test.openai.azure.com/",
            "AZURE_OPENAI_API_KEY": "test-key",
            "TELEGRAM_BOT_TOKEN": "test-token",
            "TELEGRAM_AUTHORIZED_USERS": "@Alice, Bob, @CHARLIE",
        }
        for k, v in env.items():
            os.environ[k] = v
        try:
            s = Settings(_env_file=None)
            assert s.get_authorized_users() == {"alice", "bob", "charlie"}
        finally:
            for k in env:
                os.environ.pop(k, None)

    def test_defaults(self):
        """Verify in-code default values in a clean environment.

        Uses ``clear=True`` so that ambient OS environment variables (e.g. a
        developer's exported ``AZURE_OPENAI_DEPLOYMENT``) cannot leak in and
        shadow the field defaults this test is asserting. ``_env_file=None``
        additionally keeps the repo ``.env`` out of the picture.
        """
        env = {
            "AZURE_OPENAI_ENDPOINT": "https://test.openai.azure.com/",
            "AZURE_OPENAI_API_KEY": "test-key",
            "TELEGRAM_BOT_TOKEN": "test-token",
            "TELEGRAM_AUTHORIZED_USERS": "alice",
        }
        with patch.dict(os.environ, env, clear=True):
            s = Settings(_env_file=None)
            assert s.azure_openai_deployment == "gpt-5.6-terra"
            assert s.azure_openai_transcription_deployment == "whisper-1"
            assert s.azure_openai_api_version == "2025-04-01-preview"
            assert s.llm_max_tokens == 4096
            assert s.conversation_idle_minutes == 30
            assert s.conversation_max_tokens == 60000
            assert s.health_port == 8080
            assert s.url_extraction_enabled is True
            assert s.url_extractor_backend == "crawl4ai"
            assert s.url_extraction_max_urls_per_message == 3
            assert s.attachments_folder == "Attachments"
            assert s.get_authorized_users() == {"alice"}
            assert s.get_authorized_user_ids() == set()

    def test_capture_pipeline_defaults(self):
        env = {**self.BASE_ENV, "TELEGRAM_AUTHORIZED_USERS": "alice"}
        with patch.dict(os.environ, env, clear=True):
            s = Settings(_env_file=None)
            # Next to the checkpointer on the agent-data volume, off the synced vault.
            assert s.capture_queue_db_path == "/data/captures.sqlite"
            assert s.compose_reasoning_effort == "low"

    def test_compose_reasoning_effort_can_be_disabled(self):
        """Deployments that reject the parameter need a way to not send it."""
        env = {
            **self.BASE_ENV,
            "TELEGRAM_AUTHORIZED_USERS": "alice",
            "COMPOSE_REASONING_EFFORT": " ",
        }
        with patch.dict(os.environ, env, clear=True):
            assert Settings(_env_file=None).compose_reasoning_effort == ""

    def test_smart_search_defaults(self):
        env = {
            "AZURE_OPENAI_ENDPOINT": "https://test.openai.azure.com/",
            "AZURE_OPENAI_API_KEY": "test-key",
            "TELEGRAM_BOT_TOKEN": "test-token",
            "TELEGRAM_AUTHORIZED_USERS": "alice",
        }
        with patch.dict(os.environ, env, clear=True):
            s = Settings(_env_file=None)
            assert s.smart_search_max_results == 5
            assert s.smart_search_scan_limit == 5000

    def test_smart_search_max_results_must_be_positive(self):
        env = {
            "AZURE_OPENAI_ENDPOINT": "https://test.openai.azure.com/",
            "AZURE_OPENAI_API_KEY": "test-key",
            "TELEGRAM_BOT_TOKEN": "test-token",
            "TELEGRAM_AUTHORIZED_USERS": "alice",
            "SMART_SEARCH_MAX_RESULTS": "0",
        }
        with patch.dict(os.environ, env, clear=True):
            with pytest.raises(ValueError, match="positive integer"):
                Settings(_env_file=None)

    def test_smart_search_scan_limit_must_be_positive(self):
        env = {
            "AZURE_OPENAI_ENDPOINT": "https://test.openai.azure.com/",
            "AZURE_OPENAI_API_KEY": "test-key",
            "TELEGRAM_BOT_TOKEN": "test-token",
            "TELEGRAM_AUTHORIZED_USERS": "alice",
            "SMART_SEARCH_SCAN_LIMIT": "0",
        }
        with patch.dict(os.environ, env, clear=True):
            with pytest.raises(ValueError, match="positive integer"):
                Settings(_env_file=None)

    @pytest.mark.parametrize(
        "var", ["CONVERSATION_IDLE_MINUTES", "CONVERSATION_MAX_TOKENS"]
    )
    def test_conversation_settings_must_be_positive(self, var):
        env = {
            "AZURE_OPENAI_ENDPOINT": "https://test.openai.azure.com/",
            "AZURE_OPENAI_API_KEY": "test-key",
            "TELEGRAM_BOT_TOKEN": "test-token",
            "TELEGRAM_AUTHORIZED_USERS": "alice",
            var: "0",
        }
        with patch.dict(os.environ, env, clear=True):
            with pytest.raises(ValueError, match="positive integer"):
                Settings(_env_file=None)

    @pytest.mark.parametrize(
        "endpoint",
        [
            "https://test.openai.azure.com/",  # trailing slash (the real-world value)
            "https://test.openai.azure.com",
        ],
    )
    def test_azure_v1_base_url(self, endpoint):
        """The v1 base URL is the endpoint + /openai/v1/, regardless of trailing slash."""
        env = {
            "AZURE_OPENAI_ENDPOINT": endpoint,
            "AZURE_OPENAI_API_KEY": "test-key",
            "TELEGRAM_BOT_TOKEN": "test-token",
            "TELEGRAM_AUTHORIZED_USERS": "alice",
        }
        with patch.dict(os.environ, env, clear=True):
            s = Settings(_env_file=None)
            assert s.azure_v1_base_url == "https://test.openai.azure.com/openai/v1/"

    def test_validate_url_backend_raises_for_invalid_value(self):
        with pytest.raises(ValueError, match="URL_EXTRACTOR_BACKEND"):
            Settings.validate_url_extractor_backend("unsupported")

    def test_validate_vault_relative_folder_rejects_traversal(self):
        with pytest.raises(ValueError, match="cannot contain '..'"):
            Settings.validate_vault_relative_folder("Attachments/../bad")
