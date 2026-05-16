"""Каталоги данных приложения Telegram Archive."""

from __future__ import annotations

import getpass
import os
import sys
import tempfile
from pathlib import Path

_app_data_dir_cache: Path | None = None
_install_dir_cache: Path | None = None


def app_install_dir() -> Path:
    """Папка с программой (рядом с .exe или со скриптом archive_gui.py)."""
    global _install_dir_cache
    if _install_dir_cache is not None:
        return _install_dir_cache
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parent
    _install_dir_cache = base
    return base


def app_data_dir() -> Path:
    """Настройки и сессия Telethon (AppData / профиль пользователя)."""
    global _app_data_dir_cache
    portable = app_install_dir() / "portable.marker"
    if portable.is_file():
        d = app_install_dir() / "data"
        d.mkdir(parents=True, exist_ok=True)
        _app_data_dir_cache = d
        return d
    if _app_data_dir_cache is not None:
        return _app_data_dir_cache

    candidates: list[Path] = []
    if sys.platform == "win32":
        for env in ("APPDATA", "LOCALAPPDATA"):
            raw = os.environ.get(env, "").strip()
            if raw:
                candidates.append(Path(raw) / "TelegramArchive")
        candidates.append(Path.home() / "TelegramArchive")
        try:
            user = getpass.getuser()
        except Exception:
            user = "user"
        candidates.append(Path(tempfile.gettempdir()) / f"TelegramArchive_{user}")
    elif sys.platform == "darwin":
        candidates.append(Path.home() / "Library" / "Application Support" / "TelegramArchive")
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        if xdg:
            candidates.append(Path(xdg) / "TelegramArchive")
        candidates.append(Path.home() / ".config" / "TelegramArchive")

    for d in candidates:
        try:
            d.mkdir(parents=True, exist_ok=True)
            probe = d / ".write_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            _app_data_dir_cache = d
            return d
        except OSError:
            continue

    raise RuntimeError("Не удалось создать каталог данных Telegram Archive.")


def default_session_base() -> Path:
    return app_data_dir() / "telethon_user"


def default_archives_root() -> Path:
    """Архивы по умолчанию: папка archives рядом с программой."""
    d = app_install_dir() / "archives"
    d.mkdir(parents=True, exist_ok=True)
    return d


def settings_path() -> Path:
    return app_data_dir() / "settings.json"
