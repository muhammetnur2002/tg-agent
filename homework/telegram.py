"""Telegram entry points for the homework agent."""
from __future__ import annotations

import asyncio
import json
import re
import secrets
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, Filter
from aiogram.types import CallbackQuery, ChatMemberUpdated, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.llm import LLMError
from homework.agent import ADMINS, ASSIGNMENT_HINT, PROFILE_HINT, HomeworkAgent, profile_from_text, text_preview
from homework.nlp import Brief, claim_number

PRIVATE = F.chat.type == ChatType.PRIVATE
GROUP = F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP})
STUDY_STATES = {"tutor", "brief", "brief_confirm"}
DIALOG_STATES = STUDY_STATES | {"profile", "schedule", "schedule_confirm", "join_name", "join_code"}
FORMAT_NAMES = {
    "topic": "тема", "objective": "что именно сделать", "format": "формат сдачи",
    "priority": "главное требование",
}


def tools_for(format_name: str) -> str:
    if re.search(r"презентац|слайд|pptx|powerpoint", format_name, re.I):
        return (
            "Для презентации\n"
            "Бесплатный старт: Gamma (лимит AI-кредитов) — https://gamma.app/\n"
            "Для оформления вручную: Canva Free — https://www.canva.com/\n"
            "Платный вариант для AI-генерации: Gamma Plus. Проверьте экспорт в нужный формат."
        )
    if re.search(r"таблиц|excel|xlsx", format_name, re.I):
        return (
            "Для таблицы\nБесплатный старт: Gemini — https://gemini.google.com/ "
            "и Google Sheets — https://sheets.google.com/\n"
            "Платный вариант в Excel: Microsoft 365 Copilot — https://www.microsoft.com/microsoft-365/copilot"
        )
    return (
        "Для текста, доклада или плана\n"
        "Бесплатный старт: ChatGPT — https://chatgpt.com/ или Gemini — https://gemini.google.com/\n"
        "Платный вариант для более длинной работы: ChatGPT Plus — https://chatgpt.com/pricing/"
    )


def modes(task, number):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Разобраться вместе", callback_data=f"edu:tutor:{task}:{number}"),
        InlineKeyboardButton(text="Промпт и инструменты", callback_data=f"edu:brief:{task}:{number}"),
    ], [InlineKeyboardButton(text="Уже готово", callback_data=f"edu:done:{task}:{number}")]])


def confirmation(task, number, revision):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Требования верны", callback_data=f"edu:confirm:{task}:{number}:{revision}"),
    ]])


class ActiveDialog(Filter):
    def __init__(self, agent, editorial_admin):
        self.agent = agent
        self.editorial_admin = editorial_admin

    async def __call__(self, message: Message):
        if message.from_user is None or (message.text or "").startswith("/"):
            return False
        state, _ = self.agent.store.dialog(message.from_user.id)
        if state not in DIALOG_STATES:
            return False
        if state in STUDY_STATES and message.from_user.id == self.editorial_admin:
            return bool(message.reply_to_message and message.reply_to_message.from_user
                        and message.reply_to_message.from_user.id == message.bot.id)
        return True


