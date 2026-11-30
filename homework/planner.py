"""Private day plans and reminders checked against verified study schedules."""
from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message

from homework.nlp import Lesson, week_parity

log = logging.getLogger(__name__)
PROMPT = "Какое дело запланировать?"
EXAMPLE = "Например: завтра с 14:00 до 15:00 тренировка"
INPUT = re.compile(
    r"(?P<day>сегодня|завтра|послезавтра|[0-9]{4}-[0-9]{2}-[0-9]{2})\s+"
    r"(?:с\s+)?(?P<start>[0-9]{1,2}:[0-9]{2})\s*(?:-|–|—|до)\s*"
    r"(?P<end>[0-9]{1,2}:[0-9]{2})\s+(?P<title>.+)", re.I | re.S,
)


def plan_day(value: str, today: date) -> date:
    offsets = {"сегодня": 0, "завтра": 1, "послезавтра": 2}
    offset = offsets.get(value.casefold())
    return today + timedelta(days=offset) if offset is not None else date.fromisoformat(value)


def event_times(text: str, now: datetime) -> tuple[datetime, datetime, str]:
    match = INPUT.fullmatch(text.strip())
    if not match:
        raise ValueError(f"{EXAMPLE}. Укажи дату, начало, конец и название дела.")
    try:
        day = plan_day(match["day"], now.date())
        starts, ends = (
            datetime.combine(day, time(*map(int, match[key].split(":"))), now.tzinfo)
            for key in ("start", "end")
        )
    except ValueError:
        raise ValueError("Проверь дату и время. " + EXAMPLE) from None
    title = " ".join(match["title"].split())
    if not title or len(title) > 160:
        raise ValueError("Укажи название дела длиной до 160 символов.")
    if starts <= now or ends <= starts or day > now.date() + timedelta(days=366):
        raise ValueError("Укажи будущий интервал в пределах одного дня и ближайшего года.")
    return starts, ends, title


def lessons_between(period, starts: datetime, ends: datetime):
    profile = json.loads(period["profile"])
    zone = ZoneInfo(profile["zone"])
    semester_start = date.fromisoformat(period["start"])
    valid_start = max(semester_start, date.fromisoformat(profile.get("schedule_from", period["start"])))
    valid_end = min(date.fromisoformat(period["end"]), date.fromisoformat(profile.get("schedule_until", period["end"])))
    reference = date.fromisoformat(profile["week_reference"]) if profile.get("week_reference") else semester_start
    day = max(starts.astimezone(zone).date(), valid_start)
    last = min(ends.astimezone(zone).date(), valid_end)
    lessons = [Lesson.model_validate(row) for row in json.loads(period["schedule"])]
    while day <= last:
        parity = week_parity(day, semester_start, reference, profile.get("reference_parity"))
        for lesson in lessons:
            if lesson.weekday != day.isoweekday() or lesson.weeks not in ("all", parity):
                continue
            start = datetime.combine(day, lesson.at, zone)
            exact = lesson.ends_at is not None and lesson.ends_at > lesson.at
            end = datetime.combine(day, lesson.ends_at, zone) if exact else start + timedelta(minutes=90)
            if start < ends and end > starts:
                label = "Пара · " + lesson.subject + ("" if exact else " (конец ориентировочный)")
                yield start.astimezone(starts.tzinfo), end.astimezone(starts.tzinfo), label
        day += timedelta(days=1)


def stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def line(starts: datetime, ends: datetime, title: str) -> str:
    return f"{starts:%H:%M}–{ends:%H:%M} · {title}"


