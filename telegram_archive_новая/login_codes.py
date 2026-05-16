"""Подсказки по доставке кода входа Telegram."""

from __future__ import annotations

from typing import Any


def describe_sent_code(sent: Any, phone: str) -> str:
    """Текст для пользователя: куда Telegram отправил код."""
    t = getattr(sent, "type", None)
    name = type(t).__name__ if t is not None else ""

    if "App" in name:
        return (
            "Код отправлен в приложение Telegram (чат «Telegram»), не в SMS.\n\n"
            "На телефоне откройте Telegram и найдите сообщение с кодом входа. "
            "Часто это чат «Telegram» вверху списка или push-уведомление.\n\n"
            "Если SMS нет — это нормально: Telegram часто не шлёт SMS."
        )
    if "Sms" in name:
        return (
            f"Код отправлен SMS на номер {phone}.\n"
            "Подождите 1–3 минуты. Проверьте также чат «Telegram» в приложении."
        )
    if "Call" in name:
        return (
            f"Код будет продиктован звонком на {phone}.\n"
            "Ответьте на звонок и запишите цифры."
        )
    if "Email" in name:
        return "Код отправлен на привязанную почту. Проверьте e-mail."
    if "Fragment" in name:
        return "Код отправлен через Fragment. Следуйте инструкции Telegram."

    timeout = getattr(sent, "timeout", None)
    extra = f" (повтор через {timeout} с)" if timeout else ""
    return (
        f"Запрос кода принят{extra}.\n"
        "Проверьте приложение Telegram на телефоне — чат «Telegram» или уведомления."
    )
