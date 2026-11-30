"""Telegram entry points for the homework agent."""
from __future__ import annotations

import asyncio
import json
import re
import secrets

import httpx
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject, Filter
from aiogram.types import (
    CallbackQuery, ChatMemberUpdated, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup,
    KeyboardButton, KeyboardButtonRequestChat, Message, ReplyKeyboardMarkup, ReplyKeyboardRemove, ReplyParameters,
)

from core.llm import LLMError
from homework.agent import ADMINS, ASSIGNMENT_HINT, HomeworkAgent, discipline_options, profile_from_text, text_preview
from homework.nlp import Assignment, Brief, NLPResponseError, Part, claim_number, photo_parts, photo_sections, week_parity
from homework.privacy import AGREEMENT_VERSION, PRIVACY, TERMS
from homework.schedule_knitu import is_knitu, is_knitu_group_url, load_schedule as load_knitu_schedule
from homework.schedule_web import date_in_text, fetch_timetable, group_in_text, search_timetable, timetable_excerpt

PRIVATE = F.chat.type == ChatType.PRIVATE
GROUP = F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP})
STUDY_STATES = {"tutor", "brief", "brief_confirm"}
DIALOG_STATES = STUDY_STATES | {"profile", "profile_steps", "group_target", "schedule", "schedule_confirm", "group_code", "join_name", "join_identity", "join_code"}
FORMAT_NAMES = {
    "topic": "тема", "objective": "что именно сделать", "format": "формат сдачи",
    "priority": "главное требование",
}
TASK_TABS = {"upcoming": "Срок ещё не прошёл", "past": "Срок прошёл", "undated": "Без срока"}
TASK_PAGE_SIZE = 8


def profile_matches(user, value):
    identifier = re.fullmatch(r"(?:tg://user\?id=)?([0-9]{1,16})", value, re.I)
    if identifier:
        return int(identifier[1]) == user.id
    username = re.fullmatch(r"(?:@|(?:https?://)?t\.me/)([A-Za-z0-9_]{3,32})/?", value, re.I)
    return bool(username and user.username and username[1].casefold() == user.username.casefold())


PROFILE_STEPS = (
    ("Как называется ваш вуз? Например: ВШЭ.", ()),
    ("Какая специальность или направление? Например: Маркетинг.", ()),
    ("Как называется ваша группа в вузе? Напишите учебный код группы, например М-31.", ()),
    ("На каком вы курсе? Напишите число.", ()),
    ("Какой сейчас семестр? Напишите номер, например 5.", ()),
    ("Когда начался семестр? Напишите дату ГГГГ-ММ-ДД.", ()),
    ("Когда закончится семестр? Напишите дату ГГГГ-ММ-ДД.", ()),
    ("Выберите часовой пояс или напишите свой в формате Europe/Moscow.",
     (("Москва (UTC+3)", "Europe/Moscow"), ("Ашхабад (UTC+5)", "Asia/Ashgabat"))),
    ("Во сколько отправлять дневную сводку? Выберите время или введите ЧЧ:ММ.",
     (("09:00", "09:00"), ("18:00", "18:00"))),
    ("Если в задании нет срока, как поступить?",
     (("Уточнить у владельца", "уточнять"), ("Считать сроком следующую пару", "к паре"))),
)
SCHEDULE_REQUEST = (
    "Нужно расписание на этот семестр. Бот может поискать его по вузу и коду группы. "
    "Также можно прислать публичную ссылку, текст или скриншот с дисциплинами, днями и временем."
)


def buttons(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=value) for label, value in row]
        for row in rows
    ])


def schedule_keyboard():
    return buttons((("Найти расписание в интернете", "edu:home:find"),),
                   (("Проверить код группы в вузе", "edu:home:groupcode"),))


def schedule_review_keyboard():
    return buttons((("Подтвердить расписание", "edu:home:confirm"),),
                   (("Неверная группа в вузе", "edu:home:groupcode"),
                    ("Пришлю скриншот", "edu:home:photo")))


def schedule_preview(schedule, profile, tomorrow):
    days = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
    labels = {"odd": "Нечётная неделя", "even": "Чётная неделя"}
    start, end = (date.fromisoformat(profile[field]) for field in ("start", "end"))
    schedule_start = max(start, schedule.valid_from or start)
    schedule_end = min(end, schedule.valid_until or end)
    parity = week_parity(tomorrow, start, schedule.week_reference, schedule.reference_parity)
    alternating = any(lesson.weeks != "all" for lesson in schedule.lessons)
    ordered = sorted(schedule.lessons, key=lambda item: (item.weekday, item.at, item.subject))

    def line(lesson):
        when = f"{lesson.at:%H:%M}" + (f"–{lesson.ends_at:%H:%M}" if lesson.ends_at else "")
        details = " · ".join(filter(None, (lesson.kind, lesson.room, lesson.teacher)))
        return f"{days[lesson.weekday - 1]} {when} — {lesson.subject}" + (f" · {details}" if details else "")

    tomorrow_label = f"Завтра, {tomorrow:%d.%m.%Y}" + (f" · {labels[parity].lower()}" if alternating else "")
    if not start <= tomorrow <= end:
        tomorrow_lines = ["Дата за пределами этого семестра."]
    elif not schedule_start <= tomorrow <= schedule_end:
        tomorrow_lines = ["Источник не покрывает эту дату."]
    else:
        tomorrow_lines = [line(item) for item in ordered
                          if item.weekday == tomorrow.isoweekday() and item.weeks in ("all", parity)]
        tomorrow_lines = tomorrow_lines or ["Занятий в расписании нет."]
    lines = [
        f"{profile['university']}, группа {profile['name']} · {profile['course']}-й курс, {profile['semester']}-й семестр",
        f"Семестр: {start:%d.%m.%Y} — {end:%d.%m.%Y} · {profile['zone']}",
        "",
        tomorrow_label,
        *tomorrow_lines,
    ]
    if schedule.valid_from or schedule.valid_until:
        source_start = schedule.valid_from.strftime("%d.%m.%Y") if schedule.valid_from else "не указано"
        source_end = schedule.valid_until.strftime("%d.%m.%Y") if schedule.valid_until else "не указано"
        lines.append(f"Срок действия в источнике: {source_start} — {source_end}.")
    if alternating:
        anchor = schedule.week_reference or start
        label = labels[schedule.reference_parity or "odd"].lower()
        qualifier = "Указано в источнике" if schedule.week_reference else "Принято для проверки"
        lines.append(f"{qualifier}: неделя с датой {anchor:%d.%m.%Y} — {label}. Проверьте это.")
        for week, name in labels.items():
            lines.extend(("", name, *([line(item) for item in ordered if item.weeks in ("all", week)]
                                       or ["Занятий нет."])))
    else:
        lines.extend(("", "Расписание одинаковое каждую неделю", *(line(item) for item in ordered)))
    return "\n".join(lines)


