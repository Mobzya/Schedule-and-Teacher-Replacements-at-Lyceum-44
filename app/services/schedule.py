from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from ..config import Settings
from ..db import Database
from ..domain import EffectiveLesson, PublicationState

if TYPE_CHECKING:
    from .calendar import CalendarService


def _parse_time(value: str | None) -> time | None:
    if not value:
        return None
    return time.fromisoformat(value)


class ScheduleService:
    def __init__(self, db: Database, settings: Settings, calendar: CalendarService):
        self.db = db
        self.settings = settings
        self.calendar = calendar

    def bell_times_for_class(self, class_name: str) -> dict[int, tuple[time, time]] | None:
        schedule_name = self.settings.class_bell_schedules.get(class_name, "main")
        raw = self.settings.bell_schedules.get(schedule_name)
        if not raw:
            return None
        result: dict[int, tuple[time, time]] = {}
        for idx, pair in enumerate(raw, 1):
            if not isinstance(pair, list) or len(pair) != 2:
                return None
            result[idx] = (time.fromisoformat(pair[0]), time.fromisoformat(pair[1]))
        return result

    async def status(self) -> PublicationState:
        return await self.db.publication_state()

    async def _hidden_schedule(self) -> dict[str, Any] | None:
        publication = await self.db.publication_state()
        if publication == PublicationState.WAITING:
            return {"state": "waiting", "message": await self.db.waiting_message(), "lessons": []}
        if publication == PublicationState.PAUSED:
            return {"state": "paused", "message": "Расписание временно скрыто администратором.", "lessons": []}
        return None

    async def day_schedule(self, class_name: str, profile: str | None, day: date) -> dict[str, Any]:
        hidden = await self._hidden_schedule()
        if hidden is not None:
            return hidden
        calendar = await self.calendar.school_day_info(day, class_name)
        return (await self._effective_days(class_name, profile, [day], [calendar]))[0]

    async def week_schedule(self, class_name: str, profile: str | None, monday: date) -> list[dict[str, Any]]:
        hidden = await self._hidden_schedule()
        if hidden is not None:
            return [dict(hidden, lessons=[]) for _ in range(7)]
        days = [monday + timedelta(days=i) for i in range(7)]
        calendar = await self.calendar.school_days_info(days, class_name)
        return await self._effective_days(class_name, profile, days, calendar)

    @staticmethod
    def _for_profile(candidates: list[Any], profile: str | None) -> list[Any]:
        exact = [row for row in candidates if row["profile"] == profile]
        if exact:
            return exact
        return candidates if len({row["profile"] for row in candidates}) == 1 else []

    async def _effective_days(
        self,
        class_name: str,
        profile: str | None,
        days: list[date],
        calendar: list[tuple[bool, int | None, str | None]],
    ) -> list[dict[str, Any]]:
        school_dates = [day.isoformat() for day, (is_school, _, _) in zip(days, calendar, strict=True) if is_school]
        dated, weekly, replacements = defaultdict(list), defaultdict(list), defaultdict(list)
        if school_dates:
            start, end = min(school_dates), max(school_dates)
            async with self.db.connect() as conn:
                # Read candidates once per source kind; preserve priority within each day.
                cursor = await conn.execute(
                    """SELECT dl.* FROM dated_lessons dl JOIN data_sources ds ON ds.id=dl.source_id
                       WHERE ds.enabled=1 AND dl.lesson_date BETWEEN ? AND ? AND dl.class_name=?
                         AND (ds.valid_from IS NULL OR ds.valid_from<=dl.lesson_date)
                         AND (ds.valid_until IS NULL OR ds.valid_until>=dl.lesson_date)
                       ORDER BY ds.priority DESC, ds.id DESC""",
                    (start, end, class_name),
                )
                for row in await cursor.fetchall():
                    dated[row["lesson_date"]].append(row)
                use_weekly = any(
                    is_school and weekday is not None and not self._for_profile(dated[day.isoformat()], profile)
                    for day, (is_school, weekday, _) in zip(days, calendar, strict=True)
                )
                if use_weekly:
                    cursor = await conn.execute(
                        """SELECT wl.*,ds.valid_from,ds.valid_until
                           FROM weekly_lessons wl JOIN data_sources ds ON ds.id=wl.source_id
                           WHERE ds.enabled=1 AND wl.class_name=?
                             AND (ds.valid_from IS NULL OR ds.valid_from<=?)
                             AND (ds.valid_until IS NULL OR ds.valid_until>=?)
                           ORDER BY ds.priority DESC, ds.id DESC""",
                        (class_name, end, start),
                    )
                    for row in await cursor.fetchall():
                        weekly[row["weekday"]].append(row)
                cursor = await conn.execute(
                    """SELECT r.* FROM replacements r JOIN data_sources ds ON ds.id=r.source_id
                       WHERE ds.enabled=1 AND r.lesson_date BETWEEN ? AND ? AND r.class_name=?
                       ORDER BY ds.priority DESC, ds.id DESC""",
                    (start, end, class_name),
                )
                for row in await cursor.fetchall():
                    replacements[row["lesson_date"]].append(row)

        bell_times = self.bell_times_for_class(class_name) if school_dates else None
        result = []
        for day, (is_school, weekday, note) in zip(days, calendar, strict=True):
            if not is_school:
                result.append({"state": "day_off", "message": note or "Сегодня занятий нет.", "lessons": []})
                continue
            key = day.isoformat()
            candidates = self._for_profile(dated[key], profile)
            if not candidates and weekday is not None:
                valid = [
                    row
                    for row in weekly[weekday]
                    if (row["valid_from"] is None or row["valid_from"] <= key)
                    and (row["valid_until"] is None or row["valid_until"] >= key)
                ]
                candidates = self._for_profile(valid, profile)
            selected: dict[int, Any] = {}
            repl: dict[int, Any] = {}
            for row in candidates:
                selected.setdefault(int(row["lesson_number"]), row)
            for row in replacements[key]:
                repl.setdefault(int(row["lesson_number"]), row)
            result.append(self._render_effective_day(selected, repl, bell_times, note))
        return result

    @staticmethod
    def _render_effective_day(
        selected: dict[int, Any],
        repl: dict[int, Any],
        bell_times: dict[int, tuple[time, time]] | None,
        note: str | None,
    ) -> dict[str, Any]:
        if not selected and not repl:
            return {
                "state": "no_class_data",
                "message": "Для этого класса на выбранную дату расписание пока не загружено.",
                "lessons": [],
            }

        lessons: list[EffectiveLesson] = []
        all_nums = sorted(set(selected) | set(repl))
        for num in all_nums:
            base = selected.get(num)
            change = repl.get(num)
            if base is None and change is None:
                continue
            subject = (base["subject"] if base else "Дополнительный урок") or "Урок"
            room = (base["room"] if base else "") or ""
            teacher = base["teacher"] if base else None
            start = _parse_time(base["start_time"]) if base else None
            end = _parse_time(base["end_time"]) if base else None
            if start is None and bell_times and num in bell_times:
                start, end = bell_times[num]
            changed = False
            cancelled = False
            if change:
                changed = True
                cancelled = bool(change["cancelled"])
                if change["subject"]:
                    subject = change["subject"]
                if change["room"]:
                    room = change["room"]
                if change["teacher"]:
                    teacher = change["teacher"]
            lessons.append(EffectiveLesson(num, subject, room, teacher, start, end, changed, cancelled))

        return {"state": "ready", "message": note, "lessons": lessons, "bells_known": bell_times is not None}

    async def current_and_next(
        self, class_name: str, profile: str | None, now: datetime
    ) -> tuple[EffectiveLesson | None, EffectiveLesson | None, dict]:
        info = await self.day_schedule(class_name, profile, now.date())
        if info["state"] != "ready":
            return None, None, info
        lessons = [x for x in info["lessons"] if not x.cancelled]
        current = next(
            (x for x in lessons if x.start_time and x.end_time and x.start_time <= now.time() < x.end_time), None
        )
        future = [x for x in lessons if x.start_time and x.start_time > now.time()]
        next_lesson = min(future, key=lambda x: x.start_time) if future else None
        return current, next_lesson, info
