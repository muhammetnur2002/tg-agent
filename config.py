"""Конфигурация агента. Всё читается из .env — правь его, а не этот файл."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from dotenv import load_dotenv

BASE_DIR = Path(__file__).parent
load_dotenv(BASE_DIR / ".env")


def _env(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip()


def _env_int(key: str, default: int) -> int:
    raw = _env(key)
    return int(raw) if raw else default


def _env_float(key: str, default: float) -> float:
    raw = _env(key)
    return float(raw) if raw else default


def _env_list(key: str, default: str = "") -> list[str]:
    raw = _env(key, default)
    return [x.strip() for x in raw.split(",") if x.strip()]


# Модели по умолчанию для каждого провайдера.
# writer — пишет посты (важно качество), selector — отбирает новости (важна цена).
# Актуальные ID: platform.claude.com/docs/en/models/overview и openrouter.ai/models
DEFAULT_MODELS = {
    "anthropic": {
        "writer": "claude-sonnet-5",
        "selector": "claude-haiku-4-5-20251001",
    },
    "openrouter": {
        # openrouter/free сам выбирает доступную бесплатную модель —
        # список бесплатных моделей меняется, а этот ID остаётся рабочим
        "writer": "openrouter/free",
        "selector": "openrouter/free",
    },
    "groq": {
        "writer": "llama-3.3-70b-versatile",
        "selector": "llama-3.1-8b-instant",
    },
    "gigachat": {
        # Pro пишет заметно живее обычного, Lite хватает для отбора новостей
        "writer": "GigaChat-Pro",
        "selector": "GigaChat",
    },
    "yandex": {
        # полный ID собирается как gpt://<folder_id>/<модель>
        "writer": "yandexgpt/latest",
        "selector": "yandexgpt-lite/latest",
    },
    "custom": {"writer": "", "selector": ""},
}


@dataclass
class Config:
    # --- Telegram ---
    bot_token: str = field(default_factory=lambda: _env("BOT_TOKEN"))
    channel_id: str = field(default_factory=lambda: _env("CHANNEL_ID"))
    admin_id: int = field(default_factory=lambda: _env_int("ADMIN_ID", 0))

    # --- LLM ---
    # anthropic — Claude API напрямую; openrouter — шлюз ко всем вендорам
    llm_provider: str = field(default_factory=lambda: _env("LLM_PROVIDER", "anthropic").lower())
    # отбор новостей можно увести к другому провайдеру: запросов много,
    # а задача простая — так дешёвые лимиты тратятся там, где их не жалко
    selector_provider: str = field(default_factory=lambda: _env("SELECTOR_PROVIDER").lower())
    anthropic_key: str = field(default_factory=lambda: _env("ANTHROPIC_API_KEY"))
    openrouter_key: str = field(default_factory=lambda: _env("OPENROUTER_API_KEY"))
    groq_key: str = field(default_factory=lambda: _env("GROQ_API_KEY"))
    # российские провайдеры: работают без VPN и хорошо пишут по-русски
    gigachat_key: str = field(default_factory=lambda: _env("GIGACHAT_AUTH_KEY"))
    gigachat_scope: str = field(
        default_factory=lambda: _env("GIGACHAT_SCOPE", "GIGACHAT_API_PERS")
    )
    gigachat_verify_ssl: bool = field(
        default_factory=lambda: _env("GIGACHAT_VERIFY_SSL", "false") == "true"
    )
    yandex_key: str = field(default_factory=lambda: _env("YANDEX_API_KEY"))
    yandex_folder: str = field(default_factory=lambda: _env("YANDEX_FOLDER_ID"))
    yandex_base_url: str = field(default_factory=lambda: _env("YANDEX_BASE_URL"))
    custom_key: str = field(default_factory=lambda: _env("CUSTOM_API_KEY"))
    llm_base_url: str = field(default_factory=lambda: _env("LLM_BASE_URL"))
    # если модели не заданы в .env, подставятся дефолты провайдера (см. __post_init__)
    model_writer: str = field(default_factory=lambda: _env("MODEL_WRITER"))
    model_selector: str = field(default_factory=lambda: _env("MODEL_SELECTOR"))

    # --- Расписание ---
    timezone: str = field(default_factory=lambda: _env("TIMEZONE", "Europe/Moscow"))
    # Времена публикации в формате HH:MM, по локальному времени
    slots: list[str] = field(default_factory=lambda: _env_list("SLOTS", "09:30,13:00,17:30,20:30"))
    # За сколько минут до слота готовить пост и слать на модерацию
    prep_minutes: int = field(default_factory=lambda: _env_int("PREP_MINUTES", 45))
    # Как часто опрашивать RSS (минуты)
    fetch_interval_min: int = field(default_factory=lambda: _env_int("FETCH_INTERVAL_MIN", 60))
    # Максимум постов в сутки (включая внеочередные горячие)
    max_posts_per_day: int = field(default_factory=lambda: _env_int("MAX_POSTS_PER_DAY", 5))
    # Порог score, начиная с которого новость считается «горячей» и идёт вне очереди
    hot_score: int = field(default_factory=lambda: _env_int("HOT_SCORE", 88))

    # --- Контент ---
    # Доля постов на английском (0.15 = примерно каждый седьмой)
    english_share: float = field(default_factory=lambda: _env_float("ENGLISH_SHARE", 0.15))
    max_post_chars: int = field(default_factory=lambda: _env_int("MAX_POST_CHARS", 900))
    # Сколько новостей отдавать модели на отбор за один раз
    select_batch: int = field(default_factory=lambda: _env_int("SELECT_BATCH", 40))
    # Не брать новости старше N часов
    max_age_hours: int = field(default_factory=lambda: _env_int("MAX_AGE_HOURS", 36))
    # Какой слот дня отдаём под полезный пост-разбор (0 = первый слот). -1 — выключить
    pain_slot_index: int = field(default_factory=lambda: _env_int("PAIN_SLOT_INDEX", 2))
    # Прикреплять картинку из RSS к новостным постам
    attach_images: bool = field(default_factory=lambda: _env("ATTACH_IMAGES", "true") == "true")

    # --- Сеть ---
    # Прокси для Telegram, модели и RSS, если провайдер что-то блокирует.
    # Формат: http://user:pass@host:port или socks5://host:port
    proxy_url: str = field(default_factory=lambda: _env("PROXY_URL"))

    # --- Прочее ---
    db_path: Path = field(default_factory=lambda: BASE_DIR / _env("DB_PATH", "agent.db"))
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
    # файл логов — обязателен при фоновом запуске, иначе не видно, что происходит
    log_file: str = field(default_factory=lambda: _env("LOG_FILE", "agent.log"))

    def __post_init__(self) -> None:
        defaults = DEFAULT_MODELS.get(self.llm_provider, DEFAULT_MODELS["anthropic"])
        sel_defaults = DEFAULT_MODELS.get(self.selector_llm_provider, defaults)
        self.model_writer = self.model_writer or defaults["writer"]
        self.model_selector = self.model_selector or sel_defaults["selector"]
        self._fix_model_format(defaults)
        self._expand_yandex_models()

    def _expand_yandex_models(self) -> None:
        """У Yandex модель адресуется как gpt://<folder_id>/<модель> — дописываем сами."""
        for attr, provider in (("model_writer", self.llm_provider),
                               ("model_selector", self.selector_llm_provider)):
            value = getattr(self, attr)
            if provider == "yandex" and value and not value.startswith("gpt://"):
                if not self.yandex_folder:
                    continue                # без folder id соберём позже, скажет validate()
                setattr(self, attr, f"gpt://{self.yandex_folder}/{value}")

    def _fix_model_format(self, defaults: dict[str, str]) -> None:
        """Ловим частую путаницу: ID модели от одного провайдера при другом провайдере.

        У Claude API идентификаторы без слэша (claude-sonnet-5),
        у OpenRouter — с префиксом вендора (anthropic/claude-sonnet-4.5).
        """
        checked = ["model_writer"] if self.selector_provider else ["model_writer", "model_selector"]
        for attr in checked:
            role = "writer" if attr == "model_writer" else "selector"
            value = getattr(self, attr)
            reason = self._model_mismatch(value)
            if reason:
                print(
                    f"[config] {attr.upper()}={value} — {reason}. "
                    f"Для провайдера {self.llm_provider} беру {defaults[role]}. "
                    f"Впиши подходящую модель в .env или оставь поле пустым."
                )
                setattr(self, attr, defaults[role])

    def _model_mismatch(self, model: str) -> str:
        """Возвращает причину, если ID модели явно не от текущего провайдера."""
        # у GigaChat и Yandex свои схемы имён (GigaChat-Pro, gpt://…) — не трогаем
        if self.llm_provider in ("gigachat", "yandex"):
            return ""
        low = model.lower()
        # gpt-oss — открытая модель, её хостят и Groq, и другие: она не «чужая»
        if "gpt-oss" in low:
            return ""
        # модели, которые обслуживает конкретный вендор и никто больше
        exclusive = {
            "claude": "anthropic",
            "gemini": "google",
            "gpt-": "openai",
            "grok": "xai",
        }
        for marker, vendor in exclusive.items():
            if marker in low:
                # через шлюз (openrouter, custom) чужие модели доступны — это нормально
                if self.llm_provider in ("openrouter", "custom"):
                    break
                if self.llm_provider == "anthropic" and vendor == "anthropic":
                    break
                return f"это модель {vendor}, у {self.llm_provider} её нет"

        if self.llm_provider == "anthropic" and "/" in model:
            return "у Claude API идентификаторы без слэша"
        if self.llm_provider == "openrouter" and "/" not in model:
            return "у OpenRouter идентификаторы с префиксом вендора через слэш"
        return ""

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def key_for(self, provider: str) -> str:
        return {
            "anthropic": self.anthropic_key,
            "openrouter": self.openrouter_key,
            "groq": self.groq_key,
            "gigachat": self.gigachat_key,
            "yandex": self.yandex_key,
            "custom": self.custom_key,
        }.get(provider, "")

    @property
    def llm_key(self) -> str:
        return self.key_for(self.llm_provider)

    @property
    def selector_llm_provider(self) -> str:
        """Провайдер для отбора новостей: свой, если задан, иначе основной."""
        return self.selector_provider or self.llm_provider

    def check_proxy(self) -> None:
        """SOCKS-прокси требует отдельного пакета — предупреждаем понятным текстом."""
        if not self.proxy_url:
            return
        if self.proxy_url.startswith(("socks4", "socks5")):
            try:
                import socksio  # noqa: F401
            except ImportError:
                raise SystemExit(
                    f"\nВ .env указан SOCKS-прокси ({self.proxy_url}), но он не будет работать.\n"
                    "Выбери одно:\n"
                    '  • установи пакеты:  pip install "httpx[socks]" aiohttp-socks\n'
                    "  • или очисти строку PROXY_URL= в .env и включи обычный VPN\n"
                    "\nPROXY_URL нужен, только если у тебя ЕСТЬ свой прокси-сервер.\n"
                    "Строка из примера — это просто образец адреса, а не рабочий прокси.\n"
                ) from None

    def validate(self) -> None:
        self.check_proxy()
        if self.llm_provider not in DEFAULT_MODELS:
            raise SystemExit(
                f"LLM_PROVIDER={self.llm_provider} — допустимо: " + ", ".join(DEFAULT_MODELS)
            )
        if "yandex" in (self.llm_provider, self.selector_llm_provider) \
                and not self.yandex_folder:
            raise SystemExit(
                "Для YandexGPT нужен YANDEX_FOLDER_ID в .env — "
                "это идентификатор каталога из консоли Yandex Cloud"
            )
        if self.selector_provider and not self.key_for(self.selector_provider):
            raise SystemExit(
                f"SELECTOR_PROVIDER={self.selector_provider}, но ключ для него не заполнен в .env"
            )
        key_name = {
            "anthropic": "ANTHROPIC_API_KEY", "openrouter": "OPENROUTER_API_KEY",
            "groq": "GROQ_API_KEY", "custom": "CUSTOM_API_KEY",
            "gigachat": "GIGACHAT_AUTH_KEY", "yandex": "YANDEX_API_KEY",
        }.get(self.llm_provider, "ключ модели")
        missing = [
            name
            for name, value in (
                ("BOT_TOKEN", self.bot_token),
                ("CHANNEL_ID", self.channel_id),
                ("ADMIN_ID", self.admin_id),
                (key_name, self.llm_key),
            )
            if not value
        ]
        if missing:
            raise SystemExit(
                "Не заполнены обязательные переменные в .env: " + ", ".join(missing)
            )


def load_yaml(name: str) -> dict:
    with open(BASE_DIR / name, encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_prompt(name: str, **values: object) -> str:
    """Читает промпт и подставляет значения вместо {плейсхолдеров}.

    Намеренно не используем str.format: в промптах есть примеры JSON с фигурными
    скобками, и format принимал бы их за плейсхолдеры и падал.
    """
    text = (BASE_DIR / "prompts" / name).read_text(encoding="utf-8")
    for key, value in values.items():
        text = text.replace("{" + key + "}", str(value))
    return text


cfg = Config()
