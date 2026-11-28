from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src import media


@pytest.mark.asyncio
async def test_download_document_returns_attachment_payload():
    fake_download = AsyncMock(return_value=bytearray(b"pdf-bytes"))
    fake_telegram_file = SimpleNamespace(download_as_bytearray=fake_download)
    fake_get_file = AsyncMock(return_value=fake_telegram_file)

    fake_document = SimpleNamespace(
        file_id="doc-id",
        file_unique_id="unique-id",
        file_name="Report",
        mime_type="application/pdf",
        file_size=10,
    )
    fake_message = SimpleNamespace(
        document=fake_document,
        date=datetime(2026, 3, 14, 10, 30, 0, tzinfo=UTC),
        caption="Quarterly update",
        get_bot=lambda: SimpleNamespace(get_file=fake_get_file),
    )
    fake_update = SimpleNamespace(message=fake_message)

    payload = await media.download_document(fake_update)

    assert payload is not None
    assert payload.file_name == "Report.pdf"
    assert payload.mime_type == "application/pdf"
    assert payload.file_size == 10
    assert payload.file_bytes == b"pdf-bytes"
    assert payload.caption == "Quarterly update"


@pytest.mark.asyncio
async def test_download_document_ignores_audio_mime():
    fake_document = SimpleNamespace(
        file_id="doc-id",
        file_unique_id="unique-id",
        file_name="voice.ogg",
        mime_type="audio/ogg",
        file_size=10,
    )
    fake_message = SimpleNamespace(document=fake_document)
    fake_update = SimpleNamespace(message=fake_message)

    payload = await media.download_document(fake_update)

    assert payload is None


@pytest.mark.asyncio
async def test_download_photo_returns_payload():
    fake_download = AsyncMock(return_value=bytearray(b"image-bytes"))
    fake_telegram_file = SimpleNamespace(download_as_bytearray=fake_download)
    fake_get_file = AsyncMock(return_value=fake_telegram_file)

    fake_photo = SimpleNamespace(
        file_id="photo-id",
        file_unique_id="photo-unique",
        file_size=11,
    )
    fake_message = SimpleNamespace(
        photo=[SimpleNamespace(file_id="small", file_unique_id="small", file_size=5), fake_photo],
        date=datetime(2026, 3, 14, 11, 45, 0, tzinfo=UTC),
        caption="Whiteboard",
        get_bot=lambda: SimpleNamespace(get_file=fake_get_file),
    )
    fake_update = SimpleNamespace(message=fake_message)

    payload = await media.download_photo(fake_update)

    assert payload is not None
    assert payload.file_name == "photo_photo-unique.jpg"
    assert payload.mime_type == "image/jpeg"
    assert payload.file_size == 11
    assert payload.file_bytes == b"image-bytes"
    assert payload.caption == "Whiteboard"


def test_persist_attachment_writes_bytes(tmp_path):
    settings = SimpleNamespace(
        attachments_folder="Attachments",
        mcp_vault_path=str(tmp_path),
    )
    payload = media.AttachmentPayload(
        file_name="My Report.pdf",
        file_unique_id="abc-123",
        mime_type="application/pdf",
        file_size=12,
        file_bytes=b"hello world!",
        captured_at=datetime(2026, 3, 14, 12, 0, 0, tzinfo=UTC),
        caption=None,
    )

    relative_path = media.persist_attachment(settings, payload)

    assert relative_path.startswith("Attachments/2026/03/")
    output_path = Path(tmp_path, *relative_path.split("/"))
    assert output_path.exists()
    assert output_path.read_bytes() == b"hello world!"
