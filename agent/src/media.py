"""Telegram media: download, store attachments in the vault, transcribe audio."""

from __future__ import annotations

import hashlib
import io
import mimetypes
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from openai import AsyncAzureOpenAI
    from telegram import Update

    from .config import Settings

SUPPORTED_AUDIO_MIME_PREFIX = "audio/"
ATTACHMENT_STEM_MAX_LENGTH = 50
_SAFE_ATTACHMENT_EXT_RE = re.compile(r"^\.[a-z0-9]{1,10}$")


@dataclass
class AttachmentPayload:
    file_name: str
    file_unique_id: str
    mime_type: str
    file_size: int
    file_bytes: bytes
    captured_at: datetime
    caption: str | None = None


async def download_audio(
    update: Update,
) -> tuple[bytes, str, str] | None:
    message = update.message
    if not message:
        return None

    file_id: str | None = None
    filename = "audio_input"
    mime_type = "application/octet-stream"

    if message.voice:
        file_id = message.voice.file_id
        filename = "voice.ogg"
        mime_type = message.voice.mime_type or "audio/ogg"
    elif message.audio:
        file_id = message.audio.file_id
        filename = message.audio.file_name or "audio_input.mp3"
        mime_type = message.audio.mime_type or "audio/mpeg"
    elif message.document and message.document.mime_type:
        if message.document.mime_type.startswith(SUPPORTED_AUDIO_MIME_PREFIX):
            file_id = message.document.file_id
            filename = message.document.file_name or "audio_document"
            mime_type = message.document.mime_type

    if not file_id:
        return None

    telegram_file = await message.get_bot().get_file(file_id)
    file_bytes = bytes(await telegram_file.download_as_bytearray())
    return file_bytes, filename, mime_type


async def download_document(update: Update) -> AttachmentPayload | None:
    message = update.message
    if not message or not message.document:
        return None

    document = message.document
    mime_type = document.mime_type or "application/octet-stream"
    if mime_type.startswith(SUPPORTED_AUDIO_MIME_PREFIX):
        return None

    filename = document.file_name or "attachment"
    if "." not in filename:
        guessed_ext = mimetypes.guess_extension(mime_type) or ".bin"
        filename = f"{filename}{guessed_ext}"

    telegram_file = await message.get_bot().get_file(document.file_id)
    file_bytes = bytes(await telegram_file.download_as_bytearray())
    captured_at = message.date or datetime.now(tz=timezone.utc)

    return AttachmentPayload(
        file_name=filename,
        file_unique_id=document.file_unique_id,
        mime_type=mime_type,
        file_size=document.file_size or len(file_bytes),
        file_bytes=file_bytes,
        captured_at=captured_at,
        caption=message.caption,
    )


async def download_photo(update: Update) -> AttachmentPayload | None:
    message = update.message
    if not message or not message.photo:
        return None

    # Telegram sends multiple sizes; use the last (largest) variant.
    photo = message.photo[-1]
    mime_type = "image/jpeg"
    filename = f"photo_{photo.file_unique_id}.jpg"

    telegram_file = await message.get_bot().get_file(photo.file_id)
    file_bytes = bytes(await telegram_file.download_as_bytearray())
    captured_at = message.date or datetime.now(tz=timezone.utc)

    return AttachmentPayload(
        file_name=filename,
        file_unique_id=photo.file_unique_id,
        mime_type=mime_type,
        file_size=photo.file_size or len(file_bytes),
        file_bytes=file_bytes,
        captured_at=captured_at,
        caption=message.caption,
    )


def _sanitize_attachment_stem(filename: str) -> str:
    stem = Path(filename).stem or "attachment"
    ascii_stem = (
        unicodedata.normalize("NFKD", stem)
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", ascii_stem).strip(".-").lower()
    if not safe:
        return "attachment"
    return safe[:ATTACHMENT_STEM_MAX_LENGTH]


def _safe_attachment_extension(filename: str, mime_type: str) -> str:
    suffix = Path(filename).suffix.lower()
    if not suffix:
        suffix = mimetypes.guess_extension(mime_type) or ".bin"
    if not _SAFE_ATTACHMENT_EXT_RE.match(suffix):
        return ".bin"
    return suffix


def persist_attachment(settings: Settings, attachment: AttachmentPayload) -> str:
    captured_utc = attachment.captured_at.astimezone(timezone.utc)
    stem = _sanitize_attachment_stem(attachment.file_name)
    ext = _safe_attachment_extension(attachment.file_name, attachment.mime_type)
    unique_id = re.sub(r"[^A-Za-z0-9]", "", attachment.file_unique_id or "")[:8]
    if not unique_id:
        unique_id = hashlib.sha1(attachment.file_bytes).hexdigest()[:8]

    filename = f"{captured_utc:%Y%m%d-%H%M%S}-{stem}-{unique_id}{ext}"
    relative_path = (
        f"{settings.attachments_folder}/{captured_utc:%Y}/{captured_utc:%m}/{filename}"
    )
    absolute_path = Path(settings.mcp_vault_path, *relative_path.split("/"))
    absolute_path.parent.mkdir(parents=True, exist_ok=True)
    absolute_path.write_bytes(attachment.file_bytes)
    return relative_path


def _normalize_audio_filename(filename: str, mime_type: str) -> str:
    if "." in filename:
        return filename
    guessed_ext = mimetypes.guess_extension(mime_type) or ".bin"
    return f"{filename}{guessed_ext}"


async def transcribe_audio(
    client: AsyncAzureOpenAI,
    deployment: str,
    audio_bytes: bytes,
    filename: str,
    mime_type: str,
) -> str:
    normalized_filename = _normalize_audio_filename(filename, mime_type)
    audio_file = io.BytesIO(audio_bytes)
    audio_file.name = normalized_filename

    transcription = await client.audio.transcriptions.create(
        model=deployment,
        file=audio_file,
    )

    text = (getattr(transcription, "text", "") or "").strip()
    if not text:
        raise ValueError("Transcription returned empty text")
    return text
