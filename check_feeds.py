"""Проверка живости RSS-источников.

Запуск:  python check_feeds.py
Выводит по каждому фиду: статус, количество записей, дату свежей публикации.
Мёртвые фиды помечаются [DEAD] — их можно убрать из sources.yaml.
"""
from __future__ import annotations

import sys
import time

import feedparser
import httpx
import yaml

from config import cfg
from core.fetcher import HEADERS


def check(url: str) -> tuple[bool, str]:
    try:
        r = httpx.get(url, headers=HEADERS, timeout=20, follow_redirects=True,
                      proxy=cfg.proxy_url or None)
        if r.status_code != 200:
            return False, f"HTTP {r.status_code}"
        d = feedparser.parse(r.content)
        if not d.entries:
            return False, "0 записей"
        last = ""
        entry = d.entries[0]
        for key in ("published_parsed", "updated_parsed"):
            if getattr(entry, key, None):
                last = time.strftime("%d.%m.%Y", getattr(entry, key))
                break
        return True, f"{len(d.entries):>3} записей, свежая: {last or 'без даты'}"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {str(exc)[:60]}"


def main() -> int:
    with open("sources.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    feeds = cfg.get("feeds")
    if not feeds:
        print("В sources.yaml нет секции feeds — проверь файл.")
        return 1

    # группируем вывод по рубрикам, чтобы было видно, где пусто
    by_topic: dict[str, list[dict]] = {}
    for src in feeds:
        for topic in src.get("topics") or ["прочее"]:
            by_topic.setdefault(topic, []).append(src)

    titles = cfg.get("topics_meta", {})
    dead: list[str] = []
    checked: dict[str, tuple[bool, str]] = {}

    for topic, items in by_topic.items():
        print(f"\n=== {titles.get(topic, {}).get('title', topic)} ===")
        for src in items:
            url = src["url"]
            if url not in checked:
                checked[url] = check(url)
            alive, info = checked[url]
            if not alive and src["name"] not in dead:
                dead.append(src["name"])
            print(f"{'  OK  ' if alive else '[DEAD]'} {src['name']:<26} {info}")

    print(f"\nВсего источников: {len(checked)}, из них не отвечают: {len(dead)}")
    if dead:
        print("Не работают: " + ", ".join(dead))
        print("Убери их из sources.yaml или найди новый адрес фида на сайте.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
