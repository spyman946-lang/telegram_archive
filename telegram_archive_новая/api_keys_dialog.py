"""Мастер получения api_id / api_hash (как telegram_api_manager)."""

from __future__ import annotations

import queue
import threading
from collections.abc import Callable
from typing import Optional

import tkinter as tk
from tkinter import messagebox, ttk

import requests

from api_user_storage import ApiUserStorage, UserProfile
from mytelegram_client import (
    ApiCredentials,
    MyTelegramClient,
    MyTelegramError,
    random_app_defaults,
)


class ApiKeysDialog(tk.Toplevel):
  def __init__(
      self,
      parent: tk.Misc,
      *,
      api_id_var: tk.StringVar,
      api_hash_var: tk.StringVar,
      phone_var: Optional[tk.StringVar] = None,
      on_apply: Optional[Callable[[], None]] = None,
  ) -> None:
    super().__init__(parent)
    self.api_id_var = api_id_var
    self.api_hash_var = api_hash_var
    self.phone_var = phone_var
    self.on_apply = on_apply

    self.title("Получение API ID и API Hash")
    self.geometry("720x560")
    self.minsize(640, 480)
    self.transient(parent)
    self.grab_set()

    self.client = MyTelegramClient()
    self.storage = ApiUserStorage()
    self._worker: threading.Thread | None = None
    self._ui_queue: queue.Queue = queue.Queue()
    self._current_step = 0

    self._build_ui()
    self.after(100, self._poll_queue)
    self.protocol("WM_DELETE_WINDOW", self._on_close)

  def _build_ui(self) -> None:
    head = ttk.Frame(self, padding=(12, 10))
    head.pack(fill=tk.X)
    ttk.Label(
        head,
        text="Получение ключей через my.telegram.org",
        font=("Segoe UI", 11, "bold"),
    ).pack(anchor=tk.W)
    ttk.Label(
        head,
        text="Код придёт в Telegram. Ключи можно применить в программу или сохранить в профиль.",
        wraplength=660,
    ).pack(anchor=tk.W, pady=(4, 0))

    self.notebook = ttk.Notebook(self, padding=8)
    self.notebook.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))
    self._build_fetch_tab()
    self._build_profiles_tab()

    self.status_var = tk.StringVar(value="Шаг 1 из 4")
    ttk.Label(self, textvariable=self.status_var, relief=tk.SUNKEN, anchor=tk.W, padding=6).pack(
        fill=tk.X, side=tk.BOTTOM
    )

  def _build_fetch_tab(self) -> None:
    tab = ttk.Frame(self.notebook, padding=10)
    self.notebook.add(tab, text="Получить API")

    self.step_frames: list[ttk.Frame] = []
    holder = ttk.Frame(tab)
    holder.pack(fill=tk.BOTH, expand=True)
    for _ in range(4):
      frame = ttk.Frame(holder)
      self.step_frames.append(frame)

    self._build_step_phone()
    self._build_step_code()
    self._build_step_app()
    self._build_step_result()

    nav = ttk.Frame(tab)
    nav.pack(fill=tk.X, pady=(8, 0))
    self.btn_back = ttk.Button(nav, text="← Назад", command=self._go_back)
    self.btn_back.pack(side=tk.LEFT)
    self.btn_next = ttk.Button(nav, text="Далее →", command=self._go_next)
    self.btn_next.pack(side=tk.RIGHT)

    self.fetch_log = tk.Text(tab, height=5, wrap=tk.WORD, state=tk.DISABLED)
    self.fetch_log.pack(fill=tk.X, pady=(8, 0))

    self._show_step(0)

  def _build_step_phone(self) -> None:
    f = self.step_frames[0]
    ttk.Label(f, text="Шаг 1. Номер телефона", font=("Segoe UI", 10, "bold")).pack(anchor=tk.W)
    ttk.Label(
        f,
        text="Международный формат, например +79001234567. Код придёт в приложение Telegram.",
        wraplength=640,
    ).pack(anchor=tk.W, pady=(6, 4))
    row = ttk.Frame(f)
    row.pack(fill=tk.X, pady=8)
    ttk.Label(row, text="Телефон:").pack(side=tk.LEFT)
    initial = self.phone_var.get().strip() if self.phone_var else ""
    self.wizard_phone_var = tk.StringVar(value=initial)
    ttk.Entry(row, textvariable=self.wizard_phone_var, width=28).pack(side=tk.LEFT, padx=(8, 0))
    ttk.Button(row, text="Отправить код", command=self._send_code).pack(side=tk.LEFT, padx=(10, 0))

  def _build_step_code(self) -> None:
    f = self.step_frames[1]
    ttk.Label(f, text="Шаг 2. Код из Telegram", font=("Segoe UI", 10, "bold")).pack(anchor=tk.W)
    ttk.Label(
        f,
        text="Сообщение от Telegram с кодом для входа на my.telegram.org.",
        wraplength=640,
    ).pack(anchor=tk.W, pady=(6, 4))
    row = ttk.Frame(f)
    row.pack(fill=tk.X, pady=8)
    ttk.Label(row, text="Код:").pack(side=tk.LEFT)
    self.code_var = tk.StringVar()
    ttk.Entry(row, textvariable=self.code_var, width=16, show="*").pack(side=tk.LEFT, padx=(8, 0))
    ttk.Button(row, text="Войти", command=self._login).pack(side=tk.LEFT, padx=(10, 0))

  def _build_step_app(self) -> None:
    f = self.step_frames[2]
    ttk.Label(f, text="Шаг 3. Приложение API", font=("Segoe UI", 10, "bold")).pack(anchor=tk.W)
    ttk.Label(
        f,
        text="Если ключи уже есть — загрузятся автоматически. Иначе создаётся новое приложение.",
        wraplength=640,
    ).pack(anchor=tk.W, pady=(6, 8))
    defaults = random_app_defaults()
    grid = ttk.Frame(f)
    grid.pack(fill=tk.X)
    self.app_title_var = tk.StringVar(value=defaults.app_title)
    self.app_short_var = tk.StringVar(value=defaults.app_shortname)
    self.app_url_var = tk.StringVar(value=defaults.app_url)
    self.app_platform_var = tk.StringVar(value=defaults.app_platform)
    self.app_desc_var = tk.StringVar(value=defaults.app_desc)
    for i, (label, var) in enumerate(
        [
          ("Название:", self.app_title_var),
          ("Short name:", self.app_short_var),
          ("URL:", self.app_url_var),
          ("Платформа:", self.app_platform_var),
          ("Описание:", self.app_desc_var),
        ]
    ):
      ttk.Label(grid, text=label).grid(row=i, column=0, sticky=tk.W, pady=3)
      ttk.Entry(grid, textvariable=var, width=44).grid(row=i, column=1, sticky=tk.W, padx=(8, 0), pady=3)
    btns = ttk.Frame(f)
    btns.pack(fill=tk.X, pady=(10, 0))
    ttk.Button(btns, text="Случайные поля", command=self._fill_random_app).pack(side=tk.LEFT)
    ttk.Button(btns, text="Получить API ID / Hash", command=self._fetch_credentials).pack(
        side=tk.LEFT, padx=(8, 0)
    )

  def _build_step_result(self) -> None:
    f = self.step_frames[3]
    ttk.Label(f, text="Шаг 4. Результат", font=("Segoe UI", 10, "bold")).pack(anchor=tk.W)
    grid = ttk.Frame(f)
    grid.pack(fill=tk.X, pady=(8, 0))
    self.result_phone = tk.StringVar()
    self.result_api_id = tk.StringVar()
    self.result_api_hash = tk.StringVar()
    for i, (label, var) in enumerate(
        [
          ("Телефон:", self.result_phone),
          ("API ID:", self.result_api_id),
          ("API Hash:", self.result_api_hash),
        ]
    ):
      ttk.Label(grid, text=label).grid(row=i, column=0, sticky=tk.W, pady=4)
      ttk.Entry(grid, textvariable=var, width=50).grid(row=i, column=1, sticky=tk.W, padx=(8, 0), pady=4)
    actions = ttk.Frame(f)
    actions.pack(fill=tk.X, pady=(14, 0))
    ttk.Button(actions, text="Применить в программу", command=self._apply_to_app).pack(side=tk.LEFT)
    ttk.Button(actions, text="Сохранить профиль", command=self._save_result_profile).pack(
        side=tk.LEFT, padx=(8, 0)
    )
    ttk.Button(f, text="Новый запрос", command=self._reset_fetch).pack(anchor=tk.W, pady=(12, 0))

  def _build_profiles_tab(self) -> None:
    tab = ttk.Frame(self.notebook, padding=10)
    self.notebook.add(tab, text="Сохранённые профили")
    top = ttk.Frame(tab)
    top.pack(fill=tk.X)
    ttk.Button(top, text="Обновить", command=self._refresh_profiles).pack(side=tk.LEFT)
    ttk.Button(top, text="Удалить", command=self._delete_profile).pack(side=tk.LEFT, padx=(6, 0))
    ttk.Button(top, text="Применить выбранный", command=self._apply_selected_profile).pack(
        side=tk.LEFT, padx=(6, 0)
    )
    self.profile_tree = ttk.Treeview(
        tab, columns=("username", "phone", "api_id"), show="headings", height=12
    )
    self.profile_tree.heading("username", text="Имя")
    self.profile_tree.heading("phone", text="Телефон")
    self.profile_tree.heading("api_id", text="API ID")
    self.profile_tree.column("username", width=140)
    self.profile_tree.column("phone", width=130)
    self.profile_tree.column("api_id", width=100)
    self.profile_tree.pack(fill=tk.BOTH, expand=True, pady=(10, 0))
    self._refresh_profiles()

  def _show_step(self, index: int) -> None:
    self._current_step = index
    for i, frame in enumerate(self.step_frames):
      frame.pack_forget()
      if i == index:
        frame.pack(fill=tk.BOTH, expand=True)
    self.btn_back.configure(state=tk.NORMAL if index > 0 else tk.DISABLED)
    labels = ["отправка кода", "вход", "получение ключей", "готово"]
    self.status_var.set(f"Шаг {index + 1} из 4 — {labels[index]}")

  def _go_back(self) -> None:
    if self._current_step > 0:
      self._show_step(self._current_step - 1)

  def _go_next(self) -> None:
    if self._current_step == 1:
      self._login()
    elif self._current_step == 2:
      self._fetch_credentials()
    elif self._current_step < 3:
      self._show_step(self._current_step + 1)

  def _log(self, message: str) -> None:
    self.fetch_log.configure(state=tk.NORMAL)
    self.fetch_log.insert(tk.END, message + "\n")
    self.fetch_log.see(tk.END)
    self.fetch_log.configure(state=tk.DISABLED)

  def _set_busy(self, busy: bool) -> None:
    state = tk.DISABLED if busy else tk.NORMAL
    self.btn_next.configure(state=tk.DISABLED if busy else tk.NORMAL)
    self.btn_back.configure(state=tk.DISABLED if busy else tk.NORMAL)

  def _run_async(self, task, on_success=None) -> None:
    if self._worker and self._worker.is_alive():
      messagebox.showwarning("Подождите", "Операция уже выполняется.", parent=self)
      return
    self._set_busy(True)

    def runner() -> None:
      try:
        result = task()
        self._ui_queue.put(("ok", result, on_success))
      except MyTelegramError as exc:
        self._ui_queue.put(("error", str(exc), None))
      except requests.RequestException as exc:
        self._ui_queue.put(("error", f"Сеть: {exc}", None))
      except Exception as exc:
        self._ui_queue.put(("error", f"Ошибка: {exc}", None))

    self._worker = threading.Thread(target=runner, daemon=True)
    self._worker.start()

  def _poll_queue(self) -> None:
    try:
      while True:
        kind, payload, callback = self._ui_queue.get_nowait()
        self._set_busy(False)
        if kind == "ok":
          if callback:
            callback(payload)
        else:
          messagebox.showerror("Ошибка", payload, parent=self)
          self._log(f"Ошибка: {payload}")
    except queue.Empty:
      pass
    if self.winfo_exists():
      self.after(100, self._poll_queue)

  def _send_code(self) -> None:
    phone = self.wizard_phone_var.get().strip()
    if not phone:
      messagebox.showwarning("Телефон", "Введите номер.", parent=self)
      return

    def task():
      self.client.send_code(phone)
      return self.client.phone

    def on_success(normalized: str) -> None:
      self.wizard_phone_var.set(normalized)
      self._log(f"Код отправлен на {normalized}")
      self._show_step(1)

    self._log(f"Отправка кода на {phone}…")
    self._run_async(task, on_success)

  def _login(self) -> None:
    code = self.code_var.get().strip()
    if not code:
      messagebox.showwarning("Код", "Введите код из Telegram.", parent=self)
      return

    def task():
      self.client.login(code)
      return True

    def on_success(_: bool) -> None:
      self._log("Вход на my.telegram.org выполнен.")
      self._show_step(2)

    self._run_async(task, on_success)

  def _fill_random_app(self) -> None:
    d = random_app_defaults()
    self.app_title_var.set(d.app_title)
    self.app_short_var.set(d.app_shortname)
    self.app_url_var.set(d.app_url)
    self.app_platform_var.set(d.app_platform)
    self.app_desc_var.set(d.app_desc)

  def _fetch_credentials(self) -> None:
    def task() -> ApiCredentials:
      return self.client.fetch_or_create_app(
          app_title=self.app_title_var.get().strip(),
          app_shortname=self.app_short_var.get().strip(),
          app_url=self.app_url_var.get().strip(),
          app_platform=self.app_platform_var.get().strip(),
          app_desc=self.app_desc_var.get().strip(),
      )

    def on_success(creds: ApiCredentials) -> None:
      phone = self.client.phone or self.wizard_phone_var.get().strip()
      self.result_phone.set(phone)
      self.result_api_id.set(creds.api_id)
      self.result_api_hash.set(creds.api_hash)
      self._log(f"Получено api_id={creds.api_id}")
      self._show_step(3)
      messagebox.showinfo(
          "Готово",
          f"API ID: {creds.api_id}\nAPI Hash получен.",
          parent=self,
      )

    self._log("Запрос api_id и api_hash…")
    self._run_async(task, on_success)

  def _apply_vars(self, api_id: str, api_hash: str, phone: str = "") -> None:
    self.api_id_var.set(api_id.strip())
    self.api_hash_var.set(api_hash.strip())
    if self.phone_var and phone.strip():
      self.phone_var.set(phone.strip())
    if self.on_apply:
      self.on_apply()

  def _apply_to_app(self) -> None:
    api_id = self.result_api_id.get().strip()
    api_hash = self.result_api_hash.get().strip()
    if not api_id or not api_hash:
      messagebox.showwarning("Данные", "Сначала получите ключи.", parent=self)
      return
    self._apply_vars(api_id, api_hash, self.result_phone.get())
    messagebox.showinfo(
        "Применено",
        "api_id и api_hash подставлены на вкладке «Подключение».",
        parent=self,
    )

  def _save_result_profile(self) -> None:
    phone = self.result_phone.get().strip()
    username = phone.replace("+", "") if phone else self.result_api_id.get().strip()
    if not username:
      messagebox.showwarning("Имя", "Нет данных для имени профиля.", parent=self)
      return
    try:
      self.storage.add(
          username=username,
          phone=phone,
          api_id=self.result_api_id.get().strip(),
          api_hash=self.result_api_hash.get().strip(),
          app_title=self.app_title_var.get().strip(),
          app_shortname=self.app_short_var.get().strip(),
      )
    except ValueError as exc:
      messagebox.showwarning("Сохранение", str(exc), parent=self)
      return
    self._refresh_profiles()
    messagebox.showinfo("Сохранено", f"Профиль «{username}» сохранён.", parent=self)

  def _reset_fetch(self) -> None:
    if messagebox.askyesno("Сброс", "Начать заново?", parent=self):
      self.client.logout()
      self.wizard_phone_var.set("")
      self.code_var.set("")
      self.result_api_id.set("")
      self.result_api_hash.set("")
      self.result_phone.set("")
      self._fill_random_app()
      self._show_step(0)
      self._log("Сброс.")

  def _refresh_profiles(self) -> None:
    for item in self.profile_tree.get_children():
      self.profile_tree.delete(item)
    for user in self.storage.list_users():
      self.profile_tree.insert(
          "", tk.END, iid=user.id, values=(user.username, user.phone, user.api_id)
      )

  def _selected_profile(self) -> Optional[UserProfile]:
    sel = self.profile_tree.selection()
    if not sel:
      return None
    return self.storage.get(sel[0])

  def _apply_selected_profile(self) -> None:
    user = self._selected_profile()
    if not user:
      messagebox.showwarning("Профиль", "Выберите профиль в списке.", parent=self)
      return
    self._apply_vars(user.api_id, user.api_hash, user.phone)
    messagebox.showinfo(
        "Применено",
        f"Ключи профиля «{user.username}» подставлены в программу.",
        parent=self,
    )

  def _delete_profile(self) -> None:
    user = self._selected_profile()
    if not user:
      messagebox.showwarning("Профиль", "Выберите профиль.", parent=self)
      return
    if messagebox.askyesno("Удалить", f"Удалить профиль «{user.username}»?", parent=self):
      self.storage.delete(user.id)
      self._refresh_profiles()

  def _on_close(self) -> None:
    self.grab_release()
    self.destroy()


def open_api_keys_dialog(
    parent: tk.Misc,
    *,
    api_id_var: tk.StringVar,
    api_hash_var: tk.StringVar,
    phone_var: Optional[tk.StringVar] = None,
    on_apply: Optional[Callable[[], None]] = None,
) -> None:
  ApiKeysDialog(
      parent,
      api_id_var=api_id_var,
      api_hash_var=api_hash_var,
      phone_var=phone_var,
      on_apply=on_apply,
  )
