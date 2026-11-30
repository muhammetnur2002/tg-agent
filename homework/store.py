"""Persistent state for the learning agent, isolated from the editorial tables."""
from __future__ import annotations

import json
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

PERSONAL_TASKS = """
    SELECT t.*,p.number,p.text,p.assignee,s.name,COALESCE(pr.done,0) AS done
    FROM edu_tasks t JOIN edu_parts p ON p.task=t.id
    JOIN edu_students s ON s.chat=t.chat AND s.user=?
    LEFT JOIN edu_progress pr ON pr.task=t.id AND pr.number=p.number AND pr.user=s.user
    WHERE t.status='open' AND
      (p.assignee=s.user OR
       ((SELECT COUNT(*) FROM edu_parts WHERE task=t.id)=1 AND p.assignee IS NULL))
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS edu_groups (
    id INTEGER PRIMARY KEY,
    owner INTEGER NOT NULL,
    code TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS edu_periods (
    id INTEGER PRIMARY KEY,
    chat INTEGER NOT NULL REFERENCES edu_groups(id),
    profile TEXT NOT NULL,
    schedule TEXT NOT NULL,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    UNIQUE(chat, start)
);
CREATE TABLE IF NOT EXISTS edu_students (
    chat INTEGER NOT NULL REFERENCES edu_groups(id),
    user INTEGER NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY(chat,user)
);
CREATE TABLE IF NOT EXISTS edu_tasks (
    id INTEGER PRIMARY KEY,
    chat INTEGER NOT NULL REFERENCES edu_groups(id),
    period INTEGER NOT NULL REFERENCES edu_periods(id),
    source INTEGER NOT NULL,
    source_text TEXT NOT NULL,
    posted TEXT NOT NULL,
    status TEXT NOT NULL,
    subject TEXT,
    title TEXT,
    due TEXT,
    due_kind TEXT,
    UNIQUE(chat,source)
);
CREATE TABLE IF NOT EXISTS edu_task_intake (
    task INTEGER PRIMARY KEY REFERENCES edu_tasks(id),
    author INTEGER NOT NULL,
    stage TEXT NOT NULL,
    prompt INTEGER,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS edu_parts (
    task INTEGER NOT NULL REFERENCES edu_tasks(id),
    number INTEGER NOT NULL,
    text TEXT NOT NULL,
    assignee INTEGER,
    PRIMARY KEY(task,number)
);
CREATE TABLE IF NOT EXISTS edu_progress (
    task INTEGER NOT NULL,
    number INTEGER NOT NULL,
    user INTEGER NOT NULL,
    done INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(task,number,user),
    FOREIGN KEY(task,number) REFERENCES edu_parts(task,number)
);
CREATE TABLE IF NOT EXISTS edu_agreements (
    user INTEGER NOT NULL,
    version TEXT NOT NULL,
    accepted_at TEXT NOT NULL,
    PRIMARY KEY (user,version)
);
CREATE TABLE IF NOT EXISTS edu_dialogs (
    user INTEGER PRIMARY KEY,
    state TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS edu_sent (
    chat INTEGER NOT NULL,
    recipient INTEGER NOT NULL,
    kind TEXT NOT NULL,
    day TEXT NOT NULL,
    PRIMARY KEY (chat,recipient,kind,day)
);
CREATE TABLE IF NOT EXISTS edu_model_usage (requested_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS personal_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user INTEGER NOT NULL,
    title TEXT NOT NULL,
    starts TEXT NOT NULL,
    ends TEXT NOT NULL,
    zone TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending', 'active')),
    reminded INTEGER NOT NULL DEFAULT 0,
    UNIQUE(user, starts, ends, title)
);
CREATE INDEX IF NOT EXISTS ix_personal_reminders ON personal_events(status,reminded,starts);
CREATE INDEX IF NOT EXISTS ix_edu_model_usage ON edu_model_usage(requested_at);
CREATE INDEX IF NOT EXISTS ix_edu_task_period ON edu_tasks(period, status);
"""


