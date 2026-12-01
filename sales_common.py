"""Shared low-level helpers for the sales bot (bot.py) and the Mini App
(miniapp_server.py).

This module must stay tiny and dependency-free (stdlib only, no network, no
Telegram, no panel): both processes import it, and the Mini App must be able
to import it even when bot.py itself is broken. Anything that needs bot state
(Tokens, panel, Telegram API) lives in bot.py and is reached from the Mini
App through a lazy import there — never from this module.

Only pure helpers live here: resolving the data directory (honouring
BOT_DATA_DIR, exactly like bot.py) and safe numeric conversions.
"""
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path


# --- Jalali (Persian) calendar, display only ---------------------------------
# Dates are stored as epoch timestamps everywhere; only their display is
# Jalali. Pure-python conversion (33-year cycle algorithm, no dependency).
# Output keeps the old "YYYY-MM-DD HH:MM" shape with Latin digits, so every
# place that splits, searches or groups on the string keeps working.
# Tehran has no daylight saving since 2022, so the fixed +03:30 offset is
# correct year-round.

TEHRAN_OFFSET = timedelta(hours=3, minutes=30)

_GREGORIAN_MONTH_DAYS = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
_JALALI_MONTH_DAYS = [31, 31, 31, 31, 31, 31, 30, 30, 30, 30, 30, 29]


def gregorian_to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    """Convert a Gregorian date to Jalali (year, month, day)."""
    gy2 = gy - 1600
    gm2 = gm - 1
    gd2 = gd - 1
    g_day_no = 365 * gy2 + (gy2 + 3) // 4 - (gy2 + 99) // 100 + (gy2 + 399) // 400
    g_day_no += _GREGORIAN_MONTH_DAYS[gm2] + gd2
    if gm2 > 1 and ((gy2 % 4 == 0 and gy2 % 100 != 0) or (gy2 % 400 == 0)):
        g_day_no += 1
    j_day_no = g_day_no - 79
    j_np = j_day_no // 12053
    j_day_no %= 12053
    jy = 979 + 33 * j_np + 4 * (j_day_no // 1461)
    j_day_no %= 1461
    if j_day_no >= 366:
        jy += (j_day_no - 1) // 365
        j_day_no = (j_day_no - 1) % 365
    jm = 0
    while jm < 11 and j_day_no >= _JALALI_MONTH_DAYS[jm]:
        j_day_no -= _JALALI_MONTH_DAYS[jm]
        jm += 1
    return jy, jm + 1, j_day_no + 1


def fmt_jalali_dt(dt: datetime) -> str:
    """Format a datetime as Jalali "YYYY-MM-DD HH:MM".

    The datetime's own wall time is used, so pass a Tehran datetime.
    """
    jy, jm, jd = gregorian_to_jalali(dt.year, dt.month, dt.day)
    return f"{jy:04d}-{jm:02d}-{jd:02d} {dt.hour:02d}:{dt.minute:02d}"


def fmt_jalali_date(dt: datetime) -> str:
    """Format a datetime as a Jalali "YYYY-MM-DD" date."""
    jy, jm, jd = gregorian_to_jalali(dt.year, dt.month, dt.day)
    return f"{jy:04d}-{jm:02d}-{jd:02d}"


def fmt_jalali_ts(ts: int) -> str:
    """Format an epoch timestamp as Jalali "YYYY-MM-DD HH:MM" in Tehran time."""
    if not ts:
        return "-"
    dt = datetime.fromtimestamp(int(ts), timezone.utc) + TEHRAN_OFFSET
    return fmt_jalali_dt(dt)



def resolve_data_dir() -> Path:
    """Data directory: $BOT_DATA_DIR, else the directory of this file
    (the installed /opt/sales-bot). Resolved fresh on every call so a
    re-import under a different BOT_DATA_DIR (tests) never sees a stale path."""
    return Path(os.environ.get("BOT_DATA_DIR", str(Path(__file__).resolve().parent))).resolve()


def data_path(name: str) -> Path:
    """Path of a data file inside the data directory."""
    return resolve_data_dir() / name


def safe_int(value, default: int = 0) -> int:
    """int() that never raises on user-supplied strings."""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def safe_float(value, default: float = 0.0) -> float:
    """float() that never raises on user-supplied strings."""
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default
