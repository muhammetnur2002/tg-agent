"""Telegram slash menu for the homework agent."""
import logging

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    BotCommand, BotCommandScopeAllChatAdministrators, BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats, BotCommandScopeChat,
)

log = logging.getLogger(__name__)

PRIVATE = (
    ("start", "Открыть главное меню"),
    ("edu_join", "Вступить в учебную группу по коду"),
    ("edu_tasks", "Посмотреть свои задания"),
    ("plan", "Открыть личный план на день"),
    ("plan_add", "Добавить дело и проверить пересечение с парами"),
    ("plan_remove", "Удалить дело по номеру из личного плана"),
    ("edu_reply", "Отправить ответ в режиме разбора"),
    ("edu_help", "Узнать, как пользоваться учебным агентом"),
    ("edu_cancel", "Закрыть текущий диалог"),
    ("edu_terms", "Открыть пользовательское соглашение"),
    ("edu_privacy", "Узнать, как обрабатываются данные"),
)

OWNER = (
    ("edu_groups", "Открыть свои привязанные группы"),
    ("edu_setup", "Настроить и привязать учебную группу"),
    ("edu_schedule", "Обновить расписание группы"),
    ("edu_semester", "Добавить новый семестр"),
    ("edu_confirm", "Подтвердить расписание"),
    ("edu_fix", "Уточнить условие черновика задания"),
    ("edu_assign", "Назначить студенту пункт задания"),
    ("edu_due", "Изменить срок сдачи задания"),
)

GROUP = (
    ("task", "Добавить задание текстом или фото"),
    ("edu_tasks", "Посмотреть задания группы и сроки сдачи"),
)
BIND = ("edu_bind", "Завершить привязку учебной группы")


async def register_commands(bot: Bot, owners: set[int], *, editorial_admin: int = 0) -> None:
    scopes = [
        (BotCommandScopeAllPrivateChats(), PRIVATE),
        (BotCommandScopeAllGroupChats(), GROUP),
        (BotCommandScopeAllChatAdministrators(), (*GROUP, BIND)),
    ]
    for owner in sorted(owners):
        private = PRIVATE
        if owner == editorial_admin:
            private = (("start", "Открыть меню агента канала"), *PRIVATE[1:])
        scopes.append((BotCommandScopeChat(chat_id=owner), (*private, *OWNER)))

    updated = 0
    for scope, commands in scopes:
        try:
            await bot.set_my_commands(
                [BotCommand(command=name, description=hint) for name, hint in commands],
                scope=scope,
            )
        except TelegramAPIError as exc:
            log.warning("Не удалось обновить команды Telegram (%s): %s", scope.type, type(exc).__name__)
        else:
            updated += 1
    log.info("Подсказки команд Telegram обновлены для %d из %d областей.", updated, len(scopes))
