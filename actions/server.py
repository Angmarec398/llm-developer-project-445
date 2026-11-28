"""Action-MCP: инструменты действий — OAuth 2.1 resource server.

    uvicorn actions.server:app --host 127.0.0.1 --port 8220

Сервер под JWT (make_mcp_server из core.server_auth): каждый вызов несёт
Bearer-токен; сервер сам проверяет подпись по JWKS издателя, издателя,
аудиторию (aud = адрес actions, RFC 8707) и срок — токен чужого сервера
получает 401. Субъект операции читается из проверенного токена
(get_access_token().subject), а не из аргументов: идентификатора
пользователя в контрактах нет, подменять нечего — структурная защита
от IDOR.

Инструменты:
  prepare_tariff_change / prepare_toggle_service /
  prepare_contacts_update — для LLM (подготовка карточки подтверждения);
  execute_action — НЕ для LLM, его вызывает код оркестратора после явного
  «да»; create_ticket — эскалация в поддержку.
Ошибка ActionError превращается в MCPError с кодом и полем data, чтобы
подсказки доехали до модели.

Запуск: Starlette + Mount("/actions", streamable_http_app()) + lifespan,
где session manager живёт в event loop uvicorn (приём стенда, stand.py).
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.shared.exceptions import MCPError
from starlette.applications import Starlette
from starlette.routing import Mount

from actions import service as action_service
from actions.contracts import ActionError
from core.config import RESOURCES
from core.server_auth import make_mcp_server

ACTION_ERROR_MCP_CODE = -32002  # прикладной код стенда: отказ действия с подсказками

actions_server = make_mcp_server(
    "actions",
    resource=RESOURCES["actions"],
    instructions="Действия абонента: подготовка изменений (prepare_*) с карточкой "
                 "подтверждения и эскалация в поддержку. Субъект — из токена вызова.",
)


def _subject() -> str:
    """Субъект вызова из проверенного Bearer-токена, не из аргументов."""
    access_token = get_access_token()
    assert access_token is not None, "инструмент вызван без аутентифицированного токена"
    return access_token.subject


def _as_mcp_error(error: ActionError) -> MCPError:
    """ActionError → MCPError: код ошибки в message, подсказки в data."""
    return MCPError(
        code=ACTION_ERROR_MCP_CODE,
        message=error.code,
        data=error.to_tool_result(),
    )


@actions_server.tool()
async def prepare_tariff_change(tariff: str) -> dict:
    """Подготовить смену тарифа: предусловия и карточка, без исполнения."""
    try:
        return await action_service.prepare_tariff_change(_subject(), tariff)
    except ActionError as error:
        raise _as_mcp_error(error) from error


@actions_server.tool()
async def prepare_toggle_service(service: str, enabled: bool) -> dict:
    """Подготовить подключение или отключение услуги: предусловия и карточка."""
    try:
        return await action_service.prepare_toggle_service(_subject(), service, enabled)
    except ActionError as error:
        raise _as_mcp_error(error) from error


@actions_server.tool()
async def prepare_contacts_update(phone: str, email: str) -> dict:
    """Подготовить обновление контактов: нормализация и карточка, без исполнения."""
    try:
        return await action_service.prepare_contacts_update(_subject(), phone, email)
    except ActionError as error:
        raise _as_mcp_error(error) from error


@actions_server.tool()
async def execute_action(action: str, details_json: str,
                         pending_id: str, idempotency_key: str) -> dict:
    """ИСПОЛНИТЬ подготовленное действие — инструмент кода оркестратора, не LLM.

    Вызывается после явного подтверждения «да»; идемпотентность держит
    ключ idempotency_key (повтор с тем же ключом — исход duplicate).
    """
    try:
        return await action_service.execute_action(
            _subject(), action, details_json, pending_id, idempotency_key,
        )
    except ActionError as error:
        raise _as_mcp_error(error) from error


@actions_server.tool()
async def create_ticket(subject: str, note: str) -> dict:
    """Эскалация обращения в поддержку: создать тикет по теме и заметке."""
    try:
        return await action_service.create_ticket(_subject(), subject, note)
    except ActionError as error:
        raise _as_mcp_error(error) from error


@asynccontextmanager
async def lifespan(starlette_app: Starlette):
    """Session manager MCP живёт в event loop uvicorn (приём стенда)."""
    manager_session = actions_server.session_manager.run()
    await manager_session.__aenter__()
    try:
        yield
    finally:
        await manager_session.__aexit__(None, None, None)


app = Starlette(
    routes=[Mount("/actions", app=actions_server.streamable_http_app())],
    lifespan=lifespan,
)
