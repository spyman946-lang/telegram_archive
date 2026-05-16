# -*- coding: utf-8 -*-
"""Сборка Telegram Archive в exe (PyInstaller). Запуск: python build_exe.py"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST_NAME = "TelegramArchive"
VIEWER = ROOT / "viewer"


def main() -> None:
    if not VIEWER.is_dir():
        raise SystemExit(f"Нет папки viewer: {VIEWER}")

    sep = os.pathsep
    add_viewer = f"{VIEWER}{sep}viewer"

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        "--name",
        DIST_NAME,
        f"--add-data={add_viewer}",
        "--collect-submodules",
        "telethon",
        "--hidden-import",
        "PIL._tkinter_finder",
        "--hidden-import",
        "qrcode",
        "--hidden-import",
        "psutil",
        "--hidden-import",
        "requests",
        "--hidden-import",
        "bs4",
        "--hidden-import",
        "api_keys_dialog",
        "--hidden-import",
        "mytelegram_client",
        "--hidden-import",
        "api_user_storage",
        str(ROOT / "archive_gui.py"),
    ]
    try:
        import cryptg  # noqa: F401
    except ImportError:
        pass
    else:
        cmd.extend(["--hidden-import", "cryptg"])

    print("Сборка:", " ".join(cmd))
    subprocess.run(cmd, cwd=str(ROOT), check=True)

    dist = ROOT / "dist" / DIST_NAME
    if not dist.is_dir():
        raise SystemExit(f"Не найдена папка сборки: {dist}")

    for name in ("portable.marker", "ПЕРВЫЙ_ЗАПУСК.txt", "README.txt", "README.md"):
        src = ROOT / name
        if src.is_file():
            shutil.copy2(src, dist / name)

    (dist / "archives").mkdir(exist_ok=True)
    (dist / "data").mkdir(exist_ok=True)

    exe = dist / f"{DIST_NAME}.exe"
    print()
    print("Готово.")
    print(f"  Папка: {dist}")
    print(f"  Запуск: {exe}")


if __name__ == "__main__":
    main()
