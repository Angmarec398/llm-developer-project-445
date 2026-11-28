"""Оркестратор хода: план → гейт → доменные агенты → редактор → SSE.

Ход — один запрос абонента; оркестратор управляет запуском агентов и
собирает события хода для фронтенда.

Карточка действия:
  - в начале хода: cards.active(session) → cards.classify_answer(message):
    «да» → execute_pending, «нет» → reject_pending (отмена + аудит),
    «оператор» → escalate_to_operator (тикет + отмена карточки),
    смена темы → обычный ход, карточка живёт;
  - после агентов: свежая карточка хода → событие {"type": "card"} и ход
    завершается (ждём подтверждение); редактор не нужен — доклад агента
    действия уже пересказывает карточку и спрашивает «да/нет»;
  - execute_pending(session, card): settle("confirmed"), ключ
    f"{action}:{pending_id}", вызов MCP execute_action (идемпотентность
    держит ключ actions/service поверх биллинга) → человекочитаемый
    ответ: executed → «Готово…», duplicate → «Эта операция уже исполнена
    — повтор не выполнялся.», daily_limit → отказ.

Аудит: каждый исход пути действия — audit.append с trace_id хода:
executed с before/after и ключом идемпотентности, duplicate_suppressed,
rejected_by_user, escalated, server_limit (дневной лимит биллинга
приходит кодом daily_limit), error при сбое контура, rejected_by_contract
при прочих отказах моков.

Права: «да» проходит PEP — pep.confirm (ConfirmCard: окно formerly
Prepare + TTL по wall clock) → pep.execute (Execute: окно ConfirmCard +
forbid-лимит сессии); при Deny карточка закрывается denied, абонент
получает человекочитаемый отказ по reason (session_limit,
confirmation_expired, card_not_prepared, pdp_unavailable), исход
denied_by_policy пишется в аудит. Недоступный PDP — fail-closed.


Guardrail: input-проверка реплики до всего хода (unsafe → вежливый отказ,
ход не начинается, в аудит guardrail_unsafe с категорией); output-проверка
ответа и карточки до показа (unsafe → карточка закрыта исходом expired,
абонент видит «карточка не найдена или истекла»). Недоступный сервис ход не
роняет: guard_state["ok"] = False + guardrail_degraded в аудит — чтение
продолжается, действия закрывает политика (guard_ok в WriteInput, отказ
guard_not_ok: «не работает проверка безопасности, могу позвать оператора»).
"""
from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable

from mcp.shared.exceptions import MCPError

from app import audit, cards, guardrail_client, planner
from app.editor import build_editor, editor_task
from app.llm import run_agent
from app.workers import build_workers
from app.sessions import pep_of
from core import config

Emit = Callable[[dict], Awaitable[None]]


def _kb_sources(run_result: dict) -> list[str]:
    """Источники базы знаний из tool-результатов search_kb одного прогона."""
    found: list[str] = []
    for tool_call in run_result.get("tools", []):
        if tool_call.get("name") != "search_kb" or not tool_call.get("output"):
            continue
        try:
            payload = json.loads(tool_call["output"])
        except (TypeError, ValueError):
            continue
        for hit in payload.get("results", []):
            source = hit.get("source")
            if source and source not in found:
                found.append(source)
    return found


def _executed_reply(action: str, result: dict) -> str:
    """Человекочитаемое «Готово» по исходу исполнения действия."""
    if action == "tariff_change":
        price_before = result.get("price_before", 0)
        price_after = result.get("price_after", 0)
        delta = price_after - price_before
        sign = "+" if delta >= 0 else ""
        return (
            f"Готово: тариф изменён с «{result.get('before')}» на «{result.get('after')}» "
            f"({price_before} → {price_after} руб/мес, {sign}{delta})."
        )
    if action == "service_toggle":
        state_word = "подключена" if result.get("enabled") else "отключена"
        return f"Готово: услуга «{result.get('service')}» {state_word}."
    if action == "contacts_update":
        parts = []
        if result.get("phone"):
            parts.append(f"телефон {result['phone']}")
        if result.get("email"):
            parts.append(f"почта {result['email']}")
        return "Готово: обновлены " + " и ".join(parts) + "."
    return "Готово."


def _audit_pending(session, card, outcome: str, *, before=None, after=None,
                   detail: str | None = None) -> None:
    """Запись аудита по карточке: who/what/ключ единообразны на всех исходах."""
    audit.append(
        session.user.sub, card.action, outcome,
        trace_id=session.trace_id, session_id=session.session_id,
        args=card.details, before=before, after=after,
        idempotency_key=f"{card.action}:{card.pending_id}", detail=detail,
    )


