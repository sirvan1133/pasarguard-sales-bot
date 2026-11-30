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
from pathlib import Path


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