class PersonalPlanner:
    def __init__(self, agent, default_zone: ZoneInfo):
        self.agent = agent
        self.store = agent.store
        self.default_zone = default_zone

    async def periods(self, user: int):
        periods = {}
        for row in self.store.all("SELECT chat FROM edu_students WHERE user=? ORDER BY chat", user):
            if await self.agent.member(row["chat"], user):
                periods[row["chat"]] = self.store.period_rows(row["chat"])
        return periods

    def zone(self, periods):
        for rows in periods.values():
            if rows:
                return ZoneInfo(json.loads(rows[0]["profile"])["zone"])
        return self.default_zone

    def classes(self, periods, starts, ends):
        return sorted({
            lesson
            for rows in periods.values()
            for period in rows
            for lesson in lessons_between(period, starts, ends)
        })

    def events(self, user, starts, ends):
        return self.store.all(
            "SELECT * FROM personal_events WHERE user=? AND status='active' AND starts<? AND ends>? "
            "ORDER BY starts,id", user, stamp(ends), stamp(starts),
        )

    async def remind(self, now=None):
        now = now or datetime.now(timezone.utc)
        self.store.write("DELETE FROM personal_events WHERE status='pending' AND starts<=?", stamp(now))
        rows = self.store.all(
            "SELECT * FROM personal_events WHERE status='active' AND reminded=0 "
            "AND starts<=? AND ends>? ORDER BY starts LIMIT 100",
            stamp(now + timedelta(minutes=10)), stamp(now),
        )
        for event in rows:
            zone = ZoneInfo(event["zone"])
            starts = datetime.fromisoformat(event["starts"]).astimezone(zone)
            ends = datetime.fromisoformat(event["ends"]).astimezone(zone)
            text = "Личный план · напоминание\n" + line(starts, ends, event["title"])
            classes = self.classes(await self.periods(event["user"]), starts, ends)
            if classes:
                text += "\nВ это время есть пара:\n" + "\n".join(line(*item) for item in classes[:5])
            if not self.store.one("SELECT 1 FROM personal_events WHERE id=?", event["id"]):
                continue
            try:
                await self.agent.tell(event["user"], text)
            except TelegramAPIError as exc:
                log.warning("Личное напоминание не доставлено: %s", type(exc).__name__)
            else:
                self.store.write("UPDATE personal_events SET reminded=1 WHERE id=?", event["id"])

    async def show(self, user: int, value: str = "сегодня"):
        periods = await self.periods(user)
        zone = self.zone(periods)
        try:
            day = plan_day(value, datetime.now(zone).date())
            start = datetime.combine(day, time.min, zone)
            end = start + timedelta(days=1)
        except (ValueError, OverflowError):
            await self.agent.tell(user, "Укажите сегодня, завтра или дату ГГГГ-ММ-ДД.")
            return
        classes = self.classes(periods, start, end)
        events = [
            (datetime.fromisoformat(row["starts"]).astimezone(zone),
             datetime.fromisoformat(row["ends"]).astimezone(zone),
             f"Дело {row['id']} · {row['title']}")
            for row in self.events(user, start, end)
        ]
        entries = [line(*item) for item in sorted(classes + events)]
        text = f"Личный план на {day:%d.%m.%Y} ({zone.key})\n" + (
            "\n".join(entries[:16]) or "На этот день в плане ничего нет."
        )
        if not any(periods.values()):
            text += "\nДля сверки с парами вступи в свою учебную группу через /edu_join."
        if len(entries) > 16:
            text += f"\nЕщё записей: {len(entries) - 16}."
        actions = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Добавить дело", callback_data="plan:add"),
            InlineKeyboardButton(text="Завтра", callback_data="plan:tomorrow"),
        ]])
        await self.agent.tell(user, text, reply_markup=actions)

    async def add(self, user: int, value: str):
        periods = await self.periods(user)
        zone = self.zone(periods)
        try:
            starts, ends, title = event_times(value, datetime.now(zone))
        except ValueError as exc:
            await self.agent.tell(user, str(exc))
            return
        classes = self.classes(periods, starts, ends)
        conflicts = [line(*item) for item in classes]
        for event in self.events(user, starts, ends):
            if (event["starts"], event["ends"], event["title"]) == (stamp(starts), stamp(ends), title):
                await self.agent.tell(user, f"Дело {event['id']} уже есть в личном плане.")
                return
            conflicts.append(line(datetime.fromisoformat(event["starts"]).astimezone(zone),
                                  datetime.fromisoformat(event["ends"]).astimezone(zone), event["title"]))
        status = "pending" if conflicts else "active"
        self.store.write(
            "INSERT INTO personal_events(user,title,starts,ends,zone,status) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(user,starts,ends,title) DO UPDATE SET status=excluded.status",
            user, title, stamp(starts), stamp(ends), zone.key, status,
        )
        row = self.store.one("SELECT id FROM personal_events WHERE user=? AND starts=? AND ends=? AND title=?",
                             user, stamp(starts), stamp(ends), title)
        event = row["id"]
        if conflicts:
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Оставить как есть", callback_data=f"plan:keep:{event}"),
                InlineKeyboardButton(text="Выбрать другое время", callback_data=f"plan:move:{event}"),
            ]])
            await self.agent.tell(user, "В это время уже запланировано:\n" + "\n".join(conflicts[:8]),
                                  reply_markup=markup)
            return
        text = f"Дело {event} добавлено на {starts:%d.%m.%Y}.\n{line(starts, ends, title)}"
        if not any(periods.values()):
            text += "\nПодтверждённое расписание пока недоступно. Для сверки вступи в группу через /edu_join."
        await self.agent.tell(user, text + "\nНапомню в личке перед началом.")


