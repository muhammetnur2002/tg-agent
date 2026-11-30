"""Точка входа: бот премодерации + планировщик публикаций.

Запуск:  python main.py
"""
from __future__ import annotations

import asyncio
import logging
import os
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
from homework.agent import HomeworkAgent
from homework.commands import register_commands
from homework.nlp import HomeworkNLP
from homework.planner import PersonalPlanner, build_router as build_planner_router
from homework.store import HomeworkStore
from homework.telegram import build_router as build_homework_router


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


def enabled(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    value = value.strip().lower()
    if value in {"1", "true", "yes"}:
        return True
    if value in {"", "0", "false", "no"}:
        return False
    raise ValueError(f"{name} должен быть true или false.")


async def main() -> None:
    setup_logging()
    homework_enabled = enabled("HOMEWORK_ENABLED")
    editorial_enabled = enabled("EDITORIAL_ENABLED", default=not homework_enabled)
    if not homework_enabled and not editorial_enabled:
        raise ValueError("Включите HOMEWORK_ENABLED или EDITORIAL_ENABLED.")
    if editorial_enabled:
        cfg.validate()
    else:
        cfg.check_proxy()

    owners: set[int] = set()
    daily_limit = 0
    homework_provider = ""
    homework_key = ""
    homework_model = ""
    if homework_enabled:
        if not cfg.bot_token:
            raise ValueError("Для учебного агента нужен BOT_TOKEN.")
        homework_provider = os.getenv("HOMEWORK_LLM_PROVIDER", "openrouter").strip().lower()
        if homework_provider == "openrouter":
            homework_key = cfg.openrouter_key
            if not homework_key:
                raise ValueError("Для учебного режима OpenRouter нужен OPENROUTER_API_KEY.")
            homework_model = "openrouter/free"
        elif homework_provider == "yandex":
            homework_key = cfg.yandex_key
            if not homework_key or not cfg.yandex_folder:
                raise ValueError("Для учебного режима YandexGPT нужны YANDEX_API_KEY и YANDEX_FOLDER_ID.")
            homework_model = f"gpt://{cfg.yandex_folder}/yandexgpt-lite/latest"
        else:
            raise ValueError("HOMEWORK_LLM_PROVIDER должен быть openrouter или yandex.")
        owners = {int(user.strip()) for user in os.getenv("HOMEWORK_OWNER_IDS", "").split(",")
                  if user.strip()}
        if cfg.admin_id:
            owners.add(cfg.admin_id)
        if not owners or any(owner < 1 for owner in owners):
            raise ValueError("Укажите положительные Telegram ID в ADMIN_ID или HOMEWORK_OWNER_IDS.")
        daily_limit = int(os.getenv("HOMEWORK_DAILY_REQUEST_LIMIT", "45"))
        if daily_limit < 1:
            raise ValueError("HOMEWORK_DAILY_REQUEST_LIMIT должен быть положительным числом.")

    session = AiohttpSession(proxy=cfg.proxy_url) if cfg.proxy_url else None
    if session:
        log.info("Telegram через прокси: %s", cfg.proxy_url.split("@")[-1])
    bot = Bot(
        cfg.bot_token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    scheduler = AsyncIOScheduler(timezone=cfg.tz)
    homework_store = None
    db = None
    polling_data = {}
    try:
        if homework_enabled:
            webhook = await bot.get_webhook_info()
            if webhook.url:
                raise RuntimeError(
                    "Для этого токена установлен Telegram webhook. Остановите прежний "
                    "Telegram Trigger или удалите webhook на стороне владельца перед включением polling."
                )
            homework_store = HomeworkStore(cfg.db_path)
            homework_llm = build_llm(homework_provider, homework_key)
            homework = HomeworkAgent(
                bot, homework_store,
                HomeworkNLP(homework_llm, homework_model, lambda: homework_store.reserve_model_request(daily_limit)),
                owners, os.getenv("HOMEWORK_OCR_LANGUAGES", "rus+eng"),
            )
            planner = PersonalPlanner(homework, cfg.tz)
            dp.include_router(build_planner_router(planner))
            dp.include_router(build_homework_router(homework, cfg.admin_id if editorial_enabled else 0))
            log.info("Провайдер учебного агента: %s", homework_provider)
            scheduler.add_job(
                homework.remind, IntervalTrigger(minutes=2), id="homework_remind",
                coalesce=True, max_instances=1, next_run_time=datetime.now(cfg.tz),
            )
            scheduler.add_job(
                planner.remind, IntervalTrigger(minutes=1), id="personal_remind",
                coalesce=True, max_instances=1, next_run_time=datetime.now(cfg.tz),
            )
        if editorial_enabled:
            db = DB(cfg.db_path)
            llm = build_llm(cfg.llm_provider, cfg.llm_key, base_url=cfg.llm_base_url)
            selector_llm = (
                build_llm(cfg.selector_provider, cfg.key_for(cfg.selector_provider), base_url=cfg.llm_base_url)
                if cfg.selector_provider else llm
            )
            log.info("Пишет: %s / %s | отбирает: %s / %s",
                     llm.name, cfg.model_writer, selector_llm.name, cfg.model_selector)
            generator = Generator(llm, load_yaml("sources.yaml")["topics_meta"], selector_llm)
            pipeline = Pipeline(bot, db, generator)
            dp.include_router(router)
            build_schedule(scheduler, pipeline)
            polling_data = {"db": db, "pipeline": pipeline}
            scheduler.add_job(
                pipeline.refresh, "date", run_date=datetime.now(cfg.tz) + timedelta(minutes=1),
                id="initial_refresh",
            )

        me = await bot.get_me()
        if homework_enabled:
            await register_commands(bot, owners, editorial_admin=cfg.admin_id if editorial_enabled else 0)
        log.info("Бот @%s запущен. Учебный режим: %s, редакционный режим: %s.",
                 me.username, homework_enabled, editorial_enabled)
        if editorial_enabled:
            await notify(
                bot,
                f"🟢 Агент запущен.\nСлоты: {', '.join(cfg.slots)} ({cfg.timezone})\n"
                f"Лимит: {cfg.max_posts_per_day} постов в день.\n"
                f"Модель: {cfg.model_writer} ({llm.name})\n/help — что я умею.",
            )
        scheduler.start()
        await dp.start_polling(bot, close_bot_session=False, **polling_data)
    finally:
        if scheduler.running:
            scheduler.shutdown(wait=False)
            await asyncio.sleep(0)
        if homework_store is not None:
            homework_store.close()
        await bot.session.close()
        if db is not None:
            db.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
