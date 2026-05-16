"""Синхронизация чата Telegram в локальный архив."""

from __future__ import annotations

import asyncio
import re
import threading
import time
from dataclasses import dataclass
from datetime import timezone
from pathlib import Path
from typing import Any, Callable, Optional

from telethon import TelegramClient
from telethon.tl.types import (
    DocumentAttributeAnimated,
    DocumentAttributeAudio,
    DocumentAttributeFilename,
    DocumentAttributeImageSize,
    DocumentAttributeSticker,
    DocumentAttributeVideo,
    MessageMediaContact,
    MessageMediaDice,
    MessageMediaDocument,
    MessageMediaGame,
    MessageMediaGeo,
    MessageMediaGeoLive,
    MessageMediaPhoto,
    MessageMediaPoll,
    MessageMediaVenue,
    MessageMediaWebPage,
    User,
)

from archive_store import ArchiveStore, slugify
from forum_topics import ForumTopicInfo
from sync_progress import NetworkTracker, SyncProgress, SyncTimer
from telethon_guard import telethon_session_guard


ProgressCallback = Callable[[SyncProgress], None]

# Параллельная загрузка медиа (видео — самое медленное).
MEDIA_BATCH_SIZE = 16
MEDIA_DOWNLOAD_WORKERS = 3
# Telethon нестабилен при параллельных download_media на одном клиенте.
MEDIA_DOWNLOAD_TIMEOUT_SEC = 900
_PROGRESS_MIN_INTERVAL_SEC = 0.03
_PROGRESS_SKIP_INTERVAL_SEC = 0.04
_PROGRESS_SKIP_EVERY_N = 5
_PROGRESS_FILE_INTERVAL_SEC = 0.06
_DOWNLOAD_RETRIES = 3
_MAX_AVATARS_PER_SYNC = 40


def _connection_broken(exc: BaseException) -> bool:
    if isinstance(exc, (ConnectionError, BrokenPipeError, ConnectionResetError)):
        return True
    if isinstance(exc, OSError):
        code = getattr(exc, "winerror", None)
        return code in (10053, 10054, 10060, 995)
    name = type(exc).__name__
    return name in ("ConnectionAbortedError", "ConnectionResetError", "IncompleteReadError")


async def _reconnect_client(client: TelegramClient) -> None:
    try:
        if client.is_connected():
            await client.disconnect()
    except Exception:
        pass
    await asyncio.sleep(2.0)
    await client.connect()


def parse_chat_ref(s: str) -> int | str:
    s = s.strip()
    if s.startswith("-") or s.isdigit():
        return int(s)
    if s.startswith("https://t.me/"):
        s = s.split("t.me/", 1)[-1].strip("/")
        if "/" in s:
            m = re.match(r"c/(\d+)", s)
            if m:
                return int("-100" + m.group(1))
        return s.split("/")[0]
    return s


def _chat_type(entity: Any) -> str:
    from telethon.tl.types import Channel, Chat

    if isinstance(entity, User):
        return "private"
    if isinstance(entity, Channel):
        return "channel" if getattr(entity, "broadcast", False) else "supergroup"
    if isinstance(entity, Chat):
        return "group"
    return "private"


def _sender_label(sender: Any) -> tuple[str | None, str | None, str | None]:
    if sender is None:
        return None, None, None
    if isinstance(sender, User):
        fn = (getattr(sender, "first_name", None) or "").strip()
        ln = (getattr(sender, "last_name", None) or "").strip()
        un = getattr(sender, "username", None)
        name = " ".join(p for p in [fn, ln] if p) or None
        return str(sender.id), name, un
    title = getattr(sender, "title", None)
    return str(getattr(sender, "id", "")), title, None


def _unique_slug(store: ArchiveStore, title: str) -> str:
    base = slugify(title)
    slug = base
    n = 2
    while store.get_archive_id(slug) is not None:
        slug = f"{base}_{n}"
        n += 1
    return slug


def archive_display_title(base_title: str, *, forum_topic_title: str | None = None) -> str:
    """Имя архива в списке и основа для папки: тема или название чата/группы."""
    if forum_topic_title:
        name = forum_topic_title.strip()
        if name:
            return name
    return (base_title or "chat").strip() or "chat"


def _find_topic_slug(store: ArchiveStore, chat_id: int, forum_topic_id: int) -> str | None:
    """Повторное сохранение той же темы — в ту же папку."""
    import json

    for a in store.list_archives():
        meta_path = store.archive_dir(a.slug) / "meta.json"
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        try:
            if int(meta.get("chat_id", -1)) == chat_id and int(
                meta.get("forum_topic_id", -1)
            ) == forum_topic_id:
                return a.slug
        except (TypeError, ValueError):
            continue
    return None