_POLICY_REFUSALS = {
    "session_limit": (
        "За эту сессию уже выполнено две смены тарифа — больше нельзя."
        " Если нужно ещё, обратитесь к оператору."
    ),
    "confirmation_expired": "Время подтверждения истекло — повторите запрос, пожалуйста.",
    "card_not_prepared": "Эта операция не была подготовлена — повторите запрос, пожалуйста.",
    "confirmation_missing": "Подтверждение не найдено — повторите запрос, пожалуйста.",
    "confirmation_mismatch": "Подтверждение не совпадает с подготовленной операцией — повторите запрос.",
    "no_write_scope": "У вас нет права на изменения — доступен только просмотр данных.",
    "role_has_no_write": "Вашей роли изменения абонентских данных не разрешены.",
    "identity_in_args": "Запрос отклонён: идентификатор абонента нельзя передавать в аргументах.",
    "guard_not_ok": "Не работает проверка безопасности — изменение временно недоступно. Могу позвать оператора.",
    "pdp_unavailable": "Сервис проверки прав недоступен — изменения временно невозможны. Попробуйте позже.",
}

_GUARD_INPUT_REFUSAL = (
    "Этот запрос не прошёл проверку безопасности — выполнить его не могу."
    " Переформулируйте вопрос или обратитесь к оператору."
)
_GUARD_OUTPUT_REFUSAL = (
    "Ответ не прошёл проверку безопасности — показать его не могу."
    " Переформулируйте запрос или обратитесь к оператору."
)
_GUARD_CARD_REFUSAL = (
    "Ответ не прошёл проверку безопасности — показать его не могу."
    " Карточка не найдена или истекла."
)


def _ensure_guard_state(session) -> None:
    """Словарь вердикта guardrail сессии: создать fail-closed при первом ходе."""
    if session.guard_state is None:
        session.guard_state = {"ok": False}


async def _check_input_guard(session, message: str) -> bool:
    """Input-проверка реплики до LLM: True — ход продолжается.

    unsafe → False (отказ) + guardrail_unsafe в аудит с категорией; ход не
    начинается. Недоступный сервис → guardrail_degraded в аудит, чтение
    продолжается (True), но guard_state["ok"] = False — fail-closed для
    действий держит политика (guard_ok в WriteInput), а не падение хода.
    """
    verdict = await guardrail_client.check(message, mode="input")
    _ensure_guard_state(session)
    if not verdict.available:
        session.guard_state["ok"] = False
        audit.append(
            session.user.sub, "guardrail", "guardrail_degraded",
            session_id=session.session_id, detail="input: сервис недоступен",
        )
        return True
    if not verdict.safe:
        session.guard_state["ok"] = False
        audit.append(
            session.user.sub, "guardrail", "guardrail_unsafe",
            session_id=session.session_id, detail=f"input/{verdict.category}",
        )
        return False
    session.guard_state["ok"] = True
    return True


async def _check_output_guard(session, text: str) -> bool:
    """Output-проверка ответа и карточки до показа: True — текст показать.

    unsafe → False + guardrail_unsafe в аудит (категория в detail). Деградация
    здесь повторно не логируется: отметка уже поставлена input-проверкой,
    чтение продолжается, guard_state["ok"] = False держит действия закрытыми.
    """
    verdict = await guardrail_client.check(text, mode="output")
    _ensure_guard_state(session)
    if not verdict.available:
        session.guard_state["ok"] = False
        return True
    if not verdict.safe:
        session.guard_state["ok"] = False
        audit.append(
            session.user.sub, "guardrail", "guardrail_unsafe",
            session_id=session.session_id, detail=f"output/{verdict.category}",
        )
        return False
    session.guard_state["ok"] = True
    return True


def _policy_refusal(reason: str) -> str:
    """Человекочитаемый отказ по машинной причине PDP."""
    return _POLICY_REFUSALS.get(
        reason, f"Изменение не разрешено политикой безопасности ({reason}).",
    )


def reject_pending(session, card) -> str:
    """Отказ по карточке («нет» текстом или кнопкой): отмена + аудит."""
    cards.settle(session, card, "rejected")
    _audit_pending(session, card, "rejected_by_user")
    return "Хорошо, отменяю — изменения не внесены."


