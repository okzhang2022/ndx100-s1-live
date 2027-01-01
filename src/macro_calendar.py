"""Lightweight US macro risk calendar (FOMC, CPI, NFP, Quad Witching) — pure reminder, does not alter strategy rules."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

# Official Federal Reserve FOMC decision dates (14:00 ET = 次日凌晨 02:00/03:00 北京时间)
FOMC_DATES: tuple[str, ...] = (
    "2026-12-09",
    "2027-01-27",
    "2027-03-17",
    "2027-04-28",
    "2027-06-09",
    "2027-07-28",
    "2027-09-15",
    "2027-11-17",
    "2027-12-15",
    "2028-01-26",
)

# Official BLS CPI release dates (08:30 ET = 当晚 20:30/21:30 北京时间)
CPI_DATES: tuple[str, ...] = (
    "2026-12-10",
    "2027-01-13",
    "2027-02-11",
    "2027-03-10",
    "2027-04-13",
    "2027-05-12",
    "2027-06-10",
    "2027-07-14",
    "2027-08-11",
    "2027-09-14",
    "2027-10-14",
    "2027-11-10",
    "2027-12-10",
)


def _nth_weekday(year: int, month: int, weekday: int, nth: int) -> date:
    d = date(year, month, 1)
    offset = (weekday - d.weekday()) % 7
    return d + timedelta(days=offset + 7 * (nth - 1))


def _nfp_dates(years: list[int]) -> list[date]:
    out: list[date] = []
    for yr in years:
        for mo in range(1, 13):
            fri = _nth_weekday(yr, mo, weekday=4, nth=1)
            if (fri.month == 1 and fri.day == 1) or (fri.month == 7 and fri.day == 4):
                fri = _nth_weekday(yr, mo, weekday=4, nth=2)
            out.append(fri)
    return out


def get_upcoming_macro_events(ref_date: date, horizon_days: int = 10) -> list[dict[str, Any]]:
    """Return scheduled US macro events within [0, horizon_days] calendar days of ref_date."""
    events: list[dict[str, Any]] = []
    years = sorted({ref_date.year, (ref_date + timedelta(days=horizon_days)).year})

    def _add(code: str, name: str, ev_d: date, time_hint: str) -> None:
        days = (ev_d - ref_date).days
        if 0 <= days <= horizon_days:
            sev = "high" if days <= 2 else "info"
            events.append({
                "code": code,
                "name": name,
                "date": ev_d.isoformat(),
                "days_away": days,
                "time_hint": time_hint,
                "severity": sev,
            })

    for ds in FOMC_DATES:
        _add("FOMC", "美联储 FOMC 利率决议", date.fromisoformat(ds), "次日凌晨02:00/03:00(北京)")
    for ds in CPI_DATES:
        _add("CPI", "美国 CPI 通胀数据", date.fromisoformat(ds), "当晚20:30/21:30(北京)")
    for ev_d in _nfp_dates(years):
        _add("NFP", "美国非农就业数据", ev_d, "当晚20:30/21:30(北京)")

    events.sort(key=lambda x: (x["days_away"], x["code"]))
    return events
