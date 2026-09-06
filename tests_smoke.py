"""Быстрые проверки без сети и без Telegram:  python tests_smoke.py"""
from __future__ import annotations

import asyncio
import shutil
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import load_yaml
from core.db import DB
from core.fetcher import NewsItem, filter_fresh, guess_topics, norm_title, normalize_url, url_hash
from core.textutil import clean_draft, md_to_html

ok, failed = 0, 0


@contextmanager
def temp_db(path_only: bool = False):
    """Временная папка с базой.

    На Windows файл нельзя удалить, пока открыто соединение sqlite, поэтому
    закрываем базу до выхода из TemporaryDirectory, а на остатки не ругаемся.
    """
    tmp = tempfile.mkdtemp()
    db = None
    try:
        db_path = Path(tmp) / "t.db"
        if path_only:
            yield tmp, db_path
        else:
            db = DB(db_path)
            yield tmp, db
    finally:
        if db is not None:
            db.close()
        shutil.rmtree(tmp, ignore_errors=True)


def check(name: str, condition: bool, detail: str = "") -> None:
    global ok, failed
    if condition:
        ok += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def test_text() -> None:
    print("\ntextutil")
    html = md_to_html("**Заголовок**\n\nтекст с <тегом> и [ссылкой](https://a.b/c?x=1)")
    check("жирный", "<b>Заголовок</b>" in html)
    check("экранирование", "&lt;тегом&gt;" in html, html)
    check("ссылка", '<a href="https://a.b/c?x=1">ссылкой</a>' in html, html)

    html2 = md_to_html("## Заголовок\nтекст `code` и _курсив_")
    check("markdown-заголовок убран", not html2.startswith("#"), html2)
    check("код", "<code>code</code>" in html2, html2)
    check("курсив", "<i>курсив</i>" in html2, html2)

    check("подчёркивание внутри слова не курсив",
          "<i>" not in md_to_html("файл my_var_name тут"))

    long = "Первое предложение. " * 100
    cut = clean_draft(long, 200)
    check("обрезка по длине", len(cut) <= 201, str(len(cut)))
    check("обрезка по границе", cut.rstrip().endswith((".", "…")), cut[-20:])
    check("мусорный префикс убран",
          not clean_draft("Вот твой пост:\n\nТекст", 500).startswith("Вот"))


def test_urls() -> None:
    print("\nfetcher: url и заголовки")
    a = normalize_url("https://Example.com/news/1/?utm_source=tg&id=5#top")
    check("utm вычищены", a == "https://example.com/news/1?id=5", a)
    check("один хеш для двух форм",
          url_hash("https://a.ru/x?utm_medium=q") == url_hash("https://a.ru/x/"))
    check("нормализация заголовка",
          norm_title("Привет, МИР! (2026)") == "привет мир 2026",
          norm_title("Привет, МИР! (2026)"))


def test_topics() -> None:
    print("\nfetcher: рубрикация")
    kw = load_yaml("sources.yaml")["topic_keywords"]
    check("кофе", guess_topics("Бариста настроил помол эспрессо", kw)[0] == "coffee")
    check("hr", guess_topics("Как нанимать: рекрутинг и вакансии, найм джунов", kw)[0] == "hr")
    check("it", guess_topics("Новый фреймворк для backend на Python", kw)[0] == "it")
    check("маркетинг",
          guess_topics("Бренд запустил рекламную кампанию, маркетинг и PR", kw)[0] == "marketing")


def test_dedup() -> None:
    print("\nдедупликация")
    with temp_db() as (tmp, db):
        kw = load_yaml("sources.yaml")["topic_keywords"]
        now = datetime.now(timezone.utc)

        def item(title: str, url: str) -> NewsItem:
            return NewsItem(
                title=title, url=url, summary="Бариста и эспрессо, кофейня",
                source="test", lang="ru", weight=1.0, topics=["coffee"],
                published=now, url_hash=url_hash(url), title_norm=norm_title(title),
            )

        items = [
            item("Кофейни подняли цены на эспрессо в Казани", "https://a.ru/1"),
            item("Кофейни подняли цены на эспрессо в Казани!", "https://a.ru/2"),
            item("Бариста рассказали, как выбрать помол", "https://a.ru/3"),
        ]
        fresh = filter_fresh(items, db, kw)
        check("похожие заголовки схлопнуты", len(fresh) == 2, str(len(fresh)))

        for it in fresh:
            db.mark_seen(it.url_hash, it.title_norm, it.title, it.url, it.source)
        check("повторный прогон пустой", len(filter_fresh(items, db, kw)) == 0)

        old = item("Совсем другая новость про обжарку зерна", "https://a.ru/9")
        old.published = now - timedelta(hours=100)
        check("старое отсеяно", len(filter_fresh([old], db, kw)) == 0)