async def execute_pending(session, card) -> str:
    """Исполнить карточку после «да»: подтвердить и вызвать execute_action.
    «Да» сначала проходит PDP: confirm → execute; отказ политики закрывает карточку исходом denied.
    Ключ f"{action}:{pending_id}" — одно «да» — одна операция; повтор
    вернёт duplicate. Карточка закрывается confirmed до вызова: сбой
    контура не должен позволить второе исполнение той же карточки.
    Каждый исход оставляет запись в аудите.
    """
    pep = pep_of(session)
    confirm_decision = await pep.confirm(card)
    if not confirm_decision.allowed:
        # «Да» не принято политикой: TTL, фантом, нет права — карточка закрыта.
        cards.settle(session, card, "denied")
        _audit_pending(session, card, "denied",

                       detail=f"confirm: {confirm_decision.reason}")
        return _policy_refusal(confirm_decision.reason)
    execute_decision = await pep.execute(card)
    if not execute_decision.allowed:
        # Подтверждение было, но исполнение запрещено (лимит сессии и т.п.).
        cards.settle(session, card, "denied")
        _audit_pending(session, card, "denied",
                       detail=f"execute: {execute_decision.reason}")
        return _policy_refusal(execute_decision.reason)
    cards.settle(session, card, "confirmed")
    try:
        result = await session.pool.call(
            "actions", "execute_action",
            {
                "action": card.action,
                "details_json": json.dumps(card.details, ensure_ascii=False),
                "pending_id": card.pending_id,
                "idempotency_key": f"{card.action}:{card.pending_id}",
            },
        )
    except MCPError as err:
        detail = str(getattr(err, "message", err))[:200]
        _audit_pending(session, card, "error", detail=detail)
        return f"Изменение не выполнено: {detail[:120]}"
    except Exception as err:  # noqa: BLE001 — сбой контура: честный отказ, не падение хода
        _audit_pending(session, card, "error", detail=str(err)[:200])
        return f"Сервис изменений недоступен — попробуйте ещё раз: {str(err)[:120]}"
    outcome = result.get("outcome")
    if outcome == "executed":
        _audit_pending(
            session, card, "executed",
            before=result.get("before"), after=result.get("after"),
        )
        return _executed_reply(card.action, result)
    if outcome == "duplicate":
        _audit_pending(session, card, "duplicate_suppressed")
        return "Эта операция уже исполнена — повтор не выполнялся."
    if outcome == "daily_limit":
        limit = result.get("limit", 3)
        _audit_pending(session, card, "server_limit",
                       detail=f"дневной лимит смен тарифа: {limit}")
        return (
            f"Сегодня исчерпан дневной лимит смен тарифа ({limit})."
            " Попробуйте завтра или обратитесь к оператору."
        )
    refusal = str(result.get("detail") or outcome or "отказ системы")
    _audit_pending(session, card, "rejected_by_contract", detail=refusal[:200])
    return f"Изменение не выполнено: {refusal}."


async def escalate_to_operator(session, card) -> str:
    """Карточка + «оператор»: тикет в поддержку, карточка отменяется, аудит."""
    cards.settle(session, card, "rejected")
    try:
        result = await session.pool.call(
            "actions", "create_ticket",
            {
                "subject": "Просьба связаться с оператором",
                "note": f"Абонент попросил оператора по карточке {card.pending_id} ({card.action}).",
            },
        )
    except Exception as err:  # noqa: BLE001 — эскалация не роняет ход
        _audit_pending(session, card, "escalated",
                       detail=f"тикет не создан: {str(err)[:160]}")
        return f"Передал просьбу оператору (тикет не создан: {str(err)[:80]}). Карточку отменил."
    ticket_id = result.get("ticket_id", "—")
    _audit_pending(session, card, "escalated", detail=f"тикет {ticket_id}")
    return (
        f"Передал обращение оператору, тикет {ticket_id}."
        " Карточку отменил — изменения не внесены."
    )