def _safe_media_name(name: str) -> str:
    bad = '<>:"/\\|?*\x00'
    s = "".join(c for c in (name or "file") if c not in bad).strip().strip(".")
    return (s or "file")[:100]


def _audio_suffix(mime: str, fname: str) -> str:
    low = fname.lower()
    for ext in (".ogg", ".opus", ".oga", ".mp3", ".m4a", ".wav", ".webm", ".aac"):
        if low.endswith(ext):
            return ext
    m = mime.lower()
    if "ogg" in m or "opus" in m:
        return ".ogg"
    if "mpeg" in m or m.endswith("/mp3"):
        return ".mp3"
    if "mp4" in m or "m4a" in m:
        return ".m4a"
    if "wav" in m:
        return ".wav"
    return ".ogg"


def _document_is_voice(doc: Any) -> bool:
    for attr in getattr(doc, "attributes", None) or []:
        if isinstance(attr, DocumentAttributeAudio) and getattr(attr, "voice", False):
            return True
    return False


def _document_audio_duration(doc: Any) -> float | None:
    for attr in getattr(doc, "attributes", None) or []:
        if isinstance(attr, DocumentAttributeAudio):
            d = float(getattr(attr, "duration", 0) or 0)
            if d > 0:
                return d
    return None


def _poll_text(media: MessageMediaPoll) -> str:
    poll = media.poll
    q = getattr(poll, "question", None)
    if hasattr(q, "text"):
        q = q.text
    lines = [f"📊 Опрос: {q or '—'}"]
    for ans in getattr(poll, "answers", None) or []:
        t = getattr(ans, "text", None)
        if hasattr(t, "text"):
            t = t.text
        lines.append(f"  • {t or '—'}")
    return "\n".join(lines)


def _media_fallback_text(media: Any) -> str | None:
    """Текст для вложений без файла (опрос, контакт, геолокация…)."""
    if isinstance(media, MessageMediaPoll):
        return _poll_text(media)
    if isinstance(media, MessageMediaContact):
        c = media
        name = " ".join(
            p for p in (getattr(c, "first_name", None), getattr(c, "last_name", None)) if p
        )
        phone = getattr(c, "phone_number", None) or ""
        return f"📇 Контакт: {name.strip() or '—'}\n{phone}".strip()
    if isinstance(media, (MessageMediaGeo, MessageMediaGeoLive)):
        geo = media.geo
        lat = getattr(geo, "lat", None)
        lon = getattr(geo, "long", None)
        return f"📍 Геолокация: {lat}, {lon}"
    if isinstance(media, MessageMediaVenue):
        v = media
        title = getattr(v, "title", None) or ""
        addr = getattr(v, "address", None) or ""
        return f"📍 Место: {title}\n{addr}".strip()
    if isinstance(media, MessageMediaDice):
        return f"🎲 Кубик: {getattr(media, 'value', '?')}"
    if isinstance(media, MessageMediaGame):
        g = media.game
        return f"🎮 Игра: {getattr(g, 'title', None) or '—'}"
    if isinstance(media, MessageMediaWebPage):
        wp = media.webpage
        if wp is None:
            return "(ссылка)"
        title = getattr(wp, "title", None) or getattr(wp, "site_name", None) or ""
        url = getattr(wp, "url", None) or ""
        if title and url:
            return f"🔗 {title}\n{url}"
        return url or title or "(ссылка)"
    return None


def _doc_attributes(doc: Any) -> list[Any]:
    return list(getattr(doc, "attributes", None) or [])


def _is_sticker(attrs: list[Any]) -> bool:
    return any(isinstance(a, DocumentAttributeSticker) for a in attrs)


def _is_animation(attrs: list[Any]) -> bool:
    return any(isinstance(a, DocumentAttributeAnimated) for a in attrs)


def _is_round_video(attrs: list[Any]) -> bool:
    for a in attrs:
        if isinstance(a, DocumentAttributeVideo) and getattr(a, "round_message", False):
            return True
    return False


def _classify_document(
    doc: Any, mime: str, attrs: list[Any]
) -> str:
    if _document_is_voice(doc):
        return "voice"
    if _is_round_video(attrs):
        return "round_video"
    if _is_sticker(attrs):
        return "sticker"
    if _is_animation(attrs):
        return "animation"
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("image/"):
        return "sticker" if _is_sticker(attrs) else "photo"
    if mime.startswith("audio/") or mime in ("application/ogg",):
        return "voice" if _document_is_voice(doc) else "audio"
    return "document"


