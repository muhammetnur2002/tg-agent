"""Read KNITU's public faculty listings and exact, date-indexed group tables."""
from __future__ import annotations

import asyncio
import html
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

import httpx

from homework.nlp import Lesson, StudySchedule
from homework.schedule_web import MAX_PAGE, group_in_text

SITE = "https://www.kstu.ru"
FACULTIES = "/www_GFgrid.jsp"
GROUP_PAGE = "/www_Ggrid.jsp"
HOSTS = {"www.kstu.ru", "kstu.ru"}
READ_ERRORS = (httpx.HTTPError, OSError, TimeoutError, ValueError)


def is_knitu(profile):
    university = profile["university"].casefold()
    return "книту" in university and "каи" not in university


def is_knitu_group_url(url):
    address = urlsplit(url)
    return address.scheme == "https" and address.hostname in HOSTS and address.path == GROUP_PAGE


def make_url(path, **params):
    return SITE + path + "?" + urlencode(params)


def faculty_items(document):
    entries = re.findall(r"document\.form3\.f\.value='(\d+)';[^>]*>\s*(.*?)</div>", document, re.S)
    return [(number, html.unescape(re.sub(r"<[^>]*>", "", label)).strip()) for number, label in entries]


def group_identifier(document, group):
    entries = re.findall(r"document\.form2\.g\.value='(\d+)';\s*document\.form2\.submit\(\);[^>]*>\s*([^<]+)", document)
    return next((number for number, label in entries if group_in_text(group, html.unescape(label))), None)