def profile_input(step, text, answers):
    if not text or "|" in text or len(text) > 150:
        raise ValueError("Напишите ответ длиной до 150 символов.")
    if step in (3, 4):
        low, high = (1, 12) if step == 3 else (1, 24)
        if not text.isdecimal() or not low <= int(text) <= high:
            raise ValueError(f"Введите число от {low} до {high}.")
    elif step in (5, 6):
        try:
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
                raise ValueError
            day = date.fromisoformat(text)
        except ValueError:
            raise ValueError("Введите дату в формате ГГГГ-ММ-ДД, например 2026-09-01.") from None
        if step == 6 and not 0 <= (day - date.fromisoformat(answers[5])).days <= 366:
            raise ValueError("Конец семестра должен быть после начала или в тот же день, в пределах года.")
    elif step == 7:
        try:
            ZoneInfo(text)
        except (ValueError, KeyError):
            raise ValueError("Выберите часовой пояс кнопкой или введите, например, Europe/Moscow.") from None
    elif step == 8 and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", text):
        raise ValueError("Введите время в формате ЧЧ:ММ, например 09:00.")
    elif step == 9 and text not in {"уточнять", "к паре"}:
        raise ValueError("Выберите правило кнопкой или напишите «уточнять» либо «к паре».")


def menu_markup(owner, can_resume, has_groups=False):
    rows = [
        (("Вступить в группу", "edu:home:join"), ("Мои задания", "edu:home:tasks")),
        (("Личный план", "plan:open"),),
        (("Пользовательское соглашение", "edu:home:terms"), ("Конфиденциальность", "edu:home:privacy")),
    ]
    if owner or has_groups:
        rows.insert(0, (("Мои группы", "edu:groups:list:0"),))
    if owner:
        rows.insert(0, (("Настроить учебную группу", "edu:home:setup"),))
        if can_resume:
            rows.insert(0, (("Продолжить настройку", "edu:home:resume"),))
    return buttons(*rows)


def json_format_declined(text):
    return bool(re.search(r"\b(?:без|не|вместо)\s+(?:(?:в\s+)?формат[ае]?\s+)?json\b", text, re.I))


def json_format_requested(text):
    return bool(re.search(r"\bjson\b", text, re.I) and not json_format_declined(text))


def screenshot_format(text):
    return bool(re.search(r"\b(?:скрин\w*|снимок экрана)\b", text, re.I))