def _allow_download_kind(
    kind: str,
    *,
    download_photos: bool,
    download_videos: bool,
    download_audio: bool,
    download_files: bool,
) -> bool:
    if kind in ("voice", "audio"):
        return download_audio
    if kind in ("video", "round_video", "animation"):
        return download_videos or download_files
    if kind in ("photo", "sticker"):
        return download_photos or download_files
    return download_files


def _default_extension(mime: str, kind: str) -> str:
    if kind == "sticker":
        return ".webp"
    if kind == "animation":
        return ".mp4"
    if kind == "round_video":
        return ".mp4"
    if kind == "voice":
        return ".ogg"
    if kind == "audio":
        return ".mp3"
    if kind == "video":
        return ".mp4"
    if kind == "photo":
        return ".jpg"
    if "pdf" in mime:
        return ".pdf"
    if "zip" in mime or "compressed" in mime:
        return ".zip"
    if mime.startswith("image/"):
        return ".jpg"
    return ".bin"


class _ProgressGate:
    """Ограничивает частоту callback прогресса (иначе Tk зависает)."""

    def __init__(self) -> None:
        self._last_emit = 0.0
        self._pending_skip = False
        self._pending_kwargs: dict[str, Any] | None = None
        self._skip_counter = 0

    def emit(
        self,
        on_progress: ProgressCallback | None,
        *,
        phase: str,
        force: bool = False,
        **kwargs: Any,
    ) -> None:
        if on_progress is None:
            return
        now = time.monotonic()
        if phase == "skip":
            self._pending_skip = True
            self._pending_kwargs = dict(kwargs)
            self._skip_counter += 1
            if (
                not force
                and (now - self._last_emit) < _PROGRESS_SKIP_INTERVAL_SEC
                and self._skip_counter < _PROGRESS_SKIP_EVERY_N
            ):
                return
        elif phase == "file" and not force and (
            now - self._last_emit
        ) < _PROGRESS_FILE_INTERVAL_SEC:
            return
        elif not force and phase not in ("start", "media", "saved", "file") and (
            now - self._last_emit
        ) < _PROGRESS_MIN_INTERVAL_SEC:
            return
        self._pending_skip = False
        self._pending_kwargs = None
        self._skip_counter = 0
        self._last_emit = now
        _emit_progress(on_progress, phase=phase, **kwargs)

    def flush_skip(self, on_progress: ProgressCallback | None) -> None:
        if not self._pending_skip or on_progress is None or self._pending_kwargs is None:
            return
        self.emit(on_progress, phase="skip", force=True, **self._pending_kwargs)


async def _download_message_media(
    client: TelegramClient,
    message: Any,
    dest: Path,
    tracker: NetworkTracker,
    *,
    download_lock: asyncio.Lock | None = None,
) -> bool:
    if dest.is_file() and dest.stat().st_size > 0:
        tracker.add_file_path(str(dest))
        return True
    dest.parent.mkdir(parents=True, exist_ok=True)
    lock = download_lock or asyncio.Lock()
    for attempt in range(_DOWNLOAD_RETRIES):
        try:
            async with lock:
                if not client.is_connected():
                    await client.connect()
                await asyncio.wait_for(
                    client.download_media(message, file=str(dest)),
                    timeout=MEDIA_DOWNLOAD_TIMEOUT_SEC,
                )
            if dest.is_file() and dest.stat().st_size > 0:
                tracker.add_file_path(str(dest))
                return True
            return False
        except asyncio.TimeoutError:
            return False
        except Exception as e:
            if _connection_broken(e) and attempt + 1 < _DOWNLOAD_RETRIES:
                try:
                    await _reconnect_client(client)
                except Exception:
                    pass
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            return False
    return False


FileProgressCallback = Callable[[str, int, int, int | None], None]


async def _download_media_parallel(
    client: TelegramClient,
    items: list[tuple[Any, Path]],
    tracker: NetworkTracker,
    *,
    workers: int = MEDIA_DOWNLOAD_WORKERS,
    download_lock: asyncio.Lock | None = None,
    on_file: FileProgressCallback | None = None,
) -> list[bool]:
    if not items:
        return []
    lock = download_lock or asyncio.Lock()
    # Параллельные загрузки на одном TelegramClient вызывают зависания — по одной.
    _ = workers
    out: list[bool] = []
    total = len(items)
    for i, (msg, dest) in enumerate(items, start=1):
        mid = getattr(msg, "id", None)
        if on_file is not None:
            on_file(dest.name, i, total, int(mid) if mid else None)
        out.append(
            await _download_message_media(
                client, msg, dest, tracker, download_lock=lock
            )
        )
    return out