def test_db() -> None:
    print("\nбаза")
    with temp_db() as (tmp, db):
        pid = db.add_post("news", "Текст поста", topic="it", score=70)
        check("пост создан", db.get_post(pid)["status"] == "pending")
        db.update_post(pid, status="approved")
        check("следующий в очереди", db.next_approved()["id"] == pid)
        check("счётчик", db.count_status("approved") == 1)

        pains = ["боль A", "боль B"]
        first = db.pick_pain("hr", pains)
        db.mark_pain_used(first)
        second = db.pick_pain("hr", pains)
        check("боли не повторяются подряд", first != second, f"{first} / {second}")

        db.set_state("k", "v")
        check("состояние", db.get_state("k") == "v")


async def test_llm_providers() -> None:
    print("\nпровайдеры LLM")
    import core.llm as llm_mod
    from core.llm import AnthropicLLM, LLMError, OpenAICompatLLM, build_llm

    check("anthropic", isinstance(build_llm("anthropic", "k"), AnthropicLLM))
    router = build_llm("openrouter", "k")
    check("openrouter", isinstance(router, OpenAICompatLLM)
          and "openrouter.ai" in router.url)
    groq = build_llm("groq", "k")
    check("groq", isinstance(groq, OpenAICompatLLM) and "api.groq.com" in groq.url)
    custom = build_llm("custom", "k", base_url="https://my.server/v1")
    check("custom по base_url", custom.url == "https://my.server/v1/chat/completions", custom.url)
    for bad, label in ((("anthropic", ""), "без ключа — выход"),
                       (("custom", "k"), "custom без base_url — выход"),
                       (("выдуманный", "k"), "неизвестный провайдер — выход")):
        try:
            build_llm(*bad)
            check(label, False)
        except SystemExit:
            check(label, True)

    # заглушка сети: смотрим, что уходит в Claude API и что возвращается
    captured: dict = {}

    class FakeResponse:
        def __init__(self, status: int, payload: dict):
            self.status_code = status
            self._payload = payload

        def json(self) -> dict:
            return self._payload

        @property
        def text(self) -> str:
            return str(self._payload)

    def make_client(status: int, payload: dict):
        class FakeClient:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, headers=None, json=None):
                captured["url"] = url
                captured["headers"] = headers
                captured["body"] = json
                return FakeResponse(status, payload)

        return FakeClient

    original = llm_mod.httpx.AsyncClient
    try:
        llm_mod.httpx.AsyncClient = make_client(
            200, {"content": [{"type": "text", "text": "Готовый пост"}]}
        )
        text = await AnthropicLLM("key-123").complete(
            "claude-sonnet-5", "system", "user", temperature=1.4
        )
        check("текст из content-блоков", text == "Готовый пост", text)
        check("адрес Messages API", captured["url"].endswith("/v1/messages"))
        check("заголовок x-api-key", captured["headers"]["x-api-key"] == "key-123")
        check("версия API", captured["headers"]["anthropic-version"] == "2023-06-01")
        check("system отдельным полем", captured["body"]["system"] == "system")
        check("температура ограничена единицей", captured["body"]["temperature"] == 1.0,
              str(captured["body"]["temperature"]))

        llm_mod.httpx.AsyncClient = make_client(400, {"error": {"message": "bad model"}})
        try:
            await AnthropicLLM("k").complete("нет-такой", "s", "u", retries=3)
            check("400 не ретраится и падает", False)
        except LLMError as exc:
            check("400 не ретраится и падает", "HTTP 400" in str(exc), str(exc)[:80])
    finally:
        llm_mod.httpx.AsyncClient = original


def test_config_defaults() -> None:
    print("\nдефолтные модели по провайдеру")
    from config import DEFAULT_MODELS, Config
    check("anthropic-дефолты", DEFAULT_MODELS["anthropic"]["writer"] == "claude-sonnet-5")
    check("groq-дефолты", DEFAULT_MODELS["groq"]["writer"] == "llama-3.3-70b-versatile")

    # отбор новостей у отдельного провайдера
    c3 = Config()
    c3.llm_provider, c3.selector_provider = "openrouter", "groq"
    c3.model_writer = c3.model_selector = ""
    c3.__post_init__()
    check("модель отборщика от его провайдера",
          c3.model_selector == DEFAULT_MODELS["groq"]["selector"], c3.model_selector)
    check("модель писателя от основного",
          c3.model_writer == DEFAULT_MODELS["openrouter"]["writer"], c3.model_writer)
    c = Config()
    c.llm_provider, c.model_writer, c.model_selector = "openrouter", "", ""
    c.__post_init__()
    check("пустая модель заполняется дефолтом провайдера",
          c.model_writer == DEFAULT_MODELS["openrouter"]["writer"], c.model_writer)
    c2 = Config()
    c2.llm_provider, c2.model_writer, c2.model_selector = "anthropic", "моя-модель", ""
    c2.__post_init__()
    check("заданная модель не перетирается", c2.model_writer == "моя-модель")


