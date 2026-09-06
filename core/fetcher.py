"""Сбор новостей из RSS: загрузка, очистка, дедупликация, черновое определение рубрики."""
from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from time import mktime
from urllib.parse import urlparse, urlunparse

import feedparser
import httpx

from config import cfg

log = logging.getLogger(__name__)

# Часть сайтов (например Perfect Daily Grind) отдаёт 403 роботам,
# поэтому представляемся обычным браузером.
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept": "application/rss+xml, application/xml, text/xml, */*"}
TRACKING_PARAMS = ("utm_", "yclid", "gclid", "fbclid", "from=", "ref=")


@dataclass
class NewsItem:
    title: str
    url: str
    summary: str
    source: str
    lang: str
    weight: float
    topics: list[str]
    published: datetime | None = None
    image: str | None = None
    url_hash: str = ""
    title_norm: str = ""
    # заполняется после отбора моделью
    score: int = 0
    topic: str = ""
    angle: str = ""
    hot: bool = False
    meta: dict = field(default_factory=dict)


# ---------------------------------------------------------------- утилиты

def normalize_url(url: str) -> str:
    """Убираем utm-метки и якоря, чтобы одна и та же статья не считалась двумя."""
    try:
        p = urlparse(url)
    except ValueError:
        return url
    query = "&".join(
        part
        for part in p.query.split("&")
        if part and not any(part.lower().startswith(t) for t in TRACKING_PARAMS)
    )
    return urlunparse((p.scheme, p.netloc.lower(), p.path.rstrip("/"), "", query, ""))


def url_hash(url: str) -> str:
    return hashlib.sha1(normalize_url(url).encode("utf-8")).hexdigest()


def norm_title(title: str) -> str:
    t = html.unescape(title or "").lower()
    t = re.sub(r"[^\w\s]", " ", t, flags=re.UNICODE)
    return re.sub(r"\s+", " ", t).strip()


def strip_html(raw: str, limit: int = 1500) -> str:
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", raw or "", flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def similar(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def extract_image(entry) -> str | None:
    for key in ("media_content", "media_thumbnail"):
        media = getattr(entry, key, None)
        if media and isinstance(media, list) and media[0].get("url"):
            return media[0]["url"]
    for enc in getattr(entry, "enclosures", []) or []:
        if str(enc.get("type", "")).startswith("image"):
            return enc.get("href")
    body = ""
    if getattr(entry, "content", None):
        body = entry.content[0].get("value", "")
    body = body or getattr(entry, "summary", "")
    match = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', body or "")
    return match.group(1) if match else None


def entry_datetime(entry) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        parsed = getattr(entry, key, None)
        if parsed:
            return datetime.fromtimestamp(mktime(parsed), tz=timezone.utc)
    return None


def guess_topics(text: str, keywords: dict[str, list[str]]) -> list[str]:
    """Черновая рубрикация по ключевым словам — до обращения к модели."""
    low = text.lower()
    hits: list[tuple[str, int]] = []
    for topic, words in keywords.items():
        n = sum(1 for w in words if w.lower() in low)
        if n:
            hits.append((topic, n))
    hits.sort(key=lambda x: -x[1])
    return [t for t, _ in hits]


# ---------------------------------------------------------------- загрузка

async def fetch_feed(client: httpx.AsyncClient, src: dict) -> list[NewsItem]:
    try:
        r = await client.get(src["url"], headers=HEADERS, follow_redirects=True)
        r.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        log.warning("Фид «%s» недоступен: %s", src["name"], exc)
        return []

    parsed = await asyncio.to_thread(feedparser.parse, r.content)
    items: list[NewsItem] = []
    for entry in parsed.entries[:30]:
        title = html.unescape(getattr(entry, "title", "") or "").strip()
        link = getattr(entry, "link", "") or ""
        if not title or not link:
            continue
        summary = strip_html(
            getattr(entry, "summary", "")
            or (entry.content[0].get("value", "") if getattr(entry, "content", None) else "")
        )
        items.append(
            NewsItem(
                title=title,
                url=link,
                summary=summary,
                source=src["name"],
                lang=src.get("lang", "ru"),
                weight=float(src.get("weight", 1.0)),
                topics=list(src.get("topics", [])),
                published=entry_datetime(entry),
                image=extract_image(entry),
                url_hash=url_hash(link),
                title_norm=norm_title(title),
            )
        )
    log.info("Фид «%s»: %s записей", src["name"], len(items))
    return items


async def fetch_all(feeds: list[dict], *, concurrency: int = 6) -> list[NewsItem]:
    sem = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(timeout=30, proxy=cfg.proxy_url or None) as client:

        async def one(src: dict) -> list[NewsItem]:
            async with sem:
                return await fetch_feed(client, src)

        results = await asyncio.gather(*(one(s) for s in feeds), return_exceptions=True)

    items: list[NewsItem] = []
    for res in results:
        if isinstance(res, Exception):
            log.warning("Ошибка при сборе фида: %s", res)
            continue
        items.extend(res)
    return items


def filter_fresh(
    items: list[NewsItem],
    db,
    keywords: dict[str, list[str]],
    *,
    max_age_hours: int = 36,
    similarity_threshold: float = 0.72,
) -> list[NewsItem]:
    """Отсекаем старое, уже виденное и похожее на уже виденное."""
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=max_age_hours)
    known_titles = db.recent_titles()
    fresh: list[NewsItem] = []
    batch_titles: list[str] = []

    for item in items:
        if item.published and item.published < cutoff:
            continue
        if db.is_seen(item.url_hash):
            continue
        if len(item.title_norm) < 12:
            continue
        if any(similar(item.title_norm, t) > similarity_threshold for t in known_titles):
            continue
        if any(similar(item.title_norm, t) > similarity_threshold for t in batch_titles):
            continue

        # черновая рубрика: подсказка фида + ключевые слова из текста
        guessed = guess_topics(f"{item.title} {item.summary}", keywords)
        merged = [t for t in guessed if t in item.topics] or guessed or item.topics
        if not merged:
            continue
        item.topics = merged

        batch_titles.append(item.title_norm)
        fresh.append(item)

    fresh.sort(key=lambda i: (i.weight, i.published or now), reverse=True)
    log.info("Свежих и непохожих новостей: %s из %s", len(fresh), len(items))
    return fresh
