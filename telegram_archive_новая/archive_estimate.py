"""Оценка времени сохранения чата в архив."""

from __future__ import annotations

from typing import Any

from telethon import TelegramClient


def _format_eta(seconds: float) -> str:
    s = max(1, int(round(seconds)))
    if s < 60:
        return f"{s} сек"
    if s < 3600:
        m, sec = divmod(s, 60)
        return f"{m} мин {sec} сек" if sec else f"{m} мин"
    h, rem = divmod(s, 3600)
    m = rem // 60
    return f"{h} ч {m} мин" if m else f"{h} ч"


async def estimate_archive_time(
    *,
    api_id: int,
    api_hash: str,
    session_name: str,
    chat_ref: Any,
    limit: int | None,
    forum_topic_id: int | None = None,
    forum_topic_title: str | None = None,
    forum_topic_reply_to: int | None = None,
    download_photos: bool = True,
    download_videos: bool = True,
) -> str:
    """Оценка числа сообщений и времени архивации (без записи на диск)."""
    client = TelegramClient(session_name, api_id, api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError("Сначала войдите в Telegram (QR или телефон).")
    try:
        entity = await client.get_entity(chat_ref)
        base_title = (
            getattr(entity, "title", None)
            or getattr(entity, "first_name", None)
            or getattr(entity, "username", None)
            or str(getattr(entity, "id", ""))
        )
        from archive_sync import archive_display_title

        title = archive_display_title(str(base_title), forum_topic_title=forum_topic_title)
        sample_kw: dict[str, Any] = {"limit": 1}
        sample = None
        if forum_topic_id is not None:
            for rid in (forum_topic_id, forum_topic_reply_to):
                if not rid:
                    continue
                try:
                    sample = await client.get_messages(entity, limit=1, reply_to=int(rid))
                    break
                except Exception:
                    continue
        if sample is None:
            sample = await client.get_messages(entity, **sample_kw)
        total_in_chat = int(sample.total) if getattr(sample, "total", None) else 0

        effective = total_in_chat
        if limit is not None and limit > 0:
            effective = min(effective, limit) if effective > 0 else limit
        if effective <= 0:
            effective = limit if limit and limit > 0 else 100

        # Архив с медиа дольше экспорта в Word: загрузка файлов с серверов Telegram.
        base = 5.0
        per_msg = 0.12
        per_photo = 0.45 if download_photos else 0.0
        per_video = 1.8 if download_videos else 0.0

        # Доля сообщений с медиа (грубая оценка).
        photo_share = 0.22 if download_photos else 0.0
        video_share = 0.06 if download_videos else 0.0

        low = base + effective * (
            per_msg + photo_share * per_photo * 0.6 + video_share * per_video * 0.5
        )
        high = base + effective * (
            per_msg + photo_share * per_photo * 1.4 + video_share * per_video * 2.0
        )
        low = max(5.0, low * 0.75)
        high = max(low + 3.0, high * 1.35)

        media_note = []
        if download_photos:
            media_note.append("фото")
        if download_videos:
            media_note.append("видео")
        media_str = " и ".join(media_note) if media_note else "без медиа"

        lines = [
            f"Чат: {title}",
            f"Сообщений к обработке (оценка): {effective}",
            f"Всего в чате (Telegram): {total_in_chat if total_in_chat > 0 else '—'}",
            f"Сохранение: текст + {media_str}",
            f"Ориентировочное время: {_format_eta(low)} – {_format_eta(high)}",
            "Зависит от скорости интернета, размера фото/видео и нагрузки на Telegram.",
        ]
        if limit is not None and limit > 0:
            lines.insert(2, f"Лимит сообщений: {limit}")
        return "\n".join(lines)
    finally:
        await client.disconnect()