def tools_for(format_name: str) -> str:
    if screenshot_format(format_name):
        return ("Для скриншота открой исходную карточку на официальном сайте и захвати видимые поля. "
                "Если сведения на разных вкладках, сделай несколько снимков. "
                "Можно использовать встроенный инструмент снимков экрана телефона или компьютера.")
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
        return await message.answer(text, parse_mode=None, **kwargs)

    async def require_agreement(user, action, *, code=""):
        if store.agreed(user, AGREEMENT_VERSION):
            return True
        store.set_dialog(user, "agreement", {"action": action, "code": code, "version": AGREEMENT_VERSION})
        await agent.tell(
            user, "Перед настройкой или регистрацией прочитайте правила и уведомление о конфиденциальности. "
            "Чтобы продолжить, подтвердите согласие.",
            reply_markup=buttons(
                (("Пользовательское соглашение", "edu:home:terms"), ("Конфиденциальность", "edu:home:privacy")),
                (("Прочитал и согласен", "edu:home:accept"),),
            ),
        )
        return False

    def group_profile(group):
        active = agent.period(group["id"])
        periods = store.period_rows(group["id"]) if active is None else []
        period = active or (periods[0] if periods else None)
        return period, json.loads(period["profile"]) if period else {}, bool(active)

    async def show_owned_groups(user, page=0):
        size = 10
        groups = store.owned_groups(user, limit=size + 1, offset=page * size)
        if not groups:
            await agent.tell(user, "На этой странице нет привязанных вами групп." if page else
                             "Вы ещё не привязали учебную группу.")
            return
        rows = []
        for group in groups[:size]:
            _, profile, _ = group_profile(group)
            name = text_preview(f"{profile.get('name', 'Учебная группа')} · {profile.get('university', '')}", 64)
            rows.append(((name, f"edu:groups:open:{group['id']}"),))
        navigation = []
        if page:
            navigation.append(("← Назад", f"edu:groups:list:{page-1}"))
        if len(groups) > size:
            navigation.append(("Дальше →", f"edu:groups:list:{page+1}"))
        if navigation:
            rows.append(tuple(navigation))
        await agent.tell(user, "Группы, которые вы привязали:", reply_markup=buttons(*rows))

    async def show_owned_group(user, group):
        period, profile, active = group_profile(group)
        chat = group["id"]
        lines = [f"{profile.get('name', 'Учебная группа')} · {profile.get('university', '')}",
                 f"Код для подключения студентов: {group['code']}"]
        if period:
            label = "Активный семестр" if active else "Сохранённый семестр"
            start = date.fromisoformat(period["start"]).strftime("%d.%m.%Y")
            end = date.fromisoformat(period["end"]).strftime("%d.%m.%Y")
            lines.append(f"{label}: {profile['semester']} · {profile['course']}-й курс · {start}–{end}")
            lines.append("Расписание сохранено.")
        await agent.tell(user, "\n".join(lines), reply_markup=buttons(
            (("Обновить расписание", f"edu:groups:schedule:{chat}"),),
            (("Добавить новый семестр", f"edu:groups:semester:{chat}"),),
            (("← Мои группы", "edu:groups:list:0"),),
        ))

    async def edit_owned_group(user, group, action):
        if user not in agent.owners or not group or not await agent.member(group["id"], user, admin=True):
            await agent.tell(user, "Группа не найдена или у вас больше нет прав администратора.")
            return
        chat = group["id"]
        if action == "semester":
            await begin_profile(user, {"chat": chat})
            return
        period = agent.period(chat)
        if not period:
            await agent.tell(user, "Сейчас нет активного семестра. Добавьте новый семестр.",
                             reply_markup=buttons((("Добавить новый семестр", f"edu:groups:semester:{chat}"),)))
            return
        store.set_dialog(user, "schedule", {
            "chat": chat, "profile": json.loads(period["profile"]), "period": period["id"],
        })
        await agent.tell(user, "Пришлите новое полное расписание текущего семестра или запустите поиск.",
                         reply_markup=schedule_keyboard())

    @router.callback_query(F.data.regexp(r"^edu:groups:(?:list:\d{1,5}|(?:open|schedule|semester):-\d{1,18})$"))
    async def owner_groups_click(call: CallbackQuery):
        if not call.message or call.message.chat.type != ChatType.PRIVATE:
            await call.answer("Откройте личный чат с ботом.", show_alert=True)
            return
        user = call.from_user.id
        _, _, action, number = call.data.split(":")
        if action == "list":
            if user not in agent.owners and not store.owned_groups(user, limit=1, offset=0):
                await call.answer("У вас нет привязанных групп.", show_alert=True)
                return
            await call.answer()
            await show_owned_groups(user, int(number))
            return
        group = store.owned_group(int(number), user)
        if not group:
            await call.answer("Эта группа недоступна.", show_alert=True)
            return
        await call.answer()
        if action == "open":
            await show_owned_group(user, group)
        else:
            async with agent.dialog_locks.setdefault(user, asyncio.Lock()):
                await edit_owned_group(user, group, action)

    async def ask_profile_step(user, answers):
        step = len(answers)
        prompt, options = PROFILE_STEPS[step]
        markup = buttons(tuple(
            (label, f"edu:profile:{step}:{index}") for index, (label, _) in enumerate(options)
        )) if options else None
        await agent.tell(user, f"Шаг {step + 1} из {len(PROFILE_STEPS)}. {prompt}", reply_markup=markup)

    async def ask_group_target(user, data):
        data.setdefault("request_id", secrets.randbelow(2**31 - 1) + 1)
        store.set_dialog(user, "group_target", data)
        keyboard = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(
                text="Выбрать группу в Telegram",
                request_chat=KeyboardButtonRequestChat(
                    request_id=data["request_id"], chat_is_channel=False, request_title=True,
                ),
            )]],
            resize_keyboard=True,
            one_time_keyboard=True,
        )
        await agent.tell(user, "В какой Telegram-группе будет работать агент? Пришлите публичную "
                         "ссылку, например https://t.me/groupgentbiai, или выберите группу кнопкой. "
                         "Для закрытой группы используйте кнопку выбора.", reply_markup=keyboard)

    async def choose_group_target(user, data, message, text):
        shared = message.chat_shared
        if shared is not None:
            if shared.request_id != data.get("request_id") or shared.chat_id >= 0:
                raise ValueError("Это запрос из другого шага. Выберите группу текущей кнопкой.")
            target_id = shared.chat_id
            label = shared.title or "выбранная Telegram-группа"
        else:
            public = re.fullmatch(r"(?:@|(?:https?://)?t\.me/)([A-Za-z][A-Za-z0-9_]{3,31})/?", text, re.I)
            if not public:
                raise ValueError("Пришлите публичную ссылку t.me/имягруппы или выберите группу кнопкой.")
            try:
                chat = await agent.bot.get_chat("@" + public[1])
            except TelegramAPIError:
                raise ValueError("Telegram не открыл эту группу по ссылке. Выберите её кнопкой.") from None
            if chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
                raise ValueError("По ссылке должна быть учебная группа Telegram.")
            target_id = chat.id
            label = "@" + (chat.username or public[1])
        linked_group = store.one("SELECT owner FROM edu_groups WHERE id=?", target_id)
        if linked_group:
            if linked_group["owner"] != user:
                raise ValueError("Этот чат уже привязан.")
            await agent.tell(user, "Эта группа уже привязана. Открываю её настройки.",
                             reply_markup=ReplyKeyboardRemove())
            await show_owned_group(user, store.owned_group(target_id, user))
            return
        data["target_chat"] = target_id
        data.pop("request_id", None)
        await agent.tell(user, f"Группа выбрана: {label}.", reply_markup=ReplyKeyboardRemove())
        if data.get("schedule"):
            await finish_binding_step(user, data)
        else:
            store.set_dialog(user, "schedule", data)
            await agent.tell(user, SCHEDULE_REQUEST, reply_markup=schedule_keyboard())

    async def finish_binding_step(user, data):
        if "chat" not in data and "target_chat" not in data:
            await ask_group_target(user, data)
            return
        await agent.confirm_schedule(user, data)

    async def advance_profile(user, data, text):
        answers = data.get("answers", [])
        if not answers and text.count("|") == 9:
            data["profile"] = profile_from_text(text)
        else:
            profile_input(len(answers), text, answers)
            answers = [*answers, text]
            if len(answers) < len(PROFILE_STEPS):
                data["answers"] = answers
                store.set_dialog(user, "profile_steps", data)
                await ask_profile_step(user, answers)
                return
            data["profile"] = profile_from_text(" | ".join(answers))
        data.pop("answers", None)
        if "chat" in data:
            store.set_dialog(user, "schedule", data)
            await agent.tell(user, SCHEDULE_REQUEST, reply_markup=schedule_keyboard())
        else:
            await ask_group_target(user, data)

    async def begin_profile(user, data=None):
        if not data and not await require_agreement(user, "setup"):
            return
        store.set_dialog(user, "profile_steps", data or {})
        await ask_profile_step(user, [])

    async def finish_schedule(user):
        state, data = store.dialog(user)
        if state != "schedule_confirm" or user not in agent.owners:
            await agent.tell(user, "Сначала пришлите расписание учебной группы.")
            return
        try:
            await finish_binding_step(user, data)
        except ValueError as exc:
            await agent.tell(user, str(exc))

    async def preview_timetable(user, data, text=None, source=None, dates_match=False, *, schedule=None):
        profile = data["profile"]
        data.pop("schedule", None)
        store.set_dialog(user, "schedule", data)
        try:
            if schedule is None:
                schedule = await agent.nlp.schedule(
                    text, group=profile["name"], semester=f"{profile['start']} — {profile['end']}"
                )
        except NLPResponseError:
            await agent.tell(user, "Не удалось надёжно прочитать расписание. Группа и текущий шаг "
                             "сохранены. Пришлите более чёткий скриншот или напишите занятия текстом, "
                             "например: «Вторник 09:00 — Химия, ауд. 101».",
                             reply_markup=schedule_keyboard())
            return
        if schedule.questions:
            await agent.tell(user, "Уточните и пришлите полное расписание ещё раз:\n" + "\n".join(schedule.questions))
            return
        if ((schedule.valid_from and schedule.valid_from.isoformat() > profile["end"]) or
            (schedule.valid_until and schedule.valid_until.isoformat() < profile["start"])):
            await agent.tell(user, "Даты в источнике не покрывают указанный семестр. Проверьте код "
                             "группы, пришлите актуальное расписание или заново укажите даты семестра.",
                             reply_markup=schedule_keyboard())
            return
        profile["schedule_from"] = schedule.valid_from.isoformat() if schedule.valid_from else profile["start"]
        profile["schedule_until"] = schedule.valid_until.isoformat() if schedule.valid_until else profile["end"]
        if schedule.week_reference is not None:
            profile["week_reference"] = schedule.week_reference.isoformat()
            profile["reference_parity"] = schedule.reference_parity
        else:
            profile.pop("week_reference", None)
            profile.pop("reference_parity", None)
        if source:
            profile["schedule_source"] = source
        else:
            profile.pop("schedule_source", None)
        data["schedule"] = [lesson.model_dump(mode="json") for lesson in schedule.lessons]
        store.set_dialog(user, "schedule_confirm", data)
        tomorrow = datetime.now(ZoneInfo(profile["zone"])).date() + timedelta(days=1)
        preview = schedule_preview(schedule, profile, tomorrow)
        if source:
            evidence = ("Обе даты семестра найдены в источнике." if dates_match
                        else "Код группы совпал. Обе даты семестра подтвердить по источнику не удалось. "
                             "Проверьте указанный период перед подтверждением.")
            preview = f"Источник расписания: {source}\n{evidence}\n\n" + preview
        for offset in range(0, len(preview), 3600):
            await agent.tell(user, preview[offset:offset + 3600], disable_web_page_preview=True)
        await agent.tell(user, "Проверьте расписание, код группы и даты семестра, затем подтвердите.",
                         reply_markup=schedule_review_keyboard())

    async def lookup_timetable(user, data):
        await agent.tell(user, "Ищу расписание по вузу, коду группы и датам семестра…")
        if is_knitu(data["profile"]):
            try:
                link, schedule = await asyncio.wait_for(load_knitu_schedule(data["profile"]), timeout=32)
                await preview_timetable(user, data, source=link, schedule=schedule)
                return
            except (httpx.HTTPError, OSError, TimeoutError, ValueError):
                pass
        try:
            result = await asyncio.wait_for(search_timetable(data["profile"]), timeout=30)
            if result:
                if is_knitu_group_url(result[0]):
                    link, schedule = await asyncio.wait_for(
                        load_knitu_schedule(data["profile"], source=result[0]), timeout=25
                    )
                    await preview_timetable(user, data, source=link, schedule=schedule)
                else:
                    await preview_timetable(user, data, result[1], source=result[0], dates_match=result[2])
                return
        except (httpx.HTTPError, OSError, LLMError, TimeoutError, ValueError):
            pass
        profile = data["profile"]
        await agent.tell(user, f"Не нашёл открытое расписание для группы {profile['name']} ({profile['university']}). "
                         "Код группы в вузе сохранён. Пришлите ссылку прямо на таблицу, PDF или скриншот "
                         "из личного кабинета. Если код группы в вузе другой, исправьте его кнопкой.",
                         reply_markup=schedule_keyboard())

    async def ask_student_name(user, code=""):
        if not await require_agreement(user, "join", code=code):
            return
        store.set_dialog(user, "join_name", {"code": code})
        await agent.tell(user, "Как к тебе обращаться? Напиши имя для общения с ботом.")

    async def ask_student_identity(user, data):
        store.set_dialog(user, "join_identity", data)
        await agent.tell(
            user,
            "Теперь подтверди Telegram-профиль, с которого ты состоишь в учебной группе. "
            "Отправь свой @ник, ссылку t.me/имя или числовой Telegram ID. "
            "Можно взять профиль прямо из этого чата кнопкой.",
            reply_markup=buttons((("Использовать мой Telegram-профиль", "edu:home:identity"),)),
        )

    async def confirm_student_identity(user, data):
        data["identity_verified"] = True
        store.set_dialog(user, "join_code", data)
        if data.get("code"):
            await join(user, data["name"], data["code"])
        else:
            await agent.tell(user, "Профиль подтверждён. Теперь введи код учебной группы из её инструкции.")

    @router.callback_query(F.data.regexp(r"^edu:(?:home:(?:setup|resume|join|identity|tasks|terms|privacy|accept|confirm|find|groupcode|photo)|profile:[789]:[01])$"))
    async def menu_click(call: CallbackQuery):
        if not call.message or call.message.chat.type != ChatType.PRIVATE:
            await call.answer("Откройте личный чат с ботом.", show_alert=True)
            return
        user = call.from_user.id
        _, category, action, *index = call.data.split(":")
        if action not in {"join", "identity", "tasks", "terms", "privacy", "accept"} and user not in agent.owners:
            await call.answer("Настройка доступна владельцу.", show_alert=True)
            return
        await call.answer()
        async with agent.dialog_locks.setdefault(user, asyncio.Lock()):
            state, data = store.dialog(user)
            if action in {"terms", "privacy"}:
                await agent.tell(user, TERMS if action == "terms" else PRIVACY)
            elif action == "accept":
                if state != "agreement" or data.get("version") != AGREEMENT_VERSION:
                    await agent.tell(user, "Откройте регистрацию или настройку через /start.")
                    return
                if data["action"] == "setup" and user not in agent.owners:
                    await agent.tell(user, "Настройка доступна владельцу.")
                    return
                store.record_agreement(user, AGREEMENT_VERSION)
                if data["action"] == "setup":
                    await begin_profile(user)
                else:
                    await ask_student_name(user, data.get("code", ""))
            elif category == "profile":
                step = int(action)
                if state == "profile_steps" and len(data.get("answers", [])) == step:
                    await advance_profile(user, data, PROFILE_STEPS[step][1][int(index[0])][1])
                else:
                    await agent.tell(user, "Это кнопка из предыдущего шага. Продолжите настройку через /start.")
            elif action == "setup":
                if state == "profile_steps":
                    await ask_profile_step(user, data.get("answers", []))
                else:
                    await begin_profile(user)
            elif action == "resume":
                if state == "profile_steps":
                    await ask_profile_step(user, data.get("answers", []))
                elif state == "group_target":
                    await ask_group_target(user, data)
                elif state in {"schedule", "schedule_confirm"}:
                    await agent.tell(user, SCHEDULE_REQUEST, reply_markup=(
                        schedule_review_keyboard() if state == "schedule_confirm" else schedule_keyboard()
                    ))
                elif state == "group_code":
                    await agent.tell(user, "Введите правильный код группы в вузе, например М-31.")
                elif state == "bind":
                    if "target_chat" not in data:
                        await ask_group_target(user, data)
                    else:
                        await agent.tell(user, "Добавьте бота администратором выбранной группы и отправьте там /edu_bind.")
                else:
                    await begin_profile(user)
            elif action == "confirm":
                await finish_schedule(user)
            elif action in {"find", "groupcode", "photo"}:
                if state not in {"schedule", "schedule_confirm", "group_code"} or "profile" not in data:
                    await agent.tell(user, "Откройте текущую настройку через /start.")
                    return
                data.pop("schedule", None)
                if action == "groupcode":
                    store.set_dialog(user, "group_code", data)
                    await agent.tell(user, "Какой правильный код группы в вузе? Например: М-31.")
                else:
                    store.set_dialog(user, "schedule", data)
                    if action == "find":
                        await lookup_timetable(user, data)
                    else:
                        await agent.tell(user, "Пришлите скриншот расписания. Если есть чётная и нечётная недели, "
                                         "пришлите их одним изображением или добавьте обе таблицы текстом.")
            elif action == "join":
                await ask_student_name(user)
            elif action == "identity":
                if state == "join_identity":
                    await confirm_student_identity(user, data)
                else:
                    await agent.tell(user, "Открой текущий шаг регистрации через /edu_join.")
            else:
                await show_tasks(user)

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

    @router.message(PRIVATE, Command("edu_privacy", "edu_terms"))
    async def legal(message: Message, command: CommandObject):
        await answer(message, PRIVACY if command.command == "edu_privacy" else TERMS)

    @router.message(PRIVATE, Command("edu_groups"))
    async def groups(message: Message):
        await show_owned_groups(message.from_user.id)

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
            state, data = store.dialog(user)
            if state == "profile_steps":
                await ask_profile_step(user, data.get("answers", []))
            else:
                await begin_profile(user)
            return
        group = store.one("SELECT * FROM edu_groups WHERE code=? AND owner=?", (command.args or "").strip(), user)
        await edit_owned_group(user, group, "semester" if command.command == "edu_semester" else "schedule")

    @router.message(PRIVATE, Command("edu_confirm"))
    async def confirm(message: Message):
        user = message.from_user.id
        async with agent.dialog_locks.setdefault(user, asyncio.Lock()):
            await finish_schedule(user)

    @router.my_chat_member(GROUP, F.new_chat_member.status.in_(ADMINS))
    async def promoted(update: ChatMemberUpdated):
        state, data = store.dialog(update.from_user.id)
        if state != "bind" or data.get("target_chat") != update.chat.id:
            return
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
        user = message.from_user.id
        code = (command.args or "").strip().removeprefix("edu_")
        if command.command == "start" and not code:
            state, _ = store.dialog(user)
            await answer(message, "Учебный агент. Что хотите сделать?", reply_markup=menu_markup(
                user in agent.owners, state in {"profile_steps", "group_target", "schedule", "schedule_confirm", "group_code", "bind"},
                bool(store.owned_groups(user, limit=1, offset=0)),
            ))
        else:
            await ask_student_name(user, code)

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
            published = await agent.open_task(row, text, forced=True)
        except (LLMError, TimeoutError, ValueError):
            await answer(message, "Обработка текста временно недоступна. Попробуйте ещё раз.")
        else:
            if published:
                await answer(message, "Уточнённое задание опубликовано в группе.")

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
        await show_tasks(message.from_user.id)

    @router.message(GROUP, Command("edu_tasks"), linked)
    async def group_tasks(message: Message):
        text, markup = task_list(store.group_tasks(message.chat.id), "upcoming", 0, chat=message.chat)
        await answer(message, text, reply_markup=markup)

    async def personal_tasks(user):
        chats = [row["chat"] for row in store.all("SELECT chat FROM edu_students WHERE user=?", user)
                 if await agent.member(row["chat"], user)]
        return [task for chat in chats for task in store.personal_tasks(chat, user)], bool(chats)

    def task_list(items, tab, page, *, chat=None, registered=True):
        now = datetime.now(timezone.utc)
        matches = []
        for item in items:
            due = datetime.fromisoformat(item["due"]) if item["due"] else None
            bucket = "undated" if due is None else ("past" if due < now else "upcoming")
            if bucket == tab:
                matches.append((due, item))
        matches.sort(key=lambda pair: (pair[0] or now, pair[1]["id"]), reverse=tab == "past")
        last_page = max(0, (len(matches) - 1) // TASK_PAGE_SIZE)
        page = min(page, last_page)
        start = page * TASK_PAGE_SIZE
        lines = [f"{'Задания группы' if chat else 'Мои задания'} · {TASK_TABS[tab]}"]
        rows = []
        for due, item in matches[start:start + TASK_PAGE_SIZE]:
            profile = json.loads(item["profile"])
            subject = item["subject"]
            title = item["title"]
            label = f"{subject} — {title}" if title and title != subject else subject
            heading = f"#{item['id']} · {text_preview(label, 150)}"
            deadline = (f"Срок {due.astimezone(ZoneInfo(profile['zone'])):%d.%m.%Y %H:%M %Z}"
                        if due else "Срок уточняется")
            if chat:
                lines.extend(("", heading, deadline))
                if chat.type == ChatType.SUPERGROUP and str(chat.id).startswith("-100"):
                    rows.append([InlineKeyboardButton(text=f"Исходное задание #{item['id']}",
                                                     url=f"https://t.me/c/{str(chat.id)[4:]}/{item['source']}")])
            else:
                progress = "Выполнено" if item["done"] else "Не отмечено выполненным"
                lines.extend(("", f"{heading} · пункт {item['number']}",
                              f"{text_preview(profile['name'], 55)} · {deadline} · {progress}"))
                rows.append([InlineKeyboardButton(text=f"Открыть #{item['id']} · пункт {item['number']}",
                                                 callback_data=f"edu:menu:{item['id']}:{item['number']}")])
        if not registered:
            lines.extend(("", "Доступных заданий нет. Чтобы увидеть свои задания, вступи в учебную группу через /edu_join."))
        elif not matches:
            lines.extend(("", "Здесь пока нет заданий."))
        if last_page:
            lines.extend(("", f"Страница {page + 1} из {last_page + 1}"))
            navigation = []
            if page:
                navigation.append(InlineKeyboardButton(text="← Назад", callback_data=f"edu:list:{tab}:{page-1}"))
            if page < last_page:
                navigation.append(InlineKeyboardButton(text="Дальше →", callback_data=f"edu:list:{tab}:{page+1}"))
            rows.append(navigation)
        rows.append([InlineKeyboardButton(text=label, callback_data=f"edu:list:{key}:0")
                     for key, label in TASK_TABS.items() if key != tab])
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    async def show_tasks(user):
        items, registered = await personal_tasks(user)
        text, markup = task_list(items, "upcoming", 0, registered=registered)
        await agent.tell(user, text, reply_markup=markup)

    @router.callback_query(F.data.regexp(r"^edu:list:(upcoming|past|undated):[0-9]{1,6}$"))
    async def task_list_click(call: CallbackQuery):
        if not isinstance(call.message, Message):
            await call.answer()
            return
        chat = call.message.chat
        if chat.type != ChatType.PRIVATE and not (chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)
                                                  and await linked(call.message)):
            await call.answer("Список доступен в учебной группе или в личке.", show_alert=True)
            return
        await call.answer()
        _, _, tab, page = call.data.split(":")
        if chat.type == ChatType.PRIVATE:
            if chat.id != call.from_user.id:
                return
            items, registered = await personal_tasks(call.from_user.id)
            text, markup = task_list(items, tab, int(page), registered=registered)
        else:
            text, markup = task_list(store.group_tasks(chat.id), tab, int(page), chat=chat)
        try:
            await call.message.edit_text(text, reply_markup=markup, parse_mode=None)
        except TelegramBadRequest as exc:
            if "message is not modified" not in exc.message:
                raise

    async def task_subjects(row, author, data, page=0):
        options = data["options"]
        page_size = 12
        if not 0 <= page * page_size < len(options):
            return
        start = page * page_size
        rows = []
        for index, option in enumerate(options[start:start+page_size], start=start):
            label = f" · {option['kind']}" if option["kind"] else ""
            title = text_preview(option["subject"], 64 - len(label)) + label
            rows.append(((title, f"edu:draft:subject:{row['id']}:{index}"),))
        navigation = []
        if page:
            navigation.append(("← Назад", f"edu:draft:page:{row['id']}:{page-1}"))
        if start + page_size < len(options):
            navigation.append(("Дальше →", f"edu:draft:page:{row['id']}:{page+1}"))
        if navigation:
            rows.append(tuple(navigation))
        prompt = await agent.tell(
            row["chat"], f"Задание #{row['id']}. Теперь укажите дисциплину и тип занятия из расписания.",
            reply_markup=buttons(*rows),
            reply_parameters=ReplyParameters(message_id=row["source"], allow_sending_without_reply=True),
        )
        store.save_intake(row["id"], author, "subject", data, prompt.message_id)

    async def ask_deadline(row, author, data):
        next_available = data["assignment"]["due_type"] != "next_class"
        suffix = (" или выберите следующую пару." if next_available else
                  ". Подходящей следующей пары нет в расписании.")
        prompt = await agent.tell(
            row["chat"], f"Дисциплина выбрана: {data['assignment']['subject']}. Укажите срок: "
            "ответьте на это сообщение датой и временем в формате ГГГГ-ММ-ДД ЧЧ:ММ" + suffix,
            reply_markup=(buttons((("К следующей паре", f"edu:draft:next:{row['id']}:0"),))
                          if next_available else None),
        )
        store.save_intake(row["id"], author, "deadline", data, prompt.message_id)

    async def publish_or_deadline(row, author, data, assignment):
        data["assignment"] = assignment.model_dump(mode="json")
        # Save the selected type before atomic publication so reminders and updates use it.
        store.save_intake(row["id"], author, "deadline", data)
        if await agent.publish_draft(row, assignment, lesson_kind=data.get("lesson_kind", "")):
            store.save_intake(row["id"], author, "done", {"lesson_kind": data.get("lesson_kind", "")})
        else:
            await ask_deadline(row, author, data)

    async def task_author(chat, author, user):
        if author == user:
            return True
        owner = store.one("SELECT owner FROM edu_groups WHERE id=?", chat)
        return bool(owner and owner["owner"] == user and await agent.member(chat, user, admin=True))

    @router.callback_query(F.data.regexp(r"^edu:draft:(?:ocr|subject|page|next):\d{1,15}:\d{1,3}$"))
    async def draft_click(call: CallbackQuery):
        if not call.message or call.message.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
            await call.answer("Выберите вариант в группе задания.", show_alert=True)
            return
        _, _, action, number, value = call.data.split(":")
        task_id, selection = int(number), int(value)
        chat, user = call.message.chat.id, call.from_user.id
        async with agent.task_locks.setdefault(task_id, asyncio.Lock()):
            row = store.one("SELECT * FROM edu_tasks WHERE id=? AND chat=? AND status='draft'", task_id, chat)
            state, data = store.intake_state(task_id)
            if not row or not state or state["prompt"] != call.message.message_id:
                await call.answer("Эта кнопка устарела.", show_alert=True)
                return
            author = state["author"]
            if not await task_author(chat, author, user):
                await call.answer("Выбор доступен автору задания или владельцу группы.", show_alert=True)
                return
            await call.answer()
            if state["stage"] == "photo_review" and action == "ocr":
                sections = photo_sections(row["source_text"])
                if 0 <= selection < len(sections) <= 8:
                    await approve_photo(row, author, sections[selection][1])
            elif state["stage"] == "subject" and action == "page":
                await task_subjects(row, author, data, selection)
            elif state["stage"] == "subject" and action == "subject":
                if selection >= len(data["options"]):
                    return
                option = data["options"][selection]
                try:
                    parsed = (Assignment.model_validate(data["assignment"]) if "assignment" in data
                              else await agent.parse_task(row, row["source_text"], forced=True))
                except (LLMError, TimeoutError, ValueError):
                    # An explicitly submitted condition is still usable even without model metadata.
                    parsed = Assignment(is_homework=True)
                parts = ([Part.model_validate(part) for part in data["verified_parts"]]
                         if "verified_parts" in data else parsed.parts)
                task = parsed.model_copy(update={
                    "is_homework": True, "subject": option["subject"],
                    "parts": parts or [Part(number=1, text=row["source_text"])], "questions": [],
                })
                data["lesson_kind"] = option["kind"]
                await publish_or_deadline(row, author, data, task)
            elif state["stage"] == "deadline" and action == "next":
                task = Assignment.model_validate(data["assignment"]).model_copy(
                    update={"due_type": "next_class", "due_at": None}
                )
                await publish_or_deadline(row, author, data, task)

    async def draft_reply(message):
        reply = message.reply_to_message
        if not reply or not reply.from_user or reply.from_user.id != message.bot.id:
            return False
        chat, user = message.chat.id, message.from_user.id
        draft = store.one(
            "SELECT d.task FROM edu_task_intake d JOIN edu_tasks t ON t.id=d.task "
            "WHERE t.chat=? AND t.status='draft' AND d.prompt=? AND d.stage IN ('body','photo_review','deadline')",
            chat, reply.message_id,
        )
        if not draft:
            return False
        async with agent.task_locks.setdefault(draft["task"], asyncio.Lock()):
            row = store.one("SELECT * FROM edu_tasks WHERE id=? AND status='draft'", draft["task"])
            state, data = store.intake_state(draft["task"])
            if not row or not state or state["prompt"] != reply.message_id:
                return True
            if not await task_author(chat, state["author"], user):
                return True
            try:
                if state["stage"] in {"body", "photo_review"}:
                    text = await agent.read_message(message)
                    if not text:
                        raise ValueError("Пришлите условие текстом или приложите читаемое фото.")
                    store.write("UPDATE edu_tasks SET source_text=? WHERE id=?", text, row["id"])
                    if message.photo or message.document:
                        await review_photo(row, state["author"], text)
                    elif state["stage"] == "photo_review":
                        sections = photo_sections(text)
                        if len(sections) == 1:
                            await approve_photo(row, state["author"], sections[0][1])
                        else:
                            await review_photo(row, state["author"], text)
                    else:
                        await start_subject_selection(row, state["author"], data)
                else:
                    value = (message.text or "").strip()
                    try:
                        due = datetime.strptime(value, "%Y-%m-%d %H:%M")
                    except ValueError:
                        raise ValueError("Напишите срок в формате ГГГГ-ММ-ДД ЧЧ:ММ, например 2026-12-10 18:00.") from None
                    assignment = Assignment.model_validate(data["assignment"]).model_copy(
                        update={"due_type": "explicit", "due_at": due}
                    )
                    await publish_or_deadline(row, state["author"], data, assignment)
            except TimeoutError:
                await answer(message, "Распознавание заняло слишком много времени. Пришлите фото ещё раз или вставьте условие текстом.")
            except ValueError as exc:
                await answer(message, str(exc))
        return True

    @router.message(GROUP, F.from_user, F.text, linked)
    async def claim_or_text(message: Message):
        if await draft_reply(message):
            return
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
        if await draft_reply(message):
            return
        caption = (message.caption or "").strip()
        await intake(message, forced=bool(re.match(r"^/task(?:@\w+)?(?:\s|$)", caption)))

    async def start_subject_selection(row, author, data=None):
        data = data or {}
        period = store.one("SELECT schedule FROM edu_periods WHERE id=?", row["period"])
        options = discipline_options(json.loads(period["schedule"]))
        if not options:
            await agent.tell(row["chat"], "В расписании нет дисциплин. Попросите владельца обновить расписание.")
            return
        data["options"] = options
        await task_subjects(row, author, data)

    async def review_photo(row, author, text):
        sections = photo_sections(text)
        if not sections:
            raise ValueError("Пришлите текст задания или более чёткий снимок.")
        rows = []
        if len(sections) <= 8:
            for index, (date_label, body) in enumerate(sections):
                label = f"Список {index + 1}" + (f" · {date_label}" if date_label else "")
                preview = f"{label}\n{body}"
                for start in range(0, len(preview), 3500):
                    await agent.tell(row["chat"], preview[start:start + 3500])
                button = label if len(sections) > 1 else "Текст верный"
                rows.append(((button, f"edu:draft:ocr:{row['id']}:{index}"),))
        question = ("Фото ещё не опубликовано как задание. Проверьте текст и номера пунктов."
                    if rows else "На фото найдено слишком много отдельных списков.")
        if len(rows) > 1:
            question += " Выберите нужный список."
        question += " Если есть ошибки, ответьте на это сообщение исправленным текстом или пришлите обрезанный снимок."
        prompt = await agent.tell(
            row["chat"], question,
            reply_markup=buttons(*rows) if rows else None,
            reply_parameters=ReplyParameters(message_id=row["source"], allow_sending_without_reply=True),
        )
        store.save_intake(row["id"], author, "photo_review", {}, prompt.message_id)

    async def approve_photo(row, author, text):
        parts = photo_parts(text)
        if len(parts) > 30:
            await agent.tell(row["chat"], "В списке больше 30 пунктов. Пришлите его отдельными заданиями.")
            return
        store.write("UPDATE edu_tasks SET source_text=? WHERE id=?", text, row["id"])
        await start_subject_selection(row, author, {"verified_parts": [part.model_dump() for part in parts]})

    async def intake(message, *, forced):
        chat = message.chat.id
        period = agent.period(chat, message.date)
        if not period:
            if forced:
                await answer(message, "Нужно подтверждённое расписание активного семестра. Обратитесь к владельцу группы.")
            return
        original = (message.reply_to_message if forced and message.reply_to_message
                    and not (message.photo or message.document) else message)
        from_image = bool(original.photo or original.document)
        source = original.message_id
        stored = store.one("SELECT * FROM edu_tasks WHERE chat=? AND source=?", chat, source)
        if stored and (stored["status"] != "draft" or not forced):
            return
        author = message.from_user.id
        if stored:
            state, _ = store.intake_state(stored["id"])
            if state and not await task_author(chat, state["author"], author):
                return
            if state:
                author = state["author"]
        try:
            text = await agent.read_message(original)
            if original != message:
                text = f"{text}\n{message.text or message.caption or ''}"
            if forced:
                text = re.sub(r"(?m)^/task(?:@\w+)?(?=\s|$)[ \t]*", "", text).strip()[:12000]
            if not forced and not text:
                return
            if not forced and from_image and not (
                ASSIGNMENT_HINT.search(text) or re.search(r"(?m)^\s*\d{1,2}[).]\s+", text)
            ):
                return
            row = stored or store.put_task(chat, period["id"], source, text, original.date.isoformat())
            if stored:
                store.write("UPDATE edu_tasks SET source_text=? WHERE id=?", text, row["id"])
            if not text:
                prompt = await answer(message, "Пришлите условие задания текстом или фото ответом на это сообщение.",
                                      reply_markup=ForceReply(selective=True),
                                      reply_parameters=ReplyParameters(message_id=message.message_id))
                store.save_intake(row["id"], author, "body", {}, prompt.message_id)
                return
            if forced:
                if from_image:
                    await review_photo(row, author, text)
                else:
                    await start_subject_selection(row, author)
                return
            parsed = await agent.parse_task(row, text, forced=False)
            if parsed.is_homework:
                if from_image:
                    await review_photo(row, author, text)
                else:
                    await start_subject_selection(row, author, {"assignment": parsed.model_dump(mode="json")})
            else:
                store.write("UPDATE edu_tasks SET status='ignored' WHERE id=? AND status='draft'", row["id"])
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
            if not options:
                await answer(message, f"Пункт {number} не найден среди заданий с действующим сроком. "
                                      "Проверь номера на карточке или открой /edu_tasks.")
                return
            row = options[0] if len(options) == 1 else None
        if not row:
            await answer(message, "Ответь на карточку конкретной работы или исходное задание, например: «Я беру 1».")
            return
        if not store.one("SELECT 1 FROM edu_parts WHERE task=? AND number=?", row["id"], number):
            available = store.all("SELECT number FROM edu_parts WHERE task=? ORDER BY number", row["id"])
            numbers = ", ".join(str(part["number"]) for part in available)
            await answer(message, f"В задании #{row['id']} нет пункта {number}. Номера на карточке: {numbers}.")
            return
        if not store.take(chat, row["id"], number, user):
            await answer(message, "Пункт уже занят. Выбери другой или попроси владельца изменить назначение.")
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
                                     "Можно ответить текстом или прислать скриншот.")
                else:
                    state, data = store.dialog(user)
                    if (state != "brief_confirm" or data.get("task") != task or data.get("part") != part
                            or revision != [data.get("revision")]):
                        await agent.tell(user, "Эти требования устарели. Открой карточку задания снова.")
                        return
                    brief = Brief.model_validate(data["brief"])
                    if not data.get("json_requested") and re.search(r"\bjson\b", brief.format or "", re.I):
                        data["brief"]["format"] = None
                        store.set_dialog(user, "brief", data)
                        await agent.tell(user, "Уточни формат сдачи. Можно написать «скриншот» или сразу прислать фото.")
                        return
                    if brief.complete:
                        await agent.tell(user, tools_for(brief.format), disable_web_page_preview=True)
                        prompt = agent.brief_prompt(item, brief, source_text=data.get("source_text", ""))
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
                if state in {"profile", "profile_steps"} and user in agent.owners:
                    await advance_profile(user, data, text)
                elif state == "group_target" and user in agent.owners:
                    await choose_group_target(user, data, message, text)
                elif state == "group_code" and user in agent.owners:
                    profile_input(2, text, [])
                    data["profile"]["name"] = text
                    store.set_dialog(user, "schedule", data)
                    await agent.tell(user, SCHEDULE_REQUEST, reply_markup=schedule_keyboard())
                elif state in {"schedule", "schedule_confirm"} and user in agent.owners:
                    content = await agent.read_message(message) if override is None else text
                    if not content:
                        raise ValueError("Пришлите расписание текстом или как фото.")
                    if re.fullmatch(r"https://[^\s]+", content):
                        if is_knitu_group_url(content):
                            try:
                                link, schedule = await asyncio.wait_for(
                                    load_knitu_schedule(data["profile"], source=content), timeout=28
                                )
                            except (httpx.HTTPError, OSError, TimeoutError):
                                raise ValueError("Сайт КНИТУ не ответил вовремя. Повторите ссылку или пришлите скриншот.") from None
                            await preview_timetable(user, data, source=link, schedule=schedule)
                            return
                        try:
                            link, page = await asyncio.wait_for(fetch_timetable(content), timeout=25)
                        except (httpx.HTTPError, OSError, TimeoutError):
                            raise ValueError("Ссылка недоступна. Пришлите расписание текстом или скриншотом.") from None
                        profile = data["profile"]
                        if not group_in_text(profile["name"], page):
                            raise ValueError("На странице не найден код группы из настроек. "
                                             "Проверьте код или пришлите скриншот.")
                        exact_dates = all(date_in_text(date.fromisoformat(profile[key]), page)
                                          for key in ("start", "end"))
                        await preview_timetable(user, data, timetable_excerpt(profile["name"], page),
                                                source=link, dates_match=exact_dates)
                    else:
                        await preview_timetable(user, data, content)
                elif state == "join_name":
                    if not text or len(text) > 100:
                        raise ValueError("Напиши имя длиной до 100 символов.")
                    await ask_student_identity(user, {"name": text, "code": data.get("code", "")})
                elif state == "join_identity":
                    if profile_matches(message.from_user, text):
                        await confirm_student_identity(user, data)
                    else:
                        await answer(message, "Этот ник, ссылка или ID не совпадает с аккаунтом, "
                                     "из которого ты пишешь. Проверь данные или используй кнопку.",
                                     reply_markup=buttons((("Использовать мой Telegram-профиль", "edu:home:identity"),)))
                elif state == "join_code":
                    if data.get("identity_verified"):
                        await join(user, data["name"], text)
                    else:
                        # Resume registrations that were already at the code step before the update.
                        data["code"] = text
                        await ask_student_identity(user, data)
                elif state in STUDY_STATES:
                    item = await item_for(data["task"], data["part"], user)
                    if not item:
                        store.clear(user)
                        await answer(message, "Пункт больше недоступен. Проверь /edu_tasks.")
                        return
                    image = override is None and (message.photo or (
                        message.document and (message.document.mime_type or "").startswith("image/")
                    ))
                    source_text = ""
                    if image:
                        source_text = (await agent.read_message(message))[:4500]
                    if (not text or text.startswith("/")) and not source_text:
                        raise ValueError("Пришли ответ текстом или скриншотом.")
                    if state == "tutor":
                        reply = f"{text}\nТекст, распознанный на скриншоте: {source_text}" if source_text else text
                        await tutorial(user, item, data, reply[:5000])
                        return
                    previous = data.get("brief", {})
                    json_requested = json_format_requested(text)
                    use_screenshot = screenshot_format(text) or (image and not text and not previous.get("format"))
                    if use_screenshot:
                        previous = {**previous, "format": "скриншот"}
                        data["json_requested"] = False
                    elif json_requested:
                        previous = {**previous, "format": "JSON"}
                        data["json_requested"] = True
                    elif json_format_declined(text):
                        data["json_requested"] = False
                        previous = {**previous, "format": None}
                    elif not data.get("json_requested") and re.search(r"\bjson\b", previous.get("format") or "", re.I):
                        previous = {**previous, "format": None}
                    if source_text:
                        data["source_text"] = source_text
                    brief = await agent.nlp.brief(
                        item["text"], previous, text[:3500], source_text=source_text,
                    )
                    if use_screenshot:
                        brief = brief.model_copy(update={"format": "скриншот"})
                    elif json_requested:
                        brief = brief.model_copy(update={"format": "JSON"})
                    elif not data.get("json_requested") and re.search(r"\bjson\b", brief.format or "", re.I):
                        brief = brief.model_copy(update={"format": previous.get("format")})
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