class HomeworkStore:
    def __init__(self, path: Path):
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.executescript(SCHEMA)

    def close(self):
        self.connection.close()

    def one(self, sql, *args):
        return self.connection.execute(sql, args).fetchone()

    def all(self, sql, *args):
        return self.connection.execute(sql, args).fetchall()

    def write(self, sql, *args):
        with self.connection:
            return self.connection.execute(sql, args)

    @contextmanager
    def transaction(self):
        with self.connection:
            yield self.connection

    def dialog(self, user):
        row = self.one("SELECT state,data FROM edu_dialogs WHERE user=?", user)
        return (row["state"], json.loads(row["data"])) if row else (None, {})

    def set_dialog(self, user, state, data):
        self.write(
            "INSERT INTO edu_dialogs(user,state,data) VALUES(?,?,?) "
            "ON CONFLICT(user) DO UPDATE SET state=excluded.state,data=excluded.data",
            user, state, json.dumps(data, ensure_ascii=False),
        )

    def clear(self, user):
        self.write("DELETE FROM edu_dialogs WHERE user=?", user)

    def agreed(self, user, version):
        return bool(self.one("SELECT 1 FROM edu_agreements WHERE user=? AND version=?", user, version))

    def record_agreement(self, user, version):
        self.write("INSERT OR IGNORE INTO edu_agreements VALUES(?,?,?)",
                   user, version, datetime.now(timezone.utc).isoformat())

    def owned_group(self, chat, user):
        return self.one("SELECT * FROM edu_groups WHERE id=? AND owner=?", chat, user)

    def owned_groups(self, user, *, limit, offset):
        return self.all("SELECT * FROM edu_groups WHERE owner=? ORDER BY id LIMIT ? OFFSET ?", user, limit, offset)

    def reserve_model_request(self, limit: int) -> bool:
        now = datetime.now(timezone.utc)
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        recent = (now - timedelta(minutes=1)).isoformat()
        with self.transaction() as con:
            con.execute("DELETE FROM edu_model_usage WHERE requested_at<?", (min(day_start.isoformat(), recent),))
            total, last_minute = con.execute(
                "SELECT COUNT(CASE WHEN requested_at>=? THEN 1 END), "
                "COUNT(CASE WHEN requested_at>=? THEN 1 END) FROM edu_model_usage",
                (day_start.isoformat(), recent),
            ).fetchone()
            if total >= limit or last_minute >= 15:
                return False
            con.execute("INSERT INTO edu_model_usage VALUES(?)", (now.isoformat(),))
        return True

    def groups(self):
        return self.all("SELECT * FROM edu_groups ORDER BY id")

    def period_rows(self, chat):
        return self.all("SELECT * FROM edu_periods WHERE chat=? ORDER BY start DESC", chat)

    def put_period(self, chat, owner, profile, schedule, existing_period=None):
        with self.transaction() as con:
            con.execute(
                "INSERT OR IGNORE INTO edu_groups(id,owner,code) VALUES(?,?,?)",
                (chat, owner, secrets.token_hex(5)),
            )
            group = con.execute("SELECT * FROM edu_groups WHERE id=?", (chat,)).fetchone()
            if group is None or group["owner"] != owner:
                raise ValueError("Группа уже привязана к другому владельцу.")
            encoded = json.dumps(profile, ensure_ascii=False)
            timetable = json.dumps(schedule, ensure_ascii=False)
            if existing_period:
                con.execute(
                    "UPDATE edu_periods SET profile=?,schedule=?,end=? WHERE id=? AND chat=?",
                    (encoded, timetable, profile["end"], existing_period, chat),
                )
            else:
                overlap = con.execute(
                    "SELECT 1 FROM edu_periods WHERE chat=? AND start<=? AND end>=?",
                    (chat, profile["end"], profile["start"]),
                ).fetchone()
                if overlap:
                    raise ValueError("Даты пересекаются с уже сохранённым семестром.")
                con.execute(
                    "INSERT INTO edu_periods(chat,profile,schedule,start,end) VALUES(?,?,?,?,?)",
                    (chat, encoded, timetable, profile["start"], profile["end"]),
                )
            return group

    def put_task(self, chat, period, source, source_text, posted):
        self.write(
            "INSERT OR IGNORE INTO edu_tasks(chat,period,source,source_text,posted,status) "
            "VALUES(?,?,?,?,?,'draft')", chat, period, source, source_text, posted,
        )
        return self.one("SELECT * FROM edu_tasks WHERE chat=? AND source=?", chat, source)

    def intake_state(self, task):
        row = self.one("SELECT * FROM edu_task_intake WHERE task=?", task)
        return (row, json.loads(row["data"])) if row else (None, {})

    def save_intake(self, task, author, stage, data, prompt=None):
        self.write(
            "INSERT INTO edu_task_intake(task,author,stage,prompt,data) VALUES(?,?,?,?,?) "
            "ON CONFLICT(task) DO UPDATE SET stage=excluded.stage,prompt=excluded.prompt,data=excluded.data",
            task, author, stage, prompt, json.dumps(data, ensure_ascii=False),
        )

    def publish_task(self, task, subject, title, due, due_kind, parts):
        with self.transaction() as con:
            row = con.execute(
                "UPDATE edu_tasks SET status='open',subject=?,title=?,due=?,due_kind=? "
                "WHERE id=? AND status='draft'",
                (subject, title, due, due_kind, task),
            )
            if not row.rowcount:
                return False
            con.executemany(
                "INSERT INTO edu_parts(task,number,text) VALUES(?,?,?)",
                [(task, part.number, part.text) for part in parts],
            )
        return True

    def take(self, chat, task, number, user):
        cursor = self.write(
            "UPDATE edu_parts SET assignee=? WHERE task=? AND number=? "
            "AND (assignee IS NULL OR assignee=?) AND EXISTS("
            "SELECT 1 FROM edu_tasks WHERE id=task AND chat=? AND status='open')",
            user, task, number, user, chat,
        )
        return cursor.rowcount == 1

    def assigned(self, task, number, user):
        return self.one(
            PERSONAL_TASKS + " AND t.id=? AND p.number=?",
            user, task, number,
        )

    def personal_tasks(self, chat, user):
        return self.all(
            "SELECT task.*,period.profile FROM (" + PERSONAL_TASKS + " AND t.chat=?) task "
            "JOIN edu_periods period ON period.id=task.period",
            user, chat,
        )

    def group_tasks(self, chat):
        return self.all(
            "SELECT task.*,period.profile FROM edu_tasks task "
            "JOIN edu_periods period ON period.id=task.period WHERE task.chat=? AND task.status='open'", chat,
        )

    def mark_done(self, task, number, user):
        self.write(
            "INSERT INTO edu_progress(task,number,user,done) VALUES(?,?,?,1) "
            "ON CONFLICT(task,number,user) DO UPDATE SET done=1", task, number, user,
        )

    def sent(self, chat, recipient, kind, day):
        return self.one(
            "SELECT 1 FROM edu_sent WHERE chat=? AND recipient=? AND kind=? AND day=?",
            chat, recipient, kind, day,
        )

    def mark_sent(self, chat, recipient, kind, day):
        self.write("INSERT OR IGNORE INTO edu_sent VALUES(?,?,?,?)", chat, recipient, kind, day)
