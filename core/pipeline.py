"""Оркестрация: собрать новости → выбрать → написать → на модерацию → в канал."""
from __future__ import annotations

import json
import logging
import random
from datetime import datetime, timezone

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest

from bot.moderation import notify, send_for_moderation
from config import cfg, load_yaml
from core.db import DB
from core.fetcher import NewsItem, fetch_all, filter_fresh
from core.generator import Generator, pick_language, pick_topic
from core.textutil import looks_broken, md_to_html, preview

log = logging.getLogger(__name__)


class Pipeline:
    def __init__(self, bot: Bot, db: DB, generator: Generator):
        self.bot = bot
        self.db = db
        self.gen = generator
        sources = load_yaml("sources.yaml")
        self.feeds: list[dict] = sources["feeds"]
        self.keywords: dict[str, list[str]] = sources["topic_keywords"]
        self.topics_meta: dict = sources["topics_meta"]
        self.pains: dict[str, list[str]] = load_yaml("pains.yaml")
        self.candidates: list[NewsItem] = []

    # ------------------------------------------------------------ лимиты
    def slots_left_today(self) -> int:
        used = (
            self.db.published_today(cfg.tz)
            + self.db.count_status("approved")
            + self.db.count_status("pending")
        )
        return max(0, cfg.max_posts_per_day - used)

    # ------------------------------------------------------------ новости
    async def refresh(self) -> None:
        log.info("Обход RSS…")
        raw = await fetch_all(self.feeds)
        fresh = filter_fresh(raw, self.db, self.keywords, max_age_hours=cfg.max_age_hours)
        if not fresh:
            log.info("Новых материалов нет")
            return

        batch = fresh[: cfg.select_batch]
        chosen = await self.gen.select(batch, max_items=6)

        # всё, что показали модели, помечаем виденным — второй раз не предложим
        for item in batch:
            self.db.mark_seen(
                item.url_hash, item.title_norm, item.title, item.url, item.source
            )

        known = {c.url_hash for c in self.candidates}
        self.candidates.extend(c for c in chosen if c.url_hash not in known)
        self.candidates.sort(key=lambda i: -i.score)
        self.candidates = self.candidates[:20]
        log.info("В очереди кандидатов: %s", len(self.candidates))

        await self._maybe_hot()

    async def _maybe_hot(self) -> None:
        """Крупная новость выходит вне расписания — но не чаще одной в день."""
        if not self.candidates or self.slots_left_today() <= 0:
            return
        today = datetime.now(cfg.tz).date().isoformat()
        if self.db.get_state("hot_date") == today:
            return
        top = self.candidates[0]
        if not (top.hot and top.score >= cfg.hot_score):
            return
        log.info("Горячая новость (score=%s): %s", top.score, top.title)
        self.db.set_state("hot_date", today)
        await self.make_news_post(top, extra_note="🔥 горячая, вне расписания")

    # ------------------------------------------------------------ подготовка
    async def prepare_slot(self, slot_index: int) -> None:
        if self.slots_left_today() <= 0:
            log.info("Дневной лимит постов исчерпан — слот %s пропускаю", slot_index)
            return

        if slot_index >= 0 and slot_index == cfg.pain_slot_index:
            await self.make_pain_post()
            return

        if not self.candidates:
            await self.refresh()
        if self.candidates:
            item = self.take_candidate()
            if item:
                await self.make_news_post(item)
                return
        log.info("Кандидатов нет — вместо новости готовлю полезный пост")
        await self.make_pain_post()

    def take_candidate(self) -> NewsItem | None:
        """Берём лучшую новость из рубрики, которой давно не было."""
        if not self.candidates:
            return None
        available = list({c.topic for c in self.candidates if c.topic})
        wanted = pick_topic(self.db, self.topics_meta, available)
        for i, c in enumerate(self.candidates):
            if c.topic == wanted:
                return self.candidates.pop(i)
        return self.candidates.pop(0)

    async def _write_checked(self, make, language: str, what: str) -> tuple[str | None, str]:
        """Пишем черновик и проверяем, не развалился ли текст.

        Слабые модели иногда выдают бессвязный набор слов. Один раз пробуем
        переписать, и только потом отдаём человеку — с честной пометкой.
        """
        text = await make()
        problem = looks_broken(text, language)
        if not problem:
            return text, ""

        log.warning("Черновик (%s) выглядит сломанным: %s. Пробую ещё раз.", what, problem)
        second = await make()
        if not looks_broken(second, language):
            return second, ""

        log.error("Модель дважды выдала бессвязный текст (%s)", problem)
        return second, problem

    async def make_news_post(self, item: NewsItem, *, extra_note: str = "") -> int | None:
        language = pick_language(self.db)
        try:
            text, problem = await self._write_checked(
                lambda: self.gen.news_post(item, language=language), language, "новость"
            )
        except Exception as exc:  # noqa: BLE001
            log.error("Не смог написать пост по новости «%s»: %s", item.title, exc)
            await notify(self.bot, f"⚠️ Не получилось написать пост: {exc}")
            return None
        if problem:
            extra_note = f"⚠️ {problem} — стоит сменить модель в .env"

        post_id = self.db.add_post(
            "news",
            text,
            topic=item.topic,
            language=language,
            photo_url=item.image if cfg.attach_images else None,
            source_name=item.source,
            source_url=item.url,
            score=item.score,
            meta={
                "title": item.title,
                "summary": item.summary,
                "angle": item.angle,
                "url": item.url,
                "source": item.source,
                "image": item.image,
                "published": item.published.isoformat() if item.published else None,
                "note": extra_note,
            },
        )
        await send_for_moderation(self.bot, self.db, post_id)
        return post_id

    async def make_pain_post(self, topic: str | None = None) -> int | None:
        topic = topic or pick_topic(self.db, self.topics_meta, list(self.pains.keys()))
        candidates = list(self.pains.get(topic, [])) + self.db.extra_pains(topic)
        pain = self.db.pick_pain(topic, candidates)
        if not pain:
            log.warning("Для рубрики %s нет ни одной боли в pains.yaml", topic)
            return None

        language = pick_language(self.db)
        try:
            text, problem = await self._write_checked(
                lambda: self.gen.pain_post(topic, pain, language=language), language, "разбор"
            )
        except Exception as exc:  # noqa: BLE001
            log.error("Не смог написать полезный пост: %s", exc)
            await notify(self.bot, f"⚠️ Не получилось написать полезный пост: {exc}")
            return None

        self.db.mark_pain_used(pain)
        post_id = self.db.add_post(
            "pain", text, topic=topic, language=language,
            meta={"pain": pain, "note": f"⚠️ {problem}" if problem else ""},
        )
        await send_for_moderation(self.bot, self.db, post_id)
        return post_id

    async def make_personal_post(self, note: str, photo_file_id: str | None) -> int | None:
        try:
            text, problem = await self._write_checked(
                lambda: self.gen.personal_post(note, has_photo=bool(photo_file_id)),
                "ru", "личный пост",
            )
        except Exception as exc:  # noqa: BLE001
            log.error("Не смог написать личный пост: %s", exc)
            await notify(self.bot, f"⚠️ Не получилось: {exc}")
            return None

        post_id = self.db.add_post(
            "personal",
            text,
            topic="personal",
            language="ru",
            photo_file_id=photo_file_id,
            meta={"note": note, "warning": f"⚠️ {problem}" if problem else ""},
        )
        await send_for_moderation(self.bot, self.db, post_id)
        return post_id

    # ------------------------------------------------------------ перегенерация
    async def regenerate(self, post_id: int) -> str | None:
        post = self.db.get_post(post_id)
        if not post:
            return None
        meta = json.loads(post["meta"] or "{}")
        kind = post["kind"]
        try:
            if kind == "news":
                item = NewsItem(
                    title=meta.get("title", ""),
                    url=meta.get("url", post["source_url"] or ""),
                    summary=meta.get("summary", ""),
                    source=meta.get("source", post["source_name"] or ""),
                    lang="ru",
                    weight=1.0,
                    topics=[post["topic"] or "it"],
                    published=None,
                    image=meta.get("image"),
                )
                item.topic = post["topic"] or "it"
                item.angle = random.choice(
                    [
                        "зайди с другой стороны, чем в прошлый раз",
                        "сделай упор на практическом выводе для читателя",
                        "начни с неожиданной детали из новости",
                    ]
                )
                text = await self.gen.news_post(item, language=post["language"])
            elif kind == "pain":
                text = await self.gen.pain_post(
                    post["topic"] or "hr", meta.get("pain", ""), language=post["language"]
                )
            else:
                text = await self.gen.personal_post(
                    meta.get("note", post["text"]),
                    has_photo=bool(post["photo_file_id"]),
                    language=post["language"],
                )
        except Exception as exc:  # noqa: BLE001
            log.error("Перегенерация #%s не удалась: %s", post_id, exc)
            return None

        self.db.update_post(post_id, text=text)
        return text

    async def apply_feedback(self, post_id: int, feedback: str) -> str | None:
        post = self.db.get_post(post_id)
        if not post:
            return None
        try:
            text = await self.gen.rewrite(post["text"], feedback)
        except Exception as exc:  # noqa: BLE001
            log.error("Правка #%s не удалась: %s", post_id, exc)
            return None
        self.db.update_post(post_id, text=text)
        return text

    # ------------------------------------------------------------ публикация
    async def publish(self, post_id: int) -> bool:
        post = self.db.get_post(post_id)
        if not post or post["status"] == "published":
            return False

        body = md_to_html(post["text"])
        msg = None

        photo = post["photo_file_id"] or post["photo_url"]
        if photo and len(body) <= 1024:
            try:
                msg = await self.bot.send_photo(cfg.channel_id, photo, caption=body)
            except TelegramBadRequest as exc:
                log.warning("Фото не отправилось (%s) — публикую текстом", exc)
            except Exception as exc:  # noqa: BLE001
                log.warning("Фото не отправилось (%s) — публикую текстом", exc)

        if msg is None:
            try:
                msg = await self.bot.send_message(
                    cfg.channel_id, body, disable_web_page_preview=False
                )
            except Exception as exc:  # noqa: BLE001
                log.error("Публикация #%s не удалась: %s", post_id, exc)
                await notify(self.bot, f"⚠️ Не смог опубликовать #{post_id}: {exc}")
                return False

        self.db.update_post(
            post_id,
            status="published",
            # в базе всё время храним как наивный UTC — так сравнения строк корректны
            published_at=datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            channel_msg_id=msg.message_id,
        )
        self.db.set_state("last_language", post["language"])
        log.info("Опубликован пост #%s: %s", post_id, preview(post["text"], 60))
        return True

    async def publish_due(self) -> None:
        """Вызывается по расписанию в момент слота: публикуем один одобренный пост."""
        post = self.db.next_approved()
        if not post:
            log.info("Слот наступил, но в очереди нет одобренных постов")
            return
        await self.publish(post["id"])
