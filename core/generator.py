"""Отбор новостей моделью и написание постов."""
from __future__ import annotations

import logging
import random

from config import cfg, load_prompt
from core.fetcher import NewsItem
from core.llm import LLM
from core.textutil import clean_draft

log = logging.getLogger(__name__)

PERSONA = load_prompt("persona.md")
LANG_NAMES = {"ru": "русский", "en": "английский (English)"}


class Generator:
    def __init__(self, llm: LLM, topics_meta: dict, selector_llm: LLM | None = None):
        self.llm = llm                                  # пишет посты
        self.selector = selector_llm or llm             # отбирает новости
        self.topics_meta = topics_meta

    # ------------------------------------------------------- отбор новостей
    async def select(self, items: list[NewsItem], max_items: int = 6) -> list[NewsItem]:
        if not items:
            return []
        batch = items[: cfg.select_batch]
        lines = []
        for i, item in enumerate(batch):
            lines.append(
                f"[{i}] ({item.source}, вероятные рубрики: {', '.join(item.topics)})\n"
                f"Заголовок: {item.title}\n"
                f"Описание: {item.summary[:500]}\n"
            )
        prompt = load_prompt("select_news.md", 
            max_items=max_items, news_list="\n".join(lines)
        )
        try:
            data = await self.selector.complete_json(cfg.model_selector, PERSONA, prompt)
        except Exception as exc:  # noqa: BLE001
            log.error("Отбор новостей не удался: %s", exc)
            return []

        if not isinstance(data, list):
            log.error("Ожидал массив от селектора, получил %s", type(data))
            return []

        chosen: list[NewsItem] = []
        for row in data:
            try:
                idx = int(row["id"])
                item = batch[idx]
            except (KeyError, ValueError, IndexError, TypeError):
                continue
            item.score = int(row.get("score", 0))
            item.topic = str(row.get("topic") or (item.topics[0] if item.topics else "it"))
            item.angle = str(row.get("angle", "")).strip()
            item.hot = bool(row.get("hot", False))
            if item.topic not in self.topics_meta:
                item.topic = item.topics[0] if item.topics else "it"
            chosen.append(item)

        chosen.sort(key=lambda i: -i.score)
        log.info("Отобрано новостей: %s (топ score=%s)",
                 len(chosen), chosen[0].score if chosen else 0)
        return chosen

    # ------------------------------------------------------- написание
    async def news_post(self, item: NewsItem, language: str = "ru") -> str:
        meta = self.topics_meta.get(item.topic, {})
        prompt = load_prompt("news_post.md", 
            title=item.title,
            source=item.source,
            url=item.url,
            published=item.published.strftime("%d.%m.%Y") if item.published else "сегодня",
            summary=item.summary or "(в RSS только заголовок — опирайся на него)",
            topic_title=meta.get("title", item.topic),
            topic_emoji=meta.get("emoji", ""),
            angle=item.angle or "выбери сам самый практичный угол",
            language=LANG_NAMES.get(language, "русский"),
            max_chars=cfg.max_post_chars,
        )
        raw = await self.llm.complete(cfg.model_writer, PERSONA, prompt, temperature=0.85)
        return clean_draft(raw, cfg.max_post_chars)

    async def pain_post(self, topic: str, pain: str, language: str = "ru") -> str:
        meta = self.topics_meta.get(topic, {})
        prompt = load_prompt("pain_post.md", 
            topic_title=meta.get("title", topic),
            topic_emoji=meta.get("emoji", ""),
            pain=pain,
            language=LANG_NAMES.get(language, "русский"),
            max_chars=cfg.max_post_chars,
        )
        raw = await self.llm.complete(cfg.model_writer, PERSONA, prompt, temperature=0.9)
        return clean_draft(raw, cfg.max_post_chars)

    async def personal_post(self, note: str, *, has_photo: bool, language: str = "ru") -> str:
        hint = (
            "К посту будет прикреплена фотография, которую прислал автор — "
            "можешь один раз естественно сослаться на неё, но не описывай её подробно, "
            "ты её не видишь."
            if has_photo
            else "Фотографии не будет — не упоминай изображение."
        )
        prompt = load_prompt("personal_post.md", 
            note=note,
            photo_hint=hint,
            language=LANG_NAMES.get(language, "русский"),
            max_chars=cfg.max_post_chars,
        )
        raw = await self.llm.complete(cfg.model_writer, PERSONA, prompt, temperature=0.9)
        return clean_draft(raw, cfg.max_post_chars)

    async def rewrite(self, draft: str, feedback: str) -> str:
        prompt = load_prompt("rewrite.md", 
            draft=draft, feedback=feedback, max_chars=cfg.max_post_chars
        )
        raw = await self.llm.complete(cfg.model_writer, PERSONA, prompt, temperature=0.8)
        return clean_draft(raw, cfg.max_post_chars)


def pick_language(db) -> str:
    """Изредка пишем на английском — доля задаётся в ENGLISH_SHARE."""
    if cfg.english_share <= 0:
        return "ru"
    # не два английских поста подряд
    if db.get_state("last_language") == "en":
        return "ru"
    return "en" if random.random() < cfg.english_share else "ru"


def pick_topic(db, topics_meta: dict, available: list[str]) -> str:
    """Выбираем рубрику так, чтобы держаться целевых долей за последнюю неделю."""
    counts = db.topic_counts(days=7)
    total = sum(counts.values()) or 1
    best, best_gap = None, -99.0
    for topic in available:
        target = float(topics_meta.get(topic, {}).get("share", 0.25))
        actual = counts.get(topic, 0) / total
        gap = target - actual
        if gap > best_gap:
            best, best_gap = topic, gap
    return best or (available[0] if available else "it")
