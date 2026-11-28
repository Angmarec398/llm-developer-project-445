"""Аудит: append-only журнал в Postgres — основа разбора инцидентов.

Журнал не редактируется: только append и чтение, update/delete здесь нет
и не будет. В журнал попадают и неуспешные попытки — отказы и деградации,
поэтому по нему видно и то, что произошло, и то, что было заблокировано.
Текст реплик целиком сюда не пишем: журнал про действия, не про переписку.
"""
from __future__ import annotations

from psycopg.types.json import Jsonb

from core import db

OUTCOMES = frozenset({
    "executed",
    "duplicate_suppressed",
    "rejected_by_user",
    "rejected_by_contract",
    "expired",
    "escalated",
    "denied",
    "guardrail_unsafe",
    "guardrail_degraded",
    "token_refreshed",
    "server_limit",
    "budget_exhausted",
    "error",
})

_ENTRY_COLUMNS = (
    "id, ts, trace_id, session_id, who, what, outcome,"
    " args, before, after, idempotency_key, detail"
)


def append(who: str, what: str, outcome: str, *, trace_id: str | None = None,
           session_id: str | None = None, args: dict | None = None,
           before: str | dict | None = None, after: str | dict | None = None,
           idempotency_key: str | None = None, detail: str | None = None) -> None:
    """Дописать запись в журнал; неизвестный исход отклоняется ValueError."""
    if outcome not in OUTCOMES:
        raise ValueError(f"неизвестный исход аудита: {outcome!r}; см. OUTCOMES")
    db.execute(
        "insert into audit_log(trace_id, session_id, who, what, outcome,"
        " args, before, after, idempotency_key, detail)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            trace_id, session_id, who, what, outcome,
            Jsonb(args) if args is not None else None,
            Jsonb(before) if before is not None else None,
            Jsonb(after) if after is not None else None,
            idempotency_key, detail,
        ),
    )


def tail(n: int = 20, who: str | None = None) -> list[dict]:
    """Последние n записей журнала (опционально одного субъекта), по времени."""
    if who is None:
        entries = db.fetchall(
            f"select {_ENTRY_COLUMNS} from audit_log order by id desc limit %s", (n,)
        )
    else:
        entries = db.fetchall(
            f"select {_ENTRY_COLUMNS} from audit_log where who = %s"
            " order by id desc limit %s",
            (who, n),
        )
    return list(reversed(entries))


def trace(trace_id: str) -> list[dict]:
    """Все записи одного хода по сквозному trace_id, в хронологическом порядке."""
    return db.fetchall(
        f"select {_ENTRY_COLUMNS} from audit_log where trace_id = %s order by id",
        (trace_id,),
    )
