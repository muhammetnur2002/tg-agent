"""Study-group configuration, assignment intake and daily delivery."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date, datetime, time, timedelta, timezone
from io import BytesIO
from zoneinfo import ZoneInfo

from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from homework.nlp import Assignment, Brief, HomeworkNLP, Lesson, next_lesson, read_image

log = logging.getLogger(__name__)

ADMINS = {ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR}
ASSIGNMENT_HINT = re.compile(r"\b(?:домашнее\s+задание|домашка|задали|дедлайн|сдать\s+до|к следующей паре|дз)\b", re.I)
PROFILE_HINT = (
    "Пришлите в одной строке: вуз | специальность | группа | курс | семестр | "
    "начало ГГГГ-ММ-ДД | конец ГГГГ-ММ-ДД | часовой пояс | время сводки | срок по умолчанию.\n"
    "Пример: ВШЭ | Маркетинг | М-31 | 3 | 5 | 2026-09-01 | 2027-01-31 | "
    "Europe/Moscow | 09:00 | уточнять. В последнем поле можно указать «к паре»."
)


def profile_from_text(text: str) -> dict:
    items = [item.strip() for item in text.split("|")]
    if len(items) != 10 or not all(items) or any(len(item) > 150 for item in items):
        raise ValueError(PROFILE_HINT)
    university, program, name, course, semester, start, end, zone, remind, default = items
    if not (course.isdecimal() and semester.isdecimal() and 1 <= int(course) <= 12 and 1 <= int(semester) <= 24):
        raise ValueError("Курс и семестр должны быть отдельными положительными числами.")
    since, until = date.fromisoformat(start), date.fromisoformat(end)
    if not 0 <= (until - since).days <= 366:
        raise ValueError("Даты семестра должны идти по порядку и занимать не больше года.")
    try:
        ZoneInfo(zone)
    except (KeyError, ValueError) as exc:
        raise ValueError("Укажите часовой пояс, например Europe/Moscow.") from exc
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", remind):
        raise ValueError("Время сводки нужно указать в формате ЧЧ:ММ.")
    if default not in {"уточнять", "к паре"}:
        raise ValueError("Для срока по умолчанию выберите «уточнять» или «к паре».")
    return dict(university=university, program=program, name=name, course=int(course),
                semester=int(semester), start=since.isoformat(), end=until.isoformat(),
                zone=zone, remind=remind, default=default)


def text_preview(text: str, limit: int = 300) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def work_buttons(task: int, part: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Будем разбираться?", callback_data=f"edu:menu:{task}:{part}"),
    ]])


def deadline_for(data: Assignment, period, reference: datetime) -> tuple[datetime | None, str]:
    profile = json.loads(period["profile"])
    zone = ZoneInfo(profile["zone"])
    if data.due_type == "explicit" and data.due_at:
        value = data.due_at if data.due_at.tzinfo else data.due_at.replace(tzinfo=zone)
        return (value if value > reference else None), "explicit"
    if data.subject and (data.due_type == "next_class" or (
        data.due_type == "unspecified" and profile["default"] == "к паре"
    )):
        lessons = [Lesson.model_validate(lesson) for lesson in json.loads(period["schedule"])]
        start = date.fromisoformat(period["start"])
        end = date.fromisoformat(period["end"])
        schedule_start = max(start, date.fromisoformat(profile.get("schedule_from", period["start"])))
        schedule_end = min(end, date.fromisoformat(profile.get("schedule_until", period["end"])))
        return next_lesson(lessons, data.subject, reference, schedule_start, schedule_end, zone,
                           date.fromisoformat(profile["week_reference"]) if profile.get("week_reference") else start,
                           profile.get("reference_parity")), "schedule"
    return None, "unknown"


class HomeworkAgent:
    def __init__(self, bot, store, nlp: HomeworkNLP, owners: set[int], ocr_languages: str):
        self.bot = bot
        self.store = store
        self.nlp = nlp
        self.owners = owners
        self.ocr_languages = ocr_languages
        self.intake = asyncio.Semaphore(3)
        self.dialog_locks: dict[int, asyncio.Lock] = {}
        self.delivery_lock = asyncio.Lock()

    async def tell(self, chat, text, **kwargs):
        return await self.bot.send_message(chat, text, parse_mode=None, **kwargs)

    async def member(self, chat, user, *, admin=False):
        try:
            member = await self.bot.get_chat_member(chat, user)
        except TelegramAPIError:
            return False
        return member.status in ADMINS if admin else (
            member.status in ADMINS or member.status == ChatMemberStatus.MEMBER or
            (member.status == ChatMemberStatus.RESTRICTED and member.is_member)
        )

    def period(self, chat, now=None):
        now = now or datetime.now(timezone.utc)
        for row in self.store.period_rows(chat):
            today = now.astimezone(ZoneInfo(json.loads(row["profile"])["zone"])).date().isoformat()
            if row["start"] <= today <= row["end"]:
                return row
        return None

    async def read_message(self, message: Message) -> str:
        text = (message.text or message.caption or "").strip()
        attachment = message.photo[-1] if message.photo else None
        if message.document and (message.document.mime_type or "").startswith("image/"):
            attachment = message.document
        if attachment:
            if (attachment.file_size or 0) > 8 * 1024 * 1024:
                raise ValueError("Фото должно быть меньше 8 МБ.")
            image = BytesIO()
            await self.bot.download(attachment, destination=image, timeout=20)
            text += "\n" + await read_image(image.getvalue(), self.ocr_languages)
        return text.strip()[:12000]

    async def confirm_schedule(self, user, data):
        if "chat" not in data:
            if "target_chat" not in data:
                raise ValueError("Сначала выберите Telegram-группу в личке через /start.")
            self.store.set_dialog(user, "bind", data)
            try:
                if await self.bind(data["target_chat"], user, automatic=True):
                    await self.tell(user, "Расписание подтверждено. Выбранная Telegram-группа подключена.")
                    return
            except TelegramAPIError:
                log.warning("Не удалось отправить инструкцию при автоматической привязке группы.")
            await self.tell(user, "Расписание подтверждено. Добавьте бота в выбранную учебную группу, "
                            "назначьте его администратором. Если привязка не появилась, "
                            "отправьте в группе /edu_bind.")
            return
        chat = data["chat"]
        if not await self.member(chat, user, admin=True):
            raise ValueError("Для изменения расписания нужен доступ администратора этой группы.")
        self.store.put_period(chat, user, data["profile"], data["schedule"], data.get("period"))
        unresolved = []
        if data.get("period"):
            period = self.store.one("SELECT * FROM edu_periods WHERE id=?", data["period"])
            for task in self.store.all("SELECT * FROM edu_tasks WHERE period=? AND status='open' AND due_kind='schedule'", data["period"]):
                new_due, _ = deadline_for(
                    Assignment(is_homework=True, subject=task["subject"], due_type="next_class"),
                    period, datetime.fromisoformat(task["posted"]),
                )
                if not new_due:
                    unresolved.append(str(task["id"]))
                self.store.write("UPDATE edu_tasks SET due=? WHERE id=?",
                                 new_due.astimezone(timezone.utc).isoformat() if new_due else None, task["id"])
        self.store.clear(user)
        notice = "Подтверждённое расписание сохранено для этого семестра."
        if unresolved:
            notice += "\nДля заданий " + ", ".join(unresolved) + " уточните срок через /edu_due."
        await self.tell(user, notice)

    async def bind(self, chat, user, *, automatic=False):
        state, data = self.store.dialog(user)
        if state != "bind" or user not in self.owners:
            return False
        if data.get("target_chat") != chat:
            raise ValueError("Этот чат не совпадает с выбранной группой. Проверьте настройку через /start в личке.")
        if not await self.member(chat, user, admin=True) or not await self.member(chat, self.bot.id, admin=True):
            if automatic:
                return False
            raise ValueError("Назначьте бота администратором. Привязку подтверждает администратор группы.")
        group = self.store.one("SELECT * FROM edu_groups WHERE id=?", chat)
        if group is None:
            group = self.store.put_period(chat, user, data["profile"], data["schedule"])
        elif group["owner"] != user:
            raise ValueError("Группа уже привязана к другому владельцу.")
        elif self.store.sent(chat, chat, "setup", "instructions"):
            raise ValueError("Группа уже привязана. Для обновления используйте /edu_schedule в личке.")
        bot = await self.bot.get_me()
        await self.tell(
            chat,
            "Учебный агент подключён. Чтобы добавить домашку, отправьте /task, условие "
            "и дисциплину. Срок укажите датой или словами «к следующей паре». "
            "Можно прикрепить фото или ответить командой /task на фото.\n"
            "Чтобы взять пункт, ответьте на карточку или исходное задание: «Я беру №4».\n"
            f"Для личных напоминаний откройте https://t.me/{bot.username}?start=edu_{group['code']} "
            f"или введите /edu_join {group['code']} в личке. Агент проверит членство.",
            disable_web_page_preview=True,
        )
        self.store.mark_sent(chat, chat, "setup", "instructions")
        self.store.clear(user)
        return True

    async def open_task(self, row, text: str, *, forced: bool):
        period = self.store.one("SELECT * FROM edu_periods WHERE id=?", row["period"])
        profile = json.loads(period["profile"])
        reference = datetime.fromisoformat(row["posted"]).astimezone(ZoneInfo(profile["zone"]))
        subjects = sorted({lesson["subject"] for lesson in json.loads(period["schedule"])})
        async with self.intake:
            task = await self.nlp.assignment(text, subjects, reference, forced)
        if not task.is_homework and not forced:
            self.store.write("UPDATE edu_tasks SET status='ignored' WHERE id=? AND status='draft'", row["id"])
            return
        due, kind = deadline_for(task, period, reference)
        if not task.is_homework or not task.subject or not task.parts or not due or task.questions:
            hints = "\n".join(f"• {item}" for item in task.questions)
            await self.tell(
                row["chat"],
                f"Черновик #{row['id']} пока не разослан. Нужно уточнить условие, дисциплину или дедлайн.\n"
                f"{hints}\nВладелец может прислать /edu_fix {row['id']} и полный уточнённый текст в личку.",
            )
            return
        if self.store.publish_task(row["id"], task.subject, task.title or task.subject,
                                   due.astimezone(timezone.utc).isoformat(), kind, task.parts):
            await self.deliver_task(row["id"])

    async def deliver_task(self, task_id):
        async with self.delivery_lock:
            task = self.store.one("SELECT * FROM edu_tasks WHERE id=? AND status='open'", task_id)
            parts = self.store.all("SELECT * FROM edu_parts WHERE task=? ORDER BY number", task_id)
            if not task or not task["due"]:
                return
            chat = task["chat"]
            marker = str(task_id)
            if not self.store.sent(chat, chat, "announcement", marker):
                period = self.store.one("SELECT profile FROM edu_periods WHERE id=?", task["period"])
                zone = json.loads(period["profile"])["zone"]
                due = datetime.fromisoformat(task["due"]).astimezone(ZoneInfo(zone))
                content = "\n".join(f"№{part['number']}. {text_preview(part['text'], 105)}" for part in parts)
                await self.tell(chat, f"Задание #{task_id} · {task['subject']}\nСрок: {due:%d.%m.%Y %H:%M} "
                                f"({zone})\n{content}\n"
                                "Чтобы взять пункт, ответьте на эту карточку: «Я беру №4».")
                self.store.mark_sent(chat, chat, "announcement", marker)
            for part in parts:
                if len(parts) == 1 or part["assignee"] is not None:
                    await self._deliver_new(chat, task_id, part["number"], part["assignee"])

    async def deliver_new(self, chat, task, number, user=None):
        async with self.delivery_lock:
            await self._deliver_new(chat, task, number, user)

    async def _deliver_new(self, chat, task, number, user):
        students = self.store.all(
            "SELECT user FROM edu_students WHERE chat=?" + (" AND user=?" if user is not None else ""),
            chat, *((user,) if user is not None else ()),
        )
        for student in students:
            recipient = student["user"]
            if self.store.sent(chat, recipient, "assignment", f"{task}:{number}"):
                continue
            item = self.store.assigned(task, number, recipient)
            if item and not item["done"] and await self.member(chat, recipient):
                try:
                    await self.tell(recipient, f"{item['subject']} · №{number}\n{text_preview(item['text'], 1000)}",
                                    reply_markup=work_buttons(task, number))
                except TelegramAPIError:
                    continue
                self.store.mark_sent(chat, recipient, "assignment", f"{task}:{number}")

    async def remind(self):
        now = datetime.now(timezone.utc)
        for group in self.store.groups():
            try:
                await self.remind_group(group, now)
            except TelegramAPIError as exc:
                log.warning("Учебная сводка для группы %s: %s", group["id"], type(exc).__name__)

    async def remind_group(self, group, now):
        chat = group["id"]
        periods = self.store.period_rows(chat)
        active = self.period(chat, now)
        if not periods:
            return
        period = active or periods[0]
        profile = json.loads(period["profile"])
        local = now.astimezone(ZoneInfo(profile["zone"]))
        today = local.date()
        days_left = (date.fromisoformat(period["end"]) - today).days
        renewal = str(period["id"])
        if days_left <= 7 and periods[0]["id"] == period["id"] and not self.store.sent(chat, group["owner"], "renewal", renewal):
            await self.tell(group["owner"], f"{profile['name']}: подтвердите курс, новый семестр и новое "
                            f"расписание через /edu_semester {group['code']}.")
            self.store.mark_sent(chat, group["owner"], "renewal", renewal)
        pending = self.store.all(
            """SELECT id FROM edu_tasks WHERE chat=? AND status='open' AND due>=? ORDER BY id DESC LIMIT 50""",
            chat, now.isoformat(),
        )
        for task in pending:
            await self.deliver_task(task["id"])
        if local.time().replace(tzinfo=None) < time.fromisoformat(profile["remind"]):
            return
        day = today.isoformat()
        tasks = []
        for task in self.store.all("SELECT * FROM edu_tasks WHERE chat=? AND status='open' AND due IS NOT NULL ORDER BY due", chat):
            due = datetime.fromisoformat(task["due"]).astimezone(local.tzinfo)
            offset = (due.date() - today).days
            if due > local and 0 <= offset <= 2:
                tasks.append((task, due, ("Сегодня", "Завтра", "Послезавтра")[offset]))
        if tasks and not self.store.sent(chat, chat, "group", day):
            lines = ["Учебные дедлайны"]
            for task, due, label in tasks:
                parts = self.store.all("SELECT number,assignee FROM edu_parts WHERE task=? ORDER BY number", task["id"])
                free = [str(part["number"]) for part in parts if part["assignee"] is None]
                suffix = f" · свободны № {', '.join(free)}" if len(parts) > 1 and free else ""
                lines.append(f"{label} {due:%H:%M} · {task['subject']} · #{task['id']} {task['title']}{suffix}")
            await self.tell(chat, text_preview("\n".join(lines), 3800))
            self.store.mark_sent(chat, chat, "group", day)
        for student in self.store.all("SELECT * FROM edu_students WHERE chat=?", chat):
            user = student["user"]
            if self.store.sent(chat, user, "student", day):
                continue
            lines = []
            rows = []
            for task, due, label in tasks:
                for part in self.store.all("SELECT number FROM edu_parts WHERE task=? ORDER BY number", task["id"]):
                    item = self.store.assigned(task["id"], part["number"], user)
                    if item and not item["done"]:
                        lines.append(f"{label} {due:%H:%M} · {item['subject']}, №{item['number']}: "
                                     f"{text_preview(item['text'], 120)}")
                        rows.append(work_buttons(item["id"], item["number"]).inline_keyboard[0])
            if not lines or not await self.member(chat, user):
                continue
            try:
                await self.tell(user, text_preview(f"{student['name']}, твои задания:\n" + "\n".join(lines), 3800),
                                reply_markup=InlineKeyboardMarkup(inline_keyboard=rows[:15]))
            except TelegramAPIError:
                continue
            self.store.mark_sent(chat, user, "student", day)

    def brief_prompt(self, item, brief: Brief) -> str:
        return (
            f"Помоги выполнить учебное задание. Дисциплина: {item['subject']}.\n"
            f"Тема: {brief.topic}. Пункт №{item['number']}: {item['text']}\n"
            f"Что нужно сделать: {brief.objective}\nФормат: {brief.format}\n"
            f"Главное требование: {brief.priority}\n"
            "Соблюдай требования преподавателя, объясни ключевые шаги, а если данных "
            "не хватает, задай уточняющий вопрос. Не выдумывай ссылки и факты."
        )
