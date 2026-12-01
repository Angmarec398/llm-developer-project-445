"""PEP: оркестратор спрашивает PDP — сам решений о write-пути не принимает.

Перед каждым шагом write-пути (подготовка карточки, «да», исполнение)
PEP спрашивает сервис решений (PDP, pdp/service.py) и исполняет вердикт:
Allow — шаг разрешён, Deny — отказ с машинной причиной (reason) для
человекочитаемого ответа. Субъектные факты (sub, role, scopes) берутся из
проверенного JWT сессии и передаются PDP вместе с данными вызова.

Fail-closed: недоступный PDP — Decision(False, "pdp_unavailable"),
действия закрываются. guard_state сессии (словарь {"ok": bool}) оркестратор
обновляет каждый ход проверками guardrail: вердикт едет в политику как
context.input.guard_ok; None — проверка не подключена, guard_ok=True.

"""
from __future__ import annotations

import json
from dataclasses import dataclass

import httpx

from core import config

_TIMEOUT = httpx.Timeout(5.0)


@dataclass
class Decision:
    """Вердикт PDP: allowed + машинная причина отказа ("" при Allow)."""

    allowed: bool
    reason: str = ""


class Pep:
    """Клиент PDP одной сессии: prepare / confirm / execute карточки."""

    def __init__(self, session_id: str, claims: dict, guard_state: dict | None = None) -> None:
        """Субъектные факты — из проверенного токена сессии."""
        self._session_id = session_id
        self._subject = {
            "sub": claims["sub"],
            "role": claims["role"],
            "scopes": claims.get("scope", "").split(),
        }
        self._guard_state = guard_state
        self._opened = False

    def _guard_ok(self) -> bool:
        """Вердикт guardrail на этом ходу; без сервиса проверка не подключена."""
        if self._guard_state is None:
            return True
        return bool(self._guard_state.get("ok"))

    def _input(self, card) -> dict:
        """Контракт WriteInput из schema.cedarschema: данные вызова + субъект."""
        return {
            "action": card.action,
            "pending_id": card.pending_id,
            "details": json.dumps(card.details, ensure_ascii=False),
            "guard_ok": self._guard_ok(),
            **self._subject,
        }

    async def _post(self, path: str, payload: dict) -> dict:
        """POST к PDP; любой сбой транспорта — исключение для fail-closed."""
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            response = await client.post(f"{config.PDP_URL}{path}", json=payload)
            response.raise_for_status()
            return response.json()

    async def _ensure_open(self) -> None:
        """Открыть сессию в PDP один раз: журнал решений ведётся per-session."""
        if not self._opened:
            await self._post(
                "/session",
                {"session_id": self._session_id, "subject": self._subject},
            )
            self._opened = True

    async def _decide(self, path: str, payload: dict) -> Decision:
        """Запрос решения с fail-closed: недоступный PDP закрывает действия.

        Сбой при уже открытой сессии — вероятно, PDP перезапустился и
        забыл её (404 на authorize/confirm): один раз переоткрываем
        сессию и повторяем запрос. Повторный сбой — честный отказ.
        """
        for first_attempt in (True, False):
            try:
                await self._ensure_open()
                body = await self._post(path, payload)
            except Exception:  # noqa: BLE001 — fail-closed: сбой PDP = отказ
                if first_attempt and self._opened:
                    self._opened = False
                    continue
                return Decision(False, "pdp_unavailable")
            return Decision(body.get("decision") == "Allow", body.get("reason", ""))
        return Decision(False, "pdp_unavailable")


    async def prepare(self, card) -> Decision:
        """Подготовка карточки: Allow фиксирует её в журнале PDP."""
        return await self._decide(
            "/authorize",
            {"session_id": self._session_id, "action": "Prepare", "input": self._input(card)},
        )

    async def confirm(self, card) -> Decision:
        """«Да» по карточке: PDP проверяет окно formerly Prepare и TTL."""
        return await self._decide(
            "/confirm",
            {"session_id": self._session_id, "input": self._input(card)},
        )

    async def execute(self, card) -> Decision:
        """Исполнение: окно formerly ConfirmCard + forbid-лимит сессии."""
        return await self._decide(
            "/authorize",
            {"session_id": self._session_id, "action": "Execute", "input": self._input(card)},
        )