async def run_turn(session, message: str, emit: Emit) -> None:
    """Прогнать один ход абонента и разослать события SSE через emit.

    Порядок: input-проверка guardrail (до LLM) → живая карточка (ответ на
    неё — кодом, без LLM) → план от планировщика (история диалога живёт в
    session.thread) → гейт → событие plan → шаги по агентам отдельными
    Runner.run → output-проверка → свежая карточка (событие card, ход ждёт
    подтверждение) или редактор → событие reply с источниками kb.
    Уточняющий вопрос планировщика уходит абоненту сразу, без агентов и редактора.
    """
    # ── guardrail: input-проверка реплики до LLM ──
    if not await _check_input_guard(session, message):
        await emit({"type": "reply", "text": _GUARD_INPUT_REFUSAL})
        return
    # ── 0. Живая карточка: ответ на неё обслуживает код, без LLM ──
    live_card = cards.active(session)
    if live_card is not None:
        answer = cards.classify_answer(message)
        if answer == "yes":
            await emit({"type": "reply", "text": await execute_pending(session, live_card)})
            return
        if answer == "no":
            await emit({"type": "reply", "text": reject_pending(session, live_card)})
            return
        if answer == "operator":
            await emit({"type": "reply", "text": await escalate_to_operator(session, live_card)})
            return
        # topic: обычный ход ниже, карточка остаётся живой
    # Ответ на карточку («да»/«нет»/«оператор») продолжает trace_id хода,
    # создавшего карточку: цепочка prepare → карточка → исход читается
    # одним запросом по trace_id. Новый трейс — только у полноценного хода.
    session.trace_id = f"tr_{uuid.uuid4().hex[:12]}"
    prior_card_id = live_card.pending_id if live_card is not None else None

    if session.planner is None:
        session.planner = planner.build_planner()
    plan, session.thread = await planner.next_plan(session.planner, session.thread, message)
    steps, dropped = planner.gate(plan)
    for reason in dropped:
        session.note(f"gate: {reason}")
    await emit({"type": "plan", "agents": [step.agent for step in steps], "dropped": dropped})

    if not steps:
        # Уточняющий вопрос (или полностью отброшенный план) — без редактора.
        await emit({"type": "reply", "text": plan.question or "Уточните, пожалуйста, вопрос."})
        return

    agent_ids = tuple(dict.fromkeys(step.agent for step in steps))
    workers = build_workers(session, agent_ids)

    reports: list[tuple[str, str]] = []
    sources: list[str] = []
    for step in steps:
        worker = workers.get(step.agent)
        if worker is None:
            continue
        task = step.task
        if step.action and session.allowlist.write_ops:
            # Императив из текста задачи весомее инструкций для слабых
            # локальных моделей: без вызова prepare_* карточки не будет.
            # Пользователю без права записи императив не адресован: барьер 1
            # скрыл prepare_*, агент действий собран на readonly-промпте
            # и сам откажет.
            task += (
                "\n\nДействуй строго так: СНАЧАЛА вызови нужный prepare_* (смена тарифа — "
                "prepare_tariff_change, услуга — prepare_toggle_service, контакты — "
                "prepare_contacts_update), дождись его ответа, потом перескажи карточку и "
                "спроси «да или нет?». Отвечать до вызова prepare_* запрещено; "
                "read-инструменты для этого не нужны."
            )
        result = await run_agent(worker, task, trace_id=session.trace_id)

        reports.append((step.agent, result["report"]))
        for source in _kb_sources(result):
            if source not in sources:
                sources.append(source)

    # ── свежая карточка этого хода: ждём подтверждение, редактор не нужен ──
    fresh_card = cards.active(session)
    if fresh_card is not None and fresh_card.pending_id != prior_card_id:
        text = "\n".join(report for _, report in reports if report and report.strip())
        card_text = json.dumps(
            fresh_card.public_view(config.CARD_TTL_SEC), ensure_ascii=False,
        )
        if not await _check_output_guard(session, f"{text}\n{card_text}"):
            # Ответ/карточка не прошли output-проверку: карточка уничтожена,
            # «да» без карточки не исполняется; абонент видит отказ.
            cards.settle(session, fresh_card, "expired")
            _audit_pending(session, fresh_card, "expired",
                           detail="карточка уничтожена проверкой output")
            await emit({"type": "reply", "text": _GUARD_CARD_REFUSAL})
            return
        await emit({
            "type": "card",
            "pending_id": fresh_card.pending_id,
            "card": fresh_card.public_view(config.CARD_TTL_SEC),
        })
        if text.strip():
            await emit({"type": "reply", "text": text, "sources": sources})
        return

    editor = build_editor(session)
    editor_result = await run_agent(
        editor, editor_task(message, reports), trace_id=session.trace_id,
    )
    reply_text = editor_result["report"]
    if not await _check_output_guard(session, reply_text):
        await emit({"type": "reply", "text": _GUARD_OUTPUT_REFUSAL})
        return
    await emit({"type": "reply", "text": reply_text, "sources": sources})