async def test_pipeline() -> None:
    """Полный путь: черновик → модерация → одобрение → публикация, с заглушками."""
    print("\nпайплайн (заглушки вместо Telegram и LLM)")
    import config
    import core.pipeline as pl

    class FakeMsg:
        message_id = 111

    class FakeBot:
        def __init__(self) -> None:
            self.sent: list[tuple[str, str]] = []

        async def send_message(self, chat, text, **kw):
            self.sent.append(("text", text))
            return FakeMsg()

        async def send_photo(self, chat, photo, caption="", **kw):
            self.sent.append(("photo", caption))
            return FakeMsg()

    class FakeGen:
        async def pain_post(self, topic, pain, language="ru"):
            return f"**Боль:** {pain}\n\nРешение в трёх шагах.\n\n#hr #найм"

        async def news_post(self, item, language="ru"):
            return f"**{item.title}**\n\nПересказ своими словами.\n\n#it"

        async def rewrite(self, draft, feedback):
            return draft[:100] + " (короче)"

    with temp_db() as (tmp, db):
        config.cfg.db_path = Path(tmp) / "t.db"
        config.cfg.channel_id = "@test"
        config.cfg.admin_id = 1
        bot = FakeBot()
        pipe = pl.Pipeline(bot, db, FakeGen())

        post_id = await pipe.make_pain_post("hr")
        check("черновик создан", post_id is not None)
        check("карточка ушла админу", len(bot.sent) == 1, str(bot.sent))
        check("статус pending", db.get_post(post_id)["status"] == "pending")
        check("лимит учитывает pending", pipe.slots_left_today() == config.cfg.max_posts_per_day - 1)

        db.update_post(post_id, status="approved")
        await pipe.publish_due()
        post = db.get_post(post_id)
        check("опубликован", post["status"] == "published", post["status"])
        check("ушло в канал", len(bot.sent) == 2)
        check("посчитан в сегодняшних", db.published_today(config.cfg.tz) == 1)

        new_text = await pipe.apply_feedback(post_id, "короче")
        check("правка применилась", new_text.endswith("(короче)"), str(new_text)[-30:])


def test_imports() -> None:
    print("\nимпорты модулей")
    import bot.handlers  # noqa: F401
    import bot.keyboards  # noqa: F401
    import bot.moderation  # noqa: F401
    import core.generator  # noqa: F401
    import core.llm  # noqa: F401
    import core.pipeline  # noqa: F401
    import main  # noqa: F401
    check("все модули импортируются", True)


def test_prompts() -> None:
    print("\nпромпты")
    from config import load_prompt

    # в select_news.md есть пример JSON с фигурными скобками:
    # str.format на нём падал, подстановка через replace — нет
    filled = load_prompt("select_news.md", max_items=5, news_list="[0] Заголовок")
    check("подстановка не ломается о JSON в промпте", '"id"' in filled and "{max_items}" not in filled)
    check("значения подставились", "[0] Заголовок" in filled and "5" in filled)

    for name, keys in {
        "news_post.md": ["{title}", "{url}", "{max_chars}", "{language}"],
        "pain_post.md": ["{pain}", "{max_chars}"],
        "personal_post.md": ["{note}", "{photo_hint}"],
        "select_news.md": ["{news_list}", "{max_items}"],
        "rewrite.md": ["{draft}", "{feedback}"],
    }.items():
        text = load_prompt(name)
        check(f"{name} — плейсхолдеры", all(k in text for k in keys))


def test_schedule() -> None:
    print("\nрасписание")
    from main import parse_slot
    check("парсинг слота", parse_slot("09:30") == (9, 30))
    hour, minute = parse_slot("00:20")
    prep = datetime(2000, 1, 1, hour, minute) - timedelta(minutes=45)
    check("подготовка через полночь", (prep.hour, prep.minute) == (23, 35),
          f"{prep.hour}:{prep.minute}")


async def test_llm_parse() -> None:
    print("\nразбор JSON от модели")
    from core.llm import parse_json
    data = parse_json('Вот результат:\n```json\n[{"id": 1, "score": 80}]\n```')
    check("json из ```-обёртки", data[0]["score"] == 80)
    check("json без обёртки", parse_json('[{"id":2}]')[0]["id"] == 2)


def main_() -> int:
    test_text()
    test_urls()
    test_topics()
    test_dedup()
    test_db()
    test_prompts()
    test_schedule()
    asyncio.run(test_llm_parse())
    test_config_defaults()
    asyncio.run(test_llm_providers())
    test_imports()
    asyncio.run(test_pipeline())
    print(f"\nИтого: {ok} ok, {failed} FAIL")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main_())
