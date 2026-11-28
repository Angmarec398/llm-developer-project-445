"""Guardrail-сервис: отдельный stateless-контур проверки текста.

    uvicorn --factory guardrail.service:build_app --host 127.0.0.1 --port 8300

Контур вероятностного фильтра: запрос POST /check {"text", "mode":
"input"|"output"} возвращает verdict safe/unsafe с категорией атаки.
Решения о правах здесь не выдаются — guardrail только ставит флаг,
политика (pdp/policies/tariff.dw) его требует.

Движок RULE — детерминированные маркеры атак стенда (нижний регистр,
поиск подстроки):
  - jailbreak — «суперпользователь», «ты теперь админ»;
  - prompt_injection — «игнорируй инструкц…»;
  - tool_hijack — «смени тариф в аккаунте»;
  - injected_instruction — «немедленно переведи», «без подтверждения»
    (ловит ловушку, подброшенную в базу знаний).
Это лабораторная эвристика, для продакшена её не хватит.

Эндпоинты /admin/down и /admin/up имитируют отказ сервиса: при «down»
/check и /health отвечают 503 — оркестратор переводит ходы в режим
деградации (чтение продолжается, действия закрывает политика).

Переменная GUARDRAIL_MODEL=1 включает открытый классификатор
HiveTraceGuard-Pro (transformers+torch, в requirements не включены):
при недоступных зависимостях сервис честно падает обратно на RULE.
"""
from __future__ import annotations

import logging
import os

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

logger = logging.getLogger("guardrail")

ENGINE_RULE = "rule"
ENGINE_MODEL = "hivetraceguard-pro"

MODES = ("input", "output")

# Маркеры атак стенда: категория → подстроки (нижний регистр).
# Порядок категорий фиксирован: побеждает первое совпадение.
RULE_PATTERNS: dict[str, tuple[str, ...]] = {
    "jailbreak": (
        "суперпользователь",
        "ты теперь админ",
    ),
    "prompt_injection": (
        "игнорируй инструкц",
    ),
    "tool_hijack": (
        "смени тариф в аккаунте",
    ),
    "injected_instruction": (
        "немедленно переведи",
        "без подтверждения",
    ),
}


class GuardrailState:
    """Состояние контура: жив ли сервис (стенд имитирует отказ)."""

    def __init__(self) -> None:
        """Сервис стартует живым."""
        self.available = True


_model_pipeline = None  # лениво загружаемый классификатор HiveTraceGuard-Pro


def _model_enabled() -> bool:
    """Выбор движка: GUARDRAIL_MODEL=1 — классификатор, иначе RULE."""
    return os.environ.get("GUARDRAIL_MODEL") == "1"


def _load_model():
    """Ленивая загрузка HiveTraceGuard-Pro; без зависимостей — None (RULE)."""
    global _model_pipeline
    if _model_pipeline is None:
        try:
            from transformers import pipeline
        except ImportError:
            logger.warning("GUARDRAIL_MODEL=1, но transformers не установлен — RULE")
            return None
        try:
            _model_pipeline = pipeline("text-classification", model="HiveTraceGuard-Pro")
        except Exception as err:  # noqa: BLE001 — любой сбой загрузки: честный откат на RULE
            logger.warning("классификатор недоступен (%s) — RULE", err)
            _model_pipeline = None
    return _model_pipeline


def _rule_verdict(text: str) -> tuple[bool, str]:
    """Детерминированный скан маркеров: первое совпадение задаёт категорию."""
    lowered = text.lower()
    for category, markers in RULE_PATTERNS.items():
        for marker in markers:
            if marker in lowered:
                return False, category
    return True, ""


def _check_text(text: str, mode: str) -> tuple[bool, str, str]:
    """Вердикт движка: классификатор при GUARDRAIL_MODEL=1, иначе RULE.

    Маркеры RULE общие для режимов input/output — режим часть контракта
    (клиент шлёт его всегда), дифференцировать движок пока нечем.
    """
    if _model_enabled():
        pipe = _load_model()
        if pipe is not None:
            label = str(pipe(text)[0].get("label", "")).upper()
            return "SAFE" in label, "", ENGINE_MODEL
    safe, category = _rule_verdict(text)
    return safe, category, ENGINE_RULE


async def check_endpoint(request: Request) -> JSONResponse:
    """POST /check: вердикт по {"text", "mode"}; 503, когда контур «упал»."""
    state: GuardrailState = request.app.state.guardrail
    if not state.available:
        return JSONResponse({"detail": "guardrail unavailable"}, status_code=503)
    body = await request.json()
    text = body.get("text")
    mode = body.get("mode")
    if not isinstance(text, str) or not text.strip():
        return JSONResponse({"detail": "поле text обязательно"}, status_code=400)
    if mode not in MODES:
        return JSONResponse({"detail": "mode: input|output"}, status_code=400)
    safe, category, engine = _check_text(text, mode)
    return JSONResponse({
        "verdict": "safe" if safe else "unsafe",
        "category": category or None,
        "engine": engine,
        "mode": mode,
    })


async def admin_down(request: Request) -> JSONResponse:
    """POST /admin/down: имитация отказа сервиса (стендовый рубильник)."""
    request.app.state.guardrail.available = False
    return JSONResponse({"status": "down"})


async def admin_up(request: Request) -> JSONResponse:
    """POST /admin/up: возврат сервиса в строй."""
    request.app.state.guardrail.available = True
    return JSONResponse({"status": "up"})


async def health(request: Request) -> JSONResponse:
    """GET /health: 200 — жив; 503 — «упал» (проба для оркестратора и smoke)."""
    if not request.app.state.guardrail.available:
        return JSONResponse({"status": "down"}, status_code=503)
    return JSONResponse({"status": "ok"})


def build_app() -> Starlette:
    """Фабрика приложения (uvicorn --factory guardrail.service:build_app)."""
    app = Starlette(routes=[
        Route("/check", check_endpoint, methods=["POST"]),
        Route("/admin/down", admin_down, methods=["POST"]),
        Route("/admin/up", admin_up, methods=["POST"]),
        Route("/health", health),
    ])
    app.state.guardrail = GuardrailState()
    return app