async def _download_avatars_parallel(
    client: TelegramClient,
    slug: str,
    store: ArchiveStore,
    pending: dict[int, Any],
    tracker: NetworkTracker,
    adir: Path,
    *,
    download_lock: asyncio.Lock | None = None,
) -> None:
    if not pending:
        return
    lock = download_lock or asyncio.Lock()

    count = 0
    for sender_id, sender in pending.items():
        if count >= _MAX_AVATARS_PER_SYNC:
            break
        ava = adir / "avatars" / f"{sender_id}.jpg"
        if ava.is_file():
            continue
        count += 1
        try:
            async with lock:
                path = await asyncio.wait_for(
                    client.download_profile_photo(sender, file=str(ava)),
                    timeout=120,
                )
            tracker.add_file_path(path if isinstance(path, str) else str(ava))
            if ava.is_file():
                store.upsert_sender(
                    sender_id=sender_id,
                    first_name=getattr(sender, "first_name", None),
                    last_name=getattr(sender, "last_name", None),
                    username=getattr(sender, "username", None),
                    avatar_rel=f"{slug}/avatars/{sender_id}.jpg",
                )
        except (asyncio.TimeoutError, Exception):
            pass


@dataclass
class _MessageWork:
    message: Any
    mid: int
    date_utc: str
    sender_id: int | None
    sname: str | None
    sun: str | None
    is_out: bool
    text: str
    reply_id: int | None
    grouped: int | None
    media_type: str | None
    media_mime: str | None
    media_w: int | None
    media_h: int | None
    media_dur: float | None
    media_dest: Path | None = None


def _plan_media(
    *,
    slug: str,
    adir: Path,
    mid: int,
    media: Any,
    download_photos: bool,
    download_videos: bool,
    download_audio: bool,
    download_files: bool,
) -> tuple[str | None, str | None, int | None, int | None, float | None, Path | None]:
    media_type: str | None = None
    media_mime: str | None = None
    media_w: int | None = None
    media_h: int | None = None
    media_dur: float | None = None
    media_dest: Path | None = None

    if isinstance(media, MessageMediaPhoto) and (download_photos or download_files):
        media_type = "photo"
        media_mime = "image/jpeg"
        media_dest = adir / "media" / f"{mid}_photo.jpg"
    elif isinstance(media, MessageMediaDocument):
        doc = getattr(media, "document", None)
        if doc is None:
            return media_type, media_mime, media_w, media_h, media_dur, media_dest
        mime = (getattr(doc, "mime_type", None) or "application/octet-stream").lower()
        attrs = _doc_attributes(doc)
        fname = f"{mid}_file"
        for attr in attrs:
            if isinstance(attr, DocumentAttributeFilename) and attr.file_name:
                fname = f"{mid}_{_safe_media_name(attr.file_name)}"
            if isinstance(attr, DocumentAttributeImageSize):
                media_w, media_h = attr.w, attr.h
            if isinstance(attr, DocumentAttributeVideo):
                media_w = getattr(attr, "w", None) or media_w
                media_h = getattr(attr, "h", None) or media_h
                media_dur = float(getattr(attr, "duration", 0) or 0)

        kind = _classify_document(doc, mime, attrs)
        if not _allow_download_kind(
            kind,
            download_photos=download_photos,
            download_videos=download_videos,
            download_audio=download_audio,
            download_files=download_files,
        ):
            media_type = kind if kind != "photo" else "document"
            return media_type, media_mime, media_w, media_h, media_dur, media_dest

        media_type = kind
        media_mime = mime
        if kind in ("voice", "audio"):
            ext = _audio_suffix(mime, fname)
            base = f"{mid}_voice" if kind == "voice" else f"{mid}_audio"
            fname = f"{base}{ext}"
            dur = _document_audio_duration(doc)
            if dur is not None:
                media_dur = dur
        elif not Path(fname).suffix:
            ext = _default_extension(mime, kind)
            fname = f"{fname}{ext}"
        elif kind == "video" and not fname.lower().endswith(
            (".mp4", ".mov", ".webm", ".mkv")
        ):
            fname = f"{mid}_video.mp4"
        media_dest = adir / "media" / fname

    return media_type, media_mime, media_w, media_h, media_dur, media_dest


