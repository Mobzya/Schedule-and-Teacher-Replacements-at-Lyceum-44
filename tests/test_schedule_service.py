from datetime import date
from pathlib import Path

import pytest

from app.config import Settings
from app.db import Database
from app.domain import ParsedLesson, ParsedReplacement, PublicationState, SourceType
from app.services.schedule import ScheduleService


class FakeCalendar:
    async def school_day_info(self, day, class_name=None):
        return True, day.weekday(), None


def settings(path):
    return Settings(
        "",
        frozenset(),
        None,
        "Europe/Moscow",
        "2026-2027",
        path,
        10000,
        10,
        30,
        15,
        {},
        {},
        {"main": [["08:15", "09:00"], ["09:15", "10:00"]]},
        {},
    )


@pytest.mark.asyncio
async def test_waiting_hides_snapshots_and_date_overrides_weekly(tmp_path: Path):
    db = Database(tmp_path / "db.sqlite")
    await db.init()
    st = settings(tmp_path / "db.sqlite")
    weekly = await db.add_source("w", SourceType.WEEKLY, "x", 100, None, None, "2026-2027", 1)
    dated = await db.add_source("d", SourceType.DATE, "x", 500, date(2026, 9, 7), date(2026, 9, 7), "2026-2027", 1)
    repl = await db.add_source("r", SourceType.REPLACEMENTS, "x", 100, None, None, "2026-2027", 1)
    await db.replace_source_snapshot(
        weekly, SourceType.WEEKLY, [ParsedLesson("10а", None, 0, None, 1, "Алгебра", "316")], []
    )
    await db.replace_source_snapshot(
        dated, SourceType.DATE, [ParsedLesson("10а", None, None, date(2026, 9, 7), 1, "Физика", "301")], []
    )
    await db.replace_source_snapshot(
        repl, SourceType.REPLACEMENTS, [], [ParsedReplacement(date(2026, 9, 7), "10а", 1, None, "Иванов", "305")]
    )
    svc = ScheduleService(db, st, FakeCalendar())
    waiting = await svc.day_schedule("10а", None, date(2026, 9, 7))
    assert waiting["state"] == "waiting"
    await db.set_publication_state(PublicationState.READY, 1)
    ready = await svc.day_schedule("10а", None, date(2026, 9, 7))
    assert ready["state"] == "ready"
    lesson = ready["lessons"][0]
    assert lesson.subject == "Физика" and lesson.room == "305" and lesson.changed
    assert lesson.start_time.strftime("%H:%M") == "08:15"


@pytest.mark.asyncio
async def test_stale_saved_profile_falls_back_to_only_current_profile(tmp_path: Path):
    db = Database(tmp_path / "db.sqlite")
    await db.init()
    st = settings(tmp_path / "db.sqlite")
    weekly = await db.add_source("final", SourceType.WEEKLY, "x", 100, None, None, "2026-2027", 1)
    await db.replace_source_snapshot(
        weekly,
        SourceType.WEEKLY,
        [ParsedLesson("11а", "тех", 0, None, 1, "Алгебра", "316")],
        [],
    )
    await db.set_publication_state(PublicationState.READY, 1)

    info = await ScheduleService(db, st, FakeCalendar()).day_schedule("11а", "ест", date(2026, 9, 7))

    assert info["state"] == "ready"
    assert info["lessons"][0].subject == "Алгебра"


@pytest.mark.asyncio
async def test_profile_fallback_is_not_used_when_class_has_multiple_profiles(tmp_path: Path):
    db = Database(tmp_path / "db.sqlite")
    await db.init()
    st = settings(tmp_path / "db.sqlite")
    weekly = await db.add_source("profiles", SourceType.WEEKLY, "x", 100, None, None, "2026-2027", 1)
    await db.replace_source_snapshot(
        weekly,
        SourceType.WEEKLY,
        [
            ParsedLesson("10а", "тех", 0, None, 1, "Физика", "304"),
            ParsedLesson("10а", "соц", 0, None, 1, "История", "103"),
        ],
        [],
    )
    await db.set_publication_state(PublicationState.READY, 1)

    info = await ScheduleService(db, st, FakeCalendar()).day_schedule("10а", "старый", date(2026, 9, 7))

    assert info["state"] == "no_class_data"


@pytest.mark.asyncio
async def test_week_batch_matches_days_and_loads_only_five_selects(tmp_path):
    from contextlib import asynccontextmanager
    from datetime import timedelta

    from app.services.calendar import CalendarService

    class CountingDatabase(Database):
        reads = 0

        @asynccontextmanager
        async def connect(self):
            async with super().connect() as conn:
                await conn.set_trace_callback(self._trace)
                yield conn

        def _trace(self, statement):
            if statement.lstrip().upper().startswith("SELECT"):
                self.reads += 1

    db = CountingDatabase(tmp_path / "week.sqlite")
    await db.init()
    monday = date(2026, 9, 7)
    tuesday, wednesday, thursday, saturday = (monday + timedelta(days=i) for i in (1, 2, 3, 5))
    await db.set_publication_state(PublicationState.READY)
    await db.set_calendar_day(tuesday, False, None, "Выходной по приказу", 1)
    await db.set_calendar_day(saturday, True, 0, "Рабочая суббота", 1)
    whole_week = await db.add_source("w", SourceType.WEEKLY, "x", 100, None, None, "2026-2027", 1)
    short_week = await db.add_source("short", SourceType.WEEKLY, "x", 500, monday, wednesday, "2026-2027", 1)
    dated = await db.add_source("d", SourceType.DATE, "x", 500, None, None, "2026-2027", 1)
    repl = await db.add_source("r", SourceType.REPLACEMENTS, "x", 100, None, None, "2026-2027", 1)
    await db.replace_source_snapshot(
        whole_week,
        SourceType.WEEKLY,
        [
            ParsedLesson("10а", "тех", 0, None, 1, "Алгебра", "316"),
            ParsedLesson("10а", "тех", 2, None, 1, "Геометрия", "101"),
            ParsedLesson("10а", "тех", 3, None, 1, "Русский", "102"),
            ParsedLesson("10а", "соц", 4, None, 1, "История", "103"),
            ParsedLesson("10а", "ест", 4, None, 1, "Биология", "104"),
        ],
        [],
    )
    await db.replace_source_snapshot(
        short_week, SourceType.WEEKLY, [ParsedLesson("10а", "тех", 0, None, 1, "Физика", "301")], []
    )
    await db.replace_source_snapshot(
        dated, SourceType.DATE, [ParsedLesson("10а", "тех", None, wednesday, 1, "Химия", "302")], []
    )
    await db.replace_source_snapshot(
        repl, SourceType.REPLACEMENTS, [], [ParsedReplacement(thursday, "10а", 1, None, "Иванов", "305")]
    )
    svc = ScheduleService(db, settings(tmp_path), CalendarService(db))
    db.reads = 0
    batch = await svc.week_schedule("10а", "старый", monday)
    assert db.reads == 5
    separate = [await svc.day_schedule("10а", "старый", monday + timedelta(days=i)) for i in range(7)]
    assert batch == separate
    assert batch[0]["lessons"][0].subject == "Физика"
    assert batch[1]["state"] == "day_off"
    assert batch[2]["lessons"][0].subject == "Химия"
    assert batch[3]["lessons"][0].room == "305"
    assert batch[4]["state"] == "no_class_data"
    assert batch[5]["lessons"][0].subject == "Алгебра"
    assert batch[6]["state"] == "day_off"