def build_router(planner: PersonalPlanner) -> Router:
    router = Router(name="personal_planner")
    private = F.chat.type == ChatType.PRIVATE
    tell = planner.agent.tell

    async def prompt(user):
        await tell(user, f"{PROMPT}\n{EXAMPLE}. Дела сохраняются только в твоём личном плане.",
                   reply_markup=ForceReply())

    @router.message(private, Command("plan"), F.from_user)
    async def show(message: Message, command: CommandObject):
        await planner.show(message.from_user.id, (command.args or "сегодня").strip())

    @router.message(private, Command("plan_add"), F.from_user)
    async def add(message: Message, command: CommandObject):
        if command.args:
            await planner.add(message.from_user.id, command.args)
        else:
            await prompt(message.from_user.id)

    @router.message(private, Command("plan_remove"), F.from_user)
    async def remove(message: Message, command: CommandObject):
        event = (command.args or "").strip()
        if not re.fullmatch(r"[0-9]{1,16}", event):
            await tell(message.from_user.id, "Укажи номер дела из /plan, например /plan_remove 3.")
            return
        result = planner.store.write("DELETE FROM personal_events WHERE id=? AND user=?",
                                     int(event), message.from_user.id)
        await tell(message.from_user.id, "Дело удалено." if result.rowcount else "Дело не найдено.")

    @router.message(private, F.from_user, F.text, ~F.text.startswith("/"),
                    F.reply_to_message.text.startswith(PROMPT))
    async def reply(message: Message):
        source = message.reply_to_message.from_user
        if source and source.id == planner.agent.bot.id:
            await planner.add(message.from_user.id, message.text)

    @router.callback_query(F.data.regexp(r"^plan:(?:open|tomorrow|add|(?:keep|move):[0-9]{1,16})$"))
    async def click(call: CallbackQuery):
        if not call.message or call.message.chat.type != ChatType.PRIVATE:
            await call.answer("Открой личный чат с ботом.", show_alert=True)
            return
        await call.answer()
        user = call.from_user.id
        _, action, *event = call.data.split(":")
        if action in {"open", "tomorrow"}:
            await planner.show(user, "завтра" if action == "tomorrow" else "сегодня")
        elif action == "add":
            await prompt(user)
        elif action == "move":
            result = planner.store.write("DELETE FROM personal_events WHERE id=? AND user=? AND status='pending'",
                                         int(event[0]), user)
            if result.rowcount:
                await prompt(user)
            else:
                await tell(user, "Этот вариант уже недоступен. Открой /plan.")
        else:
            result = planner.store.write(
                "UPDATE personal_events SET status='active' WHERE id=? AND user=? AND status='pending' AND starts>?",
                int(event[0]), user, stamp(datetime.now(timezone.utc)),
            )
            text = ("Дело добавлено. Напомню о нём и о пересечении с парой, если оно сохранится."
                    if result.rowcount else "Этот вариант уже недоступен. Открой /plan.")
            await tell(user, text)

    return router
