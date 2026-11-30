"""Offline regression tests for Telegram routing, deadlines and personal progress."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.methods import AnswerCallbackQuery, EditMessageText, GetChat, GetChatMember, GetMe, SendMessage
from aiogram.types import ChatMemberAdministrator, ChatMemberLeft, ChatMemberMember, InlineKeyboardMarkup, Message, Update, User

from homework.agent import HomeworkAgent, deadline_for, discipline_options, profile_from_text
from homework.nlp import Assignment, Brief, HomeworkNLP, Lesson, LessonTurn, NLPResponseError, Part, StudySchedule, claim_number, next_lesson
from homework.planner import PersonalPlanner, build_router as build_planner_router
from homework.store import HomeworkStore
from homework.privacy import AGREEMENT_VERSION
from homework.schedule_knitu import faculty_items, group_identifier, parse_week
from homework.schedule_web import date_in_text, group_in_text, public_hostname, timetable_excerpt
from homework.telegram import build_router, schedule_preview, tools_for

BOT_ID = 99999
OWNER = 200
STUDENT = 201
OTHER = 202
OUTSIDER = 203
GROUP = -10001


def account(user):
    return User(id=user, first_name=f"User{user}", is_bot=user == BOT_ID,
                username="edu_test_bot" if user == BOT_ID else ("test_student" if user == STUDENT else None))


class TelegramSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.bot_admin = True
        self.allowed = {OWNER, STUDENT, OTHER, BOT_ID}

    async def close(self):
        pass

    async def stream_content(self, url, **kwargs):
        yield b""

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, SendMessage):
            return Message(
                message_id=1000 + len(self.calls), date=datetime.now(timezone.utc),
                chat={"id": method.chat_id, "type": "supergroup" if method.chat_id == GROUP else "private",
                      "title": "Marketing" if method.chat_id == GROUP else None},
                text=method.text, from_user=account(BOT_ID),
                reply_markup=method.reply_markup if isinstance(method.reply_markup, InlineKeyboardMarkup) else None,
            )
        if isinstance(method, (AnswerCallbackQuery, EditMessageText)):
            return True
        if isinstance(method, GetMe):
            return account(BOT_ID)
        if isinstance(method, GetChat):
            return SimpleNamespace(id=GROUP, type="supergroup", username="groupgentbiai")
        if isinstance(method, GetChatMember):
            if method.user_id == BOT_ID and not self.bot_admin:
                return ChatMemberMember(user=account(BOT_ID))
            if method.user_id in {OWNER, BOT_ID}:
                flags = {key: False for key in ChatMemberAdministrator.model_fields if key.startswith("can_")}
                return ChatMemberAdministrator(user=account(method.user_id), is_anonymous=False, **flags)
            if method.user_id in self.allowed:
                return ChatMemberMember(user=account(method.user_id))
            return ChatMemberLeft(user=account(method.user_id))
        raise AssertionError(type(method))

    def messages(self, recipient):
        return [call for call in self.calls if isinstance(call, SendMessage) and call.chat_id == recipient]


class HomeworkFlow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "test.db"
        self.store = HomeworkStore(self.path)
        self.addCleanup(self.store.close)
        for user in (OWNER, STUDENT, OTHER, OUTSIDER):
            self.store.record_agreement(user, AGREEMENT_VERSION)
        self.session = TelegramSession()
        self.bot = Bot(f"{BOT_ID}:test-token", session=self.session)
        self.nlp = AsyncMock(spec=HomeworkNLP)
        self.nlp.schedule.return_value = StudySchedule(lessons=[
            Lesson(subject="Маркетинг", weekday=4, at="10:00"),
        ])
        self.nlp.assignment.return_value = Assignment(
            is_homework=True, subject="Маркетинг", title="Рынок",
            due_type="explicit", due_at=datetime.now(timezone.utc) + timedelta(days=1),
            parts=[Part(number=1, text="Сравнить цены"), Part(number=4, text="Анализ конкурентов")],
        )
        self.nlp.brief.return_value = Brief(
            topic="Конкуренты", objective="Сравнить трёх конкурентов",
            format="презентация", priority="Нужны проверяемые источники",
        )
        self.nlp.tutor.side_effect = [
            LessonTurn(response="Пример: сравним признаки. Теперь попробуй сам."),
            LessonTurn(response="Разобрали пункт полностью.", solved=True),
        ]
        self.agent = HomeworkAgent(self.bot, self.store, self.nlp, {OWNER}, "eng")
        self.dispatcher = Dispatcher()
        self.dispatcher.include_router(build_router(self.agent, OWNER))
        self.index = 0

    async def send(self, user, text, chat=None, reply=None, photo=False, chat_shared=None):
        self.index += 1
        data = {
            "message_id": self.index, "from": account(user), "date": datetime.now(timezone.utc),
            "chat": {"id": chat or user, "type": "supergroup" if chat else "private"},
        }
        if photo:
            data.update(caption=text, photo=[{"file_id": "img", "file_unique_id": "u", "width": 640, "height": 480}])
        else:
            data["text"] = text
        if reply:
            data["reply_to_message"] = reply
        if chat_shared:
            data["chat_shared"] = chat_shared
        await self.dispatcher.feed_update(self.bot, Update(update_id=self.index, message=Message.model_validate(data)))
        return data

    async def choose(self, user, data, chat=None, message_id=None):
        self.index += 1
        update = Update.model_validate({
            "update_id": self.index, "callback_query": {
                "id": str(self.index), "from": account(user), "chat_instance": "fake", "data": data,
                "message": {"message_id": message_id or self.index, "date": datetime.now(timezone.utc),
                            "chat": {"id": chat or user, "type": "supergroup" if chat else "private"},
                            "from": account(BOT_ID)},
            },
        })
        await self.dispatcher.feed_update(self.bot, update)

    async def select_discipline(self, user=OWNER, index=0, task=None):
        task = task or self.store.one("SELECT id FROM edu_tasks ORDER BY id DESC LIMIT 1")["id"]
        draft, _ = self.store.intake_state(task)
        await self.choose(user, f"edu:draft:subject:{task}:{index}", chat=GROUP, message_id=draft["prompt"])

    def bot_reply(self, message_id):
        return {"message_id": message_id, "date": datetime.now(timezone.utc),
                "chat": {"id": GROUP, "type": "supergroup"}, "from": account(BOT_ID)}

    async def configure(self):
        today = datetime.now(timezone.utc).date()
        await self.send(OWNER, "/edu_setup")
        await self.send(OWNER, f"Вуз | Маркетинг | M-31 | 3 | 5 | {today-timedelta(days=1)} | "
                              f"{today+timedelta(days=30)} | UTC | 00:00 | к паре")
        await self.send(OWNER, "/edu_bind", GROUP)
        self.assertEqual(self.store.groups(), [])
        await self.send(OWNER, "https://t.me/groupgentbiai")
        await self.send(OWNER, "Четверг 10:00 Маркетинг")
        self.session.bot_admin = False
        await self.send(OWNER, "/edu_confirm")
        self.session.bot_admin = True
        await self.send(OWNER, "/edu_bind", GROUP - 1)
        self.assertFalse(self.store.groups())
        self.assertIn("не совпадает", self.session.messages(GROUP - 1)[-1].text)
        await self.send(OWNER, "/edu_bind", GROUP)
        return self.store.groups()[0]["code"]

    async def register(self, code, player):
        await self.send(player, f"/start edu_{code}")
        await self.send(player, f"Студент {player}")
        await self.send(player, str(player))

    async def test_deadline_tabs_scope_group_and_personal_lists(self):
        code = await self.configure()
        await self.register(code, STUDENT)
        period = self.store.period_rows(GROUP)[0]
        now = datetime.now(timezone.utc)

        def publish(subject, chat, source, due, assignee=None):
            task = self.store.put_task(chat, self.store.period_rows(chat)[0]["id"], source, subject, now.isoformat())
            self.store.publish_task(task["id"], subject, subject, due, "explicit",
                                    [Part(number=1, text="Пункт 1"), Part(number=2, text="Пункт 2")])
            if assignee:
                self.store.take(chat, task["id"], 1, assignee)
            return task["id"]

        future = (now + timedelta(days=1)).isoformat()
        past = (now - timedelta(days=1)).isoformat()
        publish("Будущая работа", GROUP, 1, future, STUDENT)
        completed = publish("Прошедшая работа", GROUP, 2, past, STUDENT)
        self.store.mark_done(completed, 1, STUDENT)
        publish("Чужой пункт", GROUP, 3, past, OTHER)
        publish("Срок уточняется", GROUP, 4, None)
        self.store.put_task(GROUP, period["id"], 5, "Черновик", now.isoformat())
        foreign = GROUP - 10
        self.store.put_period(foreign, OTHER, json.loads(period["profile"]), json.loads(period["schedule"]))
        publish("Соседняя группа", foreign, 2, past)

        await self.send(STUDENT, "/edu_tasks", GROUP)
        message = self.session.messages(GROUP)[-1]
        self.assertIn("Будущая работа", message.text)
        self.assertNotIn("Прошедшая работа", message.text)
        await self.choose(STUDENT, "edu:list:past:0", chat=GROUP)
        group_history = next(call for call in reversed(self.session.calls) if isinstance(call, EditMessageText))
        self.assertIn("Прошедшая работа", group_history.text)
        self.assertIn("Чужой пункт", group_history.text)
        self.assertNotIn("Соседняя группа", group_history.text)
        self.assertNotIn("Выполнено", group_history.text)
        await self.choose(STUDENT, "edu:list:undated:0", chat=GROUP)
        self.assertIn("Срок уточняется", self.session.calls[-1].text)
        self.assertNotIn("Черновик", self.session.calls[-1].text)

        await self.send(STUDENT, "/edu_tasks")
        self.assertIn("Будущая работа", self.session.messages(STUDENT)[-1].text)
        await self.choose(STUDENT, "edu:list:past:0")
        self.assertIn("Прошедшая работа", self.session.calls[-1].text)
        self.assertIn("Выполнено", self.session.calls[-1].text)
        self.assertNotIn("Чужой пункт", self.session.calls[-1].text)
        self.session.allowed.discard(STUDENT)
        await self.choose(STUDENT, "edu:list:upcoming:0")
        self.assertIn("/edu_join", self.session.calls[-1].text)
        self.assertNotIn("Будущая работа", self.session.calls[-1].text)

    async def test_personal_plan_checks_parity_and_keeps_events_private(self):
        zone = ZoneInfo("Europe/Moscow")
        tomorrow = datetime.now(zone).date() + timedelta(days=1)
        profile = profile_from_text(
            f"Вуз | Маркетинг | М-31 | 3 | 5 | {tomorrow - timedelta(days=1)} | "
            f"{tomorrow + timedelta(days=30)} | {zone.key} | 09:00 | к паре"
        )
        profile.update(week_reference=tomorrow.isoformat(), reference_parity="even")
        self.store.put_period(GROUP, OWNER, profile, [
            {"subject": "Практика", "weekday": tomorrow.isoweekday(), "at": "14:00",
             "ends_at": "15:30", "weeks": "even"},
            {"subject": "Другая неделя", "weekday": tomorrow.isoweekday(), "at": "15:00",
             "ends_at": "16:00", "weeks": "odd"},
        ])
        self.store.write("INSERT INTO edu_students(chat,user,name) VALUES(?,?,?)", GROUP, STUDENT, "Студент")
        planner = PersonalPlanner(self.agent, zone)
        self.dispatcher = Dispatcher()
        self.dispatcher.include_router(build_planner_router(planner))
        self.dispatcher.include_router(build_router(self.agent, OWNER))

        await self.send(STUDENT, "/start")
        self.assertIn("Личный план", str(self.session.messages(STUDENT)[-1].reply_markup))
        await self.choose(STUDENT, "plan:add")
        prompt = self.session.messages(STUDENT)[-1].text
        await self.send(STUDENT, "завтра с 14:30 до 15:00 тренировка", reply={
            "message_id": 1000, "date": datetime.now(timezone.utc), "chat": {"id": STUDENT, "type": "private"},
            "from": account(BOT_ID), "text": prompt,
        })
        warning = self.session.messages(STUDENT)[-1].text
        self.assertIn("Практика", warning)
        self.assertNotIn("Другая неделя", warning)
        event = self.store.one("SELECT * FROM personal_events")
        self.assertEqual(event["status"], "pending")
        await self.choose(OWNER, f"plan:keep:{event['id']}")
        await self.send(OWNER, f"/plan_remove {event['id']}")
        self.assertEqual(self.store.one("SELECT status FROM personal_events")["status"], "pending")
        await self.choose(STUDENT, f"plan:keep:{event['id']}")
        await self.send(STUDENT, "/plan завтра")
        self.assertIn("тренировка", self.session.messages(STUDENT)[-1].text)
        await self.send(OWNER, "/plan завтра")
        self.assertNotIn("тренировка", self.session.messages(OWNER)[-1].text)
        await self.send(STUDENT, "/plan_add завтра 15:30–16:00 прогулка")
        self.assertIn("добавлено", self.session.messages(STUDENT)[-1].text)
        now = datetime.fromisoformat(event["starts"]) - timedelta(minutes=9)
        await planner.remind(now)
        self.assertIn("В это время есть пара", self.session.messages(STUDENT)[-1].text)
        count = len(self.session.messages(STUDENT))
        await planner.remind(now)
        self.assertEqual(len(self.session.messages(STUDENT)), count)
        self.assertFalse(self.session.messages(GROUP))
        await self.send(STUDENT, f"/plan_remove {event['id']}")
        self.assertIsNone(self.store.one("SELECT 1 FROM personal_events WHERE id=?", event["id"]))

    async def test_groups_dashboard_only_discloses_groups_to_their_owner(self):
        await self.configure()
        self.agent.owners.add(OTHER)
        base = self.store.period_rows(GROUP)[0]
        foreign = GROUP - 10
        profile = json.loads(base["profile"])
        self.store.put_period(foreign, OTHER, {**profile, "name": "ЧУЖАЯ-42", "university": "Другой вуз"},
                              json.loads(base["schedule"]))
        self.dispatcher = Dispatcher()
        self.dispatcher.include_router(build_router(self.agent, editorial_admin=0))
        await self.send(OWNER, "/start")
        self.assertIn("Мои группы", str(self.session.messages(OWNER)[-1].reply_markup))
        await self.choose(OWNER, "edu:groups:list:0")
        menu = self.session.messages(OWNER)[-1].reply_markup.inline_keyboard
        self.assertEqual(len(menu), 1)
        self.assertIn("M-31", menu[0][0].text)
        self.assertNotIn("ЧУЖАЯ", menu[0][0].text)
        before = len(self.session.messages(OWNER))
        await self.choose(OWNER, f"edu:groups:open:{foreign}")
        await self.choose(OWNER, f"edu:groups:schedule:{foreign}")
        self.assertEqual(len(self.session.messages(OWNER)), before)
        await self.choose(OWNER, f"edu:groups:open:{GROUP}")
        self.assertIn("Расписание сохранено", self.session.messages(OWNER)[-1].text)
        await self.choose(OWNER, f"edu:groups:schedule:{GROUP}")
        self.assertEqual(self.store.dialog(OWNER)[1]["chat"], GROUP)
        before = len(self.session.messages(STUDENT))
        await self.choose(STUDENT, f"edu:groups:open:{GROUP}")
        self.assertEqual(len(self.session.messages(STUDENT)), before)

    async def test_selecting_an_existing_group_opens_its_saved_schedule(self):
        await self.configure()
        original = dict(self.store.period_rows(GROUP)[0])
        await self.send(OWNER, "/edu_setup")
        await self.send(OWNER, f"Другой вуз | Химия | Новый черновик | 4 | 7 | {original['start']} | "
                              f"{original['end']} | UTC | 18:00 | уточнять")
        await self.send(OWNER, "https://t.me/groupgentbiai")
        self.assertIn("M-31", self.session.messages(OWNER)[-1].text)
        self.assertIn("Расписание сохранено", self.session.messages(OWNER)[-1].text)
        self.assertEqual(dict(self.store.period_rows(GROUP)[0]), original)

    async def test_agreement_is_required_before_new_join(self):
        code = await self.configure()
        self.store.write("DELETE FROM edu_agreements WHERE user=?", STUDENT)
        await self.send(STUDENT, f"/start edu_{code}")
        self.assertEqual(self.store.dialog(STUDENT)[0], "agreement")
        await self.choose(STUDENT, "edu:home:privacy")
        self.assertIn("Конфиденциальность", self.session.messages(STUDENT)[-1].text)
        self.assertFalse(self.store.agreed(STUDENT, AGREEMENT_VERSION))
        await self.choose(STUDENT, "edu:home:accept")
        self.assertTrue(self.store.agreed(STUDENT, AGREEMENT_VERSION))
        self.assertEqual(self.store.dialog(STUDENT), ("join_name", {"code": code}))
        await self.send(STUDENT, "Коля")
        await self.send(STUDENT, str(STUDENT))
        self.assertEqual(self.store.one("SELECT name FROM edu_students WHERE user=?", STUDENT)["name"], "Коля")

    async def test_student_name_and_telegram_identity_are_separate(self):
        code = await self.configure()
        await self.send(STUDENT, f"/start edu_{code}")
        await self.send(STUDENT, "Коля")
        self.assertIn("Telegram-профиль", self.session.messages(STUDENT)[-1].text)
        await self.send(STUDENT, str(OTHER))
        await self.send(STUDENT, "https://t.me/other_student")
        self.assertIn("не совпадает", self.session.messages(STUDENT)[-1].text)
        self.assertFalse(self.store.one("SELECT 1 FROM edu_students WHERE user=?", STUDENT))
        await self.send(STUDENT, "https://t.me/Test_Student")
        row = self.store.one("SELECT * FROM edu_students WHERE chat=? AND user=?", GROUP, STUDENT)
        self.assertEqual(row["name"], "Коля")

        await self.choose(OTHER, "edu:home:join")
        await self.send(OTHER, "Дима")
        await self.choose(OTHER, "edu:home:identity")
        self.assertIn("Теперь введи код учебной группы", self.session.messages(OTHER)[-1].text)
        await self.send(OTHER, code)
        self.assertEqual(self.store.one("SELECT * FROM edu_students WHERE user=?", OTHER)["name"], "Дима")

    async def test_owner_menu_and_guided_setup_buttons(self):
        await self.send(OUTSIDER, "/start")
        outsider_menu = self.session.messages(OUTSIDER)[-1]
        self.assertNotIn("edu:home:setup", str(outsider_menu.reply_markup))
        await self.choose(OUTSIDER, "edu:home:setup")
        self.assertEqual(self.store.dialog(OUTSIDER)[0], None)

        await self.send(STUDENT, "/start")
        await self.choose(STUDENT, "edu:home:tasks")
        self.assertIn("заданий нет", self.session.messages(STUDENT)[-1].text)

        # Production runs without the editorial router, so /start belongs to homework.
        self.dispatcher = Dispatcher()
        self.dispatcher.include_router(build_router(self.agent, editorial_admin=0))
        await self.send(OWNER, "/start")
        self.assertIn("edu:home:setup", str(self.session.messages(OWNER)[-1].reply_markup))
        await self.choose(OWNER, "edu:home:setup")
        self.assertIn("вуз", self.session.messages(OWNER)[-1].text)
        for value in ("ВШЭ", "Маркетинг", "М-31"):
            await self.send(OWNER, value)
        await self.send(OWNER, "первый")
        self.assertIn("Введите число", self.session.messages(OWNER)[-1].text)
        await self.send(OWNER, "/start")
        self.assertIn("edu:home:resume", str(self.session.messages(OWNER)[-1].reply_markup))
        await self.choose(OWNER, "edu:home:resume")
        self.assertIn("курсе", self.session.messages(OWNER)[-1].text)
        today = datetime.now(timezone.utc).date()
        for value in ("3", "5", str(today-timedelta(days=1)), str(today+timedelta(days=30))):
            await self.send(OWNER, value)
        await self.choose(OWNER, "edu:profile:7:1")
        await self.choose(OWNER, "edu:profile:8:0")
        await self.choose(OWNER, "edu:profile:9:1")
        keyboard = self.session.messages(OWNER)[-1].reply_markup
        request = keyboard.keyboard[0][0].request_chat
        self.assertFalse(request.chat_is_channel)
        payload = {"request_id": request.request_id, "chat_id": GROUP, "title": "Учебная группа"}
        await self.send(OWNER, None, chat_shared=dict(payload, request_id=request.request_id + 1))
        self.assertEqual(self.store.dialog(OWNER)[0], "group_target")
        await self.send(OWNER, None, chat_shared=payload)
        self.assertIn("Нужно расписание", self.session.messages(OWNER)[-1].text)
        await self.send(OWNER, "Четверг 10:00 Маркетинг")
        self.assertIn("edu:home:confirm", str(self.session.messages(OWNER)[-1].reply_markup))
        await self.choose(OWNER, "edu:home:confirm")
        self.assertIn("Telegram-группа подключена", self.session.messages(OWNER)[-1].text)
        profile = json.loads(self.store.period_rows(GROUP)[0]["profile"])
        self.assertEqual((profile["university"], profile["course"], profile["semester"]), ("ВШЭ", 3, 5))
        self.assertEqual((profile["zone"], profile["remind"], profile["default"]), ("Asia/Ashgabat", "09:00", "к паре"))

    async def test_schedule_lookup_and_group_code_correction(self):
        today = datetime.now(timezone.utc).date()
        start, end = today - timedelta(days=6), today + timedelta(days=50)
        await self.send(OWNER, "/edu_setup")
        await self.send(OWNER, f"КНИТУ | Химия | 999 | 3 | 5 | {start} | {end} | UTC | 08:00 | уточнять")
        await self.send(OWNER, "https://t.me/groupgentbiai")
        with (patch("homework.telegram.search_timetable", new_callable=AsyncMock) as search,
              patch("homework.telegram.load_knitu_schedule", side_effect=ValueError("No direct result"))):
            search.return_value = None
            await self.choose(OWNER, "edu:home:find")
            self.assertIn("не нашёл", self.session.messages(OWNER)[-1].text.lower())
            self.assertEqual(search.call_args.args[0]["name"], "999")
            await self.choose(OWNER, "edu:home:groupcode")
            await self.send(OWNER, "123")
            tomorrow = today + timedelta(days=1)
            self.nlp.schedule.return_value = StudySchedule(
                lessons=[
                    Lesson(subject="Химия", weekday=tomorrow.isoweekday(), at="09:00", weeks="even"),
                    Lesson(subject="Математика", weekday=tomorrow.isoweekday(), at="08:00", weeks="odd"),
                ],
                valid_from=start, valid_until=end, week_reference=tomorrow, reference_parity="even",
            )
            search.return_value = ("https://www.kstu.ru/timetable", f"123 {start} {end}", True)
            await self.choose(OWNER, "edu:home:find")
            self.assertEqual(search.call_args.args[0]["name"], "123")
        preview = self.session.messages(OWNER)[-2].text
        self.assertIn(f"Завтра, {tomorrow:%d.%m.%Y} · чётная неделя", preview)
        self.assertIn("https://www.kstu.ru/timetable", preview)
        self.assertIn("Нечётная неделя", preview)
        self.assertIn("Чётная неделя", preview)
        self.assertEqual(self.store.dialog(OWNER)[0], "schedule_confirm")
        self.assertFalse(self.store.groups())
        await self.choose(OWNER, "edu:home:photo")
        self.nlp.schedule.return_value = StudySchedule(
            lessons=[Lesson(subject="Архив", weekday=1, at="09:00")],
            valid_until=start - timedelta(days=1),
        )
        self.agent.read_message = AsyncMock(return_value="Опубликован старый учебный семестр")
        await self.send(OWNER, "", photo=True)
        self.assertIn("не покрывают указанный семестр", self.session.messages(OWNER)[-1].text)
        self.assertEqual(self.store.dialog(OWNER)[0], "schedule")

    async def test_knitu_group_link_uses_dated_official_schedule(self):
        today = datetime.now(timezone.utc).date()
        start, end = today - timedelta(days=6), today + timedelta(days=50)
        await self.send(OWNER, "/edu_setup")
        await self.send(OWNER, f"КНИТУ | ИУИ | 341-3124 | 3 | 5 | {start} | {end} | UTC | 08:00 | уточнять")
        await self.send(OWNER, "https://t.me/groupgentbiai")
        url = "https://www.kstu.ru/www_Ggrid.jsp?x=www_GFgrid&d=2026-11-30&f=243&g=47297"
        supplied = StudySchedule(
            lessons=[Lesson(subject="Химия", weekday=(today+timedelta(days=1)).isoweekday(),
                            at="09:00", weeks="even")],
            valid_from=start, valid_until=end, week_reference=today, reference_parity="even",
        )
        with patch("homework.telegram.load_knitu_schedule", return_value=(url, supplied)) as loader:
            await self.send(OWNER, url)
        self.assertEqual(loader.call_args.kwargs["source"], url)
        self.nlp.schedule.assert_not_awaited()
        self.assertEqual(self.store.dialog(OWNER)[0], "schedule_confirm")
        self.assertIn("КНИТУ", self.session.messages(OWNER)[-2].text)

    async def test_bad_schedule_result_has_a_friendly_retry_and_keeps_group(self):
        today = datetime.now(timezone.utc).date()
        await self.send(OWNER, "/edu_setup")
        await self.send(OWNER, f"КНИТУ | Химия | 341-3124 | 3 | 5 | {today} | "
                              f"{today+timedelta(days=30)} | UTC | 08:00 | уточнять")
        await self.send(OWNER, "https://t.me/groupgentbiai")
        await self.send(OWNER, "Четверг 10:00 Маркетинг")
        self.assertEqual(self.store.dialog(OWNER)[0], "schedule_confirm")
        self.nlp.schedule.side_effect = NLPResponseError("internal detail: errors.pydantic.dev/missing")
        await self.send(OWNER, "Вторник 09:00 Химия")
        response = self.session.messages(OWNER)[-1].text
        self.assertIn("Не удалось надёжно прочитать расписание", response)
        self.assertNotIn("pydantic", response)
        state, data = self.store.dialog(OWNER)
        self.assertEqual(state, "schedule")
        self.assertEqual(data["target_chat"], GROUP)
        self.assertEqual(data["profile"]["name"], "341-3124")
        self.assertNotIn("schedule", data)
        await self.choose(OWNER, "edu:home:confirm")
        self.assertFalse(self.store.groups())

    async def test_group_onboarding_photo_claims_reminders_and_both_modes(self):
        code = await self.configure()
        self.assertIn(f"start=edu_{code}", self.session.messages(GROUP)[-1].text)
        for user in (STUDENT, OTHER, OUTSIDER):
            await self.register(code, user)
        self.assertFalse(self.store.one("SELECT 1 FROM edu_students WHERE user=?", OUTSIDER))

        self.agent.read_message = AsyncMock(return_value=(
            "/task Маркетинг\n5. Предыдущий список\n6. Его продолжение\n30.11.2026\n"
            "1. Сравнить цены\n4. Анализ конкурентов"
        ))
        self.nlp.assignment.return_value = self.nlp.assignment.return_value.model_copy(update={
            "parts": [Part(number=1, text="Ошибочно перенумерованный пункт")],
        })
        photo = await self.send(OWNER, "/task Маркетинг", GROUP, photo=True)
        self.assertTrue(self.agent.read_message.await_args.args[0].photo)
        await self.send(OWNER, "/task", GROUP, reply=photo)
        self.nlp.assignment.assert_not_awaited()
        task = self.store.one("SELECT id,status FROM edu_tasks")
        state, _ = self.store.intake_state(task["id"])
        self.assertEqual(task["status"], "draft")
        self.assertEqual(state["stage"], "photo_review")
        self.assertIn("Список 2 · 30.11.2026", str(self.session.messages(GROUP)[-1].reply_markup))
        await self.choose(STUDENT, f"edu:draft:ocr:{task['id']}:1", chat=GROUP, message_id=state["prompt"])
        self.assertEqual(self.store.intake_state(task["id"])[0]["stage"], "photo_review")
        await self.choose(OWNER, f"edu:draft:ocr:{task['id']}:1", chat=GROUP, message_id=state["prompt"])
        await self.select_discipline()
        self.assertEqual(self.nlp.assignment.await_count, 1)
        self.assertNotIn("Предыдущий список", self.nlp.assignment.await_args.args[0])
        self.assertIn("«Я беру 1»", self.session.messages(GROUP)[-1].text)
        await self.send(STUDENT, "Я беру 5", GROUP, reply=photo)
        self.assertIn("нет пункта 5", self.session.messages(GROUP)[-1].text)
        await self.send(STUDENT, "Я беру 4", GROUP, reply=photo)
        student_delivery = self.session.messages(STUDENT)[-1]
        self.assertIn("Анализ конкурентов", student_delivery.text)
        await self.send(OTHER, "Я беру №4", GROUP, reply=photo)
        self.assertIn("уже занят", self.session.messages(GROUP)[-1].text)
        await self.send(OTHER, "я беру 1", GROUP, reply=photo)
        self.assertIn("Сравнить цены", self.session.messages(OTHER)[-1].text)

        now = datetime.now(timezone.utc)
        group = self.store.groups()[0]
        self.session.calls.clear()
        await self.agent.remind_group(group, now)
        await self.agent.remind_group(group, now)
        self.assertEqual(len(self.session.messages(GROUP)), 1)
        self.assertIn("Взятые пункты: 1, 4.", self.session.messages(GROUP)[0].text)
        self.assertEqual(len(self.session.messages(STUDENT)), 1)
        self.assertNotIn("Сравнить цены", self.session.messages(STUDENT)[0].text)
        self.assertNotIn("Анализ конкурентов", self.session.messages(OTHER)[0].text)
        self.assertEqual(self.session.messages(OUTSIDER), [])

        task = self.store.one("SELECT id FROM edu_tasks")["id"]
        await self.choose(STUDENT, f"edu:brief:{task}:4")
        await self.send(STUDENT, "Презентация, конкуренты, главное проверяемые источники")
        self.assertNotIn("Gamma", self.session.messages(STUDENT)[-1].text)
        confirm = self.session.messages(STUDENT)[-1].reply_markup.inline_keyboard[0][0].callback_data
        await self.choose(STUDENT, confirm)
        self.assertTrue(any("Gamma Plus" in msg.text for msg in self.session.messages(STUDENT)))
        self.assertTrue(any("Что нужно сделать: Сравнить трёх конкурентов" in msg.text
                            for msg in self.session.messages(STUDENT)))
        self.assertFalse(self.store.assigned(task, 4, STUDENT)["done"])

        await self.choose(OTHER, f"edu:tutor:{task}:1")
        await self.send(OTHER, "Сравнил цены по категориям")
        self.assertTrue(self.store.assigned(task, 1, OTHER)["done"])
        self.assertEqual(self.nlp.tutor.await_args.args[0], "Сравнить цены")
        reopened = HomeworkStore(self.path)
        try:
            self.assertEqual(reopened.assigned(task, 4, STUDENT)["assignee"], STUDENT)
            self.assertTrue(reopened.assigned(task, 1, OTHER)["done"])
        finally:
            reopened.close()

    async def test_new_semester_keeps_membership_and_requires_a_new_schedule(self):
        code = await self.configure()
        await self.register(code, STUDENT)
        first = self.store.period_rows(GROUP)[0]
        start = date.fromisoformat(first["end"]) + timedelta(days=1)
        await self.send(OWNER, f"/edu_semester {code}")
        await self.send(OWNER, f"Вуз | Маркетинг | M-31 | 3 | 6 | {start} | "
                              f"{start+timedelta(days=120)} | UTC | 00:00 | уточнять")
        await self.send(OWNER, "/edu_confirm")
        self.assertEqual(len(self.store.period_rows(GROUP)), 1)
        self.nlp.schedule.return_value = StudySchedule(lessons=[Lesson(subject="Аналитика", weekday=2, at="09:00")])
        await self.send(OWNER, "Вторник 09:00 Аналитика")
        await self.send(OWNER, "/edu_confirm")
        new = self.agent.period(GROUP, datetime.combine(start, datetime.min.time(), timezone.utc))
        self.assertEqual(json.loads(new["profile"])["semester"], 6)
        self.assertEqual(json.loads(new["schedule"])[0]["subject"], "Аналитика")
        self.assertEqual(json.loads(first["profile"])["semester"], 5)
        self.assertTrue(self.store.one("SELECT 1 FROM edu_students WHERE chat=? AND user=?", GROUP, STUDENT))

    async def test_screenshot_is_accepted_and_model_does_not_choose_json(self):
        code = await self.configure()
        await self.register(code, STUDENT)
        self.nlp.assignment.return_value = Assignment(
            is_homework=True, subject="Маркетинг",
            due_type="explicit", due_at=datetime.now(timezone.utc) + timedelta(days=1),
            parts=[Part(number=1, text="Проверить карточку товарного знака в реестре ФИПС")],
        )
        await self.send(OWNER, "/task Проверить карточку товарного знака", GROUP)
        await self.select_discipline()
        self.nlp.brief.return_value = Brief(
            topic="РОСКОШЬ", objective="Собрать сведения из карточки",
            format="JSON", priority="Проверяемая карточка ФИПС",
        )
        await self.choose(STUDENT, "edu:brief:1:1")
        await self.send(STUDENT, "Карточка РОСКОШЬ из ФИПС")
        self.assertIn("Осталось уточнить: формат сдачи", self.session.messages(STUDENT)[-1].text)
        self.agent.read_message = AsyncMock(return_value="РОСКОШЬ. Правообладатель указан в карточке.")
        await self.send(STUDENT, "", photo=True)
        self.assertIn("РОСКОШЬ", self.nlp.brief.await_args.kwargs["source_text"])
        state, data = self.store.dialog(STUDENT)
        self.assertEqual(state, "brief_confirm")
        self.assertEqual(data["brief"]["format"], "скриншот")
        callback = self.session.messages(STUDENT)[-1].reply_markup.inline_keyboard[0][0].callback_data
        await self.choose(STUDENT, callback)
        self.assertTrue(any("Текст с предоставленного скриншота" in x.text
                            for x in self.session.messages(STUDENT)))
        await self.choose(STUDENT, "edu:tutor:1:1")
        await self.send(STUDENT, "", photo=True)
        self.assertIn("Текст, распознанный на скриншоте", self.nlp.tutor.await_args.args[-1])
        self.assertIn("РОСКОШЬ", self.nlp.tutor.await_args.args[-1])

    async def test_task_asks_for_unique_discipline_types_and_preserves_condition(self):
        self.nlp.schedule.return_value = StudySchedule(lessons=[
            Lesson(subject="Информационное право", weekday=2, at="09:00", kind="ЛЕКЦ"),
            Lesson(subject="Информационное право", weekday=3, at="09:00", kind="ПЗ", weeks="odd"),
            Lesson(subject="Информационное право (ПЗ)", weekday=3, at="09:00", weeks="even"),
        ])
        await self.configure()
        await self.send(OWNER, "/task", GROUP)
        initial = self.store.intake_state(1)[0]
        self.assertEqual(initial["stage"], "body")
        self.assertIn("Пришлите условие", self.session.messages(GROUP)[-1].text)
        condition = "Найти товарный знак и указать, кто правообладатель."
        await self.send(OTHER, "Это ответ не автора", GROUP, reply=self.bot_reply(initial["prompt"]))
        self.assertEqual(self.store.intake_state(1)[0]["stage"], "body")
        await self.send(OWNER, condition, GROUP, reply=self.bot_reply(initial["prompt"]))
        choices = self.session.messages(GROUP)[-1].reply_markup.inline_keyboard
        self.assertEqual([row[0].text for row in choices],
                         ["Информационное право · лекция", "Информационное право · практика"])
        await self.select_discipline(OTHER, index=1)
        self.nlp.assignment.assert_not_awaited()
        self.nlp.assignment.return_value = Assignment(
            is_homework=True, subject="Неверная догадка", due_type="unclear",
            questions=["Кто правообладатель?"],
        )
        await self.select_discipline(index=1)
        response = self.session.messages(GROUP)[-1].text
        self.assertIn("Укажите срок", response)
        self.assertNotIn("Кто правообладатель?", response)
        pending = self.store.intake_state(1)[0]
        due = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d 18:00")
        await self.send(OWNER, due, GROUP, reply=self.bot_reply(pending["prompt"]))
        self.assertIn("Информационное право (практика)", self.session.messages(GROUP)[-1].text)
        self.assertEqual(self.store.one("SELECT text FROM edu_parts")["text"], condition)

    async def test_group_digest_identifies_a_single_unclaimed_part(self):
        await self.configure()
        self.nlp.assignment.return_value = Assignment(
            is_homework=True, subject="Маркетинг", title="Маркетинг",
            due_type="explicit", due_at=datetime.now(timezone.utc) + timedelta(days=1),
            parts=[Part(number=1, text="Сравнить товарные знаки")],
        )
        await self.send(OWNER, "/task Сравнить товарные знаки", GROUP)
        await self.select_discipline()
        self.session.calls.clear()
        group = self.store.groups()[0]
        await self.agent.remind_group(group, datetime.now(timezone.utc))
        digest = self.session.messages(GROUP)[0].text
        self.assertIn("Задание #1 · Маркетинг", digest)
        self.assertEqual(digest.count("Маркетинг"), 1)
        self.assertIn("Пункт 1 — пока свободен.", digest)
        self.assertIn("«Я беру 1»", digest)

    async def test_edu_fix_notice_is_only_sent_to_the_group_owner(self):
        await self.configure()
        self.nlp.assignment.return_value = Assignment(
            is_homework=True, subject="Маркетинг", parts=[Part(number=1, text="Пример")],
            due_type="unclear",
        )
        await self.send(OWNER, "/task Маркетинг", GROUP)
        before = len(self.session.messages(GROUP))
        await self.send(OWNER, "/edu_fix 1 Маркетинг, пример задания")
        self.assertIn("/edu_fix 1", self.session.messages(OWNER)[-1].text)
        self.assertEqual(len(self.session.messages(GROUP)), before)
        self.assertEqual(self.store.one("SELECT status FROM edu_tasks")["status"], "draft")

    async def test_unresolved_deadline_stays_in_draft(self):
        await self.configure()
        self.nlp.assignment.return_value = Assignment(
            is_homework=True, subject="Маркетинг", parts=[Part(number=1, text="Пример")],
            due_type="unclear", questions=["Когда сдавать?"],
        )
        await self.send(OWNER, "/task Маркетинг", GROUP)
        await self.select_discipline()
        self.assertEqual(self.store.one("SELECT status FROM edu_tasks")["status"], "draft")
        self.assertIn("Укажите срок", self.session.messages(GROUP)[-1].text)
        self.assertFalse(self.store.all("SELECT * FROM edu_parts"))


class HomeworkNLPTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_lesson_field_is_retried_with_schema_feedback(self):
        client = SimpleNamespace(complete=AsyncMock(side_effect=[
            '{"lessons":[{"weekday":2,"at":"09:00"}]}',
            '{"lessons":[{"subject":"Химия","weekday":2,"at":"09:00"}]}',
        ]))
        calls = []
        parser = HomeworkNLP(client, "test-model", lambda: calls.append(True) or True)
        with self.assertLogs("homework.nlp", level="WARNING"):
            result = await parser.schedule("Вторник, 09:00 — Химия")
        self.assertEqual(result.lessons[0].subject, "Химия")
        self.assertEqual(len(calls), 2)
        self.assertIn("lessons.0.subject (missing)", client.complete.call_args.args[1])

    async def test_unreadable_schedule_can_return_questions(self):
        client = SimpleNamespace(complete=AsyncMock(return_value='{"questions":["Какой день недели?"]}'))
        parser = HomeworkNLP(client, "test-model", lambda: True)
        result = await parser.schedule("09:00 — Химия")
        self.assertEqual(result.questions, ["Какой день недели?"])
        client.complete.assert_awaited_once()


class ScheduleTests(unittest.TestCase):
    def test_schedule_alternation_and_non_matching_subject(self):
        zone = ZoneInfo("Europe/Moscow")
        since, until = date(2026, 11, 2), date(2026, 11, 30)
        lessons = [Lesson(subject="Маркетинг", weekday=4, at="10:00", weeks="even")]
        now = datetime(2026, 11, 3, 10, tzinfo=zone)
        self.assertEqual(next_lesson(lessons, "маркетинг", now, since, until, zone),
                         datetime(2026, 11, 12, 10, tzinfo=zone))
        self.assertIsNone(next_lesson(lessons, "Физика", now, since, until, zone))

    def test_timetable_preview_and_public_source_checks(self):
        profile = profile_from_text("КФУ | Химия | М-31 | 3 | 5 | 2026-11-01 | 2026-12-30 | UTC | 09:00 | к паре")
        tomorrow = date(2026, 11, 3)
        schedule = StudySchedule(lessons=[Lesson(subject="Химия", weekday=2, at="10:00", room="101")])
        preview = schedule_preview(schedule, profile, tomorrow)
        self.assertIn("Завтра, 03.11.2026\nВт 10:00 — Химия · 101", preview)
        self.assertIn("Расписание одинаковое каждую неделю", preview)
        self.assertTrue(group_in_text("М-31", "Учебная группа М – 31"))
        self.assertFalse(group_in_text("М-31", "Учебная группа М-311"))
        self.assertTrue(date_in_text(tomorrow, "с 3.11.2026"))
        self.assertFalse(date_in_text(tomorrow, "с 03.11.2025"))
        self.assertEqual(public_hostname("https://kpfu.ru/timetable"), "kpfu.ru")
        for url in ("http://kpfu.ru/", "https://localhost/", "https://127.0.0.1/",
                    "https://pro.example:8888/", "https://user@kpfu.ru/"):
            with self.assertRaises(ValueError):
                public_hostname(url)

    def test_knitu_parses_official_dated_cells_and_group_identifier(self):
        index = """<div onclick="document.form3.f.value='243'; document.form3.submit();"><b>ИУИ</b> Институт</div>
        <div onclick="form2.action='www_Ggrid.jsp'; document.form2.g.value='47297'; document.form2.submit();">341-3124</div>"""
        self.assertEqual(faculty_items(index), [("243", "ИУИ Институт")])
        self.assertEqual(group_identifier(index, "341-3124"), "47297")
        self.assertIsNone(group_identifier(index, "341-312"))
        document = """<title>Расписание группы 341-3124 ИУИ</title>
        чётная неделя. <a>01.09.2026</a> - 24.01.2027
        <table class="brstu-table"><tr><td>Время</td><td>30.11.2026 ПОНЕДЕЛЬНИК</td><td>01.12.2026 ВТОРНИК</td></tr>
        <tr><td>1 пара<br>08:00-09:30</td><td><b></b><br/><br></td>
        <td><b>В-101</b><br>Химия (ЛЕКЦ)<br>1 сен - 30 дек<br><a>Преподаватель</a></td></tr></table>"""
        week = parse_week(document, "341-3124", date(2026, 12, 1))
        self.assertEqual(week.parity, "even")
        self.assertEqual((week.lessons[0].weekday, week.lessons[0].room, week.lessons[0].kind), (2, "В-101", "ЛЕКЦ"))
        with self.assertRaises(ValueError):
            parse_week(document, "341-3124", date(2026, 12, 8))
        with self.assertRaises(ValueError):
            parse_week(document, "341-312", date(2026, 12, 1))

    def test_public_excerpt_finds_group_late_in_source(self):
        text = "С 01.09.2026 по 31.12.2026\n" + "другая строка " * 2500 + " Группа 341-3124: Химия, 09:00 "
        excerpt = timetable_excerpt("341-3124", text)
        self.assertIn("31.12.2026", excerpt)
        self.assertIn("Группа 341-3124: Химия, 09:00", excerpt)
        self.assertLessEqual(len(excerpt), 18000)

    def test_source_can_cover_only_part_of_semester(self):
        profile = profile_from_text("КНИТУ | Химия | 341-3124 | 3 | 5 | 2026-09-01 | 2027-01-31 | UTC | 09:00 | к паре")
        schedule = StudySchedule(
            lessons=[Lesson(subject="Химия", weekday=2, at="09:00")],
            valid_from=date(2026, 9, 1), valid_until=date(2026, 12, 31),
        )
        self.assertIn("Вт 09:00 — Химия", schedule_preview(schedule, profile, date(2026, 12, 1)))
        self.assertIn("Источник не покрывает эту дату", schedule_preview(schedule, profile, date(2027, 1, 5)))
        profile["schedule_until"] = "2026-12-31"
        period = {"profile": json.dumps(profile), "start": profile["start"], "end": profile["end"],
                  "schedule": json.dumps([lesson.model_dump(mode="json") for lesson in schedule.lessons])}
        data = Assignment(is_homework=True, subject="Химия", due_type="next_class")
        self.assertEqual(deadline_for(data, period, datetime(2026, 12, 29, 10, tzinfo=timezone.utc)),
                         (None, "schedule"))

    def test_local_quota_persists(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "quota.db"
            store = HomeworkStore(path)
            try:
                self.assertTrue(store.reserve_model_request(1))
            finally:
                store.close()
            restored = HomeworkStore(path)
            try:
                self.assertFalse(restored.reserve_model_request(1))
            finally:
                restored.close()

    def test_lesson_type_deduplication_and_next_practice_deadline(self):
        lessons = [
            {"subject": "Право", "kind": "ЛЕКЦ", "weekday": 2, "at": "09:00"},
            {"subject": "Право (ПЗ)", "weekday": 3, "at": "09:00"},
            {"subject": "Право", "kind": "практическое занятие", "weekday": 4, "at": "09:00"},
            {"subject": "Право", "weekday": 4, "at": "10:00"},
        ]
        self.assertEqual([x["kind"] for x in discipline_options(lessons)], ["лекция", "практика"])
        start, end = "2026-11-02", "2026-12-30"
        period = {"profile": json.dumps({"zone": "UTC", "default": "к паре"}), "start": start, "end": end,
                  "schedule": json.dumps(lessons)}
        parsed = Assignment(is_homework=True, subject="Право", due_type="next_class")
        reference = datetime(2026, 11, 2, 10, tzinfo=timezone.utc)
        self.assertEqual(deadline_for(parsed, period, reference, lesson_kind="практика")[0],
                         datetime(2026, 11, 4, 9, tzinfo=timezone.utc))

    def test_deadlines_and_claims(self):
        profile = profile_from_text("Вуз | Маркетинг | М-31 | 3 | 5 | 2026-11-01 | 2026-12-30 | UTC | 09:00 | к паре")
        self.assertEqual((profile["course"], profile["semester"]), (3, 5))
        period = {"profile": json.dumps(profile), "start": profile["start"], "end": profile["end"],
                  "schedule": json.dumps([{"subject":"Тест", "weekday":4,"at":"10:00"}])}
        now = datetime(2026, 11, 3, 10, tzinfo=timezone.utc)
        explicit = Assignment(is_homework=True, subject="Тест", due_type="explicit", due_at=now + timedelta(days=1))
        self.assertEqual(deadline_for(explicit, period, now), (now + timedelta(days=1), "explicit"))
        next_class = Assignment(is_homework=True, subject="Тест")
        self.assertEqual(deadline_for(next_class, period, now),
                         (datetime(2026, 11, 5, 10, tzinfo=timezone.utc), "schedule"))
        self.assertEqual(claim_number("Я четвёртый беру"), 4)
        self.assertEqual(claim_number("Я беру №2."), 2)
        self.assertIsNone(claim_number("беру кофе"))
        self.assertIn("Gamma", tools_for("слайды pptx"))
        self.assertIn("Microsoft 365", tools_for("таблица Excel"))


if __name__ == "__main__":
    unittest.main()
