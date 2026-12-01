# AI-оператор для сайта мобильного оператора связи

[![hexlet-check](https://github.com/Angmarec398/llm-developer-project-445/actions/workflows/hexlet-check.yml/badge.svg)](https://github.com/Angmarec398/llm-developer-project-445/actions)

Соберите агентный чат для сайта мобильного оператора. Он отвечает абоненту на вопросы о тарифе, списаниях и правилах со ссылками на базу знаний, а смену тарифа, услуг и контактов проводит через карточку подтверждения. По пути освоите оркестрацию нескольких агентов на OpenAI Agents SDK, MCP-серверы с JWT, контракты действий с идемпотентностью, журнал аудита, права через политики Dogwood и guardrail-сервис, при отказе которого действия закрываются.

Учебный проект Хекслета: https://ru.hexlet.io/programs/llm-developer
Как это должно работать: https://files.hexlet.app/a/i3355x

## Стек

- Python 3.12+, Docker (Postgres + pgvector), make;
- LM Studio с двумя моделями (OpenAI-совместимый API на :1234):
  чат-модель (`qwen3-4b-instruct-2507`) и эмбеддинги
  `text-embedding-embeddinggemma-300m-qat` (именно QAT-квант: с другим
  топ-2 векторного поиска съезжает). Без модели эмбеддингов база
  знаний работает в лексическом фолбэке.

## Установка

```bash
git clone https://github.com/Angmarec398/llm-developer-project-445.git
cd llm-developer-project-445
cp .env.example .env   # при необходимости поправьте LLM_MODEL под свою модель
make infra             # postgres+pgvector в docker compose
make setup             # зависимости, схема БД, демо-данные и база знаний
```

## Использование

Контур — пять процессов, каждый в своём терминале:

```bash
make stand      # стенд: issuer + read-MCP + моки + веб-чат (:8100)
make api        # backend + оркестратор (:8000)
make actions    # action-MCP, контракты действий (:8220)
make pdp        # PDP с политиками Dogwood (:9100)
make guardrail  # guardrail-сервис (:8300)
```

Веб-чат: http://127.0.0.1:8100 — пользователи anna (клиент с правом
смены тарифа), boris (клиент только на чтение), olga (оператор).

Проверки:

```bash
make smoke        # 54 проверки без LLM, группы 0–5; одна группа: make smoke G=4
make scenarios    # матрица диалоговых сценариев на живой LLM (11 штук)
make reset        # вернуть демо-данные моков в исходное
```

Отчёт приёмки — `docs/acceptance.md`, архитектурные решения — `docs/adr/`.

<details>
<summary>Автоматические тесты Хекслета</summary>

Тесты запускаются на каждый коммит. За запуск отвечает файл `.github/workflows/hexlet-check.yml` — не удаляйте и не переименовывайте ни его, ни репозиторий.

</details>

## О Хекслете

[Хекслет](https://ru.hexlet.io/) — школа программирования: авторские программы обучения с практикой, поддержкой наставников и реальными проектами, которые остаются в резюме. Этот репозиторий — один из таких проектов.