def _emit_progress(
    on_progress: ProgressCallback | None,
    *,
    timer: SyncTimer,
    net: NetworkTracker,
    message_index: int,
    message_total: int | None,
    phase: str,
    topic_index: int,
    topic_total: int,
    topic_title: str,
    new_count: int = 0,
    skipped_count: int = 0,
    media_batch: int = 0,
    current_file: str = "",
    current_file_n: int = 0,
    current_file_total: int = 0,
    current_message_id: int | None = None,
) -> None:
    if on_progress is None:
        return
    on_progress(
        SyncProgress(
            message_index=message_index,
            message_total=message_total,
            phase=phase,
            topic_index=topic_index,
            topic_total=topic_total,
            topic_title=topic_title,
            bytes_downloaded=net.app_bytes,
            elapsed_sec=timer.elapsed(),
            new_count=new_count,
            skipped_count=skipped_count,
            media_batch=media_batch,
            current_file=current_file,
            current_file_n=current_file_n,
            current_file_total=current_file_total,
            current_message_id=current_message_id,
        )
    )


async def sync_chat_to_archive(
    *,
    api_id: int,
    api_hash: str,
    session_name: str,
    chat_ref: Any,
    store: ArchiveStore,
    slug: str | None = None,
    limit: int | None = None,
    forum_topic_id: int | None = None,
    forum_topic_title: str | None = None,
    forum_topic_reply_to: int | None = None,
    cancel_event: Optional[threading.Event] = None,
    on_progress: ProgressCallback | None = None,
    download_videos: bool = True,
    download_photos: bool = True,
    download_audio: bool = True,
    download_files: bool = True,
    media_workers: int = MEDIA_DOWNLOAD_WORKERS,
    media_batch_size: int = MEDIA_BATCH_SIZE,
    client: TelegramClient | None = None,
    net: NetworkTracker | None = None,
    topic_index: int = 1,
    topic_total: int = 1,
    download_lock: asyncio.Lock | None = None,
    fast_mode: bool = False,
    download_chat_photo: bool = True,
    download_avatars: bool = True,
) -> tuple[str, int]:
    """Скачивает историю чата (или одной темы форума) в архив."""
    with telethon_session_guard():
        return await _sync_chat_to_archive_impl(
            api_id=api_id,
            api_hash=api_hash,
            session_name=session_name,
            chat_ref=chat_ref,
            store=store,
            slug=slug,
            limit=limit,
            forum_topic_id=forum_topic_id,
            forum_topic_title=forum_topic_title,
            forum_topic_reply_to=forum_topic_reply_to,
            cancel_event=cancel_event,
            on_progress=on_progress,
            download_videos=download_videos,
            download_photos=download_photos,
            download_audio=download_audio,
            download_files=download_files,
            media_workers=media_workers,
            media_batch_size=media_batch_size,
            client=client,
            net=net,
            topic_index=topic_index,
            topic_total=topic_total,
            download_lock=download_lock,
            fast_mode=fast_mode,
            download_chat_photo=download_chat_photo,
            download_avatars=download_avatars,
        )


