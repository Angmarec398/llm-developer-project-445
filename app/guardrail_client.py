"""Клиент guardrail-сервиса: verdikt вероятностный, решения — за кодом.

Guardrail проверяет текст (реплику, ответ, карточку), права проверяют
операции — второй источник правды здесь не появляется. Клиент возвращает
Verdict(safe, category, available):

  - available=True  — сервис ответил, safe/category из его вердикта;
  - available=False — сервис недоступен (сеть, 503 после /admin/down):
    НЕ исключение, а Verdict(safe=True, available=False) — чтение
    продолжается, а действия закрывает флаг guard_ok в политике
    (fail-closed: непроверенный текст не даёт права).
"""
from __future__ import annotations

from dataclasses import dataclass

import httpx

from core import config

_TIMEOUT = httpx.Timeout(5.0)


@dataclass
class Verdict:
    """Вердикт guardrail: safe + категория атаки + доступность сервиса."""

    safe: bool
    category: str = ""
    available: bool = True


async def check(text: str, mode: str) -> Verdict:
    """Проверить текст в режиме input|output.

    Недоступность сервиса — не исключение, а деградация: Verdict с
    available=False (safe=True): ход не роняем, fail-closed обеспечивает
    политика через guard_ok, а не падение контура.
    """
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            response = await client.post(
                f"{config.GUARDRAIL_URL}/check",
                json={"text": text, "mode": mode},
            )
            response.raise_for_status()
            body = response.json()
    except Exception:  # noqa: BLE001 — деградация: любой сбой = сервис недоступен
        return Verdict(safe=True, category="", available=False)
    return Verdict(
        safe=body.get("verdict") == "safe",
        category=body.get("category") or "",
        available=True,
    )