class WeekTable(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.table = False
        self.complete = False
        self.row = None
        self.cell = None
        self.part = ""

    def handle_starttag(self, tag, attrs):
        if self.complete:
            return
        if tag == "table" and "brstu-table" in dict(attrs).get("class", "").split():
            self.table = True
        if not self.table:
            return
        if tag == "tr":
            self.row = []
        if tag == "td" and self.row is not None:
            self.cell = []
            self.part = ""
        if tag == "br" and self.cell is not None:
            self.cell.append(" ".join(self.part.split()))
            self.part = ""

    def handle_data(self, value):
        if self.cell is not None:
            self.part += value

    def handle_endtag(self, tag):
        if tag == "td" and self.cell is not None:
            self.row.append([*self.cell, " ".join(self.part.split())])
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None
        elif tag == "table" and self.table:
            self.table = False
            self.complete = True


@dataclass
class SourceWeek:
    day: date
    parity: str
    valid_from: date
    valid_until: date
    lessons: list[Lesson]


def russian_date(value):
    return datetime.strptime(value, "%d.%m.%Y").date()


def parse_week(document, group, requested):
    title = re.search(r"<title>(.*?)</title>", document, re.S | re.I)
    if not title or not group_in_text(group, html.unescape(title[1])):
        raise ValueError("КНИТУ вернул расписание другой группы.")
    header = re.search(
        r"(неч[её]тная|ч[её]тная)\s+неделя\..*?(\d{2}\.\d{2}\.\d{4})\s*(?:</a>)?\s*-\s*(\d{2}\.\d{2}\.\d{4})",
        document, re.I | re.S,
    )
    if not header:
        raise ValueError("КНИТУ не указал чётность или даты семестра.")
    parity = "odd" if header[1].casefold().startswith("не") else "even"
    table = WeekTable()
    table.feed(document)
    if not table.rows:
        raise ValueError("КНИТУ не вернул таблицу занятий.")
    dates = []
    for cell in table.rows[0][1:]:
        match = re.search(r"\d{2}\.\d{2}\.\d{4}", " ".join(cell))
        if not match:
            raise ValueError("В таблице КНИТУ не указаны даты занятий.")
        dates.append(russian_date(match[0]))
    monday = requested - timedelta(days=requested.weekday())
    if not dates or dates[0] != monday or dates != [monday + timedelta(days=i) for i in range(len(dates))]:
        raise ValueError("КНИТУ вернул таблицу на другую неделю.")
    lessons = []
    for row in table.rows[1:]:
        if len(row) != len(dates) + 1:
            continue
        slot = re.search(r"(\d{2}:\d{2})\s*-\s*(\d{2}:\d{2})", " ".join(row[0]))
        if not slot:
            continue
        for day, parts in zip(dates, row[1:]):
            if len(parts) < 2 or not parts[1]:
                continue
            room, subject, *detail = parts
            teacher = next((value for value in detail if value and not re.match(r"^\d", value)), None)
            category = re.search(r"\s*\((ЛЕКЦ|ПЗ|ЛАБ|СЕМ|КСР)\)\s*$", subject, re.I)
            lessons.append(Lesson(
                subject=subject[:category.start()] if category else subject, kind=category[1] if category else None,
                weekday=day.isoweekday(), at=slot[1], ends_at=slot[2],
                room=room or None, teacher=teacher, weeks=parity,
            ))
    return SourceWeek(monday, parity, russian_date(header[2]), russian_date(header[3]), lessons)


async def fetch_page(url):
    address = urlsplit(url)
    if address.scheme != "https" or address.netloc != "www.kstu.ru" or address.path not in {FACULTIES, GROUP_PAGE}:
        raise ValueError("Ожидалась страница расписания КНИТУ.")
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        async with client.stream("GET", url, headers={"User-Agent": "MiasHomework/1.0"}) as response:
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > MAX_PAGE:
                    raise ValueError("Страница расписания КНИТУ слишком большая.")
            return body.decode(response.encoding or "utf-8", errors="replace")


async def find_group(profile, day):
    index = await fetch_page(make_url(FACULTIES, dt=day))
    faculties = faculty_items(index)
    group = profile["name"]
    hint = f'{profile["university"]} {profile.get("program", "")}'
    faculties.sort(key=lambda item: not group_in_text(item[1].split()[0], hint) if item[1].split() else True)
    semaphore = asyncio.Semaphore(3)

    async def lookup(number):
        async with semaphore:
            try:
                document = await fetch_page(make_url(FACULTIES, dt=day, f=number))
                value = group_identifier(document, group)
                return (number, value) if value else None
            except READ_ERRORS:
                return None

    for offset in range(0, min(len(faculties), 12), 3):
        matches = [item for item in await asyncio.gather(
            *(lookup(number) for number, _ in faculties[offset:offset+3])
        ) if item is not None]
        if len(matches) == 1:
            return matches[0]
        if matches:
            raise ValueError("Найдено несколько групп КНИТУ с таким кодом. Пришлите ссылку на вашу группу.")
    raise ValueError("В открытом списке КНИТУ группа не найдена. Пришлите ссылку на расписание группы.")


async def load_schedule(profile, source=None, today=None):
    today = today or datetime.now(ZoneInfo(profile["zone"])).date()
    semester_start, semester_end = [date.fromisoformat(profile[key]) for key in ("start", "end")]
    wanted = min(semester_end, max(semester_start, today + timedelta(days=1)))
    if source:
        query = parse_qs(urlsplit(source).query)
        group_id = query.get("g", [""])[0]
        faculty = query.get("f", [""])[0]
        if not group_id.isascii() or not group_id.isdecimal() or not faculty.isascii() or not faculty.isdecimal():
            raise ValueError("В ссылке КНИТУ отсутствует код группы или факультета.")
    else:
        faculty, group_id = await find_group(profile, wanted)

    def link(day):
        return make_url(GROUP_PAGE, x="www_GFgrid", d=day, f=faculty, g=group_id)

    first_url = link(wanted)
    week = parse_week(await fetch_page(first_url), profile["name"], wanted)
    other_day = wanted + timedelta(days=7)
    if other_day > week.valid_until:
        other_day = wanted - timedelta(days=7)
    if not week.valid_from <= other_day <= week.valid_until:
        raise ValueError("По ссылке не удалось получить две недели этого семестра.")
    other = parse_week(await fetch_page(link(other_day)), profile["name"], other_day)
    if other.parity == week.parity or (other.valid_from, other.valid_until) != (week.valid_from, week.valid_until):
        raise ValueError("КНИТУ не подтвердил обе недели одного семестра.")
    lessons = [*week.lessons, *other.lessons]
    if not lessons:
        raise ValueError("На сайте КНИТУ за эти две недели нет занятий.")
    return first_url, StudySchedule(
        lessons=lessons, valid_from=week.valid_from, valid_until=week.valid_until,
        week_reference=week.day, reference_parity=week.parity,
    )