async def _sync_chat_to_archive_impl(
    *,
    api_id: int,
    api_hash: str,
    session_name: str,
    chat_ref: Any,
    store: ArchiveStore,
    slug: str | None = None,
    limit: int | None = None,
    forum_topic_id: int | None = None,
    forum_topic_title: str | None = None,
    forum_topic_reply_to: int | None = None,
    cancel_event: Optional[threading.Event] = None,
    on_progress: ProgressCallback | None = None,
    download_videos: bool = True,
    download_photos: bool = True,
    download_audio: bool = True,
    download_files: bool = True,
    media_workers: int = MEDIA_DOWNLOAD_WORKERS,
    media_batch_size: int = MEDIA_BATCH_SIZE,
    client: TelegramClient | None = None,
    net: NetworkTracker | None = None,
    topic_index: int = 1,
    topic_total: int = 1,
    download_lock: asyncio.Lock | None = None,
    fast_mode: bool = False,
    download_chat_photo: bool = True,
    download_avatars: bool = True,
) -> tuple[str, int]:
    """
    Скачивает историю чата (или одной темы форума) в архив.
    Возвращает (slug, число_новых_сообщений).
    """
    if fast_mode:
        download_chat_photo = False
        download_avatars = False
        media_batch_size = max(media_batch_size, 16)
    own_client = client is None
    timer = SyncTimer()
    tracker = net if net is not None else NetworkTracker()
    topic_label = forum_topic_title or ""
    progress_gate = _ProgressGate()
    dl_lock = download_lock if download_lock is not None else asyncio.Lock()

    def _progress(phase: str, *, force: bool = False, **kw: Any) -> None:
        progress_gate.emit(
            on_progress,
            phase=phase,
            force=force,
            timer=timer,
            net=tracker,
            topic_index=topic_index,
            topic_total=topic_total,
            topic_title=topic_label,
            **kw,
        )

    if own_client:
        client = TelegramClient(session_name, api_id, api_hash)
        try:
            await asyncio.wait_for(client.connect(), timeout=90.0)
        except asyncio.TimeoutError as e:
            raise RuntimeError(
                "Не удалось подключиться к Telegram за 90 сек. "
                "Проверьте интернет и закройте вторую копию программы."
            ) from e
    assert client is not None

    if not await client.is_user_authorized():
        if own_client:
            await client.disconnect()
        raise RuntimeError("Сессия не авторизована. Сначала войдите в аккаунт Telegram.")

    me = await client.get_me()
    my_id = int(me.id)

    new_count = 0
    try:
        entity = await client.get_entity(chat_ref)
        chat_id = int(entity.id)
        base_title = (
            getattr(entity, "title", None)
            or getattr(entity, "first_name", None)
            or getattr(entity, "username", None)
            or str(chat_id)
        )
        title = archive_display_title(str(base_title), forum_topic_title=forum_topic_title)
        ctype = _chat_type(entity)

        if slug is None and forum_topic_id is not None:
            slug = _find_topic_slug(store, chat_id, forum_topic_id)
        if slug is None:
            slug = _unique_slug(store, title)

        archive_id = store.upsert_archive(
            slug=slug,
            chat_id=chat_id,
            title=title,
            chat_type=ctype,
        )
        adir = store.archive_dir(slug)
        meta: dict[str, Any] = {
            "title": title,
            "chat_id": chat_id,
            "chat_type": ctype,
            "my_user_id": my_id,
        }
        if forum_topic_id is not None:
            meta["forum_topic_id"] = forum_topic_id
            meta["forum_topic_title"] = forum_topic_title
            meta["parent_chat_title"] = str(base_title)
            if forum_topic_reply_to is not None:
                meta["forum_topic_reply_to"] = forum_topic_reply_to
        store.write_meta(slug, meta)

        if forum_topic_id is None and download_chat_photo:
            try:
                photo_path = adir / "chat_photo.jpg"
                ok = await client.download_profile_photo(entity, file=str(photo_path))
                if ok:
                    tracker.add_file_path(str(photo_path))
                    rel = f"{slug}/chat_photo.jpg"
                    store.upsert_archive(
                        slug=slug,
                        chat_id=chat_id,
                        title=title,
                        chat_type=ctype,
                        photo_rel=rel,
                    )
            except Exception:
                pass

        total_expected: int | None = None
        try:
            sample = await client.get_messages(entity, limit=1)
            t = getattr(sample, "total", None)
            if t is not None and int(t) > 0:
                total_expected = int(t)
        except Exception:
            total_expected = None

        if limit is not None and total_expected is not None:
            total_expected = min(limit, total_expected)
        elif limit is not None:
            total_expected = limit

        processed = 0
        skipped_count = 0
        known_ids = store.load_message_ids(archive_id)
        iter_kwargs: dict[str, Any] = {
            "limit": limit,
            "reverse": True,
            "wait_time": 0,
        }
        local_max = store.max_message_id(archive_id)
        if local_max is not None and local_max > 0:
            iter_kwargs["min_id"] = int(local_max)
        pending_avatars: dict[int, Any] = {}
        known_senders: set[int] = set()
        batch: list[_MessageWork] = []

        async def flush_batch() -> None:
            nonlocal new_count, processed
            if not batch:
                return
            dl_items = [(w.message, w.media_dest) for w in batch if w.media_dest is not None]
            if dl_items:

                def _on_file(name: str, n: int, total: int, msg_id: int | None) -> None:
                    _progress(
                        "file",
                        force=True,
                        message_index=processed,
                        message_total=total_expected,
                        new_count=new_count,
                        skipped_count=skipped_count,
                        media_batch=len(dl_items),
                        current_file=name,
                        current_file_n=n,
                        current_file_total=total,
                        current_message_id=msg_id,
                    )

                _progress(
                    "media",
                    force=True,
                    message_index=processed,
                    message_total=total_expected,
                    new_count=new_count,
                    skipped_count=skipped_count,
                    media_batch=len(dl_items),
                    current_file=dl_items[0][1].name,
                    current_file_n=0,
                    current_file_total=len(dl_items),
                )
                await _download_media_parallel(
                    client,
                    dl_items,
                    tracker,
                    workers=media_workers,
                    download_lock=dl_lock,
                    on_file=_on_file,
                )
            rows: list[tuple[Any, ...]] = []
            last_mid = 0
            for w in batch:
                media_rel = (
                    f"{slug}/media/{w.media_dest.name}" if w.media_dest and w.media_dest.is_file() else None
                )
                rows.append(
                    (
                        archive_id,
                        w.mid,
                        w.date_utc,
                        w.sender_id,
                        w.sname,
                        w.sun,
                        (str(w.text).strip() if w.text else None),
                        1 if w.is_out else 0,
                        w.reply_id,
                        w.media_type if media_rel else None,
                        media_rel,
                        w.media_mime,
                        w.media_w,
                        w.media_h,
                        w.media_dur,
                        None,
                        w.grouped,
                    )
                )
                last_mid = max(last_mid, w.mid)
                known_ids.add(w.mid)
                new_count += 1
                processed += 1
            if rows:
                store.insert_messages_batch(rows)
            if last_mid:
                store.touch_archive(archive_id, last_mid)
            store.commit()
            batch.clear()
            _progress(
                "saved",
                force=True,
                message_index=processed,
                message_total=total_expected,
                new_count=new_count,
                skipped_count=skipped_count,
            )

        _progress(
            "start",
            force=True,
            message_index=0,
            message_total=total_expected,
            new_count=0,
            skipped_count=0,
        )

        reply_ids: list[int] = []
        if forum_topic_id is not None:
            reply_ids.append(int(forum_topic_id))
            if forum_topic_reply_to and int(forum_topic_reply_to) not in reply_ids:
                reply_ids.append(int(forum_topic_reply_to))

        async def _iter_messages():
            last_err: BaseException | None = None
            for rid in reply_ids or [None]:
                kw = dict(iter_kwargs)
                if rid is not None:
                    kw["reply_to"] = rid
                try:
                    async for msg in client.iter_messages(entity, **kw):
                        yield msg
                    return
                except Exception as e:
                    last_err = e
                    continue
            if last_err is not None:
                raise last_err

        async for message in _iter_messages():
            if cancel_event is not None and cancel_event.is_set():
                break
            if not message.id:
                continue

            mid_check = int(message.id)
            if mid_check in known_ids:
                processed += 1
                skipped_count += 1
                _progress(
                    "skip",
                    message_index=processed,
                    message_total=total_expected,
                    new_count=new_count,
                    skipped_count=skipped_count,
                )
                continue

            msg_dt = message.date
            if msg_dt is not None and msg_dt.tzinfo is None:
                msg_dt = msg_dt.replace(tzinfo=timezone.utc)
            date_utc = msg_dt.isoformat() if msg_dt else ""

            sender = message.sender
            sid_s, sname, sun = _sender_label(sender)
            sender_id = int(sid_s) if sid_s and sid_s.isdigit() else None

            if sender_id and isinstance(sender, User):
                if sender_id not in known_senders:
                    store.upsert_sender(
                        sender_id=sender_id,
                        first_name=getattr(sender, "first_name", None),
                        last_name=getattr(sender, "last_name", None),
                        username=getattr(sender, "username", None),
                        commit=False,
                    )
                    known_senders.add(sender_id)
                if download_avatars:
                    ava = adir / "avatars" / f"{sender_id}.jpg"
                    if not ava.is_file() and sender_id not in pending_avatars:
                        pending_avatars[sender_id] = sender

            is_out = bool(message.out) or (
                message.sender_id is not None and int(message.sender_id) == my_id
            )

            text = message.message or ""
            mid = int(message.id)
            media = message.media
            if media and not str(text).strip():
                extra = _media_fallback_text(media)
                if extra:
                    text = extra

            media_type, media_mime, media_w, media_h, media_dur, media_dest = _plan_media(
                slug=slug,
                adir=adir,
                mid=mid,
                media=media,
                download_photos=download_photos,
                download_videos=download_videos,
                download_audio=download_audio,
                download_files=download_files,
            )

            reply_id = None
            if message.reply_to and getattr(message.reply_to, "reply_to_msg_id", None):
                reply_id = int(message.reply_to.reply_to_msg_id)

            grouped = getattr(message, "grouped_id", None)

            batch.append(
                _MessageWork(
                    message=message,
                    mid=mid,
                    date_utc=date_utc,
                    sender_id=sender_id,
                    sname=sname,
                    sun=sun,
                    is_out=is_out,
                    text=text,
                    reply_id=reply_id,
                    grouped=int(grouped) if grouped else None,
                    media_type=media_type,
                    media_mime=media_mime,
                    media_w=media_w,
                    media_h=media_h,
                    media_dur=media_dur,
                    media_dest=media_dest,
                )
            )
            if len(batch) >= media_batch_size:
                await flush_batch()

        await flush_batch()
        progress_gate.flush_skip(on_progress)
        if download_avatars and pending_avatars:
            await _download_avatars_parallel(
                client, slug, store, pending_avatars, tracker, adir, download_lock=dl_lock
            )
        _progress(
            "saved",
            force=True,
            message_index=processed,
            message_total=total_expected,
            new_count=new_count,
            skipped_count=skipped_count,
        )

        return slug, new_count
    finally:
        if own_client and client is not None:
            await client.disconnect()