def build_router(agent: HomeworkAgent, editorial_admin: int) -> Router:
    router = Router(name="homework")
    store = agent.store

    async def linked(message: Message) -> bool:
        return bool(store.one("SELECT 1 FROM edu_groups WHERE id=?", message.chat.id))

    async def answer(message, text, **kwargs):
        await message.answer(text, parse_mode=None, **kwargs)

    async def join(user, name, code):
        group = store.one("SELECT * FROM edu_groups WHERE code=?", code.strip().casefold())
        if not group or not await agent.member(group["id"], user):
            await agent.tell(user, "Не удалось подтвердить членство. Проверьте код и вступление в группу, затем отправьте код ещё раз.")
            return
        store.write(
            "INSERT INTO edu_students(chat,user,name) VALUES(?,?,?) "
            "ON CONFLICT(chat,user) DO UPDATE SET name=excluded.name",
            group["id"], user, name,
        )
        store.clear(user)
        await agent.tell(user, f"{name}, регистрация подтверждена. Свои задания можно открыть командой /edu_tasks.")

    @router.message(PRIVATE, Command("edu_help"))
    async def help_(message: Message):
        await answer(message, "/edu_join — регистрация студента, /edu_tasks — свои задания, "
                     "/edu_reply — ответ в режиме разбора. Владельцу: /edu_setup, "
                     "/edu_semester <код>, /edu_schedule <код>, /edu_confirm, /edu_fix <номер> <текст>, "
                     "/edu_assign <работа> <пункт> <Telegram ID>, /edu_due <работа> <дата время>. /edu_cancel завершает текущий диалог.")

    @router.message(PRIVATE, Command("edu_cancel"))
    async def cancel(message: Message):
        store.clear(message.from_user.id)
        await answer(message, "Диалог закрыт. Сохранённые задания и назначения доступны через /edu_tasks.")

    @router.message(PRIVATE, Command("edu_setup", "edu_semester", "edu_schedule"))
    async def setup(message: Message, command: CommandObject):
        user = message.from_user.id
        if user not in agent.owners:
            await answer(message, "Настройку может начать только допущенный владелец группы.")
            return
        if command.command == "edu_setup":
            store.set_dialog(user, "profile", {})
            await answer(message, PROFILE_HINT)
            return
        group = store.one("SELECT * FROM edu_groups WHERE code=? AND owner=?", (command.args or "").strip(), user)
        if not group or not await agent.member(group["id"], user, admin=True):
            await answer(message, "Группа не найдена или у вас больше нет прав администратора.")
            return
        if command.command == "edu_semester":
            store.set_dialog(user, "profile", {"chat": group["id"]})
            await answer(message, PROFILE_HINT)
            return
        period = agent.period(group["id"])
        if not period:
            await answer(message, "Нет активного семестра. Введите /edu_semester и код группы.")
            return
        store.set_dialog(user, "schedule", {
            "chat": group["id"], "profile": json.loads(period["profile"]), "period": period["id"],
        })
        await answer(message, "Пришлите новое полное расписание текущего семестра текстом или фото.")

    @router.message(PRIVATE, Command("edu_confirm"))
    async def confirm(message: Message):
        user = message.from_user.id
        state, data = store.dialog(user)
        if state != "schedule_confirm" or user not in agent.owners:
            await answer(message, "Сначала пришлите расписание учебной группы.")
            return
        try:
            await agent.confirm_schedule(user, data)
        except ValueError as exc:
            await answer(message, str(exc))

    @router.my_chat_member(GROUP, F.new_chat_member.status.in_(ADMINS))
    async def promoted(update: ChatMemberUpdated):
        try:
            await agent.bind(update.chat.id, update.from_user.id)
        except (ValueError, TelegramAPIError):
            await agent.tell(update.from_user.id, "Для привязки проверьте права и отправьте /edu_bind в группе.")

    @router.message(GROUP, Command("edu_bind"), F.from_user)
    async def bind(message: Message):
        try:
            if not await agent.bind(message.chat.id, message.from_user.id):
                await answer(message, "Сначала настройте профиль и подтвердите расписание в личке через /edu_setup.")
        except ValueError as exc:
            await answer(message, str(exc))

    @router.message(PRIVATE, Command("start", "edu_join"), F.from_user.id != editorial_admin)
    @router.message(PRIVATE, Command("start"), F.text.regexp(r"^/start(?:@\w+)?\s+edu_[0-9a-f]+$"))
    @router.message(PRIVATE, Command("edu_join"))
    async def register(message: Message, command: CommandObject):
        code = (command.args or "").strip().removeprefix("edu_")
        store.set_dialog(message.from_user.id, "join_name", {"code": code})
        await answer(message, "Как тебя зовут? Напиши имя. Затем я проверю код и членство в учебной группе.")

    @router.message(PRIVATE, Command("edu_fix"))
    async def fix(message: Message, command: CommandObject):
        number, _, text = (command.args or "").partition(" ")
        if not number.isdecimal() or len(number) > 15 or not text.strip():
            await answer(message, "Используйте /edu_fix <номер черновика> <полное условие, дисциплина и срок>.")
            return
        row = store.one("SELECT t.*,g.owner FROM edu_tasks t JOIN edu_groups g ON g.id=t.chat WHERE t.id=? AND t.status='draft'", int(number))
        if not row or row["owner"] != message.from_user.id or not await agent.member(row["chat"], row["owner"], admin=True):
            await answer(message, "Черновик не найден или у вас к нему нет доступа.")
            return
        try:
            await agent.open_task(row, text, forced=True)
        except (LLMError, TimeoutError, ValueError):
            await answer(message, "Обработка текста временно недоступна. Попробуйте ещё раз.")
        else:
            await answer(message, "Черновик проверен. Статус и уточнения опубликованы в группе.")

    @router.message(PRIVATE, Command("edu_assign"))
    async def assign(message: Message, command: CommandObject):
        fields = (command.args or "").split()
        if len(fields) != 3 or not all(field.isdecimal() and len(field) <= 15 for field in fields):
            await answer(message, "Формат: /edu_assign <номер работы> <номер пункта> <Telegram ID студента>.")
            return
        task_id, number, student = map(int, fields)
        task = store.one(
            "SELECT t.*,g.owner FROM edu_tasks t JOIN edu_groups g ON g.id=t.chat "
            "WHERE t.id=? AND t.status='open'", task_id,
        )
        user = message.from_user.id
        if not task or task["owner"] != user or not await agent.member(task["chat"], user, admin=True):
            await answer(message, "Задание не найдено или доступ запрещён.")
            return
        if not store.one("SELECT 1 FROM edu_students WHERE chat=? AND user=?", task["chat"], student) or not await agent.member(task["chat"], student):
            await answer(message, "Студент должен зарегистрироваться в этой группе.")
            return
        updated = store.write("UPDATE edu_parts SET assignee=? WHERE task=? AND number=?", student, task_id, number)
        if not updated.rowcount:
            await answer(message, "Такого пункта нет.")
            return
        store.write("DELETE FROM edu_sent WHERE chat=? AND recipient=? AND kind='assignment' AND day=?",
                    task["chat"], student, f"{task_id}:{number}")
        await agent.deliver_new(task["chat"], task_id, number, student)
        await answer(message, "Назначение обновлено. Студент получит свой пункт в личке.")

    @router.message(PRIVATE, Command("edu_due"))
    async def change_due(message: Message, command: CommandObject):
        task_id, _, value = (command.args or "").partition(" ")
        user = message.from_user.id
        if not task_id.isdecimal() or len(task_id) > 15:
            await answer(message, "Формат: /edu_due <номер работы> <ГГГГ-ММ-ДД ЧЧ:ММ>.")
            return
        row = store.one(
            "SELECT t.*,g.owner,p.profile FROM edu_tasks t JOIN edu_groups g ON g.id=t.chat "
            "JOIN edu_periods p ON p.id=t.period WHERE t.id=? AND t.status='open'", int(task_id),
        )
        if not row or row["owner"] != user or not await agent.member(row["chat"], user, admin=True):
            await answer(message, "Задание не найдено или доступ запрещён.")
            return
        zone = ZoneInfo(json.loads(row["profile"])["zone"])
        try:
            due = datetime.strptime(value.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=zone)
            if due <= datetime.now(timezone.utc):
                raise ValueError
        except ValueError:
            await answer(message, "Укажите будущий срок как ГГГГ-ММ-ДД ЧЧ:ММ в часовом поясе группы.")
            return
        store.write("UPDATE edu_tasks SET due=?,due_kind='explicit' WHERE id=?",
                    due.astimezone(timezone.utc).isoformat(), row["id"])
        await agent.tell(row["chat"], f"Новый срок для задания #{row['id']} ({row['subject']}): {due:%d.%m.%Y %H:%M}.")
        await answer(message, "Срок сохранён.")

    @router.message(PRIVATE, Command("edu_tasks"))
    async def tasks(message: Message):
        user = message.from_user.id
        items = []
        for membership in store.all("SELECT chat FROM edu_students WHERE user=?", user):
            chat = membership["chat"]
            if not await agent.member(chat, user):
                continue
            for part in store.all(
                "SELECT p.task,p.number FROM edu_parts p JOIN edu_tasks t ON t.id=p.task "
                "WHERE t.chat=? AND t.status='open' ORDER BY t.due DESC", chat,
            ):
                item = store.assigned(part["task"], part["number"], user)
                if item and not item["done"]:
                    items.append(item)
        if not items:
            await answer(message, "Открытых назначенных заданий нет. Если нужно, зарегистрируйтесь через /edu_join.")
            return
        rows = [
            [InlineKeyboardButton(text=text_preview(f"{item['subject']} · #{item['id']} №{item['number']}", 65),
                                  callback_data=f"edu:menu:{item['id']}:{item['number']}")]
            for item in items[:30]
        ]
        await answer(message, "Открытые задания:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

    @router.message(GROUP, F.from_user, F.text, linked)
    async def claim_or_text(message: Message):
        text = message.text.strip()
        if text.startswith("/") and not re.match(r"^/task(?:@\w+)?(?:\s|$)", text):
            return
        number = claim_number(text)
        if number is not None:
            await claim(message, number)
        elif text.startswith("/task") or ASSIGNMENT_HINT.search(text):
            await intake(message, forced=text.startswith("/task"))

    @router.message(GROUP, F.from_user, (F.photo | F.document), linked)
    async def photo(message: Message):
        if message.document and not (message.document.mime_type or "").startswith("image/"):
            return
        caption = (message.caption or "").strip()
        await intake(message, forced=bool(re.match(r"^/task(?:@\w+)?(?:\s|$)", caption)))

    async def intake(message, *, forced):
        chat = message.chat.id
        if not store.one("SELECT 1 FROM edu_groups WHERE id=?", chat):
            return
        period = agent.period(chat, message.date)
        if not period:
            if forced:
                await answer(message, "Нужно подтверждённое расписание активного семестра. Обратитесь к владельцу группы.")
            return
        original = message.reply_to_message if forced and message.reply_to_message else message
        source = original.message_id
        stored = store.one("SELECT * FROM edu_tasks WHERE chat=? AND source=?", chat, source)
        if stored and (stored["status"] != "draft" or not forced):
            return
        try:
            text = await agent.read_message(original)
            if original != message:
                text = f"{text}\n{message.text or message.caption or ''}"
            if not text:
                raise ValueError("Пришлите текст или фото задания.")
            if not forced and (original.photo or original.document) and not (
                ASSIGNMENT_HINT.search(text) or re.search(r"(?m)^\s*\d{1,2}[).]\s+", text)
            ):
                return
            row = stored or store.put_task(chat, period["id"], source, text, original.date.isoformat())
            await agent.open_task(row, text, forced=forced)
        except (LLMError, TimeoutError):
            if forced:
                await answer(message, "Распознавание временно недоступно. Ответьте /task на исходный пост, чтобы повторить.")
        except ValueError as exc:
            if forced or message.photo or message.document:
                await answer(message, f"Нужно уточнение: {text_preview(str(exc), 350)}")

    async def claim(message, number):
        chat, user = message.chat.id, message.from_user.id
        if not store.one("SELECT 1 FROM edu_groups WHERE id=?", chat):
            return
        if not store.one("SELECT 1 FROM edu_students WHERE chat=? AND user=?", chat, user):
            await answer(message, "Сначала зарегистрируйся в личке по ссылке из инструкции группы.")
            return
        reply = message.reply_to_message
        row = None
        if reply:
            row = store.one("SELECT * FROM edu_tasks WHERE chat=? AND source=? AND status='open'", chat, reply.message_id)
            if not row and reply.from_user and reply.from_user.id == message.bot.id:
                match = re.match(r"^Задание #(\d+) ·", reply.text or "")
                if match:
                    row = store.one("SELECT * FROM edu_tasks WHERE chat=? AND id=? AND status='open'", chat, int(match[1]))
        else:
            options = store.all(
                "SELECT t.* FROM edu_tasks t JOIN edu_parts p ON p.task=t.id "
                "WHERE t.chat=? AND t.status='open' AND t.due>=? AND p.number=? LIMIT 2",
                chat, datetime.now(timezone.utc).isoformat(), number,
            )
            row = options[0] if len(options) == 1 else None
        if not row:
            await answer(message, "Ответь «Я беру №…» на карточку конкретной работы или исходное задание.")
            return
        if not store.take(chat, row["id"], number, user):
            await answer(message, "Пункт уже занят или отсутствует. Выбери другой или попроси владельца изменить назначение.")
            return
        await answer(message, f"Записал пункт №{number} по дисциплине «{row['subject']}».")
        await agent.deliver_new(chat, row["id"], number, user)

    async def item_for(task, number, user):
        item = store.assigned(task, number, user)
        return item if item and not item["done"] and await agent.member(item["chat"], user) else None

    async def tutorial(user, item, data, text):
        period = store.one("SELECT profile FROM edu_periods WHERE id=?", item["period"])
        profile = json.loads(period["profile"])
        context = {key: profile[key] for key in ("university", "program", "course", "semester")}
        context["subject"] = item["subject"]
        history = data.get("history", [])
        result = await agent.nlp.tutor(item["text"], context, json.dumps(history, ensure_ascii=False), text)
        await agent.tell(user, result.response)
        if result.solved and text:
            store.mark_done(item["id"], item["number"], user)
            store.clear(user)
            await agent.tell(user, "Пункт решён. Личные напоминания по нему остановлены.")
        else:
            data["history"] = (history + [[text[:1800], result.response[:1800]]])[-5:]
            store.set_dialog(user, "tutor", data)

    @router.callback_query(F.data.regexp(r"^edu:(?:(?:menu|tutor|brief|done):\d{1,15}:\d{1,2}|confirm:\d{1,15}:\d{1,2}:[a-f0-9]{8})$"))
    async def choose(call: CallbackQuery):
        _, action, task, part, *revision = call.data.split(":")
        task, part = int(task), int(part)
        user = call.from_user.id
        if not call.message or call.message.chat.type != ChatType.PRIVATE:
            await call.answer("Открой личный чат с агентом.", show_alert=True)
            return
        item = await item_for(task, part, user)
        if not item:
            await call.answer("Этот пункт закрыт или недоступен.", show_alert=True)
            return
        await call.answer()
        lock = agent.dialog_locks.setdefault(user, asyncio.Lock())
        async with lock:
            try:
                if action == "menu":
                    await agent.tell(user, f"{item['subject']} · №{part}\n{text_preview(item['text'], 3500)}\nКак будем работать?",
                                     reply_markup=modes(task, part))
                elif action == "done":
                    store.mark_done(task, part, user)
                    state, data = store.dialog(user)
                    if data.get("task") == task and data.get("part") == part:
                        store.clear(user)
                    await agent.tell(user, "Пункт отмечен выполненным.")
                elif action == "tutor":
                    await tutorial(user, item, {"task": task, "part": part}, "")
                elif action == "brief":
                    store.set_dialog(user, "brief", {"task": task, "part": part, "brief": {}})
                    await agent.tell(user, f"По пункту №{part} ({item['subject']}) уточни тему, что именно "
                                     "нужно сделать, формат и самое важное требование преподавателя. "
                                     "Ответь на это сообщение или используй /edu_reply.")
                else:
                    state, data = store.dialog(user)
                    if (state != "brief_confirm" or data.get("task") != task or data.get("part") != part
                            or revision != [data.get("revision")]):
                        await agent.tell(user, "Эти требования устарели. Открой карточку задания снова.")
                        return
                    brief = Brief.model_validate(data["brief"])
                    if brief.complete:
                        await agent.tell(user, tools_for(brief.format), disable_web_page_preview=True)
                        prompt = agent.brief_prompt(item, brief)
                        for start in range(0, len(prompt), 3600):
                            await agent.tell(user, prompt[start:start + 3600])
                        await agent.tell(user, "Когда закончишь работу, отметь пункт готовым.",
                                         reply_markup=modes(task, part))
                        store.clear(user)
            except (LLMError, TimeoutError, ValueError):
                await agent.tell(user, "Обработка временно недоступна. Повтори действие позже.")

    @router.message(PRIVATE, Command("edu_reply"))
    async def explicit_reply(message: Message, command: CommandObject):
        await dialogue(message, command.args)

    @router.message(PRIVATE, ActiveDialog(agent, editorial_admin))
    async def natural_reply(message: Message):
        await dialogue(message)

    async def dialogue(message, override=None):
        user = message.from_user.id
        lock = agent.dialog_locks.setdefault(user, asyncio.Lock())
        async with lock:
            state, data = store.dialog(user)
            text = (override or message.text or message.caption or "").strip()
            try:
                if state == "profile" and user in agent.owners:
                    data["profile"] = profile_from_text(text)
                    store.set_dialog(user, "schedule", data)
                    await answer(message, "Расписание на указанный семестр обязательно. "
                                 "Пришлите текст или фото с дисциплинами, днями, временем и чередованием недель.")
                elif state in {"schedule", "schedule_confirm"} and user in agent.owners:
                    content = await agent.read_message(message) if override is None else text
                    if not content:
                        raise ValueError("Пришлите расписание текстом или как фото.")
                    schedule = await agent.nlp.schedule(content)
                    if schedule.questions:
                        await answer(message, "Уточните и пришлите полное расписание ещё раз:\n" + "\n".join(schedule.questions))
                        return
                    data["schedule"] = [lesson.model_dump(mode="json") for lesson in schedule.lessons]
                    store.set_dialog(user, "schedule_confirm", data)
                    weekdays = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
                    parity = {"all": "", "odd": " (нечётные недели)", "even": " (чётные недели)"}
                    lines = [f"{weekdays[item.weekday - 1]} {item.at:%H:%M} {item.subject}{parity[item.weeks]}"
                             for item in schedule.lessons]
                    profile = data["profile"]
                    overview = (f"{profile['name']}: {profile['course']}-й курс, {profile['semester']}-й семестр\n"
                                f"{profile['start']} — {profile['end']} · {profile['zone']}\n" + "\n".join(lines))
                    for start in range(0, len(overview), 3800):
                        await answer(message, overview[start:start + 3800])
                    await answer(message, "Проверьте расписание и нажмите /edu_confirm. Для правок пришлите полную замену.")
                elif state == "join_name":
                    if not text or len(text) > 100:
                        raise ValueError("Напиши имя длиной до 100 символов.")
                    store.set_dialog(user, "join_code", {"name": text})
                    if data.get("code"):
                        await join(user, text, data["code"])
                    else:
                        await answer(message, "Теперь введи код учебной группы из инструкции.")
                elif state == "join_code":
                    await join(user, data["name"], text)
                elif state in STUDY_STATES:
                    item = await item_for(data["task"], data["part"], user)
                    if not item:
                        store.clear(user)
                        await answer(message, "Пункт больше недоступен. Проверь /edu_tasks.")
                        return
                    if not text or text.startswith("/"):
                        raise ValueError("Напиши ответ текстом после /edu_reply.")
                    if state == "tutor":
                        await tutorial(user, item, data, text[:3500])
                        return
                    brief = await agent.nlp.brief(item["text"], data.get("brief", {}), text[:3500])
                    data["brief"] = brief.model_dump(mode="json")
                    if brief.complete:
                        data["revision"] = secrets.token_hex(4)
                        store.set_dialog(user, "brief_confirm", data)
                        preview = "\n".join(f"{label.capitalize()}: {getattr(brief, key)}"
                                            for key, label in FORMAT_NAMES.items())
                        for start in range(0, len(preview), 3600):
                            await answer(message, preview[start:start + 3600])
                        await answer(message, "Проверь требования. Подтверди их кнопкой или напиши исправления.",
                                     reply_markup=confirmation(item["id"], item["number"], data["revision"]))
                    else:
                        store.set_dialog(user, "brief", data)
                        fields = [label for key, label in FORMAT_NAMES.items() if not getattr(brief, key)]
                        await answer(message, "Осталось уточнить: " + ", ".join(fields) + ".")
                else:
                    await answer(message, "Сначала выбери задание через /edu_tasks.")
            except (LLMError, TimeoutError):
                await answer(message, "Обработка временно недоступна. Текущий шаг сохранён, попробуйте позже.")
            except ValueError as exc:
                await answer(message, text_preview(str(exc), 350))

    @router.message(PRIVATE, F.text.regexp(r"(?i)^да(?:[,.! ]+давай(?:\s+разбираться)?)?[!. ]*$"), F.reply_to_message)
    async def yes(message: Message):
        reply = message.reply_to_message
        if not reply.from_user or reply.from_user.id != message.bot.id or not reply.reply_markup:
            return
        buttons = [button for row in reply.reply_markup.inline_keyboard for button in row
                   if button.callback_data and button.callback_data.startswith("edu:menu:")]
        if len(buttons) != 1:
            await answer(message, "Выбери нужный пункт кнопкой под напоминанием.")
            return
        _, _, task, number = buttons[0].callback_data.split(":")
        item = await item_for(int(task), int(number), message.from_user.id)
        if item:
            await answer(message, f"{item['subject']} · №{number}. Как будем работать?",
                         reply_markup=modes(int(task), int(number)))

    return router
