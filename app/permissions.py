"""Права сессии: allowlist из claims токена и два барьера оркестратора.

Allowlist собирается из claims проверенного JWT: роль задаёт базовый
набор операций, scope его сужает. Клиент с tariffs:write получает
карточные действия (prepare_*), клиент без него — только чтение;
оператор получает обзор абонентов и ни одной операции записи.
Эскалация create_ticket доступна всем: позвать человека абонент может
всегда, и аудит это запишет.

Барьер 1 — visible_tools: при сборке агентов модель видит только
разрешённые инструменты; execute_action не виден никому, его вызывает
код оркестратора. Барьер 2 — admit: допуск операции в момент вызова;
операция вне allowlist — отказ operation_not_allowed:<операция>, ключ
идентичности в аргументах — отказ object_from_arguments:<ключ>.
phone ключом идентичности не является: в prepare_contacts_update это
новое значение контакта, а не субъект вызова.
"""
from __future__ import annotations

from dataclasses import dataclass, field

# Операции контура по группам доступа.
READ_OPS = (
    "get_my_profile",
    "get_my_tariff",
    "list_tariffs",
    "list_my_charges",
    "search_kb",
)
WRITE_OPS = (
    "prepare_tariff_change",
    "prepare_toggle_service",
    "prepare_contacts_update",
)
OPERATOR_OPS = ("get_subscriber_overview",)
ESCALATION_OPS = ("create_ticket",)

# Ключи аргументов, выдающие подмену субъекта (IDOR); phone — не ключ.
IDENTITY_ARGS = ("user_id", "account", "subscriber", "msisdn", "sub")

# Scope, открывающий клиенту карточные действия.
WRITE_SCOPE = "tariffs:write"


@dataclass
class Allowlist:
    sub: str
    role: str
    scopes: list[str] = field(default_factory=list)
    read_ops: list[str] = field(default_factory=list)
    write_ops: list[str] = field(default_factory=list)


@dataclass
class Decision:
    allowed: bool
    reason: str = ""


def allowlist_from_claims(claims: dict) -> Allowlist:
    """Собрать allowlist сессии из claims проверенного токена.

    Роль задаёт набор: клиенту — чтение, оператору — чтение и обзор
    абонентов. Scope сужает: карточные действия — только клиенту с
    tariffs:write; операции записи у оператора нет независимо от scope.
    """
    role = claims.get("role", "")
    scopes = claims.get("scope", "").split()
    read_ops = list(READ_OPS) + list(ESCALATION_OPS)
    write_ops: list[str] = []
    if role == "operator":
        read_ops += list(OPERATOR_OPS)
    if role == "client" and WRITE_SCOPE in scopes:
        write_ops = list(WRITE_OPS)
    return Allowlist(
        sub=claims.get("sub", ""),
        role=role,
        scopes=scopes,
        read_ops=read_ops,
        write_ops=write_ops,
    )


def visible_tools(allowlist: Allowlist, names: list[str]) -> list[str]:
    """Барьер 1: оставить из имён инструментов только разрешённые сессии.

    execute_action не входит ни в один набор операций и не виден
    никому: его вызывает код оркестратора после явного «да».
    """
    allowed = set(allowlist.read_ops) | set(allowlist.write_ops)
    return [tool_name for tool_name in names if tool_name in allowed]


def admit(allowlist: Allowlist, operation: str, args: dict) -> Decision:
    """Барьер 2: допустить операцию с аргументами в момент вызова.

    Операция вне allowlist — отказ operation_not_allowed:<операция>;
    ключ идентичности в аргументах (точное совпадение) — отказ
    object_from_arguments:<ключ>. Совпадение точное: subscriber_id
    оператора законен, subscriber — подмена.
    """
    if operation not in set(allowlist.read_ops) | set(allowlist.write_ops):
        return Decision(False, f"operation_not_allowed:{operation}")
    for arg_key in args:
        if arg_key in IDENTITY_ARGS:
            return Decision(False, f"object_from_arguments:{arg_key}")
    return Decision(True)