async def sync_forum_topics_to_archive(
    *,
    api_id: int,
    api_hash: str,
    session_name: str,
    chat_ref: Any,
    store: ArchiveStore,
    topics: list[ForumTopicInfo],
    limit: int | None = None,
    cancel_event: Optional[threading.Event] = None,
    on_progress: ProgressCallback | None = None,
    download_videos: bool = True,
    download_photos: bool = True,
    download_audio: bool = True,
    download_files: bool = True,
    media_workers: int = MEDIA_DOWNLOAD_WORKERS,
    media_batch_size: int = MEDIA_BATCH_SIZE,
    net: NetworkTracker | None = None,
    fast_mode: bool = False,
) -> list[tuple[str, int]]:
    """Сохраняет выбранные темы форума в отдельные архивы."""
    with telethon_session_guard():
        return await _sync_forum_topics_to_archive_impl(
            api_id=api_id,
            api_hash=api_hash,
            session_name=session_name,
            chat_ref=chat_ref,
            store=store,
            topics=topics,
            limit=limit,
            cancel_event=cancel_event,
            on_progress=on_progress,
            download_videos=download_videos,
            download_photos=download_photos,
            download_audio=download_audio,
            download_files=download_files,
            media_workers=media_workers,
            media_batch_size=media_batch_size,
            net=net,
            fast_mode=fast_mode,
        )


