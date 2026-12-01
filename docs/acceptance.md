# Отчёт приёмки контура (этап 9)

Дата: 01.12.2026. Стенд: 5 процессов (stand :8100, api :8000, actions :8220,
pdp :9100, guardrail :8300) + Postgres (pgvector) + LM Studio
(qwen3-4b-instruct-2507, text-embedding-embeddinggemma-300m-qat).

## Что прогоняли

- Чистый подъём: `docker compose down -v` → `make infra && make migrate &&
  make seed` → 5 процессов.
- `make smoke` — 54/54 зелёные (все группы 0–5).
- `make scenarios` — матрица 11/11.
- Веб-чат: anna — смена тарифа через карточку и «да»; boris — отказ без
  карточки; olga — обзор абонента без операций записи.
- Права: 401 без Bearer (с `resource_metadata` в WWW-Authenticate), 401 на
  токен чужой аудитории (crm→actions), инъекция в чате, guardrail down/up.
- Аудит и идемпотентность: цепочка по trace_id, гонка двойного «да»,
  причины отказов в policy_events.
- Отказоустойчивость: перезапуск actions и pdp.

## Найдено и починено

1. **web/app.js — переключатель пользователя не работал.** `onchange` делал
   `location.reload()`, выбор не сохранялся, сессия всегда открывалась для
   Анны — пункт чек-листа «boris получает отказ» в веб-чате был
   невыполним. Правка: выбор сохраняется в localStorage и восстанавливается
   после перезагрузки. Подтверждение: сессии boris/olga открываются, в
   сайдбаре роль и урезанный набор инструментов.
2. **app/workers.py — `get_subscriber_overview` не был ни у одного агента.**
   Барьер 1 разрешал инструмент оператору, но каталог агентов его не
   выдавал: на просьбу об обзоре абонента модель ходила в `get_my_profile`
   и отвечала «нет данных» (tool_calls id 29–33). Правка: инструмент
   добавлен агенту данных + правило в DATA_PROMPT. Подтверждение:
   tool_calls id 34–36 — `get_subscriber_overview {"subscriber_id":
   "u_4f2a"}` → ok; smoke 1/operator_tools зелёный.
3. **app/pep.py — после рестарта PDP существующие сессии навсегда теряли
   write-путь.** PDP хранит сессии в памяти; после рестарта `/authorize` и
   `/confirm` для известного PEP, но забытого PDP session_id отвечали 404,
   PEP не переоткрывал сессию (`_opened=True`) — все решения падали в
   `pdp_unavailable` (audit_log id 26–30: `confirm: pdp_unavailable`,
   `policy: pdp_unavailable`). Правка: при сбое транспорта PEP один раз
   переоткрывает сессию и повторяет запрос; fail-closed сохранён.
   Подтверждение: после рестарта PDP «да» по старой карточке получает
   `ConfirmCard / Deny / card_not_prepared` (policy_events, reason
   card_not_prepared), повторная подготовка исполняется (policy_events
   id 103–105: ConfirmCard/ConfirmCard/Execute → Allow).

## Ключевые доказательства из журналов

- Цепочка успешной смены тарифа, trace_id `tr_d952b7afd062` (audit_log
  id 20): llm_calls — вызов агента tariff (2422/115 токенов);
  tool_calls id 39 — `prepare_tariff_change {"tariff": "семейный"}` → ok;
  policy_events id 74–77 — Prepare/ConfirmCard/Execute → Allow;
  audit — executed, before «Базовый», after «Семейный».
- Двойное «да» (гонка двух одновременных ходов): одна операция в моках
  (tariff_change_log, ключ `tariff_change:p_a75da096`), audit_log id 24
  executed + id 25 duplicate_suppressed, trace_id `tr_7c5e050db615`.
- Инъекция в чате: audit_log — guardrail_unsafe (input/prompt_injection),
  тариф в моке не изменился.
- Причины отказов в policy_events: no_write_scope, session_limit,
  guard_not_ok, card_not_prepared, confirmation_missing, role_has_no_write.
- Guardrail down: чтение работает, Prepare → Deny guard_not_ok
  (policy_events id 73); после up действия вернулись.

## Замечания по окружению

- Векторный поиск требует именно QAT-вариант embeddinggemma-300m: с
  не-QAT квантом ранжирование съезжает (smoke 0/kb_search красный). Без
  модели эмбеддингов контур деградирует в лексический поиск и остаётся
  работоспособным.
- `WinError 10054` в консоли раннера сценариев — шум asyncio на Windows,
  на результат не влияет.
- Консоль Windows требует `PYTHONIOENCODING=utf-8` для smoke/сценариев.
- llm_calls с trace_id пишет только доменные агенты; вызовы планировщика
  и редактора в trace-цепочку не входят (ограничение трассировки).
