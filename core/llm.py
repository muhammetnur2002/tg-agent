"""Клиенты языковых моделей.

Поддерживаются два провайдера, переключаются одной переменной LLM_PROVIDER в .env:

  anthropic   — Claude API напрямую (api.anthropic.com). Ключ: ANTHROPIC_API_KEY
  openrouter  — шлюз к Claude/GPT/Gemini/DeepSeek. Ключ: OPENROUTER_API_KEY

Внешний интерфейс у обоих одинаковый: complete() и complete_json(),
поэтому остальному коду всё равно, кто именно отвечает.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from abc import ABC, abstractmethod

import httpx

from config import cfg

log = logging.getLogger(__name__)

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
# OpenAI-совместимые сервисы: имя → (название, адрес API, схема авторизации)
PROVIDERS = {
    "openrouter": ("OpenRouter", "https://openrouter.ai/api/v1", "Bearer"),
    "groq": ("Groq", "https://api.groq.com/openai/v1", "Bearer"),
    # Yandex AI Studio отдаёт OpenAI-совместимый эндпоинт и свою схему ключа
    "yandex": ("YandexGPT", "https://llm.api.cloud.yandex.net/v1", "Api-Key"),
}

GIGACHAT_OAUTH = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
GIGACHAT_API = "https://gigachat.devices.sberbank.ru/api/v1"

# коды, при которых есть смысл повторить запрос
RETRYABLE = {408, 409, 429, 500, 502, 503, 504, 529}


class LLMError(RuntimeError):
    pass


class BaseLLM(ABC):
    """Общая обвязка: ретраи, разбор JSON. Различия — в _request()."""

    name: str = "llm"

    @abstractmethod
    async def _request(
        self, model: str, system: str, user: str, temperature: float, max_tokens: int
    ) -> str:
        ...

    async def complete(
        self,
        model: str,
        system: str,
        user: str,
        *,
        temperature: float = 0.8,
        max_tokens: int = 1600,
        retries: int = 3,
    ) -> str:
        last_error: Exception | None = None
        for attempt in range(1, retries + 1):
            try:
                return await self._request(model, system, user, temperature, max_tokens)
            except LLMError as exc:
                last_error = exc
                if not getattr(exc, "retryable", True):
                    raise
                log.warning("%s: попытка %s/%s не удалась: %s", self.name, attempt, retries, exc)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                log.warning("%s: попытка %s/%s не удалась: %s", self.name, attempt, retries, exc)
            if attempt < retries:
                await asyncio.sleep(2 * attempt)
        raise LLMError(f"{self.name} недоступна после {retries} попыток: {last_error}")

    async def complete_json(
        self,
        model: str,
        system: str,
        user: str,
        *,
        temperature: float = 0.3,
        max_tokens: int = 2000,
    ) -> list | dict:
        raw = await self.complete(
            model, system, user, temperature=temperature, max_tokens=max_tokens
        )
        return parse_json(raw)


class AnthropicLLM(BaseLLM):
    """Claude API напрямую: https://platform.claude.com/docs/en/api/messages"""

    name = "Claude API"

    def __init__(self, api_key: str):
        self.headers = {
            "x-api-key": api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }

    async def _request(
        self, model: str, system: str, user: str, temperature: float, max_tokens: int
    ) -> str:
        payload = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            # у Claude температура ограничена единицей
            "temperature": min(max(temperature, 0.0), 1.0),
        }
        async with httpx.AsyncClient(timeout=120, proxy=cfg.proxy_url or None) as client:
            r = await client.post(ANTHROPIC_URL, headers=self.headers, json=payload)

        if r.status_code >= 400:
            raise _http_error(r, hint_401="проверь ANTHROPIC_API_KEY", provider="Claude API")

        data = r.json()
        blocks = data.get("content") or []
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
        if not text:
            stop = data.get("stop_reason")
            raise LLMError(f"Claude API вернул пустой ответ (stop_reason={stop})")
        return text


