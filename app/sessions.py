"""Сессии чата: identity, соединения с MCP, история планировщика.

Одна сессия = один пользователь чата. При открытии сессии backend —
доверенный клиент — выпускает у издателя токены для всех MCP-серверов
(по одному на resource, RFC 8707) и держит открытые соединения.

Claims токена (sub, role, scope) определяют allowlist сессии
(app.permissions): барьер 1 фильтрует инструменты при сборке агентов,
барьер 2 (admit) допускает каждый вызов инструмента. Клиент PDP (app.pep)
и guard_state сессии подключены: guard_state обновляет оркестратор каждый ход,
pep читает его как guard_ok для политики.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from app.permissions import Allowlist, allowlist_from_claims
from core import config, db
from core.mcpclient import McpPool
from core.tokens import Tokens
from app.pep import Pep


@dataclass
class Session:
    login: str
    user: config.User
    tokens: Tokens
    pool: McpPool
    claims: dict                                  # claims токена — основа allowlist
    allowlist: Allowlist                          # права сессии: два барьера
    thread: list = field(default_factory=list)   # история планировщика
    trace: list[str] = field(default_factory=list)
    trace_id: str = ""                           # сквозной id текущего хода
    planner: object | None = None                # собирается лениво на первом ходе
    pending_card: object | None = None           # живая карточка подтверждения
    pep: object | None = None 
    guard_state: dict | None = None            # вердикт guardrail на ход: {"ok": bool}
    session_id: str = field(default_factory=lambda: f"sess_{uuid.uuid4().hex[:8]}")

    def note(self, tool: str) -> None:
        """Отметить обращение к инструменту в трейсе сессии."""
        self.trace.append(tool)


SESSIONS: dict[str, Session] = {}


async def open_session(login: str) -> Session:
    """Открыть сессию: токены и соединения MCP, allowlist из claims.

    Сессия подключается и к action-MCP: без запущенного make actions
    open_session не откроется.
    """
    user = config.USERS.get(login)
    if user is None:
        raise KeyError(f"неизвестный пользователь: {login}")

    tokens = Tokens(login)
    pool = McpPool(tokens, resource_keys=("crm", "billing", "kb", "actions"))
    await pool.connect()

    # Claims у токенов сессии одинаковы (различие — только aud), поэтому
    # allowlist собирается один раз из токена любого ресурса.
    claims = await tokens.claims("crm")
    session = Session(
        login=login, user=user, tokens=tokens, pool=pool,
        claims=claims, allowlist=allowlist_from_claims(claims),
    )
    db.execute(
        "insert into sessions(session_id, login, sub) values (%s, %s, %s)",
        (session.session_id, login, user.sub),
    )
    SESSIONS[session.session_id] = session
    return session


def get(session_id: str) -> Session | None:
    """Сессия по идентификатору или None."""
    return SESSIONS.get(session_id)

def pep_of(session: Session) -> Pep:
    """Клиент PDP сессии: заводится при первом обращении, дальше отдаётся тот же.

    Её вызывают оркестратор (путь карточки) и smoke-проверки группы 3.
    guard_state сессии Pep получает ссылку один раз: оркестратор обновляет 
    тот же словарь каждый ход, вердикт едет в политику как context.input.guard_ok.
    """
    if session.pep is None:
        session.pep = Pep(
            session.session_id, session.claims,
            guard_state=getattr(session, "guard_state", None),
        )
    return session.pep
