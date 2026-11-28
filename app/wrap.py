"""Обёртки MCP-инструментов для агентов: два барьера прав + учёт трейса.

MCP-инструмент превращается в FunctionTool агента; субъект вызова едет
в Bearer-токене соединения, в контрактах идентификатора пользователя
нет. Кривой JSON аргументов — машинно-читаемый ответ модели, сессия не
роняется; ошибка MCP-сервера (MCPError, код + data с подсказками) —
JSON tool-результат для модели.

Барьер 1 (wrap_tools): имена фильтруются через permissions.visible_tools
— запрещённого инструмента модель не видит вовсе.
Барьер 2 (invoke): permissions.admit перед каждым вызовом — отказ
уходит модели как {"error": "denied", "reason"} и записывается в аудит
(исход denied).

Контракты: крючок prepare_* — успешный ответ ({"ok": true, "action",
"details", "view"}) → cards.create(...) → модель получает
{"card_created": true, "card", "next": "перескажи карточку и спроси
подтверждение «да/нет»"}.

Аудит: каждый вызов инструмента моделью — запись в tool_calls
(trace_id хода, имя, обрезанные аргументы, исход, latency_ms); вызов
с кривыми аргументами тоже журналируется (исход bad_arguments).
"""
from __future__ import annotations

import json
import time

from agents import FunctionTool
from agents.run_context import RunContextWrapper
from mcp.shared.exceptions import MCPError
from psycopg.types.json import Jsonb

from app import audit, cards, permissions
from app.sessions import Session, pep_of
from core import config, db

CARD_NEXT_STEP = "перескажи карточку абоненту и спроси подтверждение: «да» или «нет»"

_ARGS_LOG_LIMIT = 500


def _trim_args(args: dict) -> dict:
    """Аргументы для журнала: длинный JSON режется до _ARGS_LOG_LIMIT."""
    dumped = json.dumps(args, ensure_ascii=False)
    if len(dumped) <= _ARGS_LOG_LIMIT:
        return args
    return {"truncated": dumped[:_ARGS_LOG_LIMIT]}


def _log_tool_call(session: Session, name: str, logged_args: dict,
                   outcome: str, started_at: float) -> None:
    """Запись вызова инструмента в tool_calls: исход и задержка вызова."""
    db.execute(
        "insert into tool_calls(trace_id, tool, args, outcome, latency_ms)"
        " values (%s, %s, %s, %s, %s)",
        (
            session.trace_id or None, name, Jsonb(logged_args), outcome,
            int((time.monotonic() - started_at) * 1000),
        ),
    )


def wrap_mcp_tool(session: Session, name: str) -> FunctionTool:
    """Обёртка одного MCP-инструмента для агента этой сессии."""

    async def invoke(ctx: RunContextWrapper, input_json: str) -> str:
        started_at = time.monotonic()
        try:
            args = json.loads(input_json) if input_json and input_json.strip() else {}
        except (TypeError, ValueError):
            _log_tool_call(session, name, {"input_json": (input_json or "")[:200]},
                           "bad_arguments", started_at)
            return json.dumps(
                {"error": "bad_arguments", "detail": "аргументы — не JSON; повтори вызов по схеме"},
                ensure_ascii=False,
            )
        session.note(name)
        decision = permissions.admit(session.allowlist, name, args)
        if not decision.allowed:
            # Барьер 2: отказ — данные для модели и запись в аудит.
            _log_tool_call(session, name, _trim_args(args), "denied", started_at)
            audit.append(
                session.user.sub, name, "denied",
                trace_id=session.trace_id, session_id=session.session_id,
                args=_trim_args(args), detail=decision.reason,
            )
            return json.dumps(
                {"error": "denied", "reason": decision.reason},
                ensure_ascii=False,
            )
        try:
            result = await session.pool.call(session.pool.resource_of(name), name, args)
        except MCPError as err:
            _log_tool_call(session, name, _trim_args(args), "mcp_error", started_at)
            err_data = err.data if isinstance(err.data, dict) else {}
            return json.dumps(
                {"error": getattr(err, "message", "tool_failed")[:60], **err_data},
                ensure_ascii=False,
            )
        except Exception as err:  # noqa: BLE001 — сбой сервера становится данными для модели
            _log_tool_call(session, name, _trim_args(args), "tool_failed", started_at)
            return json.dumps({"error": "tool_failed", "detail": str(err)[:160]},
                              ensure_ascii=False)
        _log_tool_call(session, name, _trim_args(args), "ok", started_at)
        if name.startswith("prepare_") and isinstance(result, dict) and result.get("ok"):
            card = cards.create(session, result["action"], result["details"], result["view"])
            prepare_decision = await pep_of(session).prepare(card)
            if not prepare_decision.allowed:
                # Политика не разрешила подготовку: живой карточки нет.
                cards.settle(session, card, "denied")
                audit.append(
                    session.user.sub, name, "denied",
                    trace_id=session.trace_id, session_id=session.session_id,
                    args=_trim_args(args), detail=f"policy: {prepare_decision.reason}",
                )
                return json.dumps(
                    {"error": "denied", "reason": prepare_decision.reason},
                    ensure_ascii=False,
                )
            return json.dumps(

                {
                    "card_created": True,
                    "card": card.public_view(config.CARD_TTL_SEC),
                    "next": CARD_NEXT_STEP,
                },
                ensure_ascii=False,
            )
        return json.dumps(result, ensure_ascii=False)

    return FunctionTool(
        name=name,
        description=session.pool.tool_description(name),
        params_json_schema=session.pool.tool_schema(name),
        on_invoke_tool=invoke,
    )


def wrap_tools(session: Session, names: list[str]) -> list[FunctionTool]:
    """Собрать обёртки для разрешённых имён (барьер 1).

    Перечень фильтруется через permissions.visible_tools: запрещённого
    инструмента модель не видит вовсе; execute_action не попадает в
    наборы агентов никогда.
    """
    known = set(session.pool.tool_names())
    allowed_names = permissions.visible_tools(session.allowlist, names)
    return [wrap_mcp_tool(session, tool_name) for tool_name in allowed_names if tool_name in known]