class OpenAICompatLLM(BaseLLM):
    """Любой сервис с OpenAI-совместимым API: OpenRouter, Groq, Together, локальный.

    Отличаются только адресом и ключом, поэтому один класс обслуживает все.
    """

    def __init__(self, api_key: str, base_url: str, *, name: str = "LLM",
                 auth_scheme: str = "Bearer"):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.url = self.base_url + "/chat/completions"
        self.headers = {
            "Authorization": f"{auth_scheme} {api_key}",
            "Content-Type": "application/json",
            # OpenRouter использует их для статистики, остальные игнорируют
            "HTTP-Referer": "https://t.me/",
            "X-Title": "TG Content Agent",
        }

    async def _request(
        self, model: str, system: str, user: str, temperature: float, max_tokens: int
    ) -> str:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        async with httpx.AsyncClient(timeout=120, proxy=cfg.proxy_url or None) as client:
            r = await client.post(self.url, headers=self.headers, json=payload)

        if r.status_code >= 400:
            raise _http_error(r, hint_401="проверь ключ в .env", provider=self.name)

        data = r.json()
        if "choices" not in data:
            raise LLMError(f"{self.name}: нет choices в ответе — {str(data)[:300]}")
        message = data["choices"][0].get("message") or {}
        return (message.get("content") or "").strip()


class GigaChatLLM(BaseLLM):
    """GigaChat от Сбера.

    Отличие от остальных: ключ из личного кабинета — не токен доступа, а «ключ
    авторизации». На него раз в полчаса выменивается access_token, им и подписываются
    запросы. Здесь это спрятано: токен обновляется сам.
    """

    name = "GigaChat"

    def __init__(self, auth_key: str, *, scope: str = "GIGACHAT_API_PERS",
                 verify_ssl: bool = False):
        self.auth_key = auth_key
        self.scope = scope
        # сертификаты Сбера выпущены НУЦ Минцифры: без них проверку приходится снимать
        self.verify = verify_ssl
        self._token = ""
        self._token_until = 0.0

    async def _access_token(self) -> str:
        import time
        import uuid

        if self._token and time.time() < self._token_until - 60:
            return self._token

        headers = {
            "Authorization": f"Basic {self.auth_key}",
            "RqUID": str(uuid.uuid4()),
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        }
        async with httpx.AsyncClient(timeout=60, verify=self.verify,
                                     proxy=cfg.proxy_url or None) as client:
            r = await client.post(GIGACHAT_OAUTH, headers=headers,
                                  data={"scope": self.scope})
        if r.status_code >= 400:
            raise _http_error(r, hint_401="проверь GIGACHAT_AUTH_KEY (ключ авторизации, "
                                          "не Client Secret)", provider="GigaChat")
        data = r.json()
        self._token = data.get("access_token", "")
        # expires_at приходит в миллисекундах
        self._token_until = float(data.get("expires_at", 0)) / 1000 or (time.time() + 1500)
        if not self._token:
            raise LLMError(f"GigaChat не выдал токен: {str(data)[:200]}")
        return self._token

    async def _request(
        self, model: str, system: str, user: str, temperature: float, max_tokens: int
    ) -> str:
        token = await self._access_token()
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": max(0.01, min(temperature, 2.0)),
            "max_tokens": max_tokens,
        }
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=120, verify=self.verify,
                                     proxy=cfg.proxy_url or None) as client:
            r = await client.post(f"{GIGACHAT_API}/chat/completions",
                                  headers=headers, json=payload)

        if r.status_code == 401:
            self._token = ""            # токен протух — на следующей попытке обновится
        if r.status_code >= 400:
            raise _http_error(r, hint_401="токен GigaChat истёк", provider="GigaChat")

        data = r.json()
        if "choices" not in data:
            raise LLMError(f"GigaChat: нет choices — {str(data)[:300]}")
        return (data["choices"][0].get("message", {}).get("content") or "").strip()


