"""Прогресс синхронизации, ETA и учёт трафика."""

from __future__ import annotations

import time
from dataclasses import dataclass

import psutil


def format_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} Б"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} КБ"
    if n < 1024 * 1024 * 1024:
        return f"{n / (1024 * 1024):.2f} МБ"
    return f"{n / (1024 * 1024 * 1024):.2f} ГБ"


def format_eta(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "—"
    s = max(1, int(round(seconds)))
    if s < 60:
        return f"~{s} сек"
    if s < 3600:
        m, sec = divmod(s, 60)
        return f"~{m} мин {sec} сек" if sec else f"~{m} мин"
    h, rem = divmod(s, 3600)
    m = rem // 60
    return f"~{h} ч {m} мин" if m else f"~{h} ч"


_PHASE_LABELS = {
    "start": "Подготовка",
    "skip": "Пропуск (уже в архиве)",
    "media": "Загрузка медиа (пакет)",
    "file": "Копирование файла",
    "saved": "Запись в архив",
    "stop": "Остановка",
    "done": "Завершение",
}


@dataclass
class SyncProgress:
    message_index: int
    message_total: int | None
    phase: str
    topic_index: int = 1
    topic_total: int = 1
    topic_title: str = ""
    bytes_downloaded: int = 0
    elapsed_sec: float = 0.0
    new_count: int = 0
    skipped_count: int = 0
    media_batch: int = 0
    current_file: str = ""
    current_file_n: int = 0
    current_file_total: int = 0
    current_message_id: int | None = None

    @property
    def eta_sec(self) -> float | None:
        if self.message_total is None or self.message_total <= 0:
            return None
        if self.message_index <= 0 or self.elapsed_sec <= 0:
            return None
        remaining = max(0, self.message_total - self.message_index)
        if remaining == 0:
            return 0.0
        return (self.elapsed_sec / self.message_index) * remaining

    def percent(self) -> float | None:
        if self.message_total is None or self.message_total <= 0:
            return None
        return min(100.0, 100.0 * self.message_index / self.message_total)

    def phase_label(self) -> str:
        return _PHASE_LABELS.get(self.phase, self.phase)

    def status_line(self) -> str:
        parts: list[str] = [self.phase_label()]
        if self.current_file and self.phase in ("media", "file"):
            name = self.current_file
            if len(name) > 42:
                name = "…" + name[-39:]
            parts.append(name)
        if self.topic_total > 1:
            parts.append(f"тема {self.topic_index}/{self.topic_total}")
        if self.message_total:
            pct = self.percent()
            pstr = f" {pct:.0f}%" if pct is not None else ""
            parts.append(f"{self.message_index}/{self.message_total}{pstr}")
        parts.append(f"новых {self.new_count}")
        if self.skipped_count:
            parts.append(f"пропущено {self.skipped_count}")
        parts.append(f"осталось {format_eta(self.eta_sec)}")
        return " · ".join(parts)

    def detail_block(self, *, live: bool = False) -> str:
        from datetime import datetime

        lines: list[str] = []
        if live:
            lines.append(f"Обновлено: {datetime.now().strftime('%H:%M:%S')}")
        lines.append(f"Этап: {self.phase_label()}")
        if self.topic_total > 1:
            title = self.topic_title or "—"
            lines.append(f"Подгруппа: {self.topic_index} из {self.topic_total} — {title}")
        if self.message_total:
            pct = self.percent()
            pct_s = f" ({pct:.0f}%)" if pct is not None else ""
            lines.append(
                f"Сообщения: обработано {self.message_index} из {self.message_total}{pct_s}"
            )
            left = max(0, self.message_total - self.message_index)
            lines.append(f"Осталось сообщений: {left}")
        else:
            lines.append(f"Обработано сообщений: {self.message_index}")
        lines.append(f"Новых в этом запуске: {self.new_count}")
        if self.skipped_count:
            lines.append(f"Уже были в архиве (пропуск): {self.skipped_count}")
        if self.media_batch:
            lines.append(f"Медиафайлов в текущем пакете: {self.media_batch}")
        if self.current_file:
            lines.append(f"▶ Сейчас копируется: {self.current_file}")
            if self.current_message_id is not None:
                lines.append(f"   Сообщение Telegram id: {self.current_message_id}")
            if self.current_file_total > 0:
                lines.append(
                    f"   Файл в пакете: {self.current_file_n} из {self.current_file_total}"
                )
        lines.append(f"Прошло времени: {format_duration(self.elapsed_sec)}")
        lines.append(f"Осталось по времени (оценка): {format_eta(self.eta_sec)}")
        if self.elapsed_sec > 0.3 and self.message_index > 0:
            speed = self.message_index / self.elapsed_sec
            lines.append(f"Скорость: {speed:.1f} сообщ./сек")
        if self.elapsed_sec > 0.3 and self.new_count > 0:
            dl_speed = self.new_count / self.elapsed_sec
            lines.append(f"Новых в секунду: {dl_speed:.2f}")
        if self.message_total and self.message_index > 0 and self.elapsed_sec > 0:
            bar_w = 24
            pct = self.percent() or 0.0
            filled = int(bar_w * pct / 100.0)
            bar = "█" * filled + "░" * (bar_w - filled)
            lines.append(f"Прогресс: [{bar}] {pct:.0f}%")
        lines.append(f"Загружено данных: {format_bytes(self.bytes_downloaded)}")
        return "\n".join(lines)


def format_duration(seconds: float) -> str:
    if seconds < 0:
        return "—"
    s = int(round(seconds))
    if s < 60:
        return f"{s} сек"
    m, sec = divmod(s, 60)
    if m < 60:
        return f"{m} мин {sec} сек" if sec else f"{m} мин"
    h, rem = divmod(m, 60)
    return f"{h} ч {rem} мин" if rem else f"{h} ч"


class NetworkTracker:
    """Счётчик байт программы и сетевой активности ПК (psutil)."""

    def __init__(self) -> None:
        self.app_bytes: int = 0
        self._summary_cache = ""
        self._summary_at = 0.0
        try:
            self._start_net = psutil.net_io_counters()
        except Exception:
            self._start_net = None

    def add(self, nbytes: int) -> None:
        if nbytes > 0:
            self.app_bytes += nbytes

    def add_file_path(self, path: str | None) -> None:
        if not path:
            return
        try:
            from pathlib import Path

            p = Path(path)
            if p.is_file():
                self.add(int(p.stat().st_size))
        except OSError:
            pass

    def summary(self, *, cache_sec: float = 0.45) -> str:
        now = time.monotonic()
        if self._summary_cache and (now - self._summary_at) < cache_sec:
            return self._summary_cache
        app = format_bytes(self.app_bytes)
        try:
            cur = psutil.net_io_counters()
            if cur is None or self._start_net is None:
                self._summary_cache = f"Программа: {app}"
            else:
                sent = cur.bytes_sent - self._start_net.bytes_sent
                recv = cur.bytes_recv - self._start_net.bytes_recv
                self._summary_cache = (
                    f"Программа: {app} | "
                    f"Сеть ПК: ↓{format_bytes(recv)} ↑{format_bytes(sent)}"
                )
        except Exception:
            self._summary_cache = f"Программа: {app}"
        self._summary_at = now
        return self._summary_cache


class SyncTimer:
    def __init__(self) -> None:
        self._t0 = time.monotonic()

    def elapsed(self) -> float:
        return time.monotonic() - self._t0
