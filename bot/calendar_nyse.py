"""Kalender sesi NYSE race: 23, 24 (early close 13:00 ET), 28, 29, 30 Des 2026.
Entry close-5mnt s.d. close-30dtk (buffer anti menyeberangi close),
exit 09:35-09:45 ET, forced_exit sesi terakhir mulai close-30mnt.
Exit terlewat ditangani engine (sell kapan pun market buka & masih holding).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

ET = timezone(timedelta(hours=-5))


@dataclass(frozen=True)
class Session:
    date: str
    open_utc: datetime
    close_utc: datetime
    early_close: bool = False

    @property
    def entry_start(self) -> datetime:
        return self.close_utc - timedelta(minutes=5)

    @property
    def entry_end(self) -> datetime:
        return self.close_utc - timedelta(seconds=30)

    @property
    def exit_start(self) -> datetime:
        return self.open_utc + timedelta(minutes=5)

    @property
    def exit_end(self) -> datetime:
        return self.open_utc + timedelta(minutes=15)

    @property
    def forced_exit_start(self) -> datetime:
        return self.close_utc - timedelta(minutes=30)


def _s(date: str, close_h: int, early: bool = False) -> Session:
    y, m, d = map(int, date.split("-"))
    return Session(date,
                   datetime(y, m, d, 9, 30, tzinfo=ET).astimezone(timezone.utc),
                   datetime(y, m, d, close_h, 0, tzinfo=ET).astimezone(timezone.utc),
                   early)


SESSIONS = (_s("2026-12-23", 16), _s("2026-12-24", 13, True),
            _s("2026-12-28", 16), _s("2026-12-29", 16), _s("2026-12-30", 16))
OVERNIGHTS = tuple(zip(SESSIONS[1:], SESSIONS[2:]))
DEADLINE_SUBMIT_UTC = datetime(2026, 12, 30, 22, 13, tzinfo=timezone.utc)
RACE_FROM_UTC = datetime(2026, 12, 23, 4, 13, tzinfo=timezone.utc)


def _aware(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError("now wajib datetime aware (UTC)")
    return now


def session_at(now: datetime) -> Session | None:
    _aware(now)
    return next((s for s in SESSIONS if s.open_utc <= now < s.close_utc), None)


def is_market_open(now: datetime) -> bool:
    return session_at(now) is not None


def next_open(now: datetime) -> datetime | None:
    _aware(now)
    return next((s.open_utc for s in SESSIONS if s.open_utc > now), None)


def session_by_date(date: str) -> Session | None:
    return next((s for s in SESSIONS if s.date == date), None)


def next_session(s: Session) -> Session | None:
    i = SESSIONS.index(s)
    return SESSIONS[i + 1] if i + 1 < len(SESSIONS) else None


def phase(now: datetime) -> str:
    """exit | entry | forced_exit | intraday | closed"""
    s = session_at(now)
    if s is None:
        return "closed"
    if next_session(s) is None and now >= s.forced_exit_start:
        return "forced_exit"
    if s.exit_start <= now < s.exit_end:
        return "exit"
    if s.entry_start <= now < s.entry_end and next_session(s) is not None:
        return "entry"
    return "intraday"