def _http_error(response: httpx.Response, *, hint_401: str, provider: str) -> LLMError:
    """Понятное сообщение вместо голого кода — чтобы не гадать по логам."""
    code = response.status_code
    body = response.text[:400]
    hints = {
        400: "неверный ID модели или формат запроса",
        401: hint_401,
        403: "ключ не имеет доступа к этой модели",
        402: "закончились деньги на балансе",
        404: "модель с таким ID не найдена",
        429: "превышен лимит запросов, подожди",
        529: "провайдер перегружен",
    }
    hint = hints.get(code, "")

    # провайдеры любят возвращать 400 там, где дело вовсе не в запросе
    low = body.lower()
    if "credit balance" in low or "insufficient" in low or "quota" in low:
        hint = ("на балансе закончились деньги. Пополни: platform.claude.com → Billing "
                "(для OpenRouter — openrouter.ai/credits)")
    elif "not found" in low and "model" in low:
        hint = "модель с таким ID не найдена — проверь MODEL_WRITER/MODEL_SELECTOR в .env"

    err = LLMError(f"{provider} HTTP {code}{' — ' + hint if hint else ''}: {body}")
    err.retryable = code in RETRYABLE  # type: ignore[attr-defined]
    return err


def fetch_models(provider: str, api_key: str, base_url: str = "") -> list[str]:
    """Спрашивает у провайдера, какие модели ему сейчас доступны.

    Списки моделей меняются: провайдеры выводят старые из обращения и добавляют новые.
    Поэтому не гадаем, а берём актуальный список у самого сервиса.
    """
    provider = (provider or "").strip().lower()
    if provider == "anthropic":
        url = "https://api.anthropic.com/v1/models"
        headers = {"x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION}
    elif provider == "gigachat":
        return []                       # у GigaChat список моделей короткий и в README
    elif provider in PROVIDERS:
        name, base, scheme = PROVIDERS[provider]
        url = base + "/models"
        headers = {"Authorization": f"{scheme} {api_key}"}
    elif provider == "custom" and base_url:
        url = base_url.rstrip("/") + "/models"
        headers = {"Authorization": f"Bearer {api_key}"}
    else:
        return []

    r = httpx.get(url, headers=headers, timeout=30, proxy=cfg.proxy_url or None)
    r.raise_for_status()
    data = r.json().get("data", [])
    return sorted(str(m.get("id", "")) for m in data if m.get("id"))


# модели не для текста — в подсказках они только мешают
NON_TEXT = ("whisper", "tts", "embed", "guard", "rerank", "vision-ocr", "moderation")


def text_models(models: list[str]) -> list[str]:
    return [m for m in models if not any(bad in m.lower() for bad in NON_TEXT)]


KEY_NAMES = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "groq": "GROQ_API_KEY",
    "yandex": "YANDEX_API_KEY",
    "gigachat": "GIGACHAT_AUTH_KEY",
    "custom": "CUSTOM_API_KEY",
}


def build_llm(provider: str, api_key: str, *, base_url: str = "") -> BaseLLM:
    """Создаёт клиента по имени провайдера. Ключ и адрес берутся из конфига."""
    provider = (provider or "anthropic").strip().lower()
    if not api_key:
        raise SystemExit(
            f"Провайдер {provider} выбран, но {KEY_NAMES.get(provider, 'ключ')} пуст — заполни .env"
        )

    if provider == "anthropic":
        return AnthropicLLM(api_key)
    if provider == "gigachat":
        return GigaChatLLM(api_key, scope=cfg.gigachat_scope,
                           verify_ssl=cfg.gigachat_verify_ssl)
    if provider in PROVIDERS:
        name, url, scheme = PROVIDERS[provider]
        if provider == "yandex" and cfg.yandex_base_url:
            url = cfg.yandex_base_url
        return OpenAICompatLLM(api_key, url, name=name, auth_scheme=scheme)
    if provider == "custom":
        if not base_url:
            raise SystemExit("LLM_PROVIDER=custom требует LLM_BASE_URL в .env")
        return OpenAICompatLLM(api_key, base_url, name="Custom")
    raise SystemExit(
        f"Неизвестный провайдер: {provider}. Доступны: anthropic, openrouter, groq, custom"
    )


def parse_json(raw: str) -> list | dict:
    """Модели любят обернуть JSON в ```json ... ``` или добавить пояснение — вычищаем."""
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    match = re.search(r"(\[.*\]|\{.*\})", text, re.S)
    if match:
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError as exc:
            raise LLMError(f"не разобрал JSON из ответа модели: {text[:300]}") from exc
    raise LLMError(f"в ответе модели нет JSON: {text[:300]}")


# в аннотациях типов достаточно базового класса
LLM = BaseLLM
