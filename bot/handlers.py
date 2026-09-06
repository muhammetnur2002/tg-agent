"""Хендлеры бота: премодерация, личные посты, команды управления."""
from __future__ import annotations

import json
import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from bot.keyboards import cancel_kb, moderation_kb
from bot.moderation import header
from config import cfg
from core.db import DB
from core.pipeline import Pipeline
from core.textutil import md_to_html, preview

log = logging.getLogger(__name__)
router = Router()
router.message.filter(F.from_user.id == cfg.admin_id)
router.callback_query.filter(F.from_user.id == cfg.admin_id)

HELP = """<b>Агент канала</b>

Я сам собираю новости по IT, маркетингу/PR, HR и кофе, пишу посты своими словами
и присылаю их сюда на утверждение. Ты жмёшь кнопку — пост уходит в канал.

<b>Личный пост.</b> Просто пришли мне фото с подписью или текстом:
«сдал зачёт по PR, готовился ночь» — я разверну это в небольшой рассказ.

<b>Команды</b>
/status — что в очереди и сколько вышло сегодня
/now — подготовить пост прямо сейчас
/news — то же, но обязательно новость
/pain [рубрика] — полезный пост-разбор (it, marketing, hr, coffee)
/fetch — обойти RSS немедленно
/queue — показать одобренные посты в очереди
/stats — статистика за неделю
/addpain рубрика | текст боли — добавить тему в банк
/skip — снять с очереди ближайший одобренный пост
"""


class Edit(StatesGroup):
    waiting_feedback = State()


# ------------------------------------------------------------------ команды

@router.message(CommandStart())
@router.message(Command("help"))
async def cmd_start(message: Message) -> None:
    await message.answer(HELP)


@router.message(Command("status"))
async def cmd_status(message: Message, db: DB, pipeline: Pipeline) -> None:
    text = (
        f"Опубликовано сегодня: <b>{db.published_today(cfg.tz)}</b> из {cfg.max_posts_per_day}\n"
        f"Ждут решения: <b>{db.count_status('pending')}</b>\n"
        f"Одобрено и ждёт слота: <b>{db.count_status('approved')}</b>\n"
        f"Кандидатов-новостей в памяти: <b>{len(pipeline.candidates)}</b>\n\n"
        f"Слоты публикации ({cfg.timezone}): {', '.join(cfg.slots)}"
    )
    await message.answer(text)


@router.message(Command("now"))
async def cmd_now(message: Message, pipeline: Pipeline) -> None:
    await message.answer("Готовлю пост…")
    await pipeline.prepare_slot(slot_index=-1)


@router.message(Command("news"))
async def cmd_news(message: Message, pipeline: Pipeline) -> None:
    await message.answer("Ищу новость…")
    if not pipeline.candidates:
        await pipeline.refresh()
    item = pipeline.take_candidate()
    if not item:
        await message.answer("Свежих подходящих новостей сейчас нет.")
        return
    await pipeline.make_news_post(item)


@router.message(Command("pain"))
async def cmd_pain(message: Message, pipeline: Pipeline) -> None:
    parts = (message.text or "").split()
    topic = parts[1] if len(parts) > 1 else None
    if topic and topic not in pipeline.pains:
        await message.answer(f"Не знаю рубрику «{topic}». Доступны: "
                             + ", ".join(pipeline.pains))
        return
    await message.answer("Пишу разбор…")
    await pipeline.make_pain_post(topic)


@router.message(Command("fetch"))
async def cmd_fetch(message: Message, pipeline: Pipeline) -> None:
    await message.answer("Обхожу источники…")
    await pipeline.refresh()
    await message.answer(f"Готово. Кандидатов в очереди: {len(pipeline.candidates)}")


@router.message(Command("queue"))
async def cmd_queue(message: Message, db: DB) -> None:
    rows = db._all(  # noqa: SLF001
        "SELECT * FROM posts WHERE status = 'approved' ORDER BY score DESC, id ASC LIMIT 10"
    )
    if not rows:
        await message.answer("Очередь пуста.")
        return
    lines = [f"#{r['id']} · {r['kind']} · {r['topic']} — {preview(r['text'], 70)}" for r in rows]
    await message.answer("<b>В очереди:</b>\n\n" + "\n\n".join(lines))


@router.message(Command("stats"))
async def cmd_stats(message: Message, db: DB) -> None:
    counts = db.topic_counts(days=7)
    total = sum(counts.values())
    if not total:
        await message.answer("За неделю ещё ничего не вышло.")
        return
    lines = [f"{topic}: {n} ({n / total:.0%})" for topic, n in sorted(counts.items(),
                                                                     key=lambda x: -x[1])]
    await message.answer(f"<b>За 7 дней: {total} постов</b>\n" + "\n".join(lines))


@router.message(Command("addpain"))
async def cmd_addpain(message: Message, db: DB, pipeline: Pipeline) -> None:
    body = (message.text or "").partition(" ")[2]
    if "|" not in body:
        await message.answer("Формат: /addpain hr | Кандидат пропал перед выходом на работу")
        return
    topic, _, pain = body.partition("|")
    topic, pain = topic.strip(), pain.strip()
    if topic not in pipeline.pains:
        await message.answer("Рубрики: " + ", ".join(pipeline.pains))
        return
    db.add_pain(topic, pain)
    await message.answer(f"Добавил в банк «{topic}»: {pain}")


