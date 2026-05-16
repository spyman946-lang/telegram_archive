"""Проверка и догрузка новых сообщений из просмотрщика."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from telethon import TelegramClient

from app_paths import default_session_base, settings_path
from archive_options import ArchiveMediaOptions
from archive_store import ArchiveStore
from archive_sync import _sync_chat_to_archive_impl
from sync_progress import NetworkTracker, SyncProgress
from telethon_guard import telethon_session_guard


@dataclass
class ArchiveSyncTarget:
    slug: str
    title: str
    chat_id: int
    forum_topic_id: int | None = None
    forum_topic_title: str | None = None
    forum_topic_reply_to: int | None = None


def load_app_settings() -> dict[str, Any]:
    p = settings_path()
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def sync_credentials() -> tuple[int, str, str]:
    data = load_app_settings()
    api_id = data.get("api_id")
    api_hash = str(data.get("api_hash", "")).strip()
    if not api_id or not api_hash:
        raise RuntimeError(
            "Нет api_id/api_hash. Укажите ключи в программе (вкладка «Подключение»)."
        )
    return int(api_id), api_hash, str(default_session_base())


def media_options_from_settings() -> ArchiveMediaOptions:
    return ArchiveMediaOptions.from_settings(load_app_settings())


def target_from_archive(store: ArchiveStore, slug: str) -> ArchiveSyncTarget | None:
    info = store.get_archive_by_slug(slug)
    if info is None:
        return None
    meta_path = store.archive_dir(slug) / "meta.json"
    meta: dict[str, Any] = {}
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    chat_id = int(meta.get("chat_id", info.chat_id))
    ftid = meta.get("forum_topic_id")
    ftitle = meta.get("forum_topic_title")
    freply = meta.get("forum_topic_reply_to")
    return ArchiveSyncTarget(
        slug=slug,
        title=info.title,
        chat_id=chat_id,
        forum_topic_id=int(ftid) if ftid is not None else None,
        forum_topic_title=str(ftitle) if ftitle else None,
        forum_topic_reply_to=int(freply) if freply is not None else None,
    )


async def _latest_remote_message_id(
    client: TelegramClient,
    target: ArchiveSyncTarget,
) -> int | None:
    entity = await client.get_entity(target.chat_id)
    reply_ids: list[int] = []
    if target.forum_topic_id is not None:
        reply_ids.append(int(target.forum_topic_id))
        if target.forum_topic_reply_to is not None:
            rid = int(target.forum_topic_reply_to)
            if rid not in reply_ids:
                reply_ids.append(rid)

    last_err: BaseException | None = None
    for rid in reply_ids or [None]:
        kw: dict[str, Any] = {"limit": 1}
        if rid is not None:
            kw["reply_to"] = rid
        try:
            msgs = await client.get_messages(entity, **kw)
            if msgs and msgs[0].id:
                return int(msgs[0].id)
        except Exception as e:
            last_err = e
            continue
    if last_err is not None and not reply_ids:
        raise last_err
    return None


async def check_archive_updates(
    store: ArchiveStore,
    slug: str,
) -> dict[str, Any]:
    """Сравнивает последнее сообщение в архиве и в Telegram."""
    target = target_from_archive(store, slug)
    if target is None:
        raise ValueError(f"Архив не найден: {slug}")

    info = store.get_archive_by_slug(slug)
    assert info is not None
    local_max = store.max_message_id(info.id)

    with telethon_session_guard():
        return await _check_archive_updates_impl(store, slug, target, info, local_max)


async def _check_archive_updates_impl(
    store: ArchiveStore,
    slug: str,
    target: ArchiveSyncTarget,
    info: Any,
    local_max: int | None,
) -> dict[str, Any]:
    api_id, api_hash, session = sync_credentials()
    client = TelegramClient(session, api_id, api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            return {
                "slug": slug,
                "title": target.title,
                "authorized": False,
                "local_count": info.message_count,
                "local_max_id": local_max,
                "remote_max_id": None,
                "has_new": False,
                "estimated_new": 0,
                "message": "Сначала войдите в Telegram в программе.",
            }

        remote_max = await _latest_remote_message_id(client, target)
        has_new = False
        estimated = 0
        if remote_max is None:
            msg = "В Telegram нет сообщений для этого чата/темы."
        elif local_max is None:
            has_new = True
            estimated = 1
            msg = "Архив пуст — можно загрузить переписку."
        elif remote_max > local_max:
            has_new = True
            estimated = min(500, remote_max - local_max)
            msg = f"Есть новые сообщения (примерно от {estimated} и больше)."
        else:
            msg = "Новых сообщений не обнаружено."

        return {
            "slug": slug,
            "title": target.title,
            "authorized": True,
            "local_count": info.message_count,
            "local_max_id": local_max,
            "remote_max_id": remote_max,
            "has_new": has_new,
            "estimated_new": estimated,
            "message": msg,
        }
    finally:
        await client.disconnect()


async def check_all_archives(store: ArchiveStore) -> dict[str, Any]:
    archives = store.list_archives()
    items: list[dict[str, Any]] = []
    authorized = True
    for a in archives:
        try:
            row = await check_archive_updates(store, a.slug)
        except Exception as e:
            row = {
                "slug": a.slug,
                "title": a.title,
                "authorized": False,
                "has_new": False,
                "estimated_new": 0,
                "message": str(e),
                "error": str(e),
            }
        if not row.get("authorized", True):
            authorized = False
        items.append(row)
    with_new = sum(1 for x in items if x.get("has_new"))
    return {
        "authorized": authorized,
        "archives": items,
        "with_new": with_new,
        "total": len(items),
    }


async def run_archive_sync(
    store: ArchiveStore,
    slug: str,
    *,
    on_progress: Callable[[SyncProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    with telethon_session_guard():
        return await _run_archive_sync_impl(
            store, slug, on_progress=on_progress, cancel_event=cancel_event
        )


async def _run_archive_sync_impl(
    store: ArchiveStore,
    slug: str,
    *,
    on_progress: Callable[[SyncProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    target = target_from_archive(store, slug)
    if target is None:
        raise ValueError(f"Архив не найден: {slug}")

    api_id, api_hash, session = sync_credentials()
    media = media_options_from_settings()
    net = NetworkTracker()

    slug_out, new_count = await _sync_chat_to_archive_impl(
        api_id=api_id,
        api_hash=api_hash,
        session_name=session,
        chat_ref=target.chat_id,
        store=store,
        slug=slug,
        forum_topic_id=target.forum_topic_id,
        forum_topic_title=target.forum_topic_title,
        forum_topic_reply_to=target.forum_topic_reply_to,
        cancel_event=cancel_event,
        on_progress=on_progress,
        download_photos=media.download_photos,
        download_videos=media.download_videos,
        download_audio=media.download_audio,
        download_files=media.download_files,
        media_workers=media.media_workers,
        media_batch_size=media.media_batch_size,
        net=net,
        fast_mode=media.fast_mode,
    )

    info = store.get_archive_by_slug(slug_out)
    return {
        "slug": slug_out,
        "new_count": new_count,
        "message_count": info.message_count if info else 0,
        "bytes_downloaded": net.app_bytes,
    }


class ViewerSyncRunner:
    """Фоновая синхронизация для HTTP API просмотрщика."""

    def __init__(self, store: ArchiveStore) -> None:
        self.store = store
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._job: dict[str, Any] = {
            "status": "idle",
            "slug": None,
            "progress": None,
            "result": None,
            "error": None,
        }

    def set_store(self, store: ArchiveStore) -> None:
        self.store = store

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._job)

    def is_busy(self) -> bool:
        with self._lock:
            return self._job.get("status") == "running"

    def cancel(self) -> None:
        self._cancel.set()

    def start(self, slug: str) -> dict[str, Any]:
        with self._lock:
            if self._job.get("status") == "running":
                return {
                    "ok": False,
                    "error": "Уже выполняется синхронизация. Дождитесь завершения.",
                    "job": dict(self._job),
                }
        self._cancel.clear()

        def _progress(prog: SyncProgress) -> None:
            with self._lock:
                self._job["progress"] = {
                    "phase": prog.phase,
                    "message_index": prog.message_index,
                    "message_total": prog.message_total,
                    "new_count": prog.new_count,
                    "skipped_count": prog.skipped_count,
                    "elapsed_sec": prog.elapsed_sec,
                }

        def _run() -> None:
            with self._lock:
                self._job = {
                    "status": "running",
                    "slug": slug,
                    "started_at": time.time(),
                    "progress": None,
                    "result": None,
                    "error": None,
                }
            try:
                result = asyncio.run(
                    run_archive_sync(
                        self.store,
                        slug,
                        on_progress=_progress,
                        cancel_event=self._cancel,
                    )
                )
                with self._lock:
                    self._job["status"] = "done"
                    self._job["result"] = result
            except Exception as e:
                with self._lock:
                    self._job["status"] = "error"
                    self._job["error"] = str(e)
            finally:
                self._cancel.clear()

        self._thread = threading.Thread(target=_run, daemon=True, name="viewer-sync")
        self._thread.start()
        return {"ok": True, "job": self.snapshot()}
