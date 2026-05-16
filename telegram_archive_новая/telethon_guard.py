"""Единая блокировка сессии Telethon (один клиент на файл сессии)."""

from __future__ import annotations

import threading
from contextlib import contextmanager

# RLock: вложенные вызовы (форум → sync_chat, догрузка → sync_chat) в одном потоке.
_session_lock = threading.RLock()


@contextmanager
def telethon_session_guard():
    """Не допускает одновременных подключений к одной сессии из разных потоков."""
    _session_lock.acquire()
    try:
        yield
    finally:
        _session_lock.release()
