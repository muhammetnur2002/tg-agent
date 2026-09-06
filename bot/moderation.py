"""Отправка черновика администратору на премодерацию."""
from __future__ import annotations

import logging

from aiogram import Bot

from bot.keyboards import moderation_kb
from config import cfg
from core.textutil import md_to_html

log = logging.getLogger(__name__)

KIND_LABEL = {"news": "новость", "pain": "полезное", "personal": "личное"}


def header(post) -> str:
    import json

    kind = KIND_LABEL.get(post["kind"], post["kind"])
    parts = [f"<b>Черновик #{post['id']}</b> · {kind}"]
    if post["topic"]:
        parts.append(post["topic"])
    if post["language"] == "en":
        parts.append("🇬🇧 EN")
    if post["score"]:
        parts.append(f"score {post['score']}")
    line = " · ".join(parts)
    meta = json.loads(post["meta"] or "{}")
    warning = meta.get("note") or meta.get("warning") or ""
    if warning.startswith("⚠️"):
        line += f"\n<b>{warning}</b>"

    if post["source_name"]:
        src = post["source_name"]
        if post["source_url"]:
            src = f'<a href="{post["source_url"]}">{src}</a>'
        line += f"\nИсточник: {src}"
    return line


async def send_for_moderation(bot: Bot, db, post_id: int) -> None:
    post = db.get_post(post_id)
    if not post:
        return

    body = md_to_html(post["text"])
    card = f"{header(post)}\n\n———\n\n{body}"
    kb = moderation_kb(post_id)

    msg = None
    photo = post["photo_file_id"] or post["photo_url"]
    if photo and len(card) <= 1024:
        try:
            msg = await bot.send_photo(cfg.admin_id, photo, caption=card, reply_markup=kb)
        except Exception as exc:  # noqa: BLE001
            log.warning("Фото в модерацию не ушло (%s), отправляю текстом", exc)

    is_photo = msg is not None
    if msg is None:
        msg = await bot.send_message(
            cfg.admin_id, card[:4096], reply_markup=kb, disable_web_page_preview=True
        )

    db.update_post(post_id, mod_msg_id=msg.message_id, mod_is_photo=int(is_photo))


async def notify(bot: Bot, text: str) -> None:
    try:
        await bot.send_message(cfg.admin_id, text, disable_web_page_preview=True)
    except Exception as exc:  # noqa: BLE001
        if "can't initiate conversation" in str(exc):
            me = await bot.get_me()
            log.error(
                "\n"
                "  ┌─────────────────────────────────────────────────────────────┐\n"
                "  │  Бот не может написать тебе первым — так устроен Telegram.  │\n"
                "  │                                                             │\n"
                "  │  Открой @%-18s и нажми «Начать» (/start).      │\n"
                "  │  После этого он сможет присылать черновики на утверждение.  │\n"
                "  │  Перезапускать агента не нужно.                             │\n"
                "  └─────────────────────────────────────────────────────────────┘",
                me.username,
            )
        else:
            log.error("Не смог уведомить админа: %s", exc)
