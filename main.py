"""Точка входа: бот премодерации + планировщик публикаций.

Запуск:  python main.py
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from bot.handlers import router
from bot.moderation import notify
from config import cfg, load_yaml
from core.db import DB
from core.generator import Generator
from core.llm import build_llm
from core.pipeline import Pipeline


def setup_logging() -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]

    # при фоновом запуске консоли нет — пишем ещё и в файл, иначе агент «немой»
    if cfg.log_file:
        path = Path(cfg.log_file)
        if not path.is_absolute():
            path = Path(__file__).parent / path
        path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        )

    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s  %(levelname)-7s %(name)s: %(message)s",
        datefmt="%d.%m %H:%M:%S",
        handlers=handlers,
    )
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    logging.getLogger("apscheduler.executors").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


log = logging.getLogger("main")


def parse_slot(value: str) -> tuple[int, int]:
    hh, _, mm = value.partition(":")
    return int(hh), int(mm or 0)


def build_schedule(scheduler: AsyncIOScheduler, pipeline: Pipeline) -> None:
    tz = cfg.tz

    for index, slot in enumerate(cfg.slots):
        hour, minute = parse_slot(slot)

        # публикация в момент слота
        scheduler.add_job(
            pipeline.publish_due,
            CronTrigger(hour=hour, minute=minute, timezone=tz),
            id=f"publish_{index}",
            misfire_grace_time=600,
        )

        # подготовка черновика заранее
        prep = datetime(2000, 1, 1, hour, minute) - timedelta(minutes=cfg.prep_minutes)
        scheduler.add_job(
            pipeline.prepare_slot,
            CronTrigger(hour=prep.hour, minute=prep.minute, timezone=tz),
            args=[index],
            id=f"prepare_{index}",
            misfire_grace_time=900,
        )
        log.info(
            "Слот %s: черновик в %02d:%02d, публикация в %02d:%02d",
            index, prep.hour, prep.minute, hour, minute,
        )

    scheduler.add_job(
        pipeline.refresh,
        IntervalTrigger(minutes=cfg.fetch_interval_min, timezone=tz),
        id="refresh",
        misfire_grace_time=600,
    )
    scheduler.add_job(
        lambda: pipeline.db.cleanup(days=60),
        CronTrigger(hour=4, minute=20, timezone=tz),
        id="cleanup",
    )


async def main() -> None:
    setup_logging()
    cfg.validate()

    db = DB(cfg.db_path)
    llm = build_llm(cfg.llm_provider, cfg.llm_key, base_url=cfg.llm_base_url)
    selector_llm = (
        build_llm(cfg.selector_provider, cfg.key_for(cfg.selector_provider),
                  base_url=cfg.llm_base_url)
        if cfg.selector_provider else llm
    )
    log.info("Пишет: %s / %s | отбирает: %s / %s",
             llm.name, cfg.model_writer, selector_llm.name, cfg.model_selector)
    topics_meta = load_yaml("sources.yaml")["topics_meta"]
    generator = Generator(llm, topics_meta, selector_llm)

    session = AiohttpSession(proxy=cfg.proxy_url) if cfg.proxy_url else None
    if session:
        log.info("Telegram через прокси: %s", cfg.proxy_url.split("@")[-1])
    bot = Bot(
        cfg.bot_token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    pipeline = Pipeline(bot, db, generator)

    dp.include_router(router)

    scheduler = AsyncIOScheduler(timezone=cfg.tz)
    build_schedule(scheduler, pipeline)
    scheduler.start()

    me = await bot.get_me()
    log.info("Бот @%s запущен. Канал: %s", me.username, cfg.channel_id)
    await notify(
        bot,
        f"🟢 Агент запущен.\nСлоты: {', '.join(cfg.slots)} ({cfg.timezone})\n"
        f"Лимит: {cfg.max_posts_per_day} постов в день.\n"
        f"Модель: {cfg.model_writer} ({llm.name})\n/help — что я умею.",
    )

    # первый обход источников — через минуту после старта, чтобы не тормозить запуск
    scheduler.add_job(
        pipeline.refresh,
        "date",
        run_date=datetime.now(cfg.tz) + timedelta(minutes=1),
        id="initial_refresh",
    )

    try:
        await dp.start_polling(bot, db=db, pipeline=pipeline)
    finally:
        scheduler.shutdown(wait=False)
        await bot.session.close()
        db.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