@router.message(Command("skip"))
async def cmd_skip(message: Message, db: DB) -> None:
    post = db.next_approved()
    if not post:
        await message.answer("В очереди пусто.")
        return
    db.update_post(post["id"], status="rejected")
    await message.answer(f"Снял с очереди #{post['id']}.")


# ------------------------------------------------------------------ правка

@router.message(Edit.waiting_feedback)
async def got_feedback(message: Message, state: FSMContext, db: DB, pipeline: Pipeline) -> None:
    data = await state.get_data()
    post_id = int(data.get("post_id", 0))
    await state.clear()
    feedback = (message.text or message.caption or "").strip()
    if not feedback:
        await message.answer("Пустая правка — оставил как было.")
        return
    await message.answer("Переписываю…")
    text = await pipeline.apply_feedback(post_id, feedback)
    if not text:
        await message.answer("Не получилось переписать, попробуй ещё раз.")
        return
    await _refresh_card(message.bot, db, post_id)


# ------------------------------------------------------------------ личный пост

@router.message((F.photo | F.text) & ~F.text.startswith("/"))
async def personal_note(message: Message, pipeline: Pipeline) -> None:
    note = (message.caption or message.text or "").strip()
    photo_id = message.photo[-1].file_id if message.photo else None
    if not note and not photo_id:
        return
    if not note:
        await message.answer("Напиши пару слов к фото — что это было, я разверну в пост.")
        return
    await message.answer("Пишу пост…")
    await pipeline.make_personal_post(note, photo_id)


# ------------------------------------------------------------------ кнопки

async def _refresh_card(bot, db: DB, post_id: int) -> None:
    """Перерисовываем карточку черновика после правки."""
    post = db.get_post(post_id)
    if not post or not post["mod_msg_id"]:
        return
    card = f"{header(post)}\n\n———\n\n{md_to_html(post['text'])}"
    try:
        if post["mod_is_photo"]:
            await bot.edit_message_caption(
                chat_id=cfg.admin_id,
                message_id=post["mod_msg_id"],
                caption=card[:1024],
                reply_markup=moderation_kb(post_id),
            )
        else:
            await bot.edit_message_text(
                chat_id=cfg.admin_id,
                message_id=post["mod_msg_id"],
                text=card[:4096],
                reply_markup=moderation_kb(post_id),
                disable_web_page_preview=True,
            )
    except TelegramBadRequest as exc:
        log.warning("Не смог обновить карточку #%s: %s", post_id, exc)


async def _finish_card(bot, db: DB, post_id: int, verdict: str) -> None:
    post = db.get_post(post_id)
    if not post or not post["mod_msg_id"]:
        return
    card = f"{header(post)}\n{verdict}\n\n———\n\n{md_to_html(post['text'])}"
    try:
        if post["mod_is_photo"]:
            await bot.edit_message_caption(
                chat_id=cfg.admin_id, message_id=post["mod_msg_id"],
                caption=card[:1024], reply_markup=None,
            )
        else:
            await bot.edit_message_text(
                chat_id=cfg.admin_id, message_id=post["mod_msg_id"],
                text=card[:4096], reply_markup=None, disable_web_page_preview=True,
            )
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("approve:"))
async def cb_approve(call: CallbackQuery, db: DB) -> None:
    post_id = int(call.data.split(":")[1])
    db.update_post(post_id, status="approved")
    await call.answer("В очереди — выйдет в ближайший слот")
    await _finish_card(call.bot, db, post_id, "✅ <i>одобрено, ждёт слота</i>")


@router.callback_query(F.data.startswith("now:"))
async def cb_now(call: CallbackQuery, db: DB, pipeline: Pipeline) -> None:
    post_id = int(call.data.split(":")[1])
    await call.answer("Публикую…")
    ok = await pipeline.publish(post_id)
    await _finish_card(
        call.bot, db, post_id,
        "🚀 <i>опубликовано</i>" if ok else "⚠️ <i>не удалось опубликовать</i>",
    )


@router.callback_query(F.data.startswith("reject:"))
async def cb_reject(call: CallbackQuery, db: DB) -> None:
    post_id = int(call.data.split(":")[1])
    db.update_post(post_id, status="rejected")
    await call.answer("Отклонено")
    await _finish_card(call.bot, db, post_id, "🗑 <i>отклонено</i>")


@router.callback_query(F.data.startswith("regen:"))
async def cb_regen(call: CallbackQuery, db: DB, pipeline: Pipeline) -> None:
    post_id = int(call.data.split(":")[1])
    await call.answer("Пишу другой вариант…")
    text = await pipeline.regenerate(post_id)
    if not text:
        await call.message.answer("Не получилось перегенерировать.")
        return
    await _refresh_card(call.bot, db, post_id)


@router.callback_query(F.data.startswith("edit:"))
async def cb_edit(call: CallbackQuery, state: FSMContext) -> None:
    post_id = int(call.data.split(":")[1])
    await state.set_state(Edit.waiting_feedback)
    await state.update_data(post_id=post_id)
    await call.answer()
    await call.message.answer(
        f"Что поправить в #{post_id}? Напиши одним сообщением "
        "(например: «короче в два раза и убери последний абзац»).",
        reply_markup=cancel_kb(post_id),
    )


@router.callback_query(F.data.startswith("cancel_edit:"))
async def cb_cancel_edit(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await call.answer("Отменил")
    try:
        await call.message.delete()
    except TelegramBadRequest:
        pass
