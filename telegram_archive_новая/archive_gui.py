#!/usr/bin/env python3
"""
Telegram Archive — сохранение переписки с фото и видео и просмотр как в Telegram.

Запуск: python archive_gui.py
Ключи API: https://my.telegram.org/apps
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import re
import sqlite3
import sys
import threading
import time
import webbrowser
from urllib.parse import quote
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
import tkinter as tk
from typing import Any, Callable, Coroutine, Optional, TypeVar

import qrcode
from PIL import ImageTk
from telethon import TelegramClient
from telethon import errors as tg_errors

from login_codes import describe_sent_code

from app_paths import (
    app_data_dir,
    default_archives_root,
    default_session_base,
    settings_path,
)
from archive_estimate import estimate_archive_time
from archive_options import ArchiveMediaOptions
from archive_store import ArchiveStore
from archive_sync import parse_chat_ref, sync_chat_to_archive, sync_forum_topics_to_archive
from forum_topics import ForumTopicInfo, entity_is_forum, list_forum_topics
from sync_progress import (
    NetworkTracker,
    SyncProgress,
    format_bytes,
    format_duration,
    format_eta,
)
from viewer_server import ArchiveViewerServer
from viewer_sync import (
    ViewerSyncRunner,
    check_all_archives,
    check_archive_updates,
    run_archive_sync,
)

try:
    from api_keys_dialog import open_api_keys_dialog
except ImportError:
    open_api_keys_dialog = None  # type: ignore

T = TypeVar("T")


def _env_int(name: str) -> Optional[int]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def install_tentry_clipboard(root: tk.Misc) -> None:
    """
    Во многих сборках Tk / при русской раскладке стандартная вставка в ttk.Entry
    ведёт себя непредсказуемо. Явные Ctrl+V, Shift+Insert и меню по ПКМ.
    """

    def _paste(ev: tk.Event) -> str:
        w = ev.widget
        try:
            clip = root.clipboard_get()
        except tk.TclError:
            return "break"
        try:
            w.delete("sel.first", "sel.last")
        except tk.TclError:
            pass
        w.insert("insert", clip)
        return "break"

    def _sel_all(ev: tk.Event) -> str:
        w = ev.widget
        w.select_range(0, tk.END)
        w.icursor(tk.END)
        return "break"

    def _popup(ev: tk.Event) -> None:
        w = ev.widget

        def do_paste() -> None:
            try:
                clip = root.clipboard_get()
            except tk.TclError:
                return
            try:
                w.delete("sel.first", "sel.last")
            except tk.TclError:
                pass
            w.insert("insert", clip)

        def do_copy() -> None:
            try:
                if w.selection_present():
                    root.clipboard_clear()
                    root.clipboard_append(w.selection_get())
            except tk.TclError:
                pass

        def do_cut() -> None:
            do_copy()
            try:
                w.delete("sel.first", "sel.last")
            except tk.TclError:
                pass

        menu = tk.Menu(w, tearoff=0)
        menu.add_command(label="Вставить", command=do_paste)
        menu.add_command(label="Копировать", command=do_copy)
        menu.add_command(label="Вырезать", command=do_cut)
        menu.add_separator()
        menu.add_command(
            label="Выделить всё",
            command=lambda: (w.select_range(0, tk.END), w.icursor(tk.END)),
        )
        try:
            menu.tk_popup(ev.x_root, ev.y_root)
        finally:
            menu.grab_release()

    cls = "TEntry"
    for seq in ("<Control-v>", "<Control-V>", "<Shift-Insert>"):
        root.bind_class(cls, seq, _paste)
    for seq in ("<Control-a>", "<Control-A>"):
        root.bind_class(cls, seq, _sel_all)
    root.bind_class(cls, "<Button-3>", _popup)
    if sys.platform == "darwin":
        root.bind_class(cls, "<Button-2>", _popup)


class TelegramArchiveApp:
    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.title("Telegram Archive — сохранение чатов")
        self.root.minsize(640, 520)
        self.root.geometry("820x780")
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._loop_ready = threading.Event()
        threading.Thread(target=self._run_loop_thread, daemon=True).start()
        if not self._loop_ready.wait(timeout=10):
            messagebox.showerror("Ошибка", "Не удалось запустить фоновый цикл.")
            raise SystemExit(1)

        self._sync_cancel = threading.Event()
        self._net_tracker: Optional[NetworkTracker] = None
        self._sync_indeterminate = False
        self._last_sync_progress: SyncProgress | None = None
        self._pending_sync_progress: SyncProgress | None = None
        self._sync_progress_after_id: str | None = None
        self._sync_report_header_text = ""
        self._report_task_kind = "idle"
        self._report_log_lines: list[str] = []
        self._task_busy = 0
        self._last_status_line = ""
        self._phone_client: Optional[TelegramClient] = None
        self._qr_client: Optional[TelegramClient] = None
        self._qr_stop = threading.Event()
        self._qr_photo: Any = None
        self._viewer: Optional[ArchiveViewerServer] = None
        self._archive_sync_runner: Optional[ViewerSyncRunner] = None
        self._sync_check_cache: dict[str, dict[str, Any]] = {}
        self._sync_tab_poll_id: str | None = None
        self._sync_tab_queue: list[str] = []
        self._sync_tab_current_slug: str | None = None
        self._sync_tab_batch_total = 0
        self._sync_tab_batch_done = 0
        self._sync_tab_batch_results: list[tuple[str, int]] = []
        self.store = ArchiveStore(default_archives_root())
        self.archives_path_display = tk.StringVar(value=str(self.store.root))

        self.api_id_var = tk.StringVar()
        self.api_hash_var = tk.StringVar()
        self.phone_var = tk.StringVar()
        self.chat_var = tk.StringVar()
        self.chat_combo_var = tk.StringVar()
        self.group_combo_var = tk.StringVar()
        self.chat_search_var = tk.StringVar()
        self._dialog_labels: list[str] = []
        self._dialog_refs: list[Any] = []
        self._group_labels: list[str] = []
        self._group_refs: list[Any] = []
        self._forum_topics: list[ForumTopicInfo] = []
        self._topic_check_vars: dict[int, tk.BooleanVar] = {}
        self._topic_filtered_indices: list[int] = []
        self.topic_search_var = tk.StringVar()
        self.forum_topics_status = tk.StringVar(
            value="Для группы с подтемами: выберите чат и нажмите «Загрузить подгруппы»."
        )
        self.limit_var = tk.StringVar()
        self.text_only_var = tk.BooleanVar(value=False)
        self.download_photos_var = tk.BooleanVar(value=True)
        self.download_videos_var = tk.BooleanVar(value=True)
        self.download_audio_var = tk.BooleanVar(value=True)
        self.download_files_var = tk.BooleanVar(value=True)
        self.media_workers_var = tk.StringVar(value="3")
        self.media_batch_var = tk.StringVar(value="16")
        self.fast_mode_var = tk.BooleanVar(value=False)
        self._report_tick_after_id: str | None = None
        self._report_started_at = 0.0
        self._last_report_body = ""
        self._last_net_summary_at = 0.0
        self._last_file_log_key: tuple[str, int] | None = None
        self.archives_dir_var = tk.StringVar(value=str(default_archives_root()))
        self.status_var = tk.StringVar(value="Готов.")
        self.sync_status_var = tk.StringVar(value="Архивация не запускалась.")
        self.sync_tab_status_var = tk.StringVar(
            value="Проверьте архивы на новые сообщения в Telegram."
        )
        self.code_delivery_var = tk.StringVar(
            value="Код обычно приходит в приложение Telegram, а не в SMS."
        )

        self._load_settings()
        self._apply_archives_root_from_settings()
        if not self.api_id_var.get().strip() and _env_int("TELEGRAM_API_ID"):
            self.api_id_var.set(str(_env_int("TELEGRAM_API_ID")))
        if not self.api_hash_var.get().strip():
            h = os.environ.get("TELEGRAM_API_HASH", "").strip()
            if h:
                self.api_hash_var.set(h)

        self._build_ui()
        install_tentry_clipboard(self.root)
        self._refresh_archive_list()

    def _run_loop_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._loop_ready.set()
        loop.run_forever()

    def _schedule(
        self, coro: Coroutine[Any, Any, T], on_done: Optional[Callable[[asyncio.Future[T]], None]] = None
    ) -> None:
        assert self._loop is not None
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)

        def _cb(f: asyncio.Future[T]) -> None:
            if on_done:
                self.root.after(0, lambda: on_done(f))

        fut.add_done_callback(_cb)

    def _parse_api(self, *, fix_fields: bool = False) -> tuple[int, str, str]:
        raw_id = self.api_id_var.get()
        raw_hash = self.api_hash_var.get()
        for ch in ("\ufeff", "\u200b", "\u200c", "\u200d"):
            raw_id = raw_id.replace(ch, "")
            raw_hash = raw_hash.replace(ch, "")
        api_hash = "".join(raw_hash.split())
        api_id_s = raw_id.strip()
        m = re.search(r"\d{5,12}", api_id_s)
        if m:
            api_id_s = m.group(0)
        session = str(default_session_base())
        if not api_id_s or not api_hash:
            raise ValueError("Укажите api_id и api_hash (my.telegram.org).")
        if not re.fullmatch(r"(?i)[0-9a-f]{32}", api_hash):
            raise ValueError(
                "api_hash — 32 символа (0–9, a–f). Не путайте с api_id (короткое число)."
            )
        try:
            api_id = int(api_id_s)
        except ValueError as e:
            raise ValueError("api_id должен быть целым числом с my.telegram.org.") from e
        if fix_fields:
            self.api_id_var.set(str(api_id))
            self.api_hash_var.set(api_hash)
        return api_id, api_hash, session

    @staticmethod
    def _normalize_phone(phone: str) -> str:
        p = phone.strip()
        if p and not p.startswith("+"):
            digits = re.sub(r"\D", "", p)
            if digits.startswith("8") and len(digits) == 11:
                p = "+7" + digits[1:]
            elif digits.startswith("7") and len(digits) == 11:
                p = "+" + digits
            elif digits:
                p = "+" + digits
        return p

    @staticmethod
    def _normalize_code(code: str) -> str:
        return re.sub(r"\s+", "", code.strip())

    def _error_hint(self, exc: BaseException) -> str:
        msg_l = str(exc).lower()
        if isinstance(exc, tg_errors.FloodWaitError):
            sec = int(getattr(exc, "seconds", 60))
            return f"Слишком много запросов. Подождите {sec} сек. (~{max(1, sec // 60)} мин.) или войдите по QR."
        if isinstance(exc, tg_errors.SendCodeUnavailableError):
            return (
                "SMS сейчас недоступен. Telegram уже отправил код в приложение — "
                "откройте Telegram на телефоне, чат «Telegram»."
            )
        if isinstance(exc, tg_errors.PhoneNumberFloodError):
            return "Слишком много попыток для этого номера. Подождите несколько часов или войдите по QR."
        if isinstance(exc, tg_errors.PhoneCodeInvalidError):
            return "Неверный код. Введите цифры из Telegram без пробелов и нажмите «Войти» снова."
        if isinstance(exc, tg_errors.PhoneCodeExpiredError):
            return "Код устарел. Нажмите «Отправить код» ещё раз и введите новый."
        if isinstance(exc, tg_errors.PhoneNumberInvalidError):
            return "Неверный номер. Укажите в формате +79001234567."
        if isinstance(exc, tg_errors.ApiIdInvalidError):
            return "Проверьте api_id и api_hash на https://my.telegram.org/apps"
        if isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc).lower():
            return (
                "Файл сессии занят. Закройте вторую копию программы, "
                "завершите вход по QR/телефону и повторите."
            )
        if "database is locked" in msg_l or "session" in msg_l and "lock" in msg_l:
            return (
                "Сессия Telegram занята. Закройте просмотрщик/догрузку, "
                "перезапустите программу и повторите копирование."
            )
        if isinstance(exc, RuntimeError) and "Отправить код" in str(exc):
            return str(exc)
        if isinstance(exc, OSError) and getattr(exc, "winerror", None) == 10053:
            return (
                "Соединение с Telegram оборвалось (WinError 10053). "
                "Подождите 10–20 сек и повторите. Не запускайте две загрузки сразу; "
                "отключите VPN/антивирус, если мешают."
            )
        if "10053" in msg_l or "connectionaborted" in msg_l or "разорвала" in msg_l:
            return (
                "Соединение прервано. Повторите загрузку через минуту. "
                "Не открывайте просмотрщик и синхронизацию одновременно."
            )
        if "could not connect" in msg_l or isinstance(exc, (ConnectionError, TimeoutError)):
            return "Нет связи с Telegram. Проверьте интернет или VPN."
        return ""

    def _show_async_error(self, title: str, exc: BaseException) -> None:
        import traceback

        hint = self._error_hint(exc)
        body = str(exc) or type(exc).__name__
        if hint:
            body = f"{body}\n\n{hint}"
        tb = traceback.format_exception(type(exc), exc, exc.__traceback__)
        tail = "".join(tb).strip().splitlines()
        if len(tail) > 1:
            body += "\n\n" + "\n".join(tail[-3:])
        self.status_var.set(f"{title}: {exc}")
        messagebox.showerror(title, body)

    async def _ask_password_async(self) -> Optional[str]:
        assert self._loop is not None
        fut: asyncio.Future[Optional[str]] = self._loop.create_future()

        def ask() -> None:
            pwd = simpledialog.askstring(
                "Облачный пароль",
                "Включена двухэтапная аутентификация.\nВведите облачный пароль:",
                parent=self.root,
                show="*",
            )
            if not fut.done():
                self._loop.call_soon_threadsafe(fut.set_result, pwd)

        self.root.after(0, ask)
        return await fut

    def _build_ui(self) -> None:
        self._build_statusbar()

        main = ttk.Frame(self.root, padding=8)
        main.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(1, weight=1)

        self._build_menubar()

        nb = ttk.Notebook(main)
        nb.grid(row=0, column=0, sticky=tk.NSEW)
        main.rowconfigure(0, weight=1)

        tab_conn = ttk.Frame(nb, padding=4)
        tab_settings = ttk.Frame(nb, padding=4)
        tab_view = ttk.Frame(nb, padding=4)
        tab_sync = ttk.Frame(nb, padding=4)
        nb.add(tab_conn, text="Подключение")
        nb.add(tab_settings, text="Настройка")
        nb.add(tab_view, text="Просмотр")
        nb.add(tab_sync, text="Синхронизация")
        self._notebook = nb

        self._build_connection_tab(tab_conn)
        self._build_settings_tab(tab_settings)
        self._build_view_tab(tab_view)
        self._build_sync_tab(tab_sync)
        nb.bind("<<NotebookTabChanged>>", self._on_notebook_tab_changed)

        ttk.Label(
            main,
            text="Вставка в поля: Ctrl+V или Shift+Insert; правый клик → «Вставить».",
            font=("TkDefaultFont", 8),
            foreground="gray",
        ).grid(row=1, column=0, sticky=tk.W, pady=(4, 0))

    def _build_menubar(self) -> None:
        menubar = tk.Menu(self.root)
        file_menu = tk.Menu(menubar, tearoff=0)
        file_menu.add_command(label="Открыть папку архивов", command=self._open_archives_root_folder)
        file_menu.add_command(label="Открыть файл настроек…", command=self._open_settings_file)
        file_menu.add_separator()
        file_menu.add_command(label="Сохранить настройки", command=self._on_save_settings_menu)
        file_menu.add_separator()
        file_menu.add_command(label="Выход", command=self.root.quit)
        menubar.add_cascade(label="Файл", menu=file_menu)
        self.root.config(menu=menubar)

    def _build_scrollable_tab(self, parent: ttk.Frame) -> ttk.Frame:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)
        outer = ttk.Frame(parent)
        outer.grid(row=0, column=0, sticky=tk.NSEW)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(0, weight=1)
        canvas = tk.Canvas(outer, highlightthickness=0, borderwidth=0)
        vsb = ttk.Scrollbar(outer, orient=tk.VERTICAL, command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        canvas.grid(row=0, column=0, sticky=tk.NSEW)
        vsb.grid(row=0, column=1, sticky=tk.NS)
        body = ttk.Frame(canvas, padding=4)
        win = canvas.create_window((0, 0), window=body, anchor=tk.NW, tags="body")

        def _on_configure(_e: tk.Event) -> None:
            canvas.configure(scrollregion=canvas.bbox("all"))

        def _on_canvas_configure(e: tk.Event) -> None:
            canvas.itemconfig(win, width=e.width)

        def _wheel(e: tk.Event) -> None:
            if e.delta:
                canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")
            elif getattr(e, "num", None) == 4:
                canvas.yview_scroll(-3, "units")
            elif getattr(e, "num", None) == 5:
                canvas.yview_scroll(3, "units")

        body.bind("<Configure>", _on_configure)
        canvas.bind("<Configure>", _on_canvas_configure)
        for w in (canvas, body):
            w.bind("<MouseWheel>", _wheel)
            w.bind("<Button-4>", _wheel)
            w.bind("<Button-5>", _wheel)
        body.columnconfigure(1, weight=1)
        return body

    def _build_connection_tab(self, parent: ttk.Frame) -> None:
        body = self._build_scrollable_tab(parent)
        pad = {"padx": 4, "pady": 4}
        ttk.Label(
            body,
            text="Подключение к Telegram (ключи с my.telegram.org/apps)",
            font=("TkDefaultFont", 9, "bold"),
        ).grid(row=0, column=0, columnspan=2, sticky=tk.W, **pad)
        ttk.Label(body, text="api_id").grid(row=1, column=0, sticky=tk.W, **pad)
        ttk.Entry(body, textvariable=self.api_id_var, width=40).grid(
            row=1, column=1, sticky=tk.EW, **pad
        )
        ttk.Label(body, text="api_hash").grid(row=2, column=0, sticky=tk.W, **pad)
        ttk.Entry(body, textvariable=self.api_hash_var, width=40).grid(
            row=2, column=1, sticky=tk.EW, **pad
        )
        if open_api_keys_dialog:
            ttk.Button(
                body,
                text="Помощник: получить api_id и api_hash…",
                command=self._on_api_helper,
            ).grid(row=3, column=0, columnspan=2, sticky=tk.W, **pad)
        login_nb = ttk.Notebook(body)
        login_nb.grid(row=4, column=0, columnspan=2, sticky=tk.NSEW, pady=8)
        tab_phone = ttk.Frame(login_nb, padding=8)
        tab_qr = ttk.Frame(login_nb, padding=8)
        login_nb.add(tab_phone, text="Вход: телефон")
        login_nb.add(tab_qr, text="Вход: QR (рекомендуется)")
        self._build_login_tab(tab_phone)
        self._build_qr_tab(tab_qr)
        ttk.Label(
            body,
            text=f"Сессия и settings.json: {app_data_dir()}",
            font=("TkDefaultFont", 8),
            wraplength=560,
        ).grid(row=5, column=0, columnspan=2, sticky=tk.W, **pad)

    def _build_statusbar(self) -> None:
        bottom = ttk.Frame(self.root)
        bottom.pack(side=tk.BOTTOM, fill=tk.BOTH, expand=False)

        report_fr = ttk.LabelFrame(
            bottom, text="Отчёт копирования и синхронизации", padding=(6, 4)
        )
        report_fr.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        report_fr.rowconfigure(1, weight=1)
        report_fr.columnconfigure(0, weight=1)
        self._report_live_var = tk.StringVar(value="")
        ttk.Label(
            report_fr,
            textvariable=self._report_live_var,
            font=("Consolas", 9, "bold"),
            anchor=tk.W,
            wraplength=720,
        ).grid(row=0, column=0, columnspan=2, sticky=tk.EW, pady=(0, 4))
        report_sb = ttk.Scrollbar(report_fr, orient=tk.VERTICAL)
        self._sync_report = tk.Text(
            report_fr,
            height=10,
            wrap=tk.WORD,
            state=tk.DISABLED,
            font=("Consolas", 9),
            yscrollcommand=report_sb.set,
        )
        report_sb.configure(command=self._sync_report.yview)
        self._sync_report.grid(row=1, column=0, sticky=tk.NSEW)
        report_sb.grid(row=1, column=1, sticky=tk.NS)
        self._set_sync_report(
            "Здесь отображается ход копирования и синхронизации:\n"
            "• вкладка «Настройка» — сохранение чата в архив;\n"
            "• вкладка «Синхронизация» — проверка и догрузка новых сообщений.\n\n"
            "Строка внизу — краткий статус, это окно — подробный отчёт."
        )

        bar = ttk.Frame(bottom, padding=(8, 4))
        bar.pack(side=tk.TOP, fill=tk.X)
        self.statusbar_text = tk.StringVar(value="Готов.")
        self.statusbar_eta = tk.StringVar(value="")
        self.statusbar_net = tk.StringVar(value="Трафик: 0 Б")
        self.statusbar_progress = ttk.Progressbar(
            bar, mode="determinate", length=200, maximum=100, value=0
        )
        self.statusbar_progress.pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Label(bar, textvariable=self.statusbar_eta, anchor=tk.E).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Label(bar, textvariable=self.statusbar_net, anchor=tk.E).pack(side=tk.RIGHT, padx=(6, 0))
        self._statusbar_label = ttk.Label(bar, textvariable=self.statusbar_text, anchor=tk.W)
        self._statusbar_label.pack(side=tk.LEFT, fill=tk.X, expand=True)

    def _set_sync_report(self, text: str) -> None:
        self._sync_report.configure(state=tk.NORMAL)
        self._sync_report.delete("1.0", tk.END)
        self._sync_report.insert(tk.END, text.rstrip() + "\n")
        self._sync_report.configure(state=tk.DISABLED)
        self._sync_report.see(tk.END)

    def _append_sync_report(self, line: str) -> None:
        self._sync_report.configure(state=tk.NORMAL)
        self._sync_report.insert(tk.END, line.rstrip() + "\n")
        self._sync_report.configure(state=tk.DISABLED)
        self._sync_report.see(tk.END)

    def _report_kind_title(self) -> str:
        titles = {
            "copy": "Копирование в архив",
            "sync": "Синхронизация с Telegram",
            "check": "Проверка архивов",
            "idle": "Готов",
        }
        return titles.get(self._report_task_kind, "Операция")

    def _report_log(self, message: str) -> None:
        from datetime import datetime

        ts = datetime.now().strftime("%H:%M:%S")
        self._report_log_lines.append(f"{ts}  {message.rstrip()}")
        if len(self._report_log_lines) > 80:
            self._report_log_lines = self._report_log_lines[-80:]

    def _compose_bottom_report(
        self,
        *,
        body: str,
        include_header: bool = True,
        include_log: bool = True,
    ) -> str:
        lines: list[str] = [f"═══ {self._report_kind_title()} ═══"]
        if include_header and self._sync_report_header_text:
            lines.append(self._sync_report_header_text)
            lines.append("")
        lines.append(body.rstrip())
        if include_log and self._report_log_lines:
            lines.append("")
            lines.append("── Журнал ──")
            lines.extend(self._report_log_lines[-25:])
        return "\n".join(lines)

    def _refresh_bottom_report_from_progress(self, prog: SyncProgress) -> None:
        if prog.current_file and prog.phase in ("media", "file"):
            live = f"▶ Копируется: {prog.current_file}"
            if prog.current_file_total > 0:
                live += f"  ({prog.current_file_n}/{prog.current_file_total})"
            if prog.current_message_id is not None:
                live += f"  · сообщ. {prog.current_message_id}"
            self._report_live_var.set(live)
        elif prog.phase == "saved":
            self._report_live_var.set("💾 Запись пакета в базу архива…")
        elif prog.phase == "skip":
            self._report_live_var.set("⏭ Пропуск уже сохранённых сообщений…")
        elif prog.phase == "start":
            self._report_live_var.set("⏳ Подключение и подготовка…")
        else:
            self._report_live_var.set(prog.status_line()[:200])

        body_parts: list[str] = ["── Текущий ход ──"]
        if self._report_task_kind == "sync" and self._sync_tab_batch_total > 0:
            cur = self._sync_tab_batch_done + (1 if self._sync_tab_current_slug else 0)
            body_parts.append(
                f"Очередь архивов: {cur} из {self._sync_tab_batch_total}"
            )
            if self._sync_tab_current_slug:
                body_parts.append(
                    f"Сейчас: {self._archive_label(self._sync_tab_current_slug)}"
                )
            left_q = len(self._sync_tab_queue)
            if left_q:
                body_parts.append(f"Ожидают в очереди: {left_q}")
            body_parts.append("")
        body_parts.append(prog.detail_block(live=True))
        if self._net_tracker:
            body_parts.append(f"Сеть: {self._net_tracker.summary()}")
        body = "\n".join(body_parts)
        full = self._compose_bottom_report(body=body)
        if full != self._last_report_body:
            self._last_report_body = full
            self._set_sync_report(full)

    def _begin_report_task(self, kind: str, header: str, *, log: str | None = None) -> None:
        self._report_task_kind = kind
        self._sync_report_header_text = header
        self._report_log_lines = []
        self._last_report_body = ""
        self._last_file_log_key = None
        self._report_live_var.set("Запуск…")
        if log:
            self._report_log(log)
        self._set_sync_report(
            self._compose_bottom_report(
                body="Подключение к Telegram…" if kind != "check" else "Проверка…",
                include_log=bool(log),
            )
        )

    def _make_sync_report_header(
        self,
        *,
        chat_label: str,
        topic_titles: list[str],
        limit: int | None,
        media_label: str,
    ) -> str:
        lines = [f"Чат: {chat_label}"]
        if topic_titles:
            lines.append(f"Подгрупп к сохранению: {len(topic_titles)}")
            for i, title in enumerate(topic_titles[:12], start=1):
                lines.append(f"  {i}. {title}")
            if len(topic_titles) > 12:
                lines.append(f"  … и ещё {len(topic_titles) - 12}")
        else:
            lines.append("Режим: вся переписка чата")
        if limit is not None:
            lines.append(f"Лимит сообщений: {limit}")
        else:
            lines.append("Лимит сообщений: без ограничения")
        lines.append(f"Медиа: {media_label}")
        lines.append(f"Папка архивов: {self.archives_dir_var.get().strip() or default_archives_root()}")
        return "\n".join(lines)

    def _media_options_label(self) -> str:
        m = self._media_options()
        parts: list[str] = []
        if self.text_only_var.get():
            parts.append("только текст")
        else:
            if m.download_photos:
                parts.append("фото")
            if m.download_videos:
                parts.append("видео")
            if m.download_audio:
                parts.append("голосовые/аудио")
            if m.download_files:
                parts.append("файлы/стикеры/GIF")
            if not parts:
                parts.append("без медиа")
        parts.append(f"пакет {m.media_batch_size}")
        parts.append(f"потоков {m.media_workers}")
        if m.fast_mode:
            parts.append("быстрый режим")
        return ", ".join(parts)

    def _finish_sync_report(
        self,
        *,
        results: list[tuple[str, int]] | None,
        cancelled: bool,
        error: str | None = None,
    ) -> None:
        lines: list[str] = ["── Итог ──"]
        if error:
            lines.append("Статус: ошибка")
            lines.append(error)
            self._report_log(f"Ошибка: {error}")
        elif cancelled:
            lines.append("Статус: остановлено пользователем")
            self._report_log("Остановлено пользователем")
        else:
            lines.append("Статус: успешно завершено")
            self._report_log("Завершено успешно")

        prog = self._last_sync_progress
        if prog is not None:
            lines.append(f"Обработано сообщений: {prog.message_index}")
            if prog.message_total:
                lines.append(f"Всего в оценке: {prog.message_total}")
            lines.append(f"Новых за запуск: {prog.new_count}")
            if prog.skipped_count:
                lines.append(f"Пропущено (уже в архиве): {prog.skipped_count}")
            lines.append(f"Время работы: {format_duration(prog.elapsed_sec)}")

        if results:
            total = sum(c for _, c in results)
            lines.append(f"Архивов: {len(results)}")
            lines.append(f"Всего новых сообщений: {total}")
            lines.append("По папкам:")
            for slug, count in results:
                lines.append(f"  • {self._archive_label(slug)}: +{count}")
            self._report_log(f"Итого новых сообщений: {total}")

        if self._net_tracker:
            lines.append(f"Трафик: {self._net_tracker.summary()}")
        elif prog is not None and prog.bytes_downloaded:
            lines.append(f"Загружено программой: {format_bytes(prog.bytes_downloaded)}")

        self._set_sync_report(self._compose_bottom_report(body="\n".join(lines)))

    def _finish_check_report(self, data: dict[str, Any]) -> None:
        lines = ["── Результат проверки ──"]
        if data.get("archives"):
            total = int(data.get("total", 0))
            with_new = int(data.get("with_new", 0))
            lines.append(f"Проверено архивов: {total}")
            lines.append(f"С новыми сообщениями: {with_new}")
            for row in data.get("archives", []):
                title = row.get("title") or row.get("slug", "?")
                if row.get("has_new"):
                    est = row.get("estimated_new", 0)
                    lines.append(f"  • {title}: есть новые (~{est}+)")
                    self._report_log(f"{title}: есть новые")
                elif row.get("error"):
                    lines.append(f"  • {title}: ошибка — {row.get('error')}")
                else:
                    lines.append(f"  • {title}: актуально")
        else:
            title = data.get("title") or data.get("slug", "?")
            lines.append(f"Архив: {title}")
            lines.append(data.get("message", "—"))
            if data.get("local_max_id") is not None:
                lines.append(f"Последний в архиве: id {data.get('local_max_id')}")
            if data.get("remote_max_id") is not None:
                lines.append(f"Последний в Telegram: id {data.get('remote_max_id')}")
            self._report_log(data.get("message", "Проверка завершена"))
        self._set_sync_report(self._compose_bottom_report(body="\n".join(lines)))

    def _task_begin(self) -> None:
        if self._task_busy == 0:
            self._start_report_heartbeat()
        self._task_busy += 1

    def _task_end(self) -> None:
        self._task_busy = max(0, self._task_busy - 1)
        if self._task_busy == 0:
            self._stop_report_heartbeat()

    def _start_report_heartbeat(self) -> None:
        self._report_started_at = time.monotonic()
        self._stop_report_heartbeat()

        def tick() -> None:
            self._report_tick_after_id = None
            if self._task_busy <= 0:
                return
            prog = self._last_sync_progress
            if prog is not None:
                elapsed = time.monotonic() - self._report_started_at
                live = dataclasses.replace(prog, elapsed_sec=elapsed)
                self._refresh_bottom_report_from_progress(live)
                self.statusbar_eta.set(f"Осталось: {format_eta(live.eta_sec)}")
                pct = live.percent()
                if pct is not None and not self._sync_indeterminate:
                    self.statusbar_progress.configure(value=pct)
            self._report_tick_after_id = self.root.after(40, tick)

        tick()

    def _stop_report_heartbeat(self) -> None:
        if self._report_tick_after_id is not None:
            try:
                self.root.after_cancel(self._report_tick_after_id)
            except tk.TclError:
                pass
            self._report_tick_after_id = None

    def _status_message(self, text: str) -> None:
        self._last_status_line = text
        self.statusbar_text.set(text)
        self.status_var.set(text)

    def _status_idle(self, *, force: bool = False) -> None:
        if self._task_busy > 0 and not force:
            if self._last_status_line:
                self.statusbar_text.set(self._last_status_line)
            return
        self.statusbar_progress.stop()
        self._sync_indeterminate = False
        self.statusbar_progress.configure(mode="determinate", value=0)
        self._status_message("Готов.")
        self.statusbar_eta.set("Осталось: —")
        if self._net_tracker:
            now = time.monotonic()
            if now - self._last_net_summary_at >= 0.45:
                self._last_net_summary_at = now
                self.statusbar_net.set(self._net_tracker.summary())
        else:
            self.statusbar_net.set("Трафик: 0 Б")

    def _schedule_sync_progress(self, prog: SyncProgress) -> None:
        self._pending_sync_progress = prog
        if self._sync_progress_after_id is not None:
            try:
                self.root.after_cancel(self._sync_progress_after_id)
            except tk.TclError:
                pass
        self._sync_progress_after_id = self.root.after(35, self._flush_sync_progress)

    def _flush_sync_progress(self) -> None:
        self._sync_progress_after_id = None
        prog = self._pending_sync_progress
        if prog is not None:
            self._apply_sync_progress(prog)

    def _cancel_sync_progress_updates(self) -> None:
        if self._sync_progress_after_id is not None:
            try:
                self.root.after_cancel(self._sync_progress_after_id)
            except tk.TclError:
                pass
            self._sync_progress_after_id = None
        self._pending_sync_progress = None

    def _apply_sync_progress(self, prog: SyncProgress) -> None:
        self._last_sync_progress = prog
        if prog.phase == "file" and prog.current_file:
            key = (prog.current_file, prog.current_file_n)
            if key != self._last_file_log_key:
                self._last_file_log_key = key
                self._report_log(
                    f"Файл {prog.current_file_n}/{prog.current_file_total}: "
                    f"{prog.current_file}"
                )
        line = prog.status_line()
        prefix = {"copy": "Копирование", "sync": "Синхронизация", "check": "Проверка"}.get(
            self._report_task_kind, "Задача"
        )
        full_line = f"{prefix}: {line}"
        self._last_status_line = full_line
        self.statusbar_text.set(full_line)
        self.statusbar_eta.set(f"Осталось: {format_eta(prog.eta_sec)}")
        if self._net_tracker:
            now = time.monotonic()
            if now - self._last_net_summary_at >= 0.45:
                self._last_net_summary_at = now
                self.statusbar_net.set(self._net_tracker.summary())
        pct = prog.percent()
        if pct is not None:
            self.statusbar_progress.stop()
            self._sync_indeterminate = False
            self.statusbar_progress.configure(mode="determinate", maximum=100, value=pct)
        else:
            if not self._sync_indeterminate:
                self.statusbar_progress.stop()
                self.statusbar_progress.configure(mode="indeterminate")
                self.statusbar_progress.start(14)
                self._sync_indeterminate = True
        self.sync_status_var.set(full_line)
        if self._report_task_kind == "sync":
            self.sync_tab_status_var.set(full_line)
        self._refresh_bottom_report_from_progress(prog)

    def _build_login_tab(self, parent: ttk.Frame) -> None:
        pad = {"padx": 4, "pady": 4}
        warn = tk.Label(
            parent,
            text=(
                "Важно: код часто приходит не в SMS, а в приложение Telegram — "
                "чат «Telegram» на телефоне. Если SMS нет, откройте вкладку «Вход: QR»."
            ),
            wraplength=480,
            justify=tk.LEFT,
            fg="#c06000",
        )
        warn.grid(row=0, column=0, columnspan=2, sticky=tk.W, **pad)
        ttk.Label(parent, text="Телефон (+7…)").grid(row=1, column=0, sticky=tk.W, **pad)
        ttk.Entry(parent, textvariable=self.phone_var, width=28).grid(row=1, column=1, sticky=tk.EW, **pad)
        bf = ttk.Frame(parent)
        bf.grid(row=2, column=0, columnspan=2, pady=6, sticky=tk.W)
        ttk.Button(bf, text="Отправить код", command=self._on_send_code).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(bf, text="Запросить SMS", command=self._on_send_code_sms).pack(side=tk.LEFT)
        ttk.Label(
            parent,
            textvariable=self.code_delivery_var,
            wraplength=480,
            font=("TkDefaultFont", 9),
            justify=tk.LEFT,
        ).grid(row=3, column=0, columnspan=2, sticky=tk.W, **pad)
        self.code_var = tk.StringVar()
        ttk.Label(parent, text="Код из Telegram").grid(row=4, column=0, sticky=tk.W, **pad)
        ttk.Entry(parent, textvariable=self.code_var, width=28).grid(row=4, column=1, sticky=tk.EW, **pad)
        ttk.Button(parent, text="Войти", command=self._on_sign_in).grid(row=5, column=0, columnspan=2, pady=6)
        parent.columnconfigure(1, weight=1)

    def _build_qr_tab(self, parent: ttk.Frame) -> None:
        pad = {"padx": 4, "pady": 4}
        ttk.Label(
            parent,
            text=(
                "Самый надёжный способ входа: отсканируйте QR в Telegram на телефоне.\n"
                "Настройки → Устройства → Подключить устройство → Сканировать QR."
            ),
            wraplength=480,
        ).grid(row=0, column=0, columnspan=2, sticky=tk.W, **pad)
        self.qr_label = ttk.Label(parent, anchor=tk.CENTER)
        self.qr_label.grid(row=1, column=0, columnspan=2, pady=8)
        bf = ttk.Frame(parent)
        bf.grid(row=2, column=0, columnspan=2, pady=6)
        self.btn_qr_start = ttk.Button(bf, text="Показать QR", command=self._on_qr_start)
        self.btn_qr_start.pack(side=tk.LEFT, padx=4)
        self.btn_qr_stop = ttk.Button(bf, text="Остановить", command=self._on_qr_stop, state=tk.DISABLED)
        self.btn_qr_stop.pack(side=tk.LEFT, padx=4)
        parent.columnconfigure(0, weight=1)

    def _build_settings_tab(self, parent: ttk.Frame) -> None:
        body = self._build_scrollable_tab(parent)
        pad = {"padx": 4, "pady": 4}

        path_fr = ttk.LabelFrame(body, text="Папка для архивов", padding=6)
        path_fr.grid(row=0, column=0, columnspan=2, sticky=tk.EW, **pad)
        path_fr.columnconfigure(0, weight=1)
        rowp = ttk.Frame(path_fr)
        rowp.pack(fill=tk.X)
        rowp.columnconfigure(0, weight=1)
        ttk.Entry(rowp, textvariable=self.archives_dir_var).grid(row=0, column=0, sticky=tk.EW, padx=(0, 6))
        ttk.Button(rowp, text="Обзор…", command=self._browse_archives_dir).grid(row=0, column=1)
        ttk.Button(rowp, text="Применить", command=self._apply_archives_dir).grid(
            row=0, column=2, padx=(6, 0)
        )
        ttk.Label(
            path_fr,
            text=f"По умолчанию: {default_archives_root()} (папка archives рядом с программой)",
            font=("TkDefaultFont", 8),
            foreground="gray",
            wraplength=560,
        ).pack(anchor=tk.W, pady=(6, 0))

        chat_hdr = ttk.Frame(body)
        chat_hdr.grid(row=1, column=0, columnspan=2, sticky=tk.EW, **pad)
        chat_hdr.columnconfigure(1, weight=1)
        ttk.Label(chat_hdr, text="Чат").grid(row=0, column=0, sticky=tk.W)
        ttk.Button(chat_hdr, text="Обновить список чатов", command=self._on_load_chats).grid(
            row=0, column=1, sticky=tk.E, padx=(8, 0)
        )

        ttk.Label(body, text="Выберите из списка").grid(row=2, column=0, sticky=tk.W, **pad)
        self.chat_combo = ttk.Combobox(
            body,
            textvariable=self.chat_combo_var,
            state="readonly",
            width=46,
        )
        self.chat_combo.grid(row=2, column=1, sticky=tk.EW, **pad)
        self.chat_combo.bind("<<ComboboxSelected>>", self._on_chat_combo_select)

        ttk.Label(body, text="Группа").grid(row=3, column=0, sticky=tk.W, **pad)
        self.group_combo = ttk.Combobox(
            body,
            textvariable=self.group_combo_var,
            state="readonly",
            width=46,
        )
        self.group_combo.grid(row=3, column=1, sticky=tk.EW, **pad)
        self.group_combo.bind("<<ComboboxSelected>>", self._on_group_combo_select)

        search_fr = ttk.Frame(body)
        search_fr.grid(row=4, column=0, columnspan=2, sticky=tk.EW, **pad)
        search_fr.columnconfigure(1, weight=1)
        ttk.Label(search_fr, text="Поиск").grid(row=0, column=0, sticky=tk.W, padx=(0, 6))
        ttk.Entry(search_fr, textvariable=self.chat_search_var, width=28).grid(
            row=0, column=1, sticky=tk.EW
        )
        self.chat_search_var.trace_add("write", lambda *_: self._apply_chat_filter())
        ttk.Button(search_fr, text="✕", width=3, command=self._clear_chat_search).grid(
            row=0, column=2, padx=(4, 0)
        )

        ttk.Label(body, text="Или вручную").grid(row=5, column=0, sticky=tk.NW, **pad)
        ttk.Label(
            body,
            text="(@username, t.me/…, id — приоритет над списками)",
            font=("TkDefaultFont", 8),
            foreground="gray",
        ).grid(row=5, column=1, sticky=tk.W, **pad)
        ttk.Entry(body, textvariable=self.chat_var, width=40).grid(
            row=6, column=0, columnspan=2, sticky=tk.EW, **pad
        )

        forum_fr = ttk.LabelFrame(body, text="Подгруппы в группе (темы форума)", padding=6)
        forum_fr.grid(row=7, column=0, columnspan=2, sticky=tk.EW, **pad)
        forum_fr.columnconfigure(0, weight=1)
        topic_hdr = ttk.Frame(forum_fr)
        topic_hdr.pack(fill=tk.X)
        self.btn_load_topics = ttk.Button(
            topic_hdr, text="Загрузить подгруппы", command=self._on_load_forum_topics
        )
        self.btn_load_topics.pack(side=tk.LEFT)
        ttk.Label(topic_hdr, textvariable=self.forum_topics_status, font=("TkDefaultFont", 8)).pack(
            side=tk.LEFT, padx=(8, 0)
        )
        topic_search_fr = ttk.Frame(forum_fr)
        topic_search_fr.pack(fill=tk.X, pady=(4, 0))
        topic_search_fr.columnconfigure(1, weight=1)
        ttk.Label(topic_search_fr, text="Поиск").grid(row=0, column=0, sticky=tk.W, padx=(0, 6))
        ttk.Entry(topic_search_fr, textvariable=self.topic_search_var).grid(
            row=0, column=1, sticky=tk.EW
        )
        self.topic_search_var.trace_add("write", lambda *_: self._apply_topic_filter())
        ttk.Button(topic_search_fr, text="✕", width=3, command=self._clear_topic_search).grid(
            row=0, column=2, padx=(4, 0)
        )
        topic_sel_fr = ttk.Frame(forum_fr)
        topic_sel_fr.pack(fill=tk.X, pady=(4, 0))
        ttk.Button(topic_sel_fr, text="Выбрать все", command=self._topics_select_all).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(topic_sel_fr, text="Снять все", command=self._topics_select_none).pack(side=tk.LEFT)
        ttk.Label(
            forum_fr,
            text="Отмеченные подгруппы сохраняются отдельно. Если ничего не отмечено — сохраняется весь чат.",
            font=("TkDefaultFont", 8),
            foreground="gray",
            wraplength=460,
        ).pack(anchor=tk.W, pady=(4, 0))
        self._topic_checks_frame = ttk.Frame(forum_fr)
        self._topic_checks_frame.pack(fill=tk.X, pady=(4, 0))

        media_fr = ttk.LabelFrame(body, text="Что сохранять и скорость загрузки", padding=6)
        media_fr.grid(row=8, column=0, columnspan=2, sticky=tk.EW, **pad)
        media_fr.columnconfigure(1, weight=1)
        self._chk_text_only = ttk.Checkbutton(
            media_fr,
            text="Только текст (без фото и видео)",
            variable=self.text_only_var,
            command=self._on_text_only_toggle,
        )
        self._chk_text_only.grid(row=0, column=0, columnspan=2, sticky=tk.W, pady=(0, 4))
        ttk.Checkbutton(
            media_fr,
            text="Быстрый режим (без аватаров и обложки, крупнее пакеты)",
            variable=self.fast_mode_var,
        ).grid(row=1, column=0, columnspan=2, sticky=tk.W, pady=(0, 4))
        self._chk_photos = ttk.Checkbutton(
            media_fr, text="Сохранять фото", variable=self.download_photos_var
        )
        self._chk_photos.grid(row=2, column=0, sticky=tk.W)
        self._chk_videos = ttk.Checkbutton(
            media_fr, text="Сохранять видео", variable=self.download_videos_var
        )
        self._chk_videos.grid(row=2, column=1, sticky=tk.W, padx=(12, 0))
        self._chk_audio = ttk.Checkbutton(
            media_fr,
            text="Голосовые и аудио",
            variable=self.download_audio_var,
        )
        self._chk_audio.grid(row=3, column=0, columnspan=2, sticky=tk.W, pady=(4, 0))
        self._chk_files = ttk.Checkbutton(
            media_fr,
            text="Файлы, стикеры, GIF и документы (PDF, архивы…)",
            variable=self.download_files_var,
        )
        self._chk_files.grid(row=4, column=0, columnspan=2, sticky=tk.W, pady=(4, 0))
        speed_fr = ttk.Frame(media_fr)
        speed_fr.grid(row=5, column=0, columnspan=2, sticky=tk.W, pady=(6, 0))
        ttk.Label(speed_fr, text="Сообщений в пакете:").pack(side=tk.LEFT)
        self.media_batch_combo = ttk.Combobox(
            speed_fr,
            textvariable=self.media_batch_var,
            values=("8", "12", "16", "20", "24", "32"),
            width=4,
            state="readonly",
        )
        self.media_batch_combo.pack(side=tk.LEFT, padx=(6, 12))
        ttk.Label(speed_fr, text="Параллельных загрузок:").pack(side=tk.LEFT)
        self.media_workers_combo = ttk.Combobox(
            speed_fr,
            textvariable=self.media_workers_var,
            values=("1", "2", "3", "4", "5"),
            width=4,
            state="readonly",
        )
        self.media_workers_combo.pack(side=tk.LEFT, padx=(6, 0))
        ttk.Label(
            media_fr,
            text=(
                "Для ускорения: «Только текст» или «Быстрый режим», пакет 16–32. "
                "Медиа загружаются по очереди (стабильнее). Повторное сохранение — только новые сообщения."
            ),
            font=("TkDefaultFont", 8),
            foreground="gray",
            wraplength=520,
        ).grid(row=6, column=0, columnspan=2, sticky=tk.W, pady=(4, 0))
        self._update_media_checkboxes_state()

        ttk.Label(body, text="Лимит сообщений (пусто = всё)").grid(row=9, column=0, sticky=tk.W, **pad)
        ttk.Entry(body, textvariable=self.limit_var, width=12).grid(row=9, column=1, sticky=tk.W, **pad)

        bf = ttk.Frame(body)
        bf.grid(row=10, column=0, columnspan=2, pady=8, sticky=tk.W)
        self.btn_sync = ttk.Button(bf, text="Сохранить чат в архив", command=self._on_sync)
        self.btn_sync.pack(side=tk.LEFT, padx=(0, 8))
        self.btn_estimate = ttk.Button(bf, text="Оценить время", command=self._on_estimate_time)
        self.btn_estimate.pack(side=tk.LEFT, padx=(0, 8))
        self.btn_stop = ttk.Button(bf, text="Остановить", command=self._on_sync_stop, state=tk.DISABLED)
        self.btn_stop.pack(side=tk.LEFT)

        ttk.Label(body, textvariable=self.sync_status_var, wraplength=560).grid(
            row=11, column=0, columnspan=2, sticky=tk.W, **pad
        )

    def _get_sync_runner(self) -> ViewerSyncRunner:
        if self._archive_sync_runner is None:
            self._archive_sync_runner = ViewerSyncRunner(self.store)
        else:
            self._archive_sync_runner.set_store(self.store)
        return self._archive_sync_runner

    def _build_sync_tab(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)

        pad = {"padx": 4, "pady": 4}
        ttk.Label(
            parent,
            text="Синхронизация архивов с Telegram",
            font=("TkDefaultFont", 9, "bold"),
        ).grid(row=0, column=0, sticky=tk.W, **pad)
        ttk.Label(
            parent,
            text="Сравнение сохранённых чатов с аккаунтом: проверка новых сообщений и догрузка в архив.",
            wraplength=620,
        ).grid(row=1, column=0, sticky=tk.W, **pad)

        bf = ttk.Frame(parent)
        bf.grid(row=2, column=0, sticky=tk.W, **pad)
        ttk.Button(bf, text="Обновить список", command=self._refresh_sync_tab).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        self.btn_sync_check_all = ttk.Button(
            bf, text="Проверить все", command=self._on_sync_tab_check_all
        )
        self.btn_sync_check_all.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_sync_check_one = ttk.Button(
            bf, text="Проверить выбранный", command=self._on_sync_tab_check_one
        )
        self.btn_sync_check_one.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_sync_download_one = ttk.Button(
            bf, text="Загрузить новые", command=self._on_sync_tab_download_one
        )
        self.btn_sync_download_one.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_sync_download_all = ttk.Button(
            bf, text="Загрузить во все с новыми", command=self._on_sync_tab_download_all
        )
        self.btn_sync_download_all.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_sync_tab_stop = ttk.Button(
            bf, text="Остановить", command=self._on_sync_tab_stop, state=tk.DISABLED
        )
        self.btn_sync_tab_stop.pack(side=tk.LEFT)

        tree_fr = ttk.Frame(parent)
        tree_fr.grid(row=3, column=0, sticky=tk.NSEW, **pad)
        parent.rowconfigure(3, weight=1)
        tree_fr.columnconfigure(0, weight=1)
        tree_fr.rowconfigure(0, weight=1)

        cols = ("title", "count", "new", "info")
        self.sync_tree = ttk.Treeview(tree_fr, columns=cols, show="headings", height=12)
        self.sync_tree.heading("title", text="Архив / чат")
        self.sync_tree.heading("count", text="В архиве")
        self.sync_tree.heading("new", text="Новые?")
        self.sync_tree.heading("info", text="Статус")
        self.sync_tree.column("title", width=220, minwidth=120)
        self.sync_tree.column("count", width=80, anchor=tk.CENTER)
        self.sync_tree.column("new", width=70, anchor=tk.CENTER)
        self.sync_tree.column("info", width=280, minwidth=120)
        sb = ttk.Scrollbar(tree_fr, orient=tk.VERTICAL, command=self.sync_tree.yview)
        self.sync_tree.configure(yscrollcommand=sb.set)
        self.sync_tree.grid(row=0, column=0, sticky=tk.NSEW)
        sb.grid(row=0, column=1, sticky=tk.NS)
        self.sync_tree.tag_configure("has_new", foreground="#c06000")
        self.sync_tree.tag_configure("ok", foreground="#3a8f3a")
        self.sync_tree.tag_configure("err", foreground="#c03030")

        log_fr = ttk.LabelFrame(parent, text="Ход синхронизации", padding=4)
        log_fr.grid(row=4, column=0, sticky=tk.EW, **pad)
        log_fr.columnconfigure(0, weight=1)
        self.sync_tab_log = tk.Text(log_fr, height=5, wrap=tk.WORD, state=tk.DISABLED)
        self.sync_tab_log.grid(row=0, column=0, sticky=tk.EW)
        ttk.Label(parent, textvariable=self.sync_tab_status_var, wraplength=620).grid(
            row=5, column=0, sticky=tk.W, **pad
        )

    def _sync_tab_log_line(self, text: str) -> None:
        self.sync_tab_log.configure(state=tk.NORMAL)
        self.sync_tab_log.insert(tk.END, text.rstrip() + "\n")
        self.sync_tab_log.see(tk.END)
        self.sync_tab_log.configure(state=tk.DISABLED)

    def _sync_tab_set_busy(self, busy: bool) -> None:
        state = tk.DISABLED if busy else tk.NORMAL
        for w in (
            self.btn_sync_check_all,
            self.btn_sync_check_one,
            self.btn_sync_download_one,
            self.btn_sync_download_all,
        ):
            w.configure(state=state)
        self.btn_sync_tab_stop.configure(state=tk.NORMAL if busy else tk.DISABLED)

    def _on_notebook_tab_changed(self, _event: tk.Event) -> None:
        try:
            if self._notebook.index(self._notebook.select()) == 3:
                self._refresh_sync_tab()
        except tk.TclError:
            pass

    def _refresh_sync_tab(self) -> None:
        self._apply_archives_root_from_settings()
        if not hasattr(self, "sync_tree"):
            return
        for item in self.sync_tree.get_children():
            self.sync_tree.delete(item)
        for a in self.store.list_archives():
            cached = self._sync_check_cache.get(a.slug, {})
            has_new = cached.get("has_new")
            if has_new is True:
                new_s = "Да"
                tag = "has_new"
            elif has_new is False and cached:
                new_s = "Нет"
                tag = "ok"
            else:
                new_s = "—"
                tag = ""
            info = cached.get("message", "Нажмите «Проверить»") if cached else "Не проверялось"
            if cached.get("error"):
                tag = "err"
            self.sync_tree.insert(
                "",
                tk.END,
                iid=a.slug,
                values=(a.title, a.message_count, new_s, info),
                tags=(tag,) if tag else (),
            )
        self._refresh_archive_list()

    def _sync_tab_selected_slug(self) -> Optional[str]:
        sel = self.sync_tree.selection()
        if not sel:
            return None
        return str(sel[0])

    def _on_sync_tab_check_all(self) -> None:
        self._sync_tab_set_busy(True)
        self._task_begin()
        self._begin_report_task(
            "check",
            "Проверка всех архивов\nСравнение с аккаунтом Telegram",
            log="Старт проверки всех архивов",
        )
        self.sync_tab_status_var.set("Проверка всех архивов в Telegram…")
        self._status_message("Проверка всех архивов…")
        self._sync_tab_log_line("— Проверка всех архивов —")

        async def job() -> dict[str, Any]:
            return await check_all_archives(self.store)

        def done(fut: asyncio.Future[dict[str, Any]]) -> None:
            self._task_end()
            self._sync_tab_set_busy(False)
            try:
                data = fut.result()
                for row in data.get("archives", []):
                    self._sync_check_cache[str(row["slug"])] = row
                self._refresh_sync_tab()
                n = int(data.get("with_new", 0))
                total = int(data.get("total", 0))
                msg = f"Проверено: {total}. С новыми сообщениями: {n}."
                self.sync_tab_status_var.set(msg)
                self._status_message(msg)
                self._sync_tab_log_line(msg)
                self._finish_check_report(data)
                if not data.get("authorized", True):
                    messagebox.showwarning(
                        "Синхронизация",
                        "Сессия Telegram не авторизована. Войдите на вкладке «Подключение».",
                    )
            except Exception as e:
                self.sync_tab_status_var.set("Ошибка проверки.")
                self._report_log(f"Ошибка: {e}")
                self._set_sync_report(
                    self._compose_bottom_report(
                        body=f"── Ошибка проверки ──\n{e}",
                    )
                )
                self._show_async_error("Проверка архивов", e)
                self._status_idle(force=True)

        self._schedule(job(), done)

    def _on_sync_tab_check_one(self) -> None:
        slug = self._sync_tab_selected_slug()
        if not slug:
            messagebox.showinfo("Синхронизация", "Выберите архив в списке.")
            return
        label = self._archive_label(slug)
        self._sync_tab_set_busy(True)
        self._task_begin()
        self._begin_report_task(
            "check",
            f"Проверка архива\n{label}",
            log=f"Проверка: {label}",
        )
        self.sync_tab_status_var.set(f"Проверка: {label}…")
        self._status_message(f"Проверка: {label}…")

        async def job() -> dict[str, Any]:
            return await check_archive_updates(self.store, slug)

        def done(fut: asyncio.Future[dict[str, Any]]) -> None:
            self._task_end()
            self._sync_tab_set_busy(False)
            try:
                row = fut.result()
                self._sync_check_cache[slug] = row
                self._refresh_sync_tab()
                msg = row.get("message", "Готово")
                self.sync_tab_status_var.set(msg)
                self._status_message(msg)
                self._sync_tab_log_line(f"{row.get('title', slug)}: {msg}")
                self._finish_check_report(row)
            except Exception as e:
                self._report_log(f"Ошибка: {e}")
                self._set_sync_report(
                    self._compose_bottom_report(body=f"── Ошибка проверки ──\n{e}")
                )
                self._show_async_error("Проверка архива", e)
                self._status_idle(force=True)

        self._schedule(job(), done)

    def _on_sync_tab_download_one(self) -> None:
        slug = self._sync_tab_selected_slug()
        if not slug:
            messagebox.showinfo("Синхронизация", "Выберите архив в списке.")
            return
        cached = self._sync_check_cache.get(slug)
        if cached and not cached.get("has_new"):
            if not messagebox.askyesno(
                "Синхронизация",
                "Новых сообщений не найдено при последней проверке.\n"
                "Всё равно запустить догрузку?",
            ):
                return
        self._sync_tab_start_download([slug])

    def _on_sync_tab_download_all(self) -> None:
        slugs = [
            s
            for s, row in self._sync_check_cache.items()
            if row.get("has_new")
        ]
        if not slugs:
            slugs = [str(i) for i in self.sync_tree.get_children()]
            if not slugs:
                messagebox.showinfo("Синхронизация", "Нет архивов для загрузки.")
                return
            if not messagebox.askyesno(
                "Синхронизация",
                "Сначала не выполнялась проверка или новых не найдено.\n"
                f"Попробовать догрузить все {len(slugs)} архивов?",
            ):
                return
        else:
            if not messagebox.askyesno(
                "Синхронизация",
                f"Загрузить новые сообщения в {len(slugs)} архив(ов)?",
            ):
                return
        self._sync_tab_start_download(slugs)

    def _on_sync_tab_stop(self) -> None:
        self._sync_cancel.set()
        runner = self._archive_sync_runner
        if runner:
            runner.cancel()
        self._report_log("Запрошена остановка")
        self._sync_tab_log_line("Запрошена остановка…")
        self._refresh_bottom_report_from_progress(
            self._last_sync_progress
            or SyncProgress(message_index=0, message_total=None, phase="stop")
        )
        self._status_message("Остановка…")

    def _sync_tab_start_download(self, slugs: list[str]) -> None:
        if self._get_sync_runner().is_busy():
            messagebox.showinfo("Синхронизация", "Уже выполняется загрузка.")
            return
        self._sync_tab_queue = list(slugs)
        self._sync_tab_batch_total = len(slugs)
        self._sync_tab_batch_done = 0
        self._sync_tab_batch_results = []
        self._sync_tab_current_slug = None
        self._sync_cancel.clear()
        self._sync_tab_set_busy(True)
        self._task_begin()
        names = "\n".join(f"  • {self._archive_label(s)}" for s in slugs[:15])
        if len(slugs) > 15:
            names += f"\n  … и ещё {len(slugs) - 15}"
        header = f"Догрузка новых сообщений\nВ очереди: {len(slugs)}\n{names}"
        self._begin_report_task("sync", header, log=f"Старт догрузки ({len(slugs)} архив.)")
        self._sync_tab_log_line(f"— Загрузка: {len(slugs)} архив(ов) —")
        try:
            self._net_tracker = NetworkTracker()
            self.statusbar_net.set(self._net_tracker.summary())
        except Exception:
            self._net_tracker = None
        self._status_message("Синхронизация: загрузка…")
        self.statusbar_progress.configure(mode="indeterminate")
        self.statusbar_progress.start(14)
        self._sync_indeterminate = True
        self._sync_tab_download_next()

    def _sync_tab_download_next(self) -> None:
        if self._sync_cancel.is_set() or not self._sync_tab_queue:
            self._sync_tab_finish_download_queue(cancelled=self._sync_cancel.is_set())
            return
        slug = self._sync_tab_queue.pop(0)
        self._sync_tab_current_slug = slug
        title = self._archive_label(slug)
        self.sync_tab_status_var.set(f"Загрузка: {title}…")
        self._status_message(f"Синхронизация: {title}…")
        self._report_log(f"Загрузка: {title}")
        self._sync_tab_log_line(f"▶ {title}")

        runner = self._get_sync_runner()
        if runner.is_busy():
            self._sync_tab_queue.insert(0, slug)
            self.root.after(500, self._sync_tab_poll_runner)
            return

        def on_progress(prog: SyncProgress) -> None:
            self.root.after(0, lambda p=prog: self._apply_sync_progress(p))

        async def job() -> dict[str, Any]:
            await self._release_telethon_clients()
            return await run_archive_sync(
                self.store,
                slug,
                on_progress=on_progress,
                cancel_event=self._sync_cancel,
            )

        def done(fut: asyncio.Future[dict[str, Any]]) -> None:
            try:
                result = fut.result()
                n = int(result.get("new_count", 0))
                self._sync_tab_batch_results.append((slug, n))
                self._sync_tab_batch_done += 1
                self._report_log(f"Готово «{title}»: +{n} сообщ.")
                self._sync_tab_log_line(f"✓ {title}: +{n} сообщ.")
                self._sync_check_cache[slug] = {
                    "slug": slug,
                    "has_new": False,
                    "message": f"Загружено новых: {n}",
                }
            except Exception as e:
                self._report_log(f"Ошибка «{title}»: {e}")
                self._sync_tab_log_line(f"✗ {title}: {e}")
            self._refresh_sync_tab()
            if self._sync_tab_queue and not self._sync_cancel.is_set():
                self.root.after(200, self._sync_tab_download_next)
            else:
                self._sync_tab_finish_download_queue(
                    cancelled=self._sync_cancel.is_set()
                )

        self._schedule(job(), done)

    def _sync_tab_finish_download_queue(self, *, cancelled: bool) -> None:
        self._task_end()
        self._sync_tab_set_busy(False)
        self._sync_tab_current_slug = None
        self._refresh_sync_tab()
        self._refresh_archive_list()
        results = list(self._sync_tab_batch_results) or None
        if cancelled:
            self.sync_tab_status_var.set("Остановлено.")
            self._sync_tab_log_line("Остановлено пользователем.")
            self._finish_sync_report(results=results, cancelled=True)
        else:
            self.sync_tab_status_var.set("Синхронизация завершена.")
            self._sync_tab_log_line("— Готово —")
            self._finish_sync_report(results=results, cancelled=False)
        self._sync_tab_batch_total = 0
        self._sync_tab_batch_done = 0
        self._sync_tab_batch_results = []
        self._status_idle(force=True)

    def _sync_tab_poll_runner(self) -> None:
        """Резерв, если занят ViewerSyncRunner (просмотрщик)."""
        runner = self._archive_sync_runner
        if runner and runner.is_busy():
            self.root.after(500, self._sync_tab_poll_runner)
        else:
            self._sync_tab_download_next()

    def _build_view_tab(self, parent: ttk.Frame) -> None:
        body = self._build_scrollable_tab(parent)
        pad = {"padx": 4, "pady": 4}
        ttk.Label(
            body,
            text="Сохранённые архивы — откройте в браузере как в Telegram.",
            font=("TkDefaultFont", 9, "bold"),
        ).grid(row=0, column=0, columnspan=2, sticky=tk.W, **pad)
        ttk.Label(body, textvariable=self.archives_path_display, wraplength=560).grid(
            row=1, column=0, columnspan=2, sticky=tk.W, **pad
        )
        bf = ttk.Frame(body)
        bf.grid(row=2, column=0, columnspan=2, sticky=tk.W, **pad)
        ttk.Button(bf, text="Обновить список", command=self._refresh_archive_list).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        ttk.Button(bf, text="Открыть в просмотрщике", command=self._on_open_viewer).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        ttk.Button(bf, text="Открыть папку архива", command=self._on_open_folder).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        ttk.Button(bf, text="Открыть папку archives", command=self._open_archives_root_folder).pack(
            side=tk.LEFT
        )
        list_frame = ttk.Frame(body)
        list_frame.grid(row=3, column=0, columnspan=2, sticky=tk.NSEW, **pad)
        body.rowconfigure(3, weight=1)
        self.archive_listbox = tk.Listbox(list_frame, height=14, exportselection=False)
        sb = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.archive_listbox.yview)
        self.archive_listbox.configure(yscrollcommand=sb.set)
        self.archive_listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)

    def _apply_archives_root_from_settings(self) -> None:
        raw = self.archives_dir_var.get().strip()
        root = Path(raw) if raw else default_archives_root()
        root.mkdir(parents=True, exist_ok=True)
        resolved = root.resolve()
        self.archives_dir_var.set(str(resolved))
        prev = getattr(self, "_archives_root_resolved", None)
        if prev == resolved and hasattr(self, "store"):
            self.archives_path_display.set(str(resolved))
            return
        self._archives_root_resolved = resolved
        self.store.close()
        self.store = ArchiveStore(resolved)
        if self._viewer:
            self._viewer.stop()
            self._viewer = None
        if self._archive_sync_runner is not None:
            self._archive_sync_runner.set_store(self.store)
        self.archives_path_display.set(str(resolved))

    def _browse_archives_dir(self) -> None:
        initial = self.archives_dir_var.get().strip() or str(default_archives_root())
        path = filedialog.askdirectory(title="Папка для архивов", initialdir=initial)
        if path:
            self.archives_dir_var.set(path)

    def _apply_archives_dir(self) -> None:
        try:
            self._apply_archives_root_from_settings()
            self._save_settings()
            self._refresh_archive_list()
            messagebox.showinfo("Папка архивов", f"Архивы сохраняются в:\n{self.store.root}")
        except OSError as e:
            messagebox.showerror("Папка архивов", str(e))

    def _open_archives_root_folder(self) -> None:
        root = Path(self.archives_dir_var.get().strip() or str(default_archives_root()))
        root.mkdir(parents=True, exist_ok=True)
        os.startfile(str(root))  # type: ignore[attr-defined]

    def _open_settings_file(self) -> None:
        p = settings_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        if not p.is_file():
            self._save_settings()
        os.startfile(str(p))  # type: ignore[attr-defined]

    def _on_save_settings_menu(self) -> None:
        self._save_settings()
        messagebox.showinfo("Настройки", f"Сохранено:\n{settings_path()}")

    def _on_text_only_toggle(self) -> None:
        if self.text_only_var.get():
            self.download_photos_var.set(False)
            self.download_videos_var.set(False)
            self.download_audio_var.set(False)
            self.download_files_var.set(False)
        self._update_media_checkboxes_state()

    def _update_media_checkboxes_state(self) -> None:
        state = tk.DISABLED if self.text_only_var.get() else tk.NORMAL
        self._chk_photos.configure(state=state)
        self._chk_videos.configure(state=state)
        self._chk_audio.configure(state=state)
        self._chk_files.configure(state=state)

    def _media_options(self) -> ArchiveMediaOptions:
        if self.text_only_var.get():
            photos, videos = False, False
        else:
            photos = bool(self.download_photos_var.get())
            videos = bool(self.download_videos_var.get())
            audio = bool(self.download_audio_var.get())
            files = bool(self.download_files_var.get())
        workers_s = self.media_workers_var.get().strip() or "3"
        try:
            workers = int(workers_s)
        except ValueError:
            workers = 3
        batch_s = self.media_batch_var.get().strip() or "16"
        try:
            batch = int(batch_s)
        except ValueError:
            batch = 16
        return ArchiveMediaOptions(
            download_photos=photos,
            download_videos=videos,
            download_audio=audio,
            download_files=files,
            media_workers=max(1, min(5, workers)),
            media_batch_size=max(1, min(32, batch)),
            fast_mode=bool(self.fast_mode_var.get()),
        )

    def _load_settings(self) -> None:
        p = settings_path()
        if not p.is_file():
            return
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        self.api_id_var.set(str(data.get("api_id", "") or ""))
        self.api_hash_var.set(str(data.get("api_hash", "") or ""))
        if data.get("archives_dir"):
            self.archives_dir_var.set(str(data["archives_dir"]))
        else:
            self.archives_dir_var.set(str(default_archives_root()))
        opts = ArchiveMediaOptions.from_settings(data)
        self.text_only_var.set(bool(data.get("text_only", False)))
        self.download_photos_var.set(opts.download_photos)
        self.download_videos_var.set(opts.download_videos)
        self.download_audio_var.set(opts.download_audio)
        self.download_files_var.set(opts.download_files)
        self.media_workers_var.set(str(opts.media_workers))
        self.media_batch_var.set(str(opts.media_batch_size))
        self.fast_mode_var.set(opts.fast_mode)
        if hasattr(self, "_chk_photos"):
            self._update_media_checkboxes_state()

    def _save_settings(self) -> None:
        opts = self._media_options()
        data = {
            "api_id": self.api_id_var.get().strip(),
            "api_hash": self.api_hash_var.get().strip(),
            "archives_dir": self.archives_dir_var.get().strip(),
            **opts.to_settings(text_only=bool(self.text_only_var.get())),
        }
        settings_path().write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def _on_api_helper(self) -> None:
        if not open_api_keys_dialog:
            messagebox.showinfo(
                "API ключи",
                "Укажите api_id и api_hash вручную с https://my.telegram.org/apps",
            )
            return
        open_api_keys_dialog(
            self.root,
            api_id_var=self.api_id_var,
            api_hash_var=self.api_hash_var,
            phone_var=self.phone_var,
            on_apply=self._save_settings,
        )

    def _refresh_archive_list(self) -> None:
        self._apply_archives_root_from_settings()
        self.archive_listbox.delete(0, tk.END)
        self._archive_slugs: list[str] = []
        for a in self.store.list_archives():
            self._archive_slugs.append(a.slug)
            self.archive_listbox.insert(
                tk.END, f"{a.title}  ({a.message_count} сообщ.)"
            )

    def _archive_label(self, slug: str) -> str:
        info = self.store.get_archive_by_slug(slug)
        return info.title if info else slug

    def _selected_slug(self) -> Optional[str]:
        sel = self.archive_listbox.curselection()
        if not sel:
            return None
        idx = int(sel[0])
        if idx < 0 or idx >= len(self._archive_slugs):
            return None
        return self._archive_slugs[idx]

    def _on_open_folder(self) -> None:
        slug = self._selected_slug()
        if not slug:
            messagebox.showinfo("Архив", "Выберите архив в списке.")
            return
        path = self.store.archive_dir(slug)
        os.startfile(str(path))  # type: ignore[attr-defined]

    def _on_open_viewer(self) -> None:
        slug = self._selected_slug()
        url = self._ensure_viewer()
        if slug:
            webbrowser.open(f"{url}?chat={quote(slug, safe='')}")
        else:
            webbrowser.open(url)

    def _ensure_viewer(self) -> str:
        if self._viewer is None:
            self._viewer = ArchiveViewerServer(self.store)
            return self._viewer.start()
        return self._viewer.url

    def _apply_chat_filter(self) -> None:
        query = self.chat_search_var.get().strip().casefold()
        if hasattr(self, "chat_combo"):
            filtered: list[str] = []
            for label in self._dialog_labels:
                if not query or query in label.casefold():
                    filtered.append(label)
            self.chat_combo["values"] = filtered
            if filtered:
                if self.chat_combo_var.get() not in filtered:
                    self.chat_combo_var.set(filtered[0])
            else:
                self.chat_combo_var.set("")
        self._apply_group_filter(query)

    def _apply_group_filter(self, query: str | None = None) -> None:
        if not hasattr(self, "group_combo"):
            return
        if query is None:
            query = self.chat_search_var.get().strip().casefold()
        filtered: list[str] = []
        for label in self._group_labels:
            if not query or query in label.casefold():
                filtered.append(label)
        self.group_combo["values"] = filtered
        if filtered:
            if self.group_combo_var.get() not in filtered:
                self.group_combo_var.set(filtered[0])
        else:
            self.group_combo_var.set("")

    def _clear_chat_search(self) -> None:
        self.chat_search_var.set("")

    def _on_chat_combo_select(self, _event: tk.Event | None = None) -> None:
        self.chat_var.set("")
        self.group_combo_var.set("")
        self._clear_forum_topics()

    def _on_group_combo_select(self, _event: tk.Event | None = None) -> None:
        self.chat_var.set("")
        self.chat_combo_var.set("")
        self._clear_forum_topics()

    def _clear_forum_topics(self) -> None:
        self._forum_topics = []
        self._topic_check_vars.clear()
        self._apply_topic_filter()
        self.forum_topics_status.set(
            "Для группы с подтемами: выберите чат и нажмите «Загрузить подгруппы»."
        )

    def _ensure_topic_check_vars(self) -> None:
        for i in range(len(self._forum_topics)):
            if i not in self._topic_check_vars:
                var = tk.BooleanVar(value=True)
                var.trace_add(
                    "write", lambda *_: self.root.after_idle(self._update_forum_topics_status)
                )
                self._topic_check_vars[i] = var

    def _apply_topic_filter(self) -> None:
        if not hasattr(self, "_topic_checks_frame"):
            return
        self._ensure_topic_check_vars()
        query = self.topic_search_var.get().strip().casefold()
        self._topic_filtered_indices = []
        for child in self._topic_checks_frame.winfo_children():
            child.destroy()
        for i, topic in enumerate(self._forum_topics):
            if not query or query in topic.title.casefold():
                self._topic_filtered_indices.append(i)
                ttk.Checkbutton(
                    self._topic_checks_frame,
                    text=topic.title,
                    variable=self._topic_check_vars[i],
                ).pack(anchor=tk.W, fill=tk.X)
        self._topic_checks_frame.update_idletasks()
        self._update_forum_topics_status()

    def _update_forum_topics_status(self) -> None:
        if not self._forum_topics:
            return
        checked = len(self._checked_forum_topics())
        total = len(self._forum_topics)
        self.forum_topics_status.set(f"Подгрупп: {total} | Отмечено: {checked}")

    def _clear_topic_search(self) -> None:
        self.topic_search_var.set("")

    def _checked_forum_topics(self) -> list[ForumTopicInfo]:
        self._ensure_topic_check_vars()
        return [
            self._forum_topics[i]
            for i in range(len(self._forum_topics))
            if self._topic_check_vars.get(i) is not None and self._topic_check_vars[i].get()
        ]

    def _topics_select_all(self) -> None:
        self._ensure_topic_check_vars()
        indices = self._topic_filtered_indices or list(range(len(self._forum_topics)))
        for i in indices:
            if i in self._topic_check_vars:
                self._topic_check_vars[i].set(True)
        self._update_forum_topics_status()

    def _topics_select_none(self) -> None:
        self._ensure_topic_check_vars()
        indices = self._topic_filtered_indices or list(range(len(self._forum_topics)))
        for i in indices:
            if i in self._topic_check_vars:
                self._topic_check_vars[i].set(False)
        self._update_forum_topics_status()

    def _on_load_forum_topics(self) -> None:
        try:
            self._parse_api(fix_fields=True)
            chat_ref = self._resolve_chat_ref()
        except ValueError as e:
            messagebox.showwarning("Проверка", str(e))
            return
        self.btn_load_topics.configure(state=tk.DISABLED)
        self.forum_topics_status.set("Загрузка подгрупп…")
        self._task_begin()
        self._status_message("Загрузка подгрупп…")

        async def _run() -> tuple[str, list[ForumTopicInfo]]:
            api_id, api_hash, session = self._parse_api(fix_fields=True)
            client = TelegramClient(session, api_id, api_hash)
            try:
                await client.connect()
                if not await client.is_user_authorized():
                    raise RuntimeError("Сначала войдите в Telegram.")
                topics = await list_forum_topics(client, chat_ref)
                if topics:
                    return "ok", topics
                if await entity_is_forum(client, chat_ref):
                    return "empty", []
                return "not_forum", []
            finally:
                await client.disconnect()

        def _done(fut: asyncio.Future[tuple[str, list[ForumTopicInfo]]]) -> None:
            self.btn_load_topics.configure(state=tk.NORMAL)
            self._task_end()
            try:
                kind, topics = fut.result()
            except Exception as e:
                self.forum_topics_status.set("Ошибка загрузки.")
                self._show_async_error("Подгруппы", e)
                self._status_idle(force=True)
                return
            if kind == "not_forum":
                self._clear_forum_topics()
                self.forum_topics_status.set(
                    "У этого чата нет подгрупп. Нужна супергруппа с включёнными «Темами»."
                )
                self._status_message("Подгруппы: не форум-группа.")
                return
            self._forum_topics = topics
            self._topic_check_vars.clear()
            self._apply_topic_filter()
            if topics:
                self.forum_topics_status.set(f"Подгрупп: {len(topics)} — отметьте галочками ниже")
                self._status_message(f"Подгрупп загружено: {len(topics)}")
            else:
                self.forum_topics_status.set("Темы не найдены (пустой форум или нет доступа).")
                self._status_message("Подгруппы не найдены.")

        self._schedule(_run(), _done)

    def _resolve_chat_ref(self) -> Any:
        manual = self.chat_var.get().strip()
        if manual:
            return parse_chat_ref(manual)
        group_sel = self.group_combo_var.get().strip()
        if group_sel and group_sel in self._group_labels:
            idx = self._group_labels.index(group_sel)
            return self._group_refs[idx]
        sel = self.chat_combo_var.get().strip()
        if sel and sel in self._dialog_labels:
            idx = self._dialog_labels.index(sel)
            return self._dialog_refs[idx]
        raise ValueError(
            "Выберите группу или чат в списке, либо введите @username / ссылку t.me вручную."
        )

    def _parse_limit(self) -> int | None:
        lim_s = self.limit_var.get().strip()
        if not lim_s:
            return None
        try:
            limit = int(lim_s)
        except ValueError:
            raise ValueError("Лимит — целое число > 0 или пусто.") from None
        if limit <= 0:
            raise ValueError("Лимит — целое число > 0 или пусто.")
        return limit

    def _on_load_chats(self) -> None:
        try:
            self._parse_api(fix_fields=True)
        except ValueError as e:
            messagebox.showwarning("Проверка", str(e))
            return
        self._task_begin()
        self._status_message("Загрузка списка чатов…")
        self._schedule(self._load_dialogs_async(), self._on_load_chats_done)

    def _on_load_chats_done(self, fut: asyncio.Future[None]) -> None:
        self._task_end()
        try:
            fut.result()
            self._status_message(
                f"Чатов: {len(self._dialog_labels)}, групп: {len(self._group_labels)}"
            )
        except Exception as e:
            self._show_async_error("Список чатов", e)
            self._status_idle(force=True)

    async def _load_dialogs_async(self) -> None:
        api_id, api_hash, session = self._parse_api(fix_fields=True)
        client = TelegramClient(session, api_id, api_hash)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise RuntimeError("Сначала войдите в Telegram (вкладки «Вход: QR» или «телефон»).")
            labels: list[str] = []
            refs: list[Any] = []
            group_labels: list[str] = []
            group_refs: list[Any] = []
            async for d in client.iter_dialogs(limit=400):
                name = (d.name or "").strip() or "(без названия)"
                if len(name) > 52:
                    name = name[:49] + "…"
                is_broadcast = bool(getattr(d.entity, "broadcast", False))
                if d.is_channel:
                    kind = "Канал" if is_broadcast else "Группа"
                elif d.is_group:
                    kind = "Группа"
                elif d.is_user:
                    kind = "Личный"
                else:
                    kind = "Чат"
                label = f"[{kind}] {name}"
                labels.append(label)
                refs.append(d.entity)
                if kind == "Группа":
                    group_labels.append(label)
                    group_refs.append(d.entity)

            def apply() -> None:
                self._dialog_labels = labels
                self._dialog_refs = refs
                self._group_labels = group_labels
                self._group_refs = group_refs
                self._apply_chat_filter()
                if labels:
                    messagebox.showinfo(
                        "Список чатов",
                        f"Загружено чатов: {len(labels)}\nИз них групп: {len(group_labels)}",
                    )

            self.root.after(0, apply)
        finally:
            await client.disconnect()

    def _on_estimate_time(self) -> None:
        try:
            api_id, api_hash, session = self._parse_api(fix_fields=True)
            chat_ref = self._resolve_chat_ref()
            limit = self._parse_limit()
        except ValueError as e:
            messagebox.showwarning("Проверка", str(e))
            return

        topics = self._checked_forum_topics()
        media = self._media_options()
        self.btn_estimate.configure(state=tk.DISABLED)
        self._task_begin()
        self._status_message("Оценка времени…")

        async def _run() -> str:
            if topics:
                parts: list[str] = []
                for topic in topics:
                    part = await estimate_archive_time(
                        api_id=api_id,
                        api_hash=api_hash,
                        session_name=session,
                        chat_ref=chat_ref,
                        limit=limit,
                        forum_topic_id=topic.id,
                        forum_topic_title=topic.title,
                        forum_topic_reply_to=topic.reply_to,
                        download_photos=media.download_photos,
                        download_videos=media.download_videos,
                    )
                    parts.append(part)
                return (
                    f"Оценка для {len(topics)} отмеченных подгрупп:\n\n"
                    + "\n\n—\n\n".join(parts)
                )
            return await estimate_archive_time(
                api_id=api_id,
                api_hash=api_hash,
                session_name=session,
                chat_ref=chat_ref,
                limit=limit,
                download_photos=media.download_photos,
                download_videos=media.download_videos,
            )

        def _done(fut: asyncio.Future[str]) -> None:
            self.btn_estimate.configure(state=tk.NORMAL)
            self._task_end()
            try:
                text = fut.result()
            except Exception as e:
                self.sync_status_var.set("Ошибка оценки.")
                self._show_async_error("Оценка времени", e)
                self._status_idle(force=True)
                return
            self.sync_status_var.set("Оценка готова.")
            self._status_message("Оценка готова.")
            messagebox.showinfo("Оценка времени сохранения", text)

        self._schedule(_run(), _done)

    def _on_sync_stop(self) -> None:
        self._sync_cancel.set()
        self._report_log("Запрошена остановка копирования")
        self._refresh_bottom_report_from_progress(
            self._last_sync_progress
            or SyncProgress(message_index=0, message_total=None, phase="stop")
        )
        self._status_message("Остановка…")

    def _on_sync(self) -> None:
        try:
            self._parse_api(fix_fields=True)
            chat_ref = self._resolve_chat_ref()
            limit = self._parse_limit()
            topics = self._checked_forum_topics()
        except ValueError as e:
            messagebox.showwarning("Архив", str(e))
            return

        if self._forum_topics and not topics:
            messagebox.showwarning(
                "Архив",
                "Загружены подгруппы форума, но ни одна не отмечена.\n\n"
                "Отметьте галочками нужные подгруппы или нажмите «Выбрать все», "
                "либо очистите список подгрупп (кнопка «Очистить»), "
                "если нужно сохранить весь чат целиком.",
            )
            return

        self._apply_archives_root_from_settings()
        self._sync_cancel.clear()
        self._last_sync_progress = None
        chat_label = self.chat_var.get().strip() or str(chat_ref)
        topic_titles = [t.title for t in topics] if topics else []
        header = self._make_sync_report_header(
            chat_label=chat_label,
            topic_titles=topic_titles,
            limit=limit,
            media_label=self._media_options_label(),
        )
        self._begin_report_task("copy", header, log="Старт копирования в архив")
        try:
            self._net_tracker = NetworkTracker()
        except Exception as e:
            messagebox.showerror("Архивация", f"Не удалось инициализировать учёт трафика:\n{e}")
            return
        self._task_begin()
        self.btn_sync.configure(state=tk.DISABLED)
        self.btn_estimate.configure(state=tk.DISABLED)
        self.btn_stop.configure(state=tk.NORMAL)
        self.sync_status_var.set("Загрузка переписки…")
        self._status_message("Синхронизация с Telegram…")
        self.statusbar_net.set(self._net_tracker.summary())
        self.statusbar_progress.configure(mode="indeterminate")
        self.statusbar_progress.start(14)
        self._sync_indeterminate = True

        api_id, api_hash, session = self._parse_api(fix_fields=True)
        media = self._media_options()

        def on_progress(prog: SyncProgress) -> None:
            self.root.after(0, lambda p=prog: self._schedule_sync_progress(p))

        async def job() -> tuple[str, int, list[tuple[str, int]]]:
            await self._release_telethon_clients()
            if topics:
                results = await sync_forum_topics_to_archive(
                    api_id=api_id,
                    api_hash=api_hash,
                    session_name=session,
                    chat_ref=chat_ref,
                    store=self.store,
                    topics=topics,
                    limit=limit,
                    cancel_event=self._sync_cancel,
                    on_progress=on_progress,
                    download_photos=media.download_photos,
                    download_videos=media.download_videos,
                    download_audio=media.download_audio,
                    download_files=media.download_files,
                    media_workers=media.media_workers,
                    media_batch_size=media.media_batch_size,
                    net=self._net_tracker,
                    fast_mode=media.fast_mode,
                )
                total = sum(c for _, c in results)
                slug = results[-1][0] if results else ""
                return slug, total, results
            slug, count = await sync_chat_to_archive(
                api_id=api_id,
                api_hash=api_hash,
                session_name=session,
                chat_ref=chat_ref,
                store=self.store,
                limit=limit,
                cancel_event=self._sync_cancel,
                on_progress=on_progress,
                download_photos=media.download_photos,
                download_videos=media.download_videos,
                download_audio=media.download_audio,
                download_files=media.download_files,
                media_workers=media.media_workers,
                media_batch_size=media.media_batch_size,
                net=self._net_tracker,
                fast_mode=media.fast_mode,
            )
            return slug, count, [(slug, count)]

        def done(fut: asyncio.Future[tuple[str, int, list[tuple[str, int]]]]) -> None:
            self._cancel_sync_progress_updates()
            if self._pending_sync_progress is not None:
                self._apply_sync_progress(self._pending_sync_progress)
            cancelled = self._sync_cancel.is_set()
            self._task_end()
            self.btn_sync.configure(state=tk.NORMAL)
            self.btn_estimate.configure(state=tk.NORMAL)
            self.btn_stop.configure(state=tk.DISABLED)
            if self._net_tracker:
                self.statusbar_net.set(self._net_tracker.summary())
            try:
                slug, count, results = fut.result()
                self._save_settings()
                self._refresh_archive_list()
                self._finish_sync_report(results=results, cancelled=cancelled)
                if len(results) > 1:
                    lines = "\n".join(
                        f"• {self._archive_label(s)}: +{c}" for s, c in results
                    )
                    prefix = "Остановлено" if cancelled else "Готово"
                    line = f"{prefix}: {len(results)} подгрупп, {count} сообщ."
                    self.sync_status_var.set(line)
                    self._status_message(line)
                    msg = f"{'Сохранено (частично)' if cancelled else 'Сохранено'} подгрупп: {len(results)}\nВсего сообщений: {count}\n\n{lines}"
                else:
                    label = self._archive_label(slug)
                    prefix = "Остановлено" if cancelled else "Готово"
                    line = f"{prefix}: +{count} сообщений → {label}"
                    self.sync_status_var.set(line)
                    self._status_message(line)
                    msg = f"«{label}»: {'частично сохранено' if cancelled else 'сохранено'} новых сообщений: {count}."
                self.statusbar_progress.stop()
                self._sync_indeterminate = False
                self.statusbar_progress.configure(mode="determinate", value=100)
                if not cancelled and messagebox.askyesno("Готово", msg + "\n\nОткрыть просмотрщик?"):
                    webbrowser.open(
                        f"{self._ensure_viewer()}?chat={quote(slug, safe='')}"
                    )
                elif cancelled:
                    messagebox.showinfo("Остановлено", msg)
            except Exception as e:
                self.sync_status_var.set("Ошибка архивации.")
                err_text = str(e)
                self._finish_sync_report(results=None, cancelled=cancelled, error=err_text)
                self._show_async_error("Архивация", e)
            finally:
                if self._task_busy == 0:
                    self._status_idle(force=True)

        self._schedule(job(), done)

    async def _release_telethon_clients(self) -> None:
        """Отключает клиенты входа, чтобы не блокировать файл сессии при копировании."""
        for attr in ("_phone_client", "_qr_client"):
            cli = getattr(self, attr, None)
            if cli is None:
                continue
            try:
                if cli.is_connected():
                    await cli.disconnect()
            except Exception:
                pass
            setattr(self, attr, None)

    async def _ensure_phone_client(self) -> TelegramClient:
        api_id, api_hash, session = self._parse_api(fix_fields=True)
        if self._phone_client and self._phone_client.is_connected():
            return self._phone_client
        if self._phone_client:
            try:
                await self._phone_client.disconnect()
            except Exception:
                pass
            self._phone_client = None

        client = TelegramClient(session, api_id, api_hash)
        self._phone_client = client
        await client.connect()
        if not client.is_connected():
            self._phone_client = None
            raise RuntimeError("Нет соединения с Telegram.")
        if await client.is_user_authorized():
            await client.disconnect()
            self._phone_client = None
            self.root.after(
                0,
                lambda: messagebox.showinfo(
                    "Вход",
                    "Вы уже авторизованы. Можно сохранять чаты.",
                ),
            )
            raise RuntimeError("Уже авторизованы.")
        return client

    async def _send_code_async(self, phone: str, *, force_sms: bool = False) -> None:
        client = await self._ensure_phone_client()
        try:
            sent = await client.send_code_request(phone, force_sms=force_sms)
        except tg_errors.SendCodeUnavailableError as e:
            if force_sms:
                raise RuntimeError(
                    "SMS недоступен. Код уже был отправлен в приложение Telegram — "
                    "откройте на телефоне чат «Telegram» (не SMS)."
                ) from e
            raise
        msg = describe_sent_code(sent, phone)
        self.root.after(0, lambda m=msg: self.code_delivery_var.set(m.replace("\n", " ")[:200]))
        self.root.after(0, lambda m=msg: messagebox.showinfo("Куда пришёл код", m))

    async def _sign_in_phone_async(self, phone: str, code: str) -> None:
        client = self._phone_client
        if not client:
            raise RuntimeError(
                "Сначала нажмите «Отправить код» и дождитесь сообщения, что код отправлен."
            )
        if not client.is_connected():
            await client.connect()

        try:
            await client.sign_in(phone, code)
        except tg_errors.PhoneCodeInvalidError:
            raise
        except tg_errors.PhoneCodeExpiredError:
            raise
        except tg_errors.SessionPasswordNeededError:
            pwd = await self._ask_password_async()
            if not pwd:
                raise RuntimeError("Вход отменён — нужен облачный пароль (2FA).")
            await client.sign_in(password=pwd)

        if not await client.is_user_authorized():
            raise RuntimeError("Вход не завершён. Проверьте код и попробуйте снова.")

        sess_file = str(default_session_base()) + ".session"
        await client.disconnect()
        self._phone_client = None
        self.root.after(
            0,
            lambda p=sess_file: messagebox.showinfo(
                "Успех",
                f"Авторизация выполнена.\nСессия сохранена:\n{p}",
            ),
        )

    def _on_phone_step_done(self, fut: asyncio.Future[None]) -> None:
        try:
            fut.result()
            self._save_settings()
            self.status_var.set("Готов.")
        except Exception as e:
            self._show_async_error("Телефон / код", e)

    def _on_send_code(self) -> None:
        self._start_send_code(force_sms=False)

    def _on_send_code_sms(self) -> None:
        self._start_send_code(force_sms=True)

    def _start_send_code(self, *, force_sms: bool) -> None:
        try:
            self._parse_api(fix_fields=True)
        except ValueError as e:
            messagebox.showwarning("Проверка", str(e))
            return
        phone = self._normalize_phone(self.phone_var.get())
        if not phone:
            messagebox.showwarning("Проверка", "Укажите номер телефона (+7…).")
            return
        self.phone_var.set(phone)
        label = "SMS" if force_sms else "код"
        self.status_var.set(f"Запрос {label} на {phone}…")
        self._schedule(self._send_code_async(phone, force_sms=force_sms), self._on_phone_step_done)

    def _render_qr(self, url: str) -> None:
        qr = qrcode.QRCode(
            version=1, box_size=5, border=2, error_correction=qrcode.constants.ERROR_CORRECT_M
        )
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        self._qr_photo = ImageTk.PhotoImage(img)
        self.qr_label.configure(image=self._qr_photo)

    def _clear_qr(self) -> None:
        self._qr_photo = None
        self.qr_label.configure(image="")

    def _on_qr_start(self) -> None:
        self._qr_stop.clear()
        try:
            self._parse_api(fix_fields=True)
        except ValueError as e:
            messagebox.showwarning("Проверка", str(e))
            return
        self.btn_qr_start.configure(state=tk.DISABLED)
        self.btn_qr_stop.configure(state=tk.NORMAL)
        self.status_var.set("Ожидание сканирования QR…")
        self._schedule(self._qr_login_flow(), self._on_qr_flow_done)

    def _on_qr_stop(self) -> None:
        self._qr_stop.set()
        self.status_var.set("Остановка QR…")

    def _on_qr_flow_done(self, fut: asyncio.Future[None]) -> None:
        self.btn_qr_start.configure(state=tk.NORMAL)
        self.btn_qr_stop.configure(state=tk.DISABLED)
        try:
            fut.result()
            self._save_settings()
            self.status_var.set("Вход по QR выполнен.")
        except RuntimeError as e:
            if "Уже авторизованы" not in str(e):
                self._show_async_error("Вход по QR", e)
        except Exception as e:
            self._show_async_error("Вход по QR", e)
        finally:
            self._clear_qr()

    async def _qr_login_flow(self) -> None:
        api_id, api_hash, session = self._parse_api(fix_fields=True)
        if self._qr_client:
            try:
                await self._qr_client.disconnect()
            except Exception:
                pass
        client = TelegramClient(session, api_id, api_hash)
        self._qr_client = client
        try:
            await client.connect()
            if not client.is_connected():
                raise RuntimeError("Нет соединения с Telegram.")
            if await client.is_user_authorized():
                self.root.after(
                    0,
                    lambda: messagebox.showinfo("Вход", "Вы уже авторизованы."),
                )
                return

            qr = await client.qr_login()
            while not self._qr_stop.is_set():
                url = qr.url
                self.root.after(0, lambda u=url: self._render_qr(u))
                try:
                    await qr.wait()
                    break
                except asyncio.TimeoutError:
                    if self._qr_stop.is_set():
                        break
                    await qr.recreate()
                except tg_errors.SessionPasswordNeededError:
                    pwd = await self._ask_password_async()
                    if not pwd:
                        raise RuntimeError("Нужен облачный пароль (2FA).")
                    await client.sign_in(password=pwd)
                    break

            if self._qr_stop.is_set():
                return
            if await client.is_user_authorized():
                sess = str(default_session_base()) + ".session"
                self.root.after(
                    0,
                    lambda p=sess: messagebox.showinfo(
                        "Успех",
                        f"Вход по QR выполнен.\nСессия:\n{p}",
                    ),
                )
        finally:
            await client.disconnect()
            self._qr_client = None

    def _on_sign_in(self) -> None:
        try:
            self._parse_api(fix_fields=True)
        except ValueError as e:
            messagebox.showwarning("Проверка", str(e))
            return
        phone = self._normalize_phone(self.phone_var.get())
        code = self._normalize_code(self.code_var.get())
        if not phone or not code:
            messagebox.showwarning("Проверка", "Нужны телефон и код из Telegram.")
            return
        self.phone_var.set(phone)
        self.code_var.set(code)
        self.status_var.set("Проверка кода…")
        self._schedule(self._sign_in_phone_async(phone, code), self._on_phone_step_done)

    def run(self) -> None:
        try:
            self.root.mainloop()
        finally:
            for cli in (self._phone_client, self._qr_client):
                if cli and self._loop:
                    try:
                        asyncio.run_coroutine_threadsafe(
                            cli.disconnect(), self._loop
                        ).result(timeout=5)
                    except Exception:
                        pass
            self._phone_client = None
            self._qr_client = None
            self.store.close()
            if self._viewer:
                self._viewer.stop()


def main() -> None:
    TelegramArchiveApp().run()


if __name__ == "__main__":
    main()
