"""Темы форума (подгруппы) в супергруппах Telegram."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from telethon import TelegramClient
from telethon.tl.types import Channel, ForumTopic as TlForumTopic
from telethon.tl.types import ForumTopicDeleted as TlForumTopicDeleted


@dataclass(frozen=True)
class ForumTopicInfo:
    id: int
    title: str
    top_message_id: int = 0

    @property
    def reply_to(self) -> int:
        """ID ветки для iter_messages (top_message надёжнее id темы)."""
        return self.top_message_id or self.id


async def resolve_channel_entity(client: TelegramClient, chat: Any) -> Any:
    """Получить канал/группу с актуальными флагами (forum и т.д.)."""
    entity = await client.get_entity(chat)
    if not isinstance(entity, Channel):
        return entity
    if not getattr(entity, "megagroup", False):
        return entity
    need_full = bool(getattr(entity, "min", False))
    if not need_full and getattr(entity, "forum", None) is not None:
        return entity
    try:
        from telethon.tl.functions.channels import GetFullChannelRequest

        full = await client(GetFullChannelRequest(channel=entity))
        for ch in full.chats:
            if isinstance(ch, Channel) and ch.id == entity.id:
                return ch
    except Exception:
        pass
    return entity


async def entity_is_forum(client: TelegramClient, chat: Any) -> bool:
    entity = await resolve_channel_entity(client, chat)
    if not isinstance(entity, Channel):
        return False
    if bool(getattr(entity, "forum", False)):
        return True
    # У «урезанного» entity флаг forum иногда отсутствует — пробуем запрос тем.
    try:
        sample = await _fetch_forum_topics_batch(
            client, entity, limit=1, offset_topic=0, offset_id=0, offset_date=None
        )
        return bool(sample)
    except Exception:
        return False


def _topic_title(item: Any) -> str:
    if isinstance(item, TlForumTopic):
        title = (getattr(item, "title", None) or "").strip()
        if title:
            return title
        if getattr(item, "title_missing", False):
            return f"Тема {item.id}"
        return f"Тема {item.id}"
    if isinstance(item, TlForumTopicDeleted):
        return f"(удалена) #{item.id}"
    tid = int(getattr(item, "id", 0) or 0)
    return f"Тема {tid}" if tid else "Тема"


async def _fetch_forum_topics_batch(
    client: TelegramClient,
    entity: Channel,
    *,
    limit: int,
    offset_topic: int,
    offset_id: int,
    offset_date: datetime | None,
    query: str | None = None,
) -> list[Any]:
    from telethon.tl.functions.messages import GetForumTopicsRequest

    result = await client(
        GetForumTopicsRequest(
            peer=entity,
            q=query,
            offset_date=offset_date,
            offset_id=offset_id,
            offset_topic=offset_topic,
            limit=limit,
        )
    )
    return list(getattr(result, "topics", None) or [])


async def list_forum_topics(
    client: TelegramClient, chat: Any, *, limit: int = 500, query: str | None = None
) -> list[ForumTopicInfo]:
    entity = await resolve_channel_entity(client, chat)
    if not isinstance(entity, Channel):
        return []

    topics: list[ForumTopicInfo] = []
    seen: set[int] = set()
    offset_topic = 0
    offset_id = 0
    offset_date: datetime | None = None
    q = (query or "").strip() or None

    while len(topics) < limit:
        batch_limit = min(100, limit - len(topics))
        try:
            batch = await _fetch_forum_topics_batch(
                client,
                entity,
                limit=batch_limit,
                offset_topic=offset_topic,
                offset_id=offset_id,
                offset_date=offset_date,
                query=q,
            )
        except Exception:
            if topics:
                break
            raise
        if not batch:
            break

        for item in batch:
            if isinstance(item, (TlForumTopic, TlForumTopicDeleted)):
                tid = int(item.id)
            else:
                tid = int(getattr(item, "id", 0) or 0)
            if tid <= 0 or tid in seen:
                continue
            seen.add(tid)
            top_msg = 0
            if isinstance(item, TlForumTopic):
                top_msg = int(getattr(item, "top_message", 0) or 0)
            topics.append(
                ForumTopicInfo(id=tid, title=_topic_title(item), top_message_id=top_msg)
            )

        if len(batch) < batch_limit:
            break

        last = batch[-1]
        if isinstance(last, TlForumTopic):
            offset_topic = int(last.id)
            offset_id = int(last.top_message)
            offset_date = last.date
        else:
            offset_topic = int(getattr(last, "id", 0) or 0)
        if offset_topic <= 0:
            break

    topics.sort(key=lambda t: (t.title.casefold(), t.id))
    return topics
