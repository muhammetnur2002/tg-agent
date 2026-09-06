"""Инлайн-кнопки премодерации."""
from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder


def moderation_kb(post_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="✅ В очередь", callback_data=f"approve:{post_id}"),
        InlineKeyboardButton(text="⚡️ Сразу", callback_data=f"now:{post_id}"),
    )
    kb.row(
        InlineKeyboardButton(text="🔄 Другой вариант", callback_data=f"regen:{post_id}"),
        InlineKeyboardButton(text="✏️ Правка", callback_data=f"edit:{post_id}"),
    )
    kb.row(InlineKeyboardButton(text="🗑 Отклонить", callback_data=f"reject:{post_id}"))
    return kb.as_markup()


def cancel_kb(post_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="Отмена", callback_data=f"cancel_edit:{post_id}"))
    return kb.as_markup()
