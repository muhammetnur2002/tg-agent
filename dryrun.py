"""Прогон без Telegram: собрать новости, отобрать и написать один пост в консоль.

Нужен только ключ LLM в .env (ANTHROPIC_API_KEY или OPENROUTER_API_KEY —
смотря что стоит в LLM_PROVIDER). Полезно, чтобы покрутить промпты
и посмотреть, что агент будет писать, до подключения канала.

Запуск:  python dryrun.py
"""
from __future__ import annotations

import asyncio
import logging

from config import cfg, load_yaml
from core.db import DB
from core.fetcher import fetch_all, filter_fresh
from core.generator import Generator
from core.llm import build_llm

logging.basicConfig(level=logging.INFO, format="%(levelname)-7s %(name)s: %(message)s")


async def main() -> None:
    llm = build_llm(cfg.llm_provider, cfg.llm_key, base_url=cfg.llm_base_url)
    selector_llm = (
        build_llm(cfg.selector_provider, cfg.key_for(cfg.selector_provider),
                  base_url=cfg.llm_base_url)
        if cfg.selector_provider else llm
    )
    print(f"Пишет: {llm.name} / {cfg.model_writer}")
    print(f"Отбирает: {selector_llm.name} / {cfg.model_selector}")

    sources = load_yaml("sources.yaml")
    db = DB(cfg.db_path)
    gen = Generator(llm, sources["topics_meta"], selector_llm)

    print("\n1) Собираю RSS…")
    raw = await fetch_all(sources["feeds"])
    print(f"   всего записей: {len(raw)}")

    fresh = filter_fresh(raw, db, sources["topic_keywords"], max_age_hours=cfg.max_age_hours)
    print(f"   свежих и непохожих: {len(fresh)}")
    if not fresh:
        print("Нечего обрабатывать. Проверь фиды: python check_feeds.py")
        return

    print("\n2) Отбираю новости моделью…")
    chosen = await gen.select(fresh[: cfg.select_batch], max_items=5)
    for item in chosen:
        flag = " 🔥" if item.hot else ""
        print(f"   [{item.score}] {item.topic}{flag} — {item.title}")
        print(f"        угол: {item.angle}")
    if not chosen:
        print("Модель ничего не отобрала.")
        return

    print("\n3) Пишу пост по лучшей новости…\n")
    text = await gen.news_post(chosen[0], language="ru")
    print("─" * 60)
    print(text)
    print("─" * 60)
    print(f"\nдлина: {len(text)} символов\n")

    print("4) Пишу полезный пост-разбор…\n")
    pains = load_yaml("pains.yaml")
    topic = "hr"
    pain = db.pick_pain(topic, pains[topic])
    text2 = await gen.pain_post(topic, pain)
    print("─" * 60)
    print(text2)
    print("─" * 60)


if __name__ == "__main__":
    asyncio.run(main())