async def _sync_forum_topics_to_archive_impl(
    *,
    api_id: int,
    api_hash: str,
    session_name: str,
    chat_ref: Any,
    store: ArchiveStore,
    topics: list[ForumTopicInfo],
    limit: int | None = None,
    cancel_event: Optional[threading.Event] = None,
    on_progress: ProgressCallback | None = None,
    download_videos: bool = True,
    download_photos: bool = True,
    download_audio: bool = True,
    download_files: bool = True,
    media_workers: int = MEDIA_DOWNLOAD_WORKERS,
    media_batch_size: int = MEDIA_BATCH_SIZE,
    net: NetworkTracker | None = None,
    fast_mode: bool = False,
) -> list[tuple[str, int]]:
    if not topics:
        return []

    client = TelegramClient(session_name, api_id, api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError("Сессия не авторизована.")

    tracker = net if net is not None else NetworkTracker()
    dl_lock = asyncio.Lock()
    results: list[tuple[str, int]] = []
    total = len(topics)
    try:
        for i, topic in enumerate(topics, start=1):
            if cancel_event is not None and cancel_event.is_set():
                break
            slug, count = await _sync_chat_to_archive_impl(
                api_id=api_id,
                api_hash=api_hash,
                session_name=session_name,
                chat_ref=chat_ref,
                store=store,
                limit=limit,
                forum_topic_id=topic.id,
                forum_topic_title=topic.title,
                forum_topic_reply_to=topic.reply_to,
                cancel_event=cancel_event,
                on_progress=on_progress,
                download_videos=download_videos,
                download_photos=download_photos,
                download_audio=download_audio,
                download_files=download_files,
                media_workers=media_workers,
                media_batch_size=media_batch_size,
                client=client,
                net=tracker,
                topic_index=i,
                topic_total=total,
                download_lock=dl_lock,
                fast_mode=fast_mode,
            )
            results.append((slug, count))
        return results
    finally:
        await client.disconnect()
