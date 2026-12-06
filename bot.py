#!/usr/bin/env python3
import hashlib
import hmac
import html
import json
import logging
import mimetypes
import os
import queue
import random
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import shutil
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from collections.abc import Iterator
from pathlib import Path

try:
    import store
except ImportError:
    # A very old updater installed only bot.py/miniapp_server.py/index.html
    # and not store.py: keep running on the legacy plain JSON files
    # instead of crashing on import. The store is an optimisation, not a
    # hard boot dependency. (log is not set up yet at this point, hence print.)
    store = None
    print("WARNING: store.py is missing (old install?): falling back to plain JSON files", file=sys.stderr)
from sales_common import safe_float as _safe_float
from sales_common import safe_int as _safe_int
from sales_common import fmt_jalali_date as _fmt_jalali_date
from sales_common import fmt_jalali_dt as _fmt_jalali_dt

try:
    import fcntl
except ImportError:
    fcntl = None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("sales-bot")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("BOT_DATA_DIR", str(BASE_DIR))).resolve()
ENV_PATH = DATA_DIR / ".env"
ORDERS_PATH = DATA_DIR / "orders.json"
USERS_PATH = DATA_DIR / "users.json"
SETTINGS_PATH = DATA_DIR / "settings.json"
COUPONS_PATH = DATA_DIR / "coupons.json"
INVOICES_PATH = DATA_DIR / "invoices.json"
REMINDERS_PATH = DATA_DIR / "reminders.json"
AUTO_RENEW_PATH = DATA_DIR / "auto_renew.json"
# Auto-renew window: a sub with the toggle on is renewed from the wallet
# only within the last 24h before its expiry (never after expiry, never
# earlier). This is a fixed constant, not an admin setting.
AUTO_RENEW_WINDOW_SECONDS = 86400
META_PATH = DATA_DIR / "meta.json"
RESELLERS_PATH = DATA_DIR / "resellers.json"
LEDGER_PATH = DATA_DIR / "ledger.json"
TICKETS_PATH = DATA_DIR / "tickets.json"
TENANTS_DIR = DATA_DIR / "tenants"

DEFAULT_GB_OPTIONS = [20, 30, 50, 100, 200, 400, 1000]
DEFAULT_MONTH_OPTIONS = [1, 2, 3, 6, 12]
BSC_USDT_CONTRACT = "0x55d398326f99059ff775485246999027b3197955"
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
BSC_RPC_URLS = [
    "https://bsc-dataseed.binance.org",
    "https://bsc-dataseed1.defibit.io",
    "https://bsc-dataseed1.ninicoin.io",
    "https://bsc-rpc.publicnode.com",
]

_dir_locks_guard = threading.Lock()
_dir_locks: dict[Path, threading.RLock] = {}


def _dir_lock(directory: Path | str) -> threading.RLock:
    """Single re-entrant lock per data directory so all file-lock context
    managers share one strict lock order with SQLite's BEGIN IMMEDIATE."""
    key = Path(directory).resolve()
    with _dir_locks_guard:
        lk = _dir_locks.get(key)
        if lk is None:
            lk = threading.RLock()
            _dir_locks[key] = lk
        return lk


class OrdersLock:
    def __init__(self):
        self._local = threading.local()

    def __enter__(self):
        lk = _dir_lock(ORDERS_PATH.parent)
        lk.acquire()
        tx = _store_transaction(ORDERS_PATH.parent)
        try:
            tx.__enter__()
        except BaseException:
            lk.release()
            raise
        stack = getattr(self._local, "stack", None)
        if stack is None:
            stack = []
            self._local.stack = stack
        stack.append((lk, tx))
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        lk, tx = self._local.stack.pop()
        try:
            tx.__exit__(exc_type, exc_value, traceback)
        finally:
            lk.release()


@contextmanager
def _store_transaction(directory):
    """SQLite transaction when the store is available, else a no-op."""
    if store is not None:
        with store.transaction(directory):
            yield
    else:
        yield


orders_lock = OrdersLock()
settings_lock = threading.RLock()
tickets_lock = threading.RLock()
users_lock = threading.RLock()
_coupons_lock = threading.RLock()
resellers_lock = threading.RLock()
rate_lock = threading.Lock()
rate_cache: dict = {"ts": 0.0, "rate": 0}
panel_lock = threading.Lock()
panel_token_cache: dict = {"token": "", "ts": 0.0}
user_states: dict[int, dict] = {}
chat_renew_link_proofs: dict[int, tuple[str, str, float, dict]] = {}
bot_info_cache: dict = {"username": ""}

BTN_BUY = "🔐 خرید اشتراک"
BTN_RENEW = "♻️ تمدید سرویس"
BTN_TRAFFIC = "📦 خرید ترافیک"
BTN_TRIAL = "🎁 تست رایگان"
BTN_WINNERS = "🎲 برندگان قرعه‌کشی"
BTN_MY_SUBS = "🛍 سرویس های من"
BTN_WALLET = "💰 کیف پول"
BTN_SEND_RECEIPT = "📎 ارسال رسید پرداخت (پس از واریز)"
BTN_CHECK = "📊 استعلام اشتراک"
BTN_REFERRAL = "👥 معرفی به دوستان"
BTN_SUPPORT = "☎️ پشتیبانی"
BTN_RESELLER = "💼 پنل نمایندگی"
BTN_HELP = "📚 آموزش"
BTN_MENU_MODE = "🎛 تغییر حالت منو"
BTN_ADMIN = "👑 پنل ادمین"


def _parse_env_value(raw: str) -> str:
    """Parse one .env value: strip matching quotes, and drop an inline
    comment (`` #...``) from an unquoted value. A quoted value may also be
    followed by a comment: ``"tok en" # comment`` -> ``tok en``."""
    v = raw.strip()
    if len(v) >= 2 and v[0] in ("'", '"'):
        end = v.find(v[0], 1)
        if end != -1:
            return v[1:end]
    if " #" in v:
        v = v.split(" #", 1)[0].rstrip()
    return v


def load_env_file(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export "):].lstrip()
            k, v = line.split("=", 1)
            env[k.strip()] = _parse_env_value(v)
    return env


def load_env() -> dict[str, str]:
    """Environment variables, overlaid by the .env file (same precedence as
    before for keys present in the file, but a missing .env no longer hides
    variables exported in the process environment)."""
    env = {k: v for k, v in os.environ.items()}
    env.update(load_env_file(ENV_PATH))
    return env


def require_bot_token(env: dict[str, str]) -> str:
    """Return BOT_TOKEN or fail loudly with a clear message instead of a
    bare KeyError that restarts the bot in a crash loop."""
    token = str(env.get("BOT_TOKEN") or "").strip()
    if not token:
        raise RuntimeError("BOT_TOKEN در .env یا متغیرهای محیطی تنظیم نشده است؛ ربات بدون توکن شروع نمی‌شود")
    return token


def is_tenant_bot(env: dict[str, str] | None = None) -> bool:
    e = env if env is not None else load_env()
    return bool(e.get("ROOT_DIR") or e.get("PARENT_DIR"))


TENANT_LOCKED_SETTINGS = frozenset({
    "panel_url", "panel_user", "panel_pass", "group_id", "trial_sub_domain",
    "backup_enabled", "backup_interval_hours", "backup_bot_token", "backup_chat_id",
    "reseller_max_months",
})


def get_panel_config(env: dict[str, str]) -> dict:
    """Use the root panel location and a dedicated operator for each tenant."""
    root_s = env.get("ROOT_DIR")
    if is_tenant_bot(env):
        panel_user = str(env.get("PANEL_USER") or "").strip()
        panel_pass = str(env.get("PANEL_PASS") or "")
        if not root_s or not panel_user or not panel_pass.strip():
            raise RuntimeError("حساب اختصاصی پنل نماینده تنظیم نشده است")
        root_dir = Path(root_s)
        root_env = load_env_file(root_dir / ".env")
        root_saved = load_json(root_dir / "settings.json")
        root_user = str(root_saved.get("panel_user") or root_env.get("PANEL_USER") or "").strip()
        if panel_user.casefold() == root_user.casefold():
            raise RuntimeError("ربات نماینده باید حساب مستقل پنل داشته باشد")
        return {
            "panel_url": str(root_saved.get("panel_url") or root_env.get("PANEL_URL", "")),
            "panel_user": panel_user,
            "panel_pass": panel_pass,
            "group_id": _safe_int(root_saved.get("group_id") or root_env.get("GROUP_ID", "1"), 1),
        }
    cfg = get_settings(env)
    return {
        "panel_url": str(cfg.get("panel_url", "")),
        "panel_user": str(cfg.get("panel_user", "")),
        "panel_pass": str(cfg.get("panel_pass", "")),
        "group_id": _safe_int(cfg.get("group_id", 1), 1),
    }


def is_demo_mode(env: dict[str, str] | None = None) -> bool:
    e = env or load_env()
    return str(e.get("DEMO_MODE", "")).strip().lower() in ("1", "true", "yes", "on")


def get_admin_ids(env: dict[str, str]) -> set[int]:
    return {int(x.strip()) for x in env.get("ADMIN_IDS", "").split(",") if x.strip().isdigit()}


def get_user_menu_mode(user_id: int, env: dict[str, str] | None = None) -> str:
    return str(get_settings(env or load_env()).get("menu_mode") or "inline")


def set_user_menu_mode(user_id: int, mode: str) -> None:
    with settings_file_lock(exclusive=True):
        cfg = load_json(SETTINGS_PATH)
        cfg["menu_mode"] = mode
        save_json(SETTINGS_PATH, cfg)


# --- Chat ↔ MiniApp parity helpers (G4, G5, AG1, AG5, G6) ---
# These mirror the MiniApp's behaviour so the chat bot shows the same
# data: the trial button state, the gift winners list, the open payment
# quotes, the sales-ledger kind classification, and the order-history
# line format.
def trial_button_label(user_id: int, env: dict[str, str]) -> str:
    """The trial button label with its live state, like the MiniApp home
    trial button: off / cooldown (days or hours left) / available."""
    cfg = get_settings(env)
    if not cfg.get("trial_enabled", True):
        return "🎁 تست رایگان — غیرفعال است"
    cooldown_days = int(cfg.get("trial_cooldown_days", 7))
    now = int(time.time())
    with users_file_lock(USERS_PATH):
        u_rec = load_json(USERS_PATH).get(str(user_id), {})
    prev_trial_at = int(u_rec.get("last_trial_at") or (u_rec.get("last_seen", 0) if u_rec.get("trial_used") else 0))
    next_at = prev_trial_at + cooldown_days * 86400 if prev_trial_at else 0
    if next_at and next_at > now:
        rem = next_at - now
        if rem >= 86400:
            return f"🎁 تست رایگان — {(rem + 86399) // 86400} روز دیگر"
        return f"🎁 تست رایگان — {max(1, (rem + 3599) // 3600)} ساعت دیگر"
    return BTN_TRIAL


def gift_winners_text(env: dict[str, str], limit: int = 10) -> str:
    """The daily-draw winners list, derived from the approved "gift"
    orders exactly like miniapp_server._recent_gift_winners: newest
    first, display name, prize (GB/days) and a Jalali date."""
    orders = load_json(ORDERS_PATH)
    users = load_json(USERS_PATH)
    gifts = [o for o in orders.values()
             if o.get("type") == "gift" and o.get("status") == "approved"]
    gifts.sort(key=lambda o: int(o.get("created_at") or 0), reverse=True)
    if not gifts:
        return "🎲 هنوز قرعه‌کشی انجام نشده است."
    lines = ["🎲 <b>برندگان قرعه‌کشی روزانه</b>\n"]
    for o in gifts[:limit]:
        uid = int(o.get("user_id") or 0)
        urec = users.get(str(uid), {})
        uname = str(o.get("username") or urec.get("username") or "").strip()
        fname = str(urec.get("first_name") or "").strip()
        if uname:
            name = f"@{uname}"
        elif fname:
            name = fname
        elif uid:
            name = f"کاربر {str(uid)[:4]}…"
        else:
            name = "کاربر"
        won_at = int(o.get("created_at") or 0)
        dt = _fmt_jalali_dt(datetime.fromtimestamp(won_at, timezone.utc) + timedelta(hours=3, minutes=30))
        lines.append(f"• <b>{html.escape(name)}</b> — {int(o.get('gb') or 0)} گیگ / {int(o.get('gift_days') or 0)} روز — {dt}")
    return "\n".join(lines)


def _normalize_quote_for_list(quote: dict | None) -> dict | None:
    """Same shape as miniapp_server._receipt_quote: old quotes stored
    without a kind get it from their receipt_state, so the open-quotes
    filter sees buy/topup/traffic uniformly."""
    if not quote or quote.get("kind") in ("buy", "topup", "traffic"):
        return quote
    state = quote.get("receipt_state")
    if not isinstance(state, dict):
        return quote
    return {
        **quote,
        "kind": "topup" if state.get("is_topup") else "buy",
        "total_toman": state.get("topup_toman") if state.get("is_topup") else state.get("quoted_total_toman"),
        "usdt_amount": state.get("usdt_amount"),
        "gb": state.get("gb"),
        "months": state.get("months"),
        "target_username": state.get("target_username") or "",
        "coupon": state.get("coupon_code") or "",
        "coupon_pct": state.get("coupon_pct") or 0.0,
        "start_fresh": state.get("start_fresh") is True,
        "subscription_alias": state.get("subscription_alias") or "",
        "renew_link_proof": state.get("renew_link_proof") or "",
    }


def _open_quotes(uid: int | None = None) -> list[dict]:
    """Unpaid payment quotes still inside the 24h window, newest first.
    Chat mirror of miniapp_server._open_quotes (which bot.py cannot
    import — the MiniApp imports the bot, not the other way round)."""
    cutoff = time.time() - PAYMENT_QUOTE_TTL
    with orders_lock:
        invoices = load_json(INVOICES_PATH)
    out = []
    for quote_id, quote in reversed(list(invoices.items())):
        quote = _normalize_quote_for_list(quote)
        kind, method = quote.get("kind"), quote.get("method")
        if (kind not in ("buy", "topup", "traffic") or method not in ("card", "usdt")
                or quote.get("paid") or quote.get("cancelled")
                or _safe_int(quote.get("ts"), 0) <= cutoff):
            continue
        if uid is not None and quote.get("user_id") != uid:
            continue
        out.append({
            "quote_id": quote_id, "user_id": quote.get("user_id"), "kind": kind, "method": method,
            **{key: quote.get(key) for key in ("total_toman", "card_toman", "usdt_amount",
                                               "gb", "months", "target_username", "coupon", "ts")},
        })
    return out


def sales_entry_kind(note: str) -> str:
    """Kind of a sales-ledger entry from its note, same classification
    as the MiniApp's salesEntryKind: sale / topup / refund / deduct /
    other. The chat sales-ledger filters use exactly these kinds."""
    n = str(note or "")
    if n.startswith("فروش مستقیم") or "درآمد فروش" in n:
        return "sale"
    if "شارژ دستی" in n or n.startswith("شارژ کاربر"):
        return "topup"
    if n.startswith("بازگردانی"):
        return "refund"
    if n.startswith("کسر"):
        return "deduct"
    return "other"


def custom_duration_months(num: int) -> float:
    """Custom duration typed in the chat shop: 1–36 is a month count (as
    before); 37–720 is a day count, converted to fractional months
    (days/30) exactly like the MiniApp's custom-days input (30–720
    days, clamped to 1–24 months). Raises ValueError outside 1–720."""
    if num < 1 or num > 720:
        raise ValueError("عدد باید بین ۱ تا ۷۲۰ باشد")
    return float(num) if num <= 36 else round(num / 30, 2)


def order_search_matches(o: dict, q: str) -> bool:
    """Does an order match an order-history search query: order code,
    sub name (panel/target username, alias, Telegram username) or
    amount (Toman or Rial digits) — same fields the MiniApp profile
    search matches on."""
    q_low = q.strip().lower()
    q_digits = "".join(ch for ch in q if ch.isdigit())
    hay = " ".join(str(o.get(k) or "") for k in ("id", "panel_username", "target_username", "subscription_alias", "tg_username")).lower()
    amt_t = str(int(o.get("total_toman") or 0))
    amt_r = str(int(o.get("total_toman") or 0) * 10)
    return bool(q_low and q_low in hay) or bool(q_digits and (q_digits in amt_t or q_digits in amt_r))


def format_order_history_line(o: dict) -> str:
    """One order-history row, the same format the MiniApp profile search
    and the chat my_orders_history list use."""
    st_map = {"approved": "✅ تاییدشده", "pending": "⏳ در انتظار", "processing": "⏳ در حال پردازش", "refunded": "♻️ برگشت وجه", "reverted": "🚫 لغو شده", "rejected": "❌ رد شده", "cancelled": "🚫 لغوشده"}
    dt = _fmt_jalali_dt(datetime.fromtimestamp(int(o.get("created_at") or 0)))
    st_lbl = st_map.get(o.get("status"), str(o.get("status") or "-"))
    plan_s = "شارژ کیف پول" if o.get("type") == "topup" else f"{int(o.get('gb') or 0)} گیگابایت / {fmt_order_duration(o.get('months'))}"
    account = o.get("panel_username")
    account_label = f" | نام کاربری اشتراک: <code>{html.escape(str(account))}</code>" if account else ""
    return f"• <code>#{o.get('id')}</code> | {plan_s} | <b>{fmt_rial(int(o.get('total_toman') or 0))}</b> | {st_lbl} | {dt}{account_label}"


def render_user_ticket_thread(tk: dict) -> tuple[str, dict]:
    """A user's own ticket thread as (text, keyboard): subject, status,
    the last 20 messages, reply + close/reopen + back-to-list buttons."""
    tid = tk.get("id", "")
    st_map = {"waiting_admin": "⏳ در انتظار پاسخ", "answered": "💬 پاسخ داده شد", "closed": "🔒 بسته‌شده"}
    lines = [
        f"🎫 <b>تیکت <code>#{tid}</code></b> — {st_map.get(tk.get('status'), tk.get('status'))}",
        f"📌 {html.escape(str(tk.get('subject') or ''))}\n",
    ]
    for msg in tk.get("messages", [])[-20:]:
        who = "👤 شما" if msg.get("sender") == "user" else "👨‍💻 پشتیبانی"
        ts = _fmt_jalali_dt(datetime.fromtimestamp(int(msg.get("ts") or 0), timezone.utc) + timedelta(hours=3, minutes=30))
        lines.append(f"{who} <code>{ts}</code>:\n{html.escape(str(msg.get('text') or ''))}\n")
    rows = [[{"text": "↩️ پاسخ", "callback_data": f"usr_tk_reply:{tid}"}]]
    if tk.get("status") == "closed":
        rows[0].append({"text": "🔓 بازکردن تیکت", "callback_data": f"usr_tk_reopen:{tid}"})
    else:
        rows[0].append({"text": "🔒 بستن تیکت", "callback_data": f"usr_tk_close:{tid}"})
    rows.append([{"text": "🔙 لیست تیکت‌ها", "callback_data": "my_tickets"}])
    return "\n".join(lines), {"inline_keyboard": rows}


def main_keyboard(user_id: int, env: dict[str, str]) -> dict:
    if get_user_menu_mode(user_id, env) == "inline":
        return {"remove_keyboard": True}
    miniapp_url = (env.get("MINIAPP_URL") or "").strip()
    rows = []
    if miniapp_url and not is_tenant_bot(env):
        rows.append([{"text": "🚀 پنل شیشه‌ای پیشرفته (مینی‌اپ)", "web_app": {"url": miniapp_url}}])
    if pending_chat_receipts(user_id):
        rows.append([{"text": BTN_SEND_RECEIPT}])
    rows.extend([
        [{"text": BTN_BUY}, {"text": BTN_TRAFFIC}],
        [{"text": BTN_RENEW}, {"text": BTN_MY_SUBS}],
        [{"text": BTN_WALLET}, {"text": BTN_HELP}],
        [{"text": BTN_REFERRAL}, {"text": BTN_SUPPORT}],
        [{"text": trial_button_label(user_id, env)}, {"text": BTN_RESELLER}],
        [{"text": BTN_CHECK}],
    ])
    if user_id in get_admin_ids(env):
        # The daily-draw winners list is admin-only (each admin sees only
        # this bot's own winners, from this bot's gift orders).
        rows.append([{"text": BTN_WINNERS}])
        rows.append([{"text": BTN_ADMIN}])
    return {"keyboard": rows, "resize_keyboard": True, "is_persistent": True}


def home_menu_text(user_id: int, env: dict[str, str] | None = None) -> str:
    # The admin's persistent notice banner (same text the MiniApp home
    # shows) is prepended to the chat menu; "-" or empty hides it.
    banner = str(get_settings(env or load_env()).get("notice_banner") or "").strip()
    title = "📌 <b>منوی دسترسی سریع:</b>"
    if banner and banner != "-":
        title = f"📢 <b>اطلاعیه:</b> {html.escape(banner)}\n\n" + title
    alias = get_default_purchase_alias(user_id)
    if alias:
        title += f"\n<blockquote>نام پیش‌فرض: <code>{html.escape(alias)}</code></blockquote>"
    return title


def build_home_inline_keyboard(user_id: int, env: dict[str, str]) -> dict:
    is_res = bool(get_reseller(user_id)) or (is_tenant_bot(env) and user_id in get_admin_ids(env))
    res_lbl = "💼 پنل نمایندگی" if is_res else "🤝 درخواست نمایندگی"
    miniapp_url = (env.get("MINIAPP_URL") or "").strip()
    rows = []
    if miniapp_url and not is_tenant_bot(env):
        rows.append([{"text": "🚀 پنل شیشه‌ای پیشرفته (مینی‌اپ)", "web_app": {"url": miniapp_url}, "style": "primary"}])
    if pending_chat_receipts(user_id):
        rows.append([{"text": BTN_SEND_RECEIPT, "callback_data": "receipt:page:0", "style": "primary"}])
    rows.extend([
        [{"text": "🛒 خرید سرویس جدید", "callback_data": "home:buy", "style": "success"}],
        [
            {"text": "♻️ تمدید سرویس", "callback_data": "home:renew"},
            {"text": "📦 خرید ترافیک", "callback_data": "home:traffic"},
            {"text": "📲 سرویس های من", "callback_data": "home:subs"},
        ],
        [
            {"text": "💰 اعتبار من", "callback_data": "home:wallet"},
            {"text": "💡 آموزش استفاده", "callback_data": "conn_guide"},
        ],
        [
            {"text": "👥 معرفی به دوستان", "callback_data": "home:ref"},
            {"text": "👨‍💻 تماس با پشتیبانی", "callback_data": "home:support"},
        ],
        [
            {"text": trial_button_label(user_id, env), "callback_data": "home:trial"},
            {"text": "📊 استعلام اشتراک", "callback_data": "home:check"},
        ],
        [{"text": res_lbl, "callback_data": "res_panel", "style": "danger"}],
    ])
    if user_id in get_admin_ids(env):
        # The daily-draw winners list is admin-only (each admin sees only
        # this bot's own winners, from this bot's gift orders).
        rows.append([{"text": "🎲 برندگان قرعه‌کشی", "callback_data": "home:winners"}])
        adm_lbl = "👑 پنل ادمین (نمایشی)" if is_demo_mode(env) else "👑 پنل ادمین"
        rows.append([{"text": adm_lbl, "callback_data": "adm_open", "style": "primary"}])
    if get_default_purchase_alias(user_id):
        rows.append([{"text": "🗑 حذف نام پیش‌فرض", "callback_data": "home_clear_purchase_alias"}])
    return {"inline_keyboard": rows}


def _load_json_file(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        # Never silently turn a corrupt data file into an empty one: the
        # next save would permanently wipe all users/orders/settings.
        backup = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
        try:
            path.rename(backup)
        except OSError:
            backup = path
        log.error("Corrupt JSON file %s moved aside to %s: %s", path, backup, exc)
        raise ValueError(f"Corrupt JSON file: {path} (moved aside to {backup})") from exc
    if not isinstance(data, dict):
        backup = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
        try:
            path.rename(backup)
        except OSError:
            backup = path
        log.error("JSON file %s is not an object; moved aside to %s", path, backup)
        raise ValueError(f"JSON file is not an object: {path} (moved aside to {backup})")
    return data


def load_json(path: Path) -> dict:
    """Load a data file. Known data files come from the SQLite store
    (store.py), which imports the JSON file on first use and keeps the
    JSON files as a frozen backup; anything else keeps the plain-file
    behaviour of _load_json_file. When store.py is missing (old install),
    every file falls back to _load_json_file, quarantine guard included."""
    if store is not None and path.name in store.KNOWN_FILES:
        return store.load_json(path)
    return _load_json_file(path)


def save_json(path: Path, data: dict, *, allow_quarantined: bool = False) -> None:
    # After a corrupt file is quarantined (load_json renames it to
    # "<name>.corrupt-<ts>"), no later request may silently create a fresh
    # (empty or partial) file in its place: that would permanently lose the
    # quarantined data. The admin must restore the file or delete the
    # .corrupt-* marker first. The transient wallet journal is exempt: its
    # quarantine already discards only the in-flight write, and the next
    # wallet write must be able to start a fresh journal. recover_wallet_write
    # is also exempt: it restores committed data from the journal, it does
    # not invent a fresh file.
    if not allow_quarantined and path.name != "users.wallet-pending":
        markers = list(path.parent.glob(f"{path.name}.corrupt-*"))
        if markers:
            raise ValueError(
                f"Refusing to write {path}: it was quarantined as corrupt "
                f"({markers[0].name}); restore it or delete the marker first")
    if store is not None and path.name in store.KNOWN_FILES:
        store.save_json(path, data, allow_quarantined=allow_quarantined)
        return
    _save_json_file(path, data)


def _save_json_file(path: Path, data: dict) -> None:
    fd, temporary_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(data, output, ensure_ascii=False, indent=2)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_name, path)
    finally:
        Path(temporary_name).unlink(missing_ok=True)


def recover_wallet_write(users_path: Path) -> None:
    journal = users_path.with_suffix(".wallet-pending")
    if not journal.exists():
        return
    try:
        pending = json.loads(journal.read_text(encoding="utf-8"))
        users_data, ledger_data = pending["users"], pending["ledger"]
        if not isinstance(users_data, dict) or not isinstance(ledger_data, dict):
            raise ValueError("wallet journal is not an object")
    except Exception as exc:
        # A corrupt journal must not break every wallet operation: the last
        # in-flight write is lost, but the committed users/ledger files are
        # intact. Quarantine the journal and log loudly.
        backup = journal.with_name(f"{journal.name}.corrupt-{int(time.time())}")
        try:
            journal.rename(backup)
        except OSError:
            backup = journal
        log.error("Corrupt wallet journal %s moved aside to %s: %s", journal, backup, exc)
        return
    save_json(users_path, users_data, allow_quarantined=True)
    save_json(users_path.parent / "ledger.json", ledger_data, allow_quarantined=True)
    journal.unlink()


def save_wallet_write(users_path: Path, users: dict, ledger: dict) -> None:
    save_json(users_path.with_suffix(".wallet-pending"), {"users": users, "ledger": ledger})
    recover_wallet_write(users_path)


@contextmanager
def settings_file_lock(exclusive: bool = False):
    """Cross-process lock for settings.json. The bot and the Mini App are
    separate processes, so the old threading-only lock let the last writer
    win and silently lose settings. Shared for reads, exclusive for writes.
    Never call get_settings()/get_panel_config() while holding this lock:
    they take it themselves.

    The lock is now a SQLite transaction (store.py): a shared lock is just
    the threading lock (WAL reads are snapshot-consistent on their own),
    an exclusive lock opens a write transaction."""
    with _dir_lock(SETTINGS_PATH.parent):
        if exclusive:
            with _store_transaction(SETTINGS_PATH.parent):
                yield
        else:
            yield


@contextmanager
def users_file_lock(users_path: Path = USERS_PATH):
    """Cross-process + in-process lock for any users.json file. Now a
    SQLite write transaction (store.py) instead of an flock: every
    read-modify-write inside the lock commits or rolls back together."""
    with _dir_lock(users_path.parent):
        with _store_transaction(users_path.parent):
            recover_wallet_write(users_path)
            yield


def track_user(user: dict, referred_by: int | None = None, *, env: dict | None = None) -> None:
    if not user or "id" not in user:
        return
    uid = str(user["id"])
    now = int(time.time())
    with users_file_lock(USERS_PATH):
        # One row, not the whole file: at 10k users a full load/save of
        # users.json costs ~100 ms per message; a single-row upsert is
        # well under a millisecond. Without the store (old install), the
        # same record is written back to the JSON file instead.
        users = None
        if store is not None:
            existing = store.get_entry(USERS_PATH, uid)
        else:
            users = load_json(USERS_PATH)
            existing = users.get(uid)
        is_new = existing is None
        rejoined = False
        if is_new:
            rec = {
                "first_seen": now,
                "last_seen": now,
                "username": user.get("username") or "",
                "trial_used": False,
                "referred_by": referred_by if (referred_by and str(referred_by) != uid) else None,
                "referral_rewarded": False,
                "referrals_count": 0,
            }
        else:
            rec = existing
            rec["last_seen"] = now
            if user.get("username"):
                rec["username"] = user["username"]
            # Re-join: the user was marked left (they blocked the bot) and
            # is messaging again, so they came back. Clear the flag and
            # announce it (deduped against the my_chat_member handler,
            # which flips the same flag when the unblock update arrives).
            rejoined = bool(rec.get("left_bot"))
            if rejoined:
                rec["left_bot"] = False
                rec["left_at"] = 0
        if store is not None:
            store.upsert_entry(USERS_PATH, uid, rec)
        else:
            users[uid] = rec
            save_json(USERS_PATH, users)

    if is_new and env and not is_demo_mode(env):
        username = str(user.get("username") or "").strip().lstrip("@")
        username_label = f"<code>@{html.escape(username)}</code>" if username else "ندارد"
        notice = (
            "👤 <b>کاربر جدید وارد ربات شد</b>\n"
            f"آیدی تلگرام <code>{html.escape(uid)}</code>\n"
            f"یوزرنیم {username_label}"
        )
        for admin_id in get_admin_ids(env) - {int(uid)}:
            try:
                send_message(require_bot_token(env), admin_id, notice)
            except Exception:
                log.exception("New user notification failed for admin %s", admin_id)

    if rejoined and env and not is_demo_mode(env):
        username = str(user.get("username") or "").strip().lstrip("@")
        username_label = f"<code>@{html.escape(username)}</code>" if username else "ندارد"
        notice = (
            "👋 <b>کاربر دوباره به ربات برگشت</b>\n"
            f"آیدی تلگرام <code>{html.escape(uid)}</code>\n"
            f"یوزرنیم {username_label}"
        )
        for admin_id in get_admin_ids(env) - {int(uid)}:
            try:
                send_message(require_bot_token(env), admin_id, notice)
            except Exception:
                log.exception("Re-join notification failed for admin %s", admin_id)


def _set_user_left_bot(uid: str, left: bool) -> bool:
    """Set a user's left_bot flag. Returns True only when the flag changed.

    Used to dedup leave/re-join announcements: Telegram can deliver the
    same my_chat_member transition twice, and the re-join is also spotted
    by track_user when the user messages again — the first one to flip
    the flag wins, the other sees no change and stays quiet. A missing
    record (never a user) is not a leave: it returns False.
    """
    now = int(time.time())
    with users_file_lock(USERS_PATH):
        if store is not None:
            rec = store.get_entry(USERS_PATH, uid)
        else:
            users = load_json(USERS_PATH)
            rec = users.get(uid)
        if rec is None:
            return False
        if bool(rec.get("left_bot")) == left:
            return False
        rec["left_bot"] = left
        rec["left_at"] = now if left else 0
        if store is not None:
            store.upsert_entry(USERS_PATH, uid, rec)
        else:
            users[uid] = rec
            save_json(USERS_PATH, users)
        return True


def handle_my_chat_member(token: str, env: dict[str, str], mcm: dict) -> None:
    """Announce when a user blocks (leaves) or unblocks (re-joins) the bot.

    Telegram sends my_chat_member when a user's status with the bot
    changes. In a private chat the member is the user themselves:
    "kicked" = they blocked the bot (left), "member" = they unblocked
    or started it (joined). First joins are already announced by
    track_user's new-user notice, so this only announces leaves and
    re-joins (member after kicked). The left_bot flag dedups the
    re-join against track_user, which spots the same return when the
    user messages again.
    """
    chat = mcm.get("chat") or {}
    if chat.get("type") != "private":
        return
    user = mcm.get("from") or {}
    uid = user.get("id")
    if not uid:
        return
    old = (mcm.get("old_chat_member") or {}).get("status") or ""
    new = (mcm.get("new_chat_member") or {}).get("status") or ""
    if old == new or is_demo_mode(env):
        return
    username = str(user.get("username") or "").strip().lstrip("@")
    username_label = f"<code>@{html.escape(username)}</code>" if username else "ندارد"
    uid_s = str(uid)
    if new == "kicked":
        if not _set_user_left_bot(uid_s, True):
            return
        notice = (
            "🚪 <b>کاربر ربات را ترک کرد (بلاک کرد)</b>\n"
            f"آیدی تلگرام <code>{html.escape(uid_s)}</code>\n"
            f"یوزرنیم {username_label}"
        )
    elif new == "member" and old == "kicked":
        if not _set_user_left_bot(uid_s, False):
            return
        notice = (
            "👋 <b>کاربر دوباره به ربات برگشت (آنبلاک کرد)</b>\n"
            f"آیدی تلگرام <code>{html.escape(uid_s)}</code>\n"
            f"یوزرنیم {username_label}"
        )
    else:
        return
    for admin_id in get_admin_ids(env) - {int(uid)}:
        try:
            send_message(require_bot_token(env), admin_id, notice)
        except Exception:
            log.exception("Leave/join notification failed for admin %s", admin_id)


def get_usdt_toman_rate() -> int:
    now = time.time()
    with rate_lock:
        if rate_cache["rate"] > 0 and now - rate_cache["ts"] < 60:
            return int(rate_cache["rate"])

    rate = 0
    # 1. Nobitex (returns Rials -> divide by 10 for Tomans)
    try:
        req = urllib.request.Request("https://apiv2.nobitex.ir/v3/orderbook/USDTIRT", headers={"User-Agent": "Mozilla/5.0"})
        data = json.loads(urllib.request.urlopen(req, timeout=8).read().decode("utf-8"))
        irr = float(data.get("lastTradePrice") or 0)
        if irr > 100000:
            rate = int(round(irr / 10.0))
    except Exception as e:
        log.warning("Nobitex rate error: %s", e)

    # 2. Wallex fallback (returns Tomans)
    if rate <= 0:
        try:
            req = urllib.request.Request("https://api.wallex.ir/v1/markets", headers={"User-Agent": "Mozilla/5.0"})
            data = json.loads(urllib.request.urlopen(req, timeout=8).read().decode("utf-8"))
            tmn = float(data.get("result", {}).get("symbols", {}).get("USDTTMN", {}).get("stats", {}).get("lastPrice") or 0)
            if tmn > 10000:
                rate = int(round(tmn))
        except Exception as e:
            log.warning("Wallex rate error: %s", e)

    with rate_lock:
        if rate > 0:
            rate_cache["rate"] = rate
            rate_cache["ts"] = now
            return rate
        if rate_cache["rate"] > 0 and now - rate_cache["ts"] <= 3600:
            return int(rate_cache["rate"])
    raise RuntimeError("دریافت نرخ لحظه‌ای تتر ناموفق بود")


def get_settings(env: dict[str, str]) -> dict:
    defaults = {
        "base_price_per_gb": 15000,
        "pct_under_threshold": 2.0,
        "pct_over_threshold": 1.0,
        "bulk_threshold_gb": 100,
        "renew_discount_pct": 10.0,
        "global_discount_pct": 0.0,
        "trial_enabled": True,
        "trial_gb": 1,
        "trial_hours": 24,
        "trial_cooldown_days": 7,
        # Daily free-config giveaway (lottery): N random regular users
        # win a config each day. gift_enabled gates the automatic run;
        # a manual draw (admin button) runs regardless of it.
        "gift_enabled": False,
        "gift_count": 1,
        "gift_gb": 10,
        "gift_days": 30,
        "gift_hour": 12,
        "gift_cooldown_days": 30,
        "referral_reward_pct": 20.0,
        "reminder_days": 3,
        "reminder_pct": 10,
        "force_join_enabled": False,
        "force_join_channel": "",
        "max_pending_orders": 2,
        "card_instant_mode": "all",
        "trusted_min_orders": 1,
        "reseller_price_per_gb": 5000,
        "reseller_min_gb": 500,
        "reseller_max_gb_per_acc": 200,
        "reseller_max_months": 3,
        # Volume packages (GB) per group, comma-separated in the admin
        # form. The smallest entry of a group's list is its minimum
        # purchasable GB. The global gb_options list is gone.
        "gb_options_user": list(DEFAULT_GB_OPTIONS),
        "gb_options_reseller": list(DEFAULT_GB_OPTIONS),
        "gb_options_reseller_dedicated": list(DEFAULT_GB_OPTIONS),
        "menu_mode": "inline",
        "maintenance_mode": False,
        "maintenance_msg": "🛠 ربات در حال بروزرسانی و نگهداری سرورهاست. لطفاً دقایقی دیگر دوباره تلاش کنید.",
        "notice_banner": "",
        "pending_alert_minutes": 30,
        "backup_enabled": True,
        "backup_interval_hours": 24,
        "backup_bot_token": env.get("BACKUP_BOT_TOKEN", ""),
        "backup_chat_id": env.get("BACKUP_CHAT_ID", ""),
        "card_number": env.get("CARD_NUMBER", "0000000000000000"),
        "card_owner": env.get("CARD_OWNER", "نام صاحب کارت"),
        "usdt_bep20": env.get("USDT_BEP20", "0x0000000000000000000000000000000000000000"),
        "panel_url": env.get("PANEL_URL", ""),
        "panel_user": env.get("PANEL_USER", ""),
        "panel_pass": env.get("PANEL_PASS", ""),
        "group_id": _safe_int(env.get("GROUP_ID", "1"), 1),
    }
    with settings_file_lock():
        saved = load_json(SETTINGS_PATH)
        merged = {**defaults, **{k: v for k, v in saved.items() if v is not None}}
        return merged


def update_setting(env: dict[str, str], key: str, value) -> dict:
    with settings_file_lock(exclusive=True):
        cur = load_json(SETTINGS_PATH)
        cur[key] = value
        save_json(SETTINGS_PATH, cur)
    if key in ("panel_url", "panel_user", "panel_pass"):
        with panel_lock:
            panel_token_cache["token"] = ""
            panel_token_cache["ts"] = 0.0
    return get_settings(env)


def apply_settings_patch(patch: dict) -> dict:
    """Apply a pre-validated settings patch atomically under the file lock
    (used by the Mini App so both processes share one writer lock)."""
    with settings_file_lock(exclusive=True):
        cur = load_json(SETTINGS_PATH)
        cur.update(patch)
        save_json(SETTINGS_PATH, cur)
        return dict(cur)


def fmt_order_duration(months) -> str:
    """Duration label for an order: whole months as 'X ماهه', a fractional
    (custom-days) month as 'Y روزه' (months*30, rounded)."""
    try:
        m = float(months or 0)
    except (TypeError, ValueError):
        m = 0.0
    if m == int(m):
        return f"{int(m)} ماهه"
    return f"{round(m * 30)} روزه"


def fmt_rial(toman) -> str:
    """Format a Toman amount for display as Rial (1 Toman = 10 Rial).
    Internal storage and logic stay in Toman; only the displayed unit
    is Rial, everywhere the user sees a price."""
    try:
        return f"{int(round(float(toman))) * 10:,} ریال"
    except (TypeError, ValueError):
        return "۰ ریال"


def rial_to_toman(rial) -> int:
    """Convert a user-typed Rial amount to the internal Toman amount
    (1 Toman = 10 Rial). Truncates toward zero; the invoice the user
    sees afterwards always shows the exact amount that will move."""
    try:
        return int(int(rial) / 10)
    except (TypeError, ValueError):
        return 0


# Settings keys whose value the admin types in Rial (stored as Toman).
RIAL_SETTING_KEYS = ("base_price_per_gb", "reseller_price_per_gb")


def unique_usdt_amount(base_usdt) -> float:
    """Make a USDT invoice amount unique by appending 4 random digits
    (the 3rd-6th decimal place), e.g. 0.5 -> 0.503154. Two invoices for
    the same package then have different amounts, so one tx hash can only
    ever match one invoice — the same idea as the card flow's unique
    amount. The suffix is fixed ONCE, when the invoice/quote is created,
    and stored with it; it is never recomputed, so the user always pays
    exactly the amount they were shown, and verification (which requires
    an exact on-chain match) works against that stored amount."""
    try:
        base = Decimal(str(base_usdt))
    except Exception:
        return float(base_usdt or 0)
    suffix = secrets.randbelow(9000) + 1000
    return float(base + Decimal(suffix) / Decimal(10**6))


def calc_price(
    gb: int,
    months: int,
    env: dict[str, str] | None = None,
    is_renew: bool = False,
    coupon_pct: float = 0.0,
    user_id: int | None = None,
    renew_username: str = "",
) -> dict:
    effective_env = env or load_env()
    cfg = get_settings(effective_env)
    is_reseller_rate = bool(user_id and get_reseller(user_id))
    if is_reseller_rate:
        per_gb = get_reseller_price_per_gb(int(user_id), effective_env)
        surcharge_pct = 0.0
        renew_pct = 0.0
        global_pct = 0.0
        coupon_pct = 0.0
        total_discount_pct = 0.0
    else:
        base_price = int(cfg["base_price_per_gb"])
        threshold = int(cfg["bulk_threshold_gb"])
        pct_under = float(cfg["pct_under_threshold"])
        pct_over = float(cfg["pct_over_threshold"])
        # The renew discount is only for a subscription this user created
        # in this bot: an old/external sub pasted by link, or a sub someone
        # else created and handed over, renews at full price. And it is
        # withheld on a sub's FIRST renewal: the discount only starts from
        # the second renewal of that sub. Ownership and the renewal count
        # are both checked here (the single choke point), so every caller
        # — MiniApp quote, wallet buy, invoice, receipt — enforces it.
        if is_renew and renew_username and user_id:
            _orders = load_json(ORDERS_PATH)
            if owns_subscription(_orders, int(user_id), renew_username) \
                    and count_sub_renewals(_orders, int(user_id), renew_username) >= 1:
                renew_pct = float(cfg["renew_discount_pct"])
            else:
                renew_pct = 0.0
        else:
            renew_pct = 0.0
        global_pct = float(cfg.get("global_discount_pct", 0.0) or 0.0)
        total_discount_pct = min(90.0, renew_pct + global_pct + float(coupon_pct or 0.0))
        if months <= 1:
            surcharge_pct = 0.0
        elif gb >= threshold:
            surcharge_pct = (months - 1) * pct_over
        else:
            surcharge_pct = (months - 1) * pct_under
        per_gb = round(base_price * (1.0 + surcharge_pct / 100.0))
    raw_total = gb * per_gb
    total_toman = max(1000, round(raw_total * (1.0 - total_discount_pct / 100.0)))
    # No fake price: when no provider answers (and no <=1h cache exists),
    # usdt_rate/usdt_amount are None and callers must refuse USDT, not invent
    # a rate. Toman pricing is unaffected.
    try:
        usdt_rate = get_usdt_toman_rate()
    except Exception:
        usdt_rate = None
    # Base invoice amount (2 decimals). The amount the user actually pays
    # is made unique per invoice by unique_usdt_amount() at invoice/quote
    # creation (4 random digits in the 3rd-6th decimal place), so two
    # invoices for the same package never share an amount and one tx hash
    # can only ever match one invoice. Verification still requires an
    # exact on-chain match (see verify_bsc_usdt_tx).
    usdt_amount = round(total_toman / usdt_rate, 2) if usdt_rate else None
    return {
        "gb": gb,
        "months": months,
        "surcharge_pct": int(surcharge_pct) if surcharge_pct == int(surcharge_pct) else surcharge_pct,
        "discount_pct": int(renew_pct) if renew_pct == int(renew_pct) else renew_pct,
        "global_discount_pct": int(global_pct) if global_pct == int(global_pct) else global_pct,
        "coupon_pct": int(coupon_pct) if float(coupon_pct) == int(coupon_pct) else float(coupon_pct),
        "total_discount_pct": int(total_discount_pct) if total_discount_pct == int(total_discount_pct) else total_discount_pct,
        "per_gb": per_gb,
        "raw_total_toman": raw_total,
        "total_toman": total_toman,
        "usdt_rate": usdt_rate,
        "usdt_amount": usdt_amount,
        "is_reseller_rate": is_reseller_rate,
    }


PAYMENT_QUOTE_TTL = 24 * 3600


def save_invoice(data: dict, *, card_base: int | None = None) -> str:
    return save_payment_quote(data, card_base=card_base)[0]


def save_payment_quote(data: dict, *, card_base: int | None = None) -> tuple[str, dict]:
    now = int(time.time())
    cutoff = now - PAYMENT_QUOTE_TTL
    with orders_lock:
        invs = load_json(INVOICES_PATH)
        invs = {k: v for k, v in invs.items() if int(v.get("ts") or 0) >= cutoff}
        inv_id = secrets.token_hex(12).upper()
        while inv_id in invs:
            inv_id = secrets.token_hex(12).upper()
        invoice = {**data, "ts": now}
        if card_base is not None:
            used = {int(v.get("card_toman") or 0) for v in invs.values()}
            used.update(int(o.get("total_toman") or 0) for o in load_json(ORDERS_PATH).values()
                        if o.get("pay_method") in ("card", "card_miniapp") and int(o.get("created_at") or 0) >= cutoff)
            available = [card_base + suffix for suffix in range(101, 1000) if card_base + suffix not in used]
            if not available:
                raise RuntimeError("مبلغ یکتای کارت در دسترس نیست. با پشتیبانی تماس بگیرید.")
            invoice["card_toman"] = secrets.choice(available)
        invs[inv_id] = invoice
        save_json(INVOICES_PATH, invs)
        return inv_id, invoice


def get_invoice(inv_id: str) -> dict | None:
    with orders_lock:
        return load_json(INVOICES_PATH).get(inv_id)


def update_invoice(inv_id: str, patch: dict) -> dict | None:
    with orders_lock:
        invs = load_json(INVOICES_PATH)
        if inv_id not in invs:
            return None
        invs[inv_id].update(patch)
        save_json(INVOICES_PATH, invs)
        return invs[inv_id]


def claim_invoice(inv_id: str) -> dict | None:
    """Atomically claim an invoice once to prevent double-click double-charging."""
    with orders_lock:
        invs = load_json(INVOICES_PATH)
        inv = invs.get(inv_id)
        if not inv or inv.get("paid") or inv.get("cancelled"):
            return None
        inv["paid"] = True
        save_json(INVOICES_PATH, invs)
        return inv


def create_coupon(code: str, pct: float, max_uses: int = 1, owner_uid: int | None = None) -> dict:
    c = code.strip().upper()
    with coupons_file_lock():
        coupons = load_json(COUPONS_PATH)
        if c in coupons:
            raise ValueError("این کد از قبل وجود دارد")
        coupons[c] = {
            "code": c,
            "pct": float(pct),
            "max_uses": int(max_uses),
            "used_by": [],
            "owner_uid": owner_uid,
            "created_at": int(time.time()),
        }
        save_json(COUPONS_PATH, coupons)
        return coupons[c]


def create_personal_coupon(owner_uid: int, pct: float, code: str = "") -> dict:
    if owner_uid <= 0 or not 0 < pct <= 90:
        raise ValueError("آیدی عددی معتبر و درصد بیشتر از صفر تا ۹۰ لازم است")
    code = code.strip().upper() or f"OFF-{secrets.token_hex(4).upper()}"
    if not re.fullmatch(r"[A-Z0-9_-]{2,24}", code):
        raise ValueError("کد باید ۲ تا ۲۴ حرف انگلیسی، عدد، خط تیره یا زیرخط باشد")
    return create_coupon(code, pct, max_uses=1, owner_uid=owner_uid)


@contextmanager
def coupons_file_lock():
    with _dir_lock(COUPONS_PATH.parent), _store_transaction(COUPONS_PATH.parent):
        yield


@contextmanager
def tickets_file_lock():
    with _dir_lock(TICKETS_PATH.parent), _store_transaction(TICKETS_PATH.parent):
        yield


@contextmanager
def resellers_file_lock():
    """Cross-process file lock for resellers.json (bot + Mini App).

    The bot and the Mini App are separate processes, so the old
    threading-only resellers_lock let the last writer win and silently lose
    reseller sales: two processes could read the same snapshot, apply their
    own change, and the second save overwrote the first. Every read-modify-
    write of RESELLERS_PATH must go through this lock, like tickets.json.
    """
    RESELLERS_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _dir_lock(RESELLERS_PATH.parent), _store_transaction(RESELLERS_PATH.parent):
        yield


_SYSTEMCTL_READONLY = ("is-active", "is-enabled", "status", "show", "list-units")


def update_installed_bot(env: dict[str, str]) -> bool:
    """Install one GitHub revision without replacing the instance's data."""
    repo = "sirvan1133/pasarguard-sales-bot"
    root = Path(__file__).resolve().parent
    marker = root / ".installed-commit"
    pinned = (env.get("UPDATE_PINNED_COMMIT") or "").strip()
    if not pinned and env.get("UPDATE_CHANNEL") != "main":
        raise ValueError("برای آپدیت از گیت‌هاب، UPDATE_CHANNEL=main یا UPDATE_PINNED_COMMIT را تنظیم کنید.")

    def fetch(url: str) -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": "pasarguard-sales-bot", "Cache-Control": "no-cache"})
        with urllib.request.urlopen(req, timeout=15) as response:
            return response.read()

    with (root / ".update.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        revision = pinned or json.loads(fetch(f"https://api.github.com/repos/{repo}/commits/main"))["sha"]
        if not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise ValueError("شناسه نسخهٔ گیت‌هاب نامعتبر است.")
        if marker.exists() and marker.read_text(encoding="ascii").strip() == revision:
            return False
        files = ("bot.py", "miniapp_server.py", "sales_common.py", "topup_recovery.py",
                 "store.py",
                 "webapp/index.html", "webapp/site.html", "webapp/v2rayng.png",
                 "webapp/v2box.png", "webapp/streisand.svg")
        with tempfile.TemporaryDirectory(prefix=".update-", dir=root) as stage_dir:
            stage = Path(stage_dir)
            for rel in files:
                data = fetch(f"https://raw.githubusercontent.com/{repo}/{revision}/{rel}")
                if rel.endswith(".py"):
                    compile(data, rel, "exec")
                pending = stage / "new" / rel
                pending.parent.mkdir(parents=True, exist_ok=True)
                pending.write_bytes(data)
                if (root / rel).exists():
                    pending.chmod((root / rel).stat().st_mode & 0o777)
            (stage / "new" / marker.name).write_text(revision + "\n", encoding="ascii")
            applied = []
            try:
                for rel in (*files, marker.name):
                    dest = root / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    backup = stage / "old" / rel
                    if dest.exists():
                        backup.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(dest, backup)
                    os.replace(stage / "new" / rel, dest)
                    applied.append(rel)
                helper = ["/usr/local/bin/salesbot-systemctl", "restart-installed"]
                if os.geteuid() != 0:
                    helper[:0] = ["sudo", "-n"]
                subprocess.run(helper, check=True, timeout=10)
            except Exception:
                for rel in reversed(applied):
                    backup = stage / "old" / rel
                    if backup.exists():
                        os.replace(backup, root / rel)
                    else:
                        (root / rel).unlink()
                raise
    return True


def _systemctl_cmd(*args: str) -> list[str]:
    """systemctl invocation that keeps working when the bot runs as the
    unprivileged 'salesbot' user instead of root. Read-only queries run
    directly (they need no privilege); mutating commands go through the
    root-owned /usr/local/bin/salesbot-systemctl helper via passwordless
    sudo — sudoers allows only that helper, and the helper itself forwards
    just a fixed allowlist (tenant services, demo/miniapp restart,
    daemon-reload). As root the command is unchanged. sudo -n never
    prompts: a denied command fails fast instead of hanging."""
    if args and args[0] in _SYSTEMCTL_READONLY:
        return ["systemctl", *args]
    if os.geteuid() == 0:
        return ["systemctl", *args]
    return ["sudo", "-n", "/usr/local/bin/salesbot-systemctl", *args]


def _write_systemd_unit(path: Path, body: str) -> None:
    """Write a systemd unit file (tenant services live in /etc/systemd/system).
    As root directly; as salesbot through the same helper (write-unit), which
    only allows sales-bot-t-<digits>.service paths."""
    if os.geteuid() == 0:
        path.write_text(body, encoding="utf-8")
        return
    proc = subprocess.run(
        ["sudo", "-n", "/usr/local/bin/salesbot-systemctl", "write-unit", str(path)],
        input=body.encode(), capture_output=True, timeout=15)
    if proc.returncode != 0:
        raise RuntimeError(f"could not write {path}: {proc.stderr.decode(errors='replace').strip()}")


def reserve_coupon(code: str, user_id: int, ref: str, expected_pct: float) -> bool:
    if not code:
        return True
    with coupons_file_lock():
        coupons = load_json(COUPONS_PATH)
        item = coupons.get(code.strip().upper())
        if not item or item.get("active") is False:
            return False
        reservations = item.setdefault("reservations", {})
        if reservations.get(ref) == user_id:
            return True
        used = item.get("used_by", [])
        pct = item.get("pct") if item.get("pct") is not None else item.get("percent", 0)
        if float(pct or 0) != expected_pct or user_id in used or user_id in reservations.values():
            return False
        if item.get("owner_uid") is not None and int(item["owner_uid"]) != user_id:
            return False
        if "max_uses" in item and len(used) + len(reservations) >= int(item["max_uses"]):
            return False
        reservations[ref] = user_id
        save_json(COUPONS_PATH, coupons)
        return True


def finish_coupon(code: str, user_id: int, ref: str, *, used: bool) -> None:
    if not code:
        return
    with coupons_file_lock():
        coupons = load_json(COUPONS_PATH)
        item = coupons.get(code.strip().upper(), {})
        if item.get("reservations", {}).get(ref) != user_id:
            return
        if used and user_id not in item.get("used_by", []):
            item.setdefault("used_by", []).append(user_id)
        del item["reservations"][ref]
        save_json(COUPONS_PATH, coupons)


def can_use_coupon(user_id: int, env: dict[str, str] | None = None) -> bool:
    return not get_reseller(user_id) and user_id not in get_admin_ids(env if env is not None else load_env())


def validate_coupon(code: str, user_id: int) -> tuple[bool, str, float]:
    if not can_use_coupon(user_id):
        return False, "کد تخفیف فقط برای کاربران عادی قابل استفاده است.", 0.0
    c = code.strip().upper()
    with coupons_file_lock():
        coupons = load_json(COUPONS_PATH)
        item = coupons.get(c)
        if not item:
            return False, "❌ کد تخفیف نامعتبر است.", 0.0
        used_by = item.get("used_by", [])
        if "max_uses" in item and len(used_by) + len(item.get("reservations", {})) >= int(item["max_uses"]):
            return False, "❌ ظرفیت استفاده از این کد تخفیف تکمیل شده است.", 0.0
        if user_id in used_by:
            return False, "❌ شما قبلاً از این کد تخفیف استفاده کرده‌اید.", 0.0
        owner_uid = item.get("owner_uid")
        if owner_uid is not None and int(owner_uid) != user_id:
            return False, "❌ این کد تخفیف اختصاصی است و متعلق به حساب شما نیست.", 0.0
        pct_val = item.get("pct") if item.get("pct") is not None else item.get("percent", 0.0)
        return True, "", float(pct_val or 0.0)


def bsc_rpc(endpoint: str, method: str, params: list):
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(endpoint, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=8) as response:
        reply = json.load(response)
    if "result" not in reply:
        raise RuntimeError("BSC RPC returned no result")
    return reply["result"]


def verify_bsc_usdt_tx(
    tx_hash: str, expected_to: str, min_usdt: float, *, strict: bool = False
) -> tuple[bool, str, float]:
    """Verify a BSC BEP20 USDT transfer via public BSC JSON-RPC nodes."""
    to_norm = expected_to.strip().lower().removeprefix("0x")
    receipt = None
    rpc_used = None
    for rpc in BSC_RPC_URLS:
        try:
            receipt = bsc_rpc(rpc, "eth_getTransactionReceipt", [tx_hash])
            if receipt:
                rpc_used = rpc
                break
        except (OSError, ValueError, RuntimeError):
            continue
    if not receipt:
        return False, "تراکنش هنوز در شبکه یافت نشد؛ دوباره بررسی کنید", 0.0
    try:
        block_number = int(receipt["blockNumber"], 16)
        latest = int(bsc_rpc(rpc_used, "eth_blockNumber", []), 16)
        if latest - block_number + 1 < 12:
            return False, "تراکنش هنوز به ۱۲ تأیید شبکه نرسیده است؛ دوباره بررسی کنید", 0.0
        block = bsc_rpc(rpc_used, "eth_getBlockByNumber", [receipt["blockNumber"], False])
        if not block or block.get("hash") != receipt.get("blockHash"):
            return False, "بلاک تراکنش در شبکه تأیید نشد؛ دوباره بررسی کنید", 0.0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return False, "بررسی تأییدهای شبکه موقتاً ممکن نیست؛ دوباره تلاش کنید", 0.0
    if receipt.get("status") != "0x1":
        return False, "تراکنش در بلاک‌چین ناموفق (Failed) بوده است", 0.0

    matched_units = 0
    for lg in receipt.get("logs", []):
        addr = (lg.get("address") or "").lower()
        topics = lg.get("topics") or []
        if addr != BSC_USDT_CONTRACT or len(topics) < 3:
            continue
        if (topics[0] or "").lower() != TRANSFER_TOPIC:
            continue
        to_topic = (topics[2] or "").lower().removeprefix("0x")[-40:]
        if to_topic == to_norm:
            raw_val = int(lg.get("data") or "0x0", 16)
            matched_units += raw_val

    if matched_units <= 0:
        return False, "انتقال USDT به آدرس ولت شما در این تراکنش پیدا نشد", 0.0
    units_per_usdt = 10**18
    matched_amount = matched_units / units_per_usdt
    # Exact match only: the invoice amount is unique (4 random digits were
    # appended once at invoice creation), so an under- or over-payment is
    # never auto-approved. A mismatch still goes to admin review (the caller
    # must not cancel the invoice: the money did arrive).
    numerator, denominator = Decimal(str(min_usdt)).as_integer_ratio()
    if matched_units * denominator != numerator * units_per_usdt:
        exact_paid = f"{matched_units // units_per_usdt}.{matched_units % units_per_usdt:018d}".rstrip("0").rstrip(".")
        return False, f"مبلغ واریزی {exact_paid} USDT با مبلغ فاکتور {min_usdt} USDT برابر نیست؛ برای بازبینی ادمین ثبت شد، به پشتیبانی پیام بدهید.", matched_amount
    return True, "تایید شده روی شبکه BSC", round(matched_amount, 4)


def panel_get_token(env: dict[str, str], force_refresh: bool = False) -> str:
    now = time.time()
    pcfg = get_panel_config(env)
    identity = (pcfg["panel_url"], pcfg["panel_user"], pcfg["panel_pass"])
    with panel_lock:
        if not force_refresh and panel_token_cache.get("identity") == identity and panel_token_cache["token"] and now - panel_token_cache["ts"] < 1800:
            return panel_token_cache["token"]
        base = pcfg["panel_url"].rstrip("/")
        if not base or "your-panel-domain" in base:
            raise RuntimeError("آدرس پنل هنوز در پنل ادمین تنظیم نشده است")
        form = urllib.parse.urlencode({"username": pcfg["panel_user"], "password": pcfg["panel_pass"]}).encode("utf-8")
        req = urllib.request.Request(
            f"{base}/api/admin/token",
            data=form,
            headers={"User-Agent": "Mozilla/5.0 (compatible; SalesBot/1.0)"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            if getattr(resp, "status", 200) != 200:
                raise RuntimeError(f"پنل خطای HTTP {getattr(resp, 'status', '?')} برگرداند")
            try:
                data = json.loads(resp.read().decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise RuntimeError("پاسخ پنل JSON معتبر نیست") from exc
        if not isinstance(data, dict) or not str(data.get("access_token") or "").strip():
            raise RuntimeError("پنل توکن دسترسی برنگرداند؛ نام کاربری/رمز پنل را بررسی کنید")
        tok = str(data["access_token"])
        panel_token_cache["identity"] = identity
        panel_token_cache["token"] = tok
        panel_token_cache["ts"] = now
        return tok


def panel_request(env: dict[str, str], path: str, method: str = "GET", body: dict | None = None) -> dict:
    base = get_panel_config(env)["panel_url"].rstrip("/")
    for attempt in range(2):
        tok = panel_get_token(env, force_refresh=(attempt == 1))
        headers = {"Authorization": f"Bearer {tok}", "User-Agent": "Mozilla/5.0 (compatible; SalesBot/1.0)"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
                if not raw:
                    return {}
                try:
                    parsed = json.loads(raw)
                except ValueError as exc:
                    raise RuntimeError("پاسخ پنل JSON معتبر نیست") from exc
                if not isinstance(parsed, dict):
                    raise RuntimeError("پاسخ پنل معتبر نیست")
                return parsed
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 0:
                continue
            raise


def normalize_sub_url(env: dict[str, str], sub_url: str, is_trial: bool = False) -> str:
    sub_u = str(sub_url or "").strip()
    if not sub_u:
        return ""
    panel_dom = get_panel_config(env)["panel_url"].rstrip("/")
    trial_dom = str(get_settings(env).get("trial_sub_domain") or "").strip().rstrip("/")
    if sub_u.startswith("/"):
        base_u = trial_dom if (is_trial and trial_dom) else panel_dom
        return (base_u + sub_u) if base_u else sub_u
    if is_trial and trial_dom:
        return re.sub(r"^https?://[^/]+", trial_dom, sub_u)
    return sub_u


def create_panel_user(
    env: dict[str, str],
    order_id: str,
    buyer_id: int,
    gb: int,
    months: int,
    pay_method: str,
    hours: int | None = None,
    custom_prefix: str | None = None,
    name_candidates: Iterator[str] | None = None,
) -> dict:
    if is_demo_mode(env):
        uname = next(name_candidates) if name_candidates is not None else f"demo_{order_id.lower()}"
        duration_sec = int(round((hours * 3600) if hours is not None else (float(months) * 30 * 86400)))
        return {
            "username": uname,
            "status": "active",
            "data_limit": gb * 1024 * 1024 * 1024,
            "used_traffic": 0,
            "expire": int(time.time()) + duration_sec,
            "subscription_url": f"https://demo-sub.example.com/sub/{secrets.token_hex(8)}",
        }
    group_id = get_panel_config(env)["group_id"]
    data_limit = gb * 1024 * 1024 * 1024
    duration_sec = int(round((hours * 3600) if hours is not None else (float(months) * 30 * 86400)))
    expire = int(time.time()) + duration_sec
    base_uname = custom_prefix or f"u_{order_id.lower()}"
    candidates = name_candidates if name_candidates is not None else (
        base_uname if attempt == 0 else f"{base_uname}_{secrets.token_hex(2)}" for attempt in range(3)
    )
    for uname in candidates:
        payload = {
            "username": uname,
            "status": "active",
            "data_limit": data_limit,
            "expire": expire,
            "group_ids": [group_id],
            "note": f"tg:{buyer_id} order:{order_id} pay:{pay_method}",
        }
        try:
            res = panel_request(env, "/api/user", method="POST", body=payload)
            is_tr = pay_method in ("trial", "trial_miniapp")
            if is_tr:
                path = f"/api/user/{urllib.parse.quote(uname, safe='')}"
                res = panel_request(env, path)
                if res.get("status") != "active" or not res.get("expire"):
                    panel_request(env, path, method="PUT", body={"status": "active", "expire": expire})
                    res = panel_request(env, path)
                if res.get("status") != "active" or not res.get("expire"):
                    raise RuntimeError("پنل فعال‌شدن و شروع اعتبار تست را تأیید نکرد")
            sub_u = normalize_sub_url(env, res.get("subscription_url") or "", is_trial=is_tr)
            if sub_u:
                res["subscription_url"] = sub_u
            return res
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            if e.code in (400, 409) and "exist" in err_body.lower():
                continue
            raise RuntimeError(f"Panel API {e.code}: {err_body[:200]}")
    raise RuntimeError("ساخت نام کاربری یکتا در پنل ناموفق بود")


def owns_subscription(orders: dict, user_id: int, username: str) -> bool:
    return any(
        str(order.get("user_id")) == str(user_id)
        and order.get("status") == "approved"
        and order.get("type") in ("buy", "reseller_buy", "trial", None)
        and (order.get("panel_username") == username or
             (isinstance(order.get("panel_usernames"), list) and username in order["panel_usernames"]))
        for order in orders.values()
    )


def count_sub_renewals(orders: dict, user_id: int, username: str) -> int:
    """How many times this user has already renewed this subscription in
    this bot (approved renew orders only). The renew discount is withheld
    on a sub's first renewal and only applies from the second one on."""
    return sum(
        1
        for order in orders.values()
        if str(order.get("user_id")) == str(user_id)
        and order.get("status") == "approved"
        and order.get("type") in ("renew", "reseller_renew")
        and (order.get("panel_username") == username
             or order.get("target_username") == username)
    )


def latest_approved_order_for_sub(username: str, user_id: int | None = None) -> dict | None:
    """The newest approved order carrying this panel username (optionally
    restricted to one user). Its gb/months are the sub's current size and
    duration — what an auto-renewal repeats."""
    orders = load_json(ORDERS_PATH)
    cands = [
        o for o in orders.values()
        if o.get("status") == "approved" and o.get("panel_username") == username
        and (user_id is None or str(o.get("user_id")) == str(user_id))
    ]
    if not cands:
        return None
    return max(cands, key=lambda o: int(o.get("created_at") or 0))


def get_auto_renew(username: str) -> dict:
    """Auto-renew record for one sub ({} when the toggle was never set)."""
    return dict(load_json(AUTO_RENEW_PATH).get(username) or {})


def set_auto_renew(username: str, user_id: int, enabled: bool) -> tuple[bool, str]:
    """Enable/disable auto-renew from the wallet for one subscription.
    Only the sub's owner may toggle it, and never for a free trial.
    Gift subs may be toggled (they renew at full price: owns_subscription
    still excludes gifts, so no renew discount ever applies to them)."""
    orders = load_json(ORDERS_PATH)
    latest = latest_approved_order_for_sub(username, user_id)
    if latest is None:
        return False, "دسترسی به این سرویس ندارید"
    if latest.get("type") == "trial" or (not latest.get("type") and str(username).startswith("trial")):
        return False, "تمدید خودکار برای تست رایگان فعال نمی‌شود"
    rec = get_auto_renew(username)
    rec.update({"user_id": int(user_id), "enabled": bool(enabled),
                "last_attempt_at": int(rec.get("last_attempt_at") or 0)})
    all_rec = load_json(AUTO_RENEW_PATH)
    all_rec[username] = rec
    save_json(AUTO_RENEW_PATH, all_rec)
    return True, ""


def normalize_subscription_alias(alias: str) -> str:
    alias = " ".join(alias.split())
    if len(alias) > 48 or any(ord(char) < 32 or char in "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069" for char in alias):
        raise ValueError("نام دلخواه باید حداکثر ۴۸ کاراکتر باشد.")
    return alias


def normalize_purchase_alias(value: str) -> str:
    alias = re.sub(r"\s+", "_", value.strip())
    if alias and (not re.fullmatch(r"[A-Za-z0-9_]{1,48}", alias) or not re.search(r"[A-Za-z0-9]", alias)):
        raise ValueError("نام را با حروف انگلیسی و عدد وارد کنید. فاصله‌ها به _ تبدیل می‌شوند.")
    return alias


def batch_purchase_alias(brand: str, position: int, quantity: int) -> str:
    if not brand or quantity == 1:
        return brand
    suffix = f"_{position:02d}"
    return brand[:48 - len(suffix)].rstrip("_") + suffix


def branded_panel_names(brand: str, *, numbered: bool = False) -> Iterator[str] | None:
    if not brand or not re.fullmatch(r"[A-Za-z0-9_]{1,48}", brand):
        return None
    base = re.sub(r"_+", "_", brand).rstrip("_")
    if not base.strip("_"):
        return None

    def candidates():
        if not numbered and len(base) >= 3:
            yield base
        for number in range(1, 1001):
            yield batch_purchase_alias(base, number, 2)

    return candidates()


def get_default_purchase_alias(user_id: int) -> str:
    return str(load_json(USERS_PATH).get(str(user_id), {}).get("default_purchase_alias") or "")


def set_default_purchase_alias(user_id: int, value: str) -> str:
    alias = normalize_purchase_alias(value)
    with users_file_lock(USERS_PATH):
        users = load_json(USERS_PATH)
        user = users.setdefault(str(user_id), {})
        if alias:
            user["default_purchase_alias"] = alias
        else:
            user.pop("default_purchase_alias", None)
        save_json(USERS_PATH, users)
    return alias


def subscription_display_names(user_id: int, orders: dict) -> dict:
    names = {order["panel_username"]: order["subscription_alias"]
             for order in orders.values() if str(order.get("user_id")) == str(user_id)
             and order.get("status") == "approved" and order.get("panel_username")
             and order.get("subscription_alias")}
    names.update(load_json(USERS_PATH).get(str(user_id), {}).get("subscription_aliases", {}))
    return names


def set_subscription_alias(user_id: int, username: str, alias: str) -> str:
    alias = normalize_subscription_alias(alias)
    with orders_lock:
        orders = load_json(ORDERS_PATH)
        if not any(str(order.get("user_id")) == str(user_id) and order.get("status") == "approved"
                   and order.get("panel_username") == username for order in orders.values()):
            raise ValueError("اشتراک در سرویس‌های شما پیدا نشد.")
        with users_file_lock(USERS_PATH):
            users = load_json(USERS_PATH)
            aliases = users.setdefault(str(user_id), {}).setdefault("subscription_aliases", {})
            aliases[username] = alias
            save_json(USERS_PATH, users)
    return alias


def resolve_user_for_renew(env: dict[str, str], text: str) -> dict:
    if is_demo_mode(env):
        return {
            "username": text.strip()[:24] or "demo_user",
            "status": "active",
            "data_limit": 50 * 1024**3,
            "used_traffic": random.randint(2, 20) * 1024**3,
            "expire": int(time.time()) + 15 * 86400,
            "subscription_url": f"https://demo-sub.example.com/sub/{secrets.token_hex(8)}",
        }
    t = text.strip()
    m = re.search(r"/sub/([A-Za-z0-9._\-]+)", t)
    if m:
        sub_tok = m.group(1)
        base = get_panel_config(env)["panel_url"].rstrip("/")
        req = urllib.request.Request(
            f"{base}/sub/{sub_tok}/info",
            headers={"User-Agent": "Mozilla/5.0 (compatible; SalesBot/1.0)"},
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            info = json.loads(resp.read().decode("utf-8"))
        uname = info.get("username")
        if not uname:
            raise RuntimeError("نام کاربری از لینک ساب استخراج نشد")
        return panel_request(env, f"/api/user/{urllib.parse.quote(uname)}")
    return panel_request(env, f"/api/user/{urllib.parse.quote(t)}")


class RenewalCooldownError(RuntimeError):
    pass


def _renewal_link_signature(env: dict, username: str, sub_path: str = "") -> str:
    secret = env.get("BOT_TOKEN") or ""
    if not secret:
        raise RuntimeError("کلید تأیید لینک اشتراک در دسترس نیست")
    if sub_path:
        return "v3:" + hmac.new(secret.encode(), f"renewal-link:{username}:{sub_path}".encode(), hashlib.sha256).hexdigest()
    return "v2:" + hmac.new(secret.encode(), f"renewal-link:{username}".encode(), hashlib.sha256).hexdigest()


def validate_renewal_link(env: dict, link: str) -> tuple[dict, str]:
    supplied = urllib.parse.urlsplit(link)
    if len(link) > 2048 or supplied.scheme not in ("http", "https") or not supplied.hostname or "/sub/" not in supplied.path:
        raise ValueError("لینک کامل اشتراک لازم است")
    user = resolve_user_for_renew(env, supplied.path)
    current_path = urllib.parse.urlsplit(user.get("subscription_url") or "").path
    if not current_path:
        raise ValueError("لینک اشتراک فعال نیست")
    return user, _renewal_link_signature(env, str(user["username"]), current_path)


def can_renew_subscription(env: dict, uid: int, username: str, link_proof: str = "") -> bool:
    orders = load_json(ORDERS_PATH)
    if is_demo_mode(env) or owns_subscription(orders, uid, username):
        return True
    # A gift sub's recipient may renew it too (at full price:
    # owns_subscription still excludes gifts, so the renew discount
    # never applies to them — only the eligibility is widened).
    if any(str(o.get("user_id")) == str(uid) and o.get("status") == "approved"
           and o.get("type") == "gift" and o.get("panel_username") == username
           for o in orders.values()):
        return True
    if not link_proof:
        link_proof = next((
            str(order["renew_link_proof"]) for order in reversed(list(orders.values()))
            if str(order.get("user_id")) == str(uid) and order.get("status") == "approved"
            and order.get("type") in ("renew", "reseller_renew") and order.get("panel_username") == username
            and order.get("renew_link_proof")
        ), "")
        if not link_proof:
            return False
    if link_proof.startswith("v3:"):
        if not env.get("BOT_TOKEN"):
            return False
        user = panel_request(env, f"/api/user/{urllib.parse.quote(username, safe='')}")
        path = urllib.parse.urlsplit(user.get("subscription_url") or "").path
        return bool(path) and hmac.compare_digest(link_proof, _renewal_link_signature(env, username, path))
    if link_proof.startswith("v2:"):
        return bool(env.get("BOT_TOKEN")) and hmac.compare_digest(link_proof, _renewal_link_signature(env, username))
    user = panel_request(env, f"/api/user/{urllib.parse.quote(username, safe='')}")
    path = urllib.parse.urlsplit(user.get("subscription_url") or "").path
    return bool(path) and secrets.compare_digest(hashlib.sha256(path.encode()).hexdigest(), link_proof)


def renew_panel_user(env: dict[str, str], target_username: str, gb: int, months: int, *, actor: str = "") -> dict:
    if is_demo_mode(env):
        return _apply_panel_renewal(env, target_username, gb, months)
    if fcntl is None:
        raise RuntimeError("قفل مشترک تمدید در دسترس نیست")
    directory = Path(env.get("ROOT_DIR") or DATA_DIR) / "renewal-cooldowns"
    directory.mkdir(mode=0o700, exist_ok=True)
    key = hashlib.sha256(target_username.encode("utf-8")).hexdigest()
    shared_state = directory / f"{key}.json"
    with (directory / f"{key}.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            last = json.loads(shared_state.read_text(encoding="utf-8"))
        except FileNotFoundError:
            last = {}
        remaining = int(last.get("until", 0)) - int(time.time())
        if remaining > 0:
            minutes, seconds = divmod(remaining, 60)
            raise RenewalCooldownError(
                f"این اشتراک اخیراً توسط {last.get('actor') or 'یک کاربر'} تمدید شده است. "
                f"{minutes} دقیقه و {seconds} ثانیه دیگر دوباره تلاش کنید."
            )
        result = _apply_panel_renewal(env, target_username, gb, months)
        name = actor.strip().lstrip("@")
        save_json(shared_state, {"until": int(time.time()) + 1200,
                                 "actor": f"@{name[:2]}•••" if len(name) > 2 else "یک کاربر"})
        return result


class FreshRenewalNeedsReview(RuntimeError):
    pass


def validate_panel_user_for_traffic(u: dict) -> int:
    """Validate an existing panel user before adding extra traffic (S16)."""
    cur_limit = int(u.get("data_limit") or 0)
    if cur_limit <= 0:
        raise ValueError("این اشتراک دارای حجم نامحدود است و نیازی به خرید ترافیک اضافه ندارد")
    status = str(u.get("status") or "").lower()
    exp_raw = u.get("expire")
    exp_ts = None
    if isinstance(exp_raw, (int, float)):
        exp_ts = int(exp_raw)
    elif isinstance(exp_raw, str) and exp_raw:
        try:
            exp_ts = int(datetime.fromisoformat(exp_raw.replace("Z", "+00:00")).timestamp())
        except ValueError:
            exp_ts = None
    if status in ("expired", "disabled") or (exp_ts and exp_ts <= int(time.time())):
        raise ValueError("این اشتراک منقضی یا غیرفعال است؛ لطفاً ابتدا اشتراک را تمدید کنید")
    return cur_limit


def add_traffic_to_panel_user(env: dict[str, str], target_username: str, gb: int, *, actor: str = "") -> dict:
    """Add GB to an existing panel subscription (buy-traffic). Unlike a
    renewal, this never resets the user and never touches the expiry: the
    purchased GB is added to the current data limit, so the remaining
    volume grows and the expiry stays exactly as it is."""
    if is_demo_mode(env):
        return {
            "username": target_username,
            "status": "active",
            "data_limit": gb * 1024**3,
            "used_traffic": 0,
            "expire": int(time.time()) + 30 * 86400,
            "subscription_url": f"https://demo-sub.example.com/sub/{secrets.token_hex(8)}",
        }
    path = f"/api/user/{urllib.parse.quote(target_username, safe='')}"
    u = panel_request(env, path)
    cur_limit = validate_panel_user_for_traffic(u)
    new_limit = cur_limit + gb * 1024**3
    body: dict = {"data_limit": new_limit}
    if str(u.get("status") or "").lower() == "limited":
        body["status"] = "active"
    return panel_request(env, path, method="PUT", body=body)


def traffic_preview(user: dict, gb: int) -> str:
    """Preview of a traffic purchase: current remaining + added = new total,
    and the expiry does not change."""
    limit = int(user.get("data_limit") or 0)
    remaining = max(0, limit - int(user.get("used_traffic") or 0))
    raw = user.get("expire")
    try:
        expiry = int(raw) if isinstance(raw, (int, float)) else int(datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp())
    except (ValueError, TypeError):
        expiry = 0
    now = int(time.time())
    tz = timezone(timedelta(hours=3, minutes=30))
    date = lambda ts: _fmt_jalali_dt(datetime.fromtimestamp(ts, tz))
    remaining_gb = remaining / 1024**3
    return (f"📦 حجم فعلی: {remaining_gb:.2f} گیگابایت باقی‌مانده\n"
            f"📦 حجم اضافه‌شده: {gb} گیگابایت\n"
            f"📦 حجم جدید کل: {remaining_gb + gb:.2f} گیگابایت\n"
            f"📅 انقضا بدون تغییر: {date(expiry) if expiry else 'بدون تاریخ'}")


def _apply_panel_renewal(env: dict[str, str], target_username: str, gb: int, months: int) -> dict:
    """Apply a renewal. Every renewal starts from scratch now (the "add to
    remaining" mode is gone): the panel user is reset, then given the new
    volume and a fresh expiry from now. The previous volume/time never
    carry over."""
    if is_demo_mode(env):
        return {
            "username": target_username,
            "status": "active",
            "data_limit": gb * 1024**3,
            "used_traffic": 0,
            "expire": int(time.time()) + int(round(float(months) * 30 * 86400)),
            "subscription_url": f"https://demo-sub.example.com/sub/{secrets.token_hex(8)}",
        }
    path = f"/api/user/{urllib.parse.quote(target_username, safe='')}"
    try:
        panel_request(env, path + "/reset", method="POST")
        return panel_request(env, path, method="PUT", body={
            "data_limit": gb * 1024**3,
            "expire": int(time.time()) + int(round(float(months) * 30 * 86400)),
            "status": "active",
        })
    except Exception as exc:
        raise FreshRenewalNeedsReview("نتیجهٔ ریست پنل نیازمند بررسی است؛ دوباره پرداخت نکنید") from exc


def tg_api(token: str, method: str, payload: dict | None = None, timeout: int = 35) -> dict:
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        try:
            parsed = json.loads(resp.read().decode("utf-8"))
        except ValueError as exc:
            raise RuntimeError("پاسخ تلگرام JSON معتبر نیست") from exc
    if not isinstance(parsed, dict) or not parsed.get("ok"):
        desc = ""
        if isinstance(parsed, dict):
            desc = str(parsed.get("description") or "")
        raise RuntimeError(f"تلگرام خطا برگرداند ({method}): {desc or 'بدون توضیح'}")
    # Telegram may return "result": null; callers use .get("result", {}) and
    # would crash on None, so normalise it to an empty dict here.
    if parsed.get("result") is None:
        parsed["result"] = {}
    return parsed


def tg_send_photo(token: str, chat_id: int, photo_path: Path, caption: str = "", reply_markup: dict | None = None) -> dict | None:
    boundary = f"----WebKitFormBoundary{uuid.uuid4().hex}"
    parts: list[bytes] = []

    def add_field(name: str, val: str) -> None:
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{val}\r\n".encode("utf-8"))

    add_field("chat_id", str(chat_id))
    if caption:
        add_field("caption", caption)
        add_field("parse_mode", "HTML")
    if reply_markup is not None:
        add_field("reply_markup", json.dumps(reply_markup))

    mime = mimetypes.guess_type(photo_path.name)[0] or "image/png"
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"{photo_path.name}\"\r\n"
        f"Content-Type: {mime}\r\n\r\n".encode("utf-8")
        + photo_path.read_bytes()
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendPhoto",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8")).get("result")


def _strip_button_styles(markup: dict) -> dict:
    if not isinstance(markup, dict):
        return markup
    out = dict(markup)
    for key in ("inline_keyboard", "keyboard"):
        if key in out and isinstance(out[key], list):
            out[key] = [
                [{k: v for k, v in btn.items() if k not in ("style", "icon_custom_emoji_id")} for btn in row]
                for row in out[key]
            ]
    return out


def send_message(token: str, chat_id: int, text: str, reply_markup: dict | None = None, env: dict[str, str] | None = None, user_id: int | None = None) -> dict | None:
    markup = reply_markup
    if markup is None and env is not None and user_id is not None:
        markup = main_keyboard(user_id, env)
    payload: dict = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if markup is not None:
        payload["reply_markup"] = markup
    try:
        return tg_api(token, "sendMessage", payload, timeout=15).get("result")
    except urllib.error.HTTPError as e:
        if e.code == 400 and markup and ("inline_keyboard" in markup or "keyboard" in markup):
            payload["reply_markup"] = _strip_button_styles(markup)
            return tg_api(token, "sendMessage", payload, timeout=15).get("result")
        raise
    except RuntimeError as e:
        # Telegram answered 200 with ok:false (e.g. the bot was blocked):
        # the message cannot be delivered; log it instead of crashing the
        # caller, which treats sending as best-effort.
        log.warning("sendMessage failed: %s", e)
        return None


def edit_message(token: str, chat_id: int, message_id: int, text: str, reply_markup: dict | None = None) -> None:
    payload: dict = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    try:
        tg_api(token, "editMessageText", payload, timeout=15)
    except urllib.error.HTTPError as e:
        if e.code == 400 and reply_markup is not None:
            try:
                payload["reply_markup"] = _strip_button_styles(reply_markup)
                tg_api(token, "editMessageText", payload, timeout=15)
                return
            except urllib.error.HTTPError as e2:
                if e2.code != 400:
                    raise
                return
        if e.code != 400:
            raise


def tg_send_document(token: str, chat_id: int, doc_path: Path, caption: str = "") -> dict | None:
    boundary = f"----WebKitFormBoundary{uuid.uuid4().hex}"
    parts: list[bytes] = []

    def add_field(name: str, val: str) -> None:
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{val}\r\n".encode("utf-8"))

    add_field("chat_id", str(chat_id))
    if caption:
        add_field("caption", caption)
        add_field("parse_mode", "HTML")

    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"{doc_path.name}\"\r\n"
        f"Content-Type: application/zip\r\n\r\n".encode("utf-8")
        + doc_path.read_bytes()
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendDocument",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8")).get("result")


def resolve_tg_user_id(target: str) -> int | None:
    """Resolve a numeric Telegram ID or @username from users.json."""
    t = target.strip()
    if t.isdigit():
        return int(t)
    uname = t.lstrip("@").lower()
    if not uname:
        return None
    with users_file_lock(USERS_PATH):
        users = load_json(USERS_PATH)
        for uid_s, rec in users.items():
            if str(rec.get("username") or "").lstrip("@").lower() == uname and uid_s.isdigit():
                return int(uid_s)
    return None


def get_wallet_balance(user_id: int) -> int:
    with users_file_lock(USERS_PATH):
        return int(load_json(USERS_PATH).get(str(user_id), {}).get("balance_toman", 0))


def adjust_wallet_balance_at(users_path: Path, user_id: int, delta: int, note: str = "", allow_grace: bool = False, *, order_shares: dict[str, int] | None = None, refund_shares: dict[str, int] | None = None, operation_id: str = "") -> tuple[bool, int]:
    """Cross-process file-locked wallet adjustment + ledger logging (with optional 24h reseller grace)."""
    if order_shares is not None and (
        delta >= 0 or not order_shares or any(not key or type(value) is not int or value <= 0 for key, value in order_shares.items())
        or sum(order_shares.values()) != -delta
    ):
        raise ValueError("Wallet order shares must match the debit")
    if refund_shares is not None and (
        delta <= 0 or not refund_shares or any(not key or type(value) is not int or value <= 0 for key, value in refund_shares.items())
        or sum(refund_shares.values()) != delta
    ):
        raise ValueError("Wallet refund shares must match the credit")
    uid = str(user_id)
    now = int(time.time())
    notify_low = False
    notify_grace_start = False
    notify_grace_expired = False
    denied = False
    with users_file_lock(users_path):
        users = load_json(users_path)
        u = users.setdefault(uid, {"first_seen": now, "last_seen": now, "username": ""})
        cur = int(u.get("balance_toman", 0))
        ledger_path = users_path.parent / "ledger.json"
        ledger = load_json(ledger_path)
        entries = ledger.get(uid, [])
        if operation_id and any(entry.get("operation_id") == operation_id for entry in entries):
            return True, cur
        new_bal = cur + delta
        if new_bal < 0 and delta < 0:
            if not allow_grace:
                return False, cur
            grace_start = int(u.get("grace_started_at") or 0)
            if grace_start == 0:
                u["grace_started_at"] = now
                notify_grace_start = True
            elif now - grace_start >= 86400:
                notify_grace_expired = not bool(u.get("grace_expiry_notified"))
                if notify_grace_expired:
                    u["grace_expiry_notified"] = True
                    save_json(users_path, users)
                denied = True
        else:
            if delta > 0 and new_bal >= 0 and int(u.get("grace_started_at") or 0) > 0:
                u["grace_started_at"] = 0
                u.pop("grace_expiry_notified", None)

        if not denied:
            u["balance_toman"] = new_bal
            if delta < 0 and users_path != USERS_PATH and 0 <= new_bal <= 200000:
                last_alert = int(u.get("low_bal_alert_ts") or 0)
                if now - last_alert >= 12 * 3600:
                    u["low_bal_alert_ts"] = now
                    notify_low = True

            entries.append({"ts": now, "delta": int(delta), "balance": new_bal, "note": note or ("شارژ" if delta > 0 else "برداشت")})
            if operation_id:
                entries[-1]["operation_id"] = operation_id
            if order_shares is not None:
                entries[-1]["order_shares"] = dict(order_shares)
            if refund_shares is not None:
                entries[-1]["refund_shares"] = dict(refund_shares)
            ledger[uid] = entries
            save_wallet_write(users_path, users, ledger)

    if notify_grace_start or notify_grace_expired or notify_low:
        try:
            p_env = load_env_file(users_path.parent / ".env")
            p_tok = p_env.get("BOT_TOKEN")
            if p_tok:
                if notify_grace_start:
                    send_message(
                        p_tok,
                        user_id,
                        f"🚨 <b>هشدار قطع سرویس نمایندگی (مهلت ۲۴ ساعته)!</b>\n\n"
                        f"👛 موجودی شما تمام شد (تراز فعلی: <b>{fmt_rial(new_bal)}</b>).\n"
                        "⏳ برای جلوگیری از قطع شدن مشتریان، به شما <b>۱ روز (۲۴ ساعت) فرصت</b> داده شده است.\n"
                        "لطفاً ظرف ۲۴ ساعت آینده حساب خود را شارژ و بدهی را تسویه کنید؛ در غیر این صورت ساخت اکانت متوقف خواهد شد.",
                    )
                elif notify_grace_expired:
                    send_message(
                        p_tok,
                        user_id,
                        f"⛔ <b>مهلت ۲۴ ساعتهٔ نمایندگی به پایان رسید!</b>\n\n"
                        f"👛 بدهی فعلی: <b>{fmt_rial(cur)}</b>\n"
                        "ساخت اکانت در ربات شما متوقف شد. برای فعال‌سازی مجدد، حساب خود را شارژ کنید.",
                    )
                elif notify_low:
                    send_message(
                        p_tok,
                        user_id,
                        f"⚠️ <b>هشدار کمبود ترافیک و موجودی نمایندگی!</b>\n\n"
                        f"👛 موجودی فعلی شما به <b>{fmt_rial(new_bal)}</b> رسیده و رو به پایان است.\n"
                        "لطفاً پیش از اتمام موجودی، حساب خود را شارژ کنید.",
                    )
        except Exception as e:
            log.warning("Balance alert failed for %s: %s", user_id, e)
    if denied:
        return False, cur
    return True, new_bal


def adjust_wallet_balance(user_id: int, delta: int, note: str = "", *, order_shares: dict[str, int] | None = None, refund_shares: dict[str, int] | None = None, operation_id: str = "") -> tuple[bool, int]:
    return adjust_wallet_balance_at(USERS_PATH, user_id, delta, note=note, order_shares=order_shares, refund_shares=refund_shares, operation_id=operation_id)


def transfer_wallet_balance(sender_id: int, recipient_id: int, amount: int) -> tuple[bool, int, int]:
    if sender_id == recipient_id or amount <= 0:
        raise ValueError("Invalid wallet transfer")
    sender, recipient = str(sender_id), str(recipient_id)
    now = int(time.time())
    with users_file_lock(USERS_PATH):
        users = load_json(USERS_PATH)
        origin = users.get(sender, {})
        before = int(origin.get("balance_toman", 0))
        if before < amount:
            return False, before, 0
        destination = users.get(recipient)
        if destination is None or "trial_used" not in destination:
            # Only a user who has actually started the bot counts as a
            # member: track_user() is the only place that sets
            # "trial_used". Never create a shell account for a stranger
            # (the old setdefault did): the money would sit on an ID
            # nobody owns, with no notification and no way back, and a
            # mistyped digit would silently send it to the wrong person.
            raise ValueError("این آیدی در ربات عضو نیست؛ گیرنده باید حداقل یک بار ربات را استارت زده باشد")
        origin["balance_toman"] = before - amount
        destination["balance_toman"] = int(destination.get("balance_toman", 0)) + amount
        if destination["balance_toman"] >= 0 and destination.get("grace_started_at"):
            destination["grace_started_at"] = 0
        ledger = load_json(LEDGER_PATH)
        for key, record, delta, note in (
            (sender, origin, -amount, f"انتقال به {recipient}"),
            (recipient, destination, amount, f"دریافت انتقال از {sender}"),
        ):
            ledger.setdefault(key, []).append({
                "ts": now, "delta": delta, "balance": record["balance_toman"], "note": note,
            })
        save_wallet_write(USERS_PATH, users, ledger)
        return True, origin["balance_toman"], destination["balance_toman"]


def get_upstream_balance(env: dict[str, str]) -> int | None:
    parent_s = env.get("PARENT_DIR")
    owner_s = env.get("TENANT_OWNER_ID")
    if not parent_s or not owner_s:
        return None
    users = load_json(Path(parent_s) / "users.json")
    return int(users.get(str(owner_s), {}).get("balance_toman", 0))


def _compute_sales_backfill_locked(uid: str, exclude_order_id: str = "") -> int:
    orders = load_json(ORDERS_PATH)
    return sum(
        int(o.get("total_toman") or 0)
        for oid, o in orders.items()
        if oid != exclude_order_id
        and o.get("status") == "approved"
        and (o.get("pay_method") in ("admin_manual", "admin_miniapp") or str(o.get("user_id")) != uid)
        and (o.get("type") == "topup" or o.get("pay_method") in ("card", "usdt", "card_miniapp", "usdt_miniapp"))
    )


def get_sales_wallet_balance(user_id: int, *, initialize: bool = False) -> int:
    # Credits initialize before approval so backfill only includes prior orders.
    uid = str(user_id)
    with users_file_lock(USERS_PATH):
        users = load_json(USERS_PATH)
        u = users.get(uid, {})
        if "sales_balance_toman" in u:
            return int(u["sales_balance_toman"])
        total = _compute_sales_backfill_locked(uid)
        if total > 0 or initialize:
            u = users.setdefault(uid, {"first_seen": int(time.time()), "last_seen": int(time.time()), "username": ""})
            u["sales_balance_toman"] = total
            save_json(USERS_PATH, users)
        return total


def get_revenue_owner_uid(env: dict[str, str]) -> int:
    if is_tenant_bot(env) and str(env.get("TENANT_OWNER_ID") or "").isdigit():
        return int(env["TENANT_OWNER_ID"])
    adms = sorted(get_admin_ids(env))
    return int(adms[0]) if adms else 0


def add_sales_wallet_balance(owner_uid: int, delta: int, note: str = "", exclude_order_id: str = "") -> int:
    uid = str(owner_uid)
    now = int(time.time())
    with users_file_lock(USERS_PATH):
        users = load_json(USERS_PATH)
        u = users.setdefault(uid, {"first_seen": now, "last_seen": now, "username": ""})
        if "sales_balance_toman" in u:
            cur_bal = int(u["sales_balance_toman"])
        else:
            cur_bal = _compute_sales_backfill_locked(uid, exclude_order_id=exclude_order_id)
        new_bal = cur_bal + int(delta)
        u["sales_balance_toman"] = new_bal
        ledger = load_json(LEDGER_PATH)
        entries = ledger.get(f"sales_{uid}", [])
        entries.append({"ts": now, "delta": int(delta), "balance": new_bal, "note": note or "درآمد فروش"})
        ledger[f"sales_{uid}"] = entries
        save_wallet_write(USERS_PATH, users, ledger)
    return new_bal


def adjust_admin_wallet(
    env: dict[str, str],
    target_uid: int,
    delta: int,
    admin_uid: int = 0,
    source: str = "admin_manual",
    *,
    note: str = "",
) -> tuple[bool, int]:
    oid = secrets.token_hex(4).upper() if delta > 0 else ""
    ok, balance = adjust_wallet_balance(target_uid, delta, note, operation_id=f"topup-credit:{oid}" if oid else "")
    if not ok:
        return ok, balance
    if delta < 0:
        if get_reseller(target_uid):
            rev_owner = get_revenue_owner_uid(env) or int(admin_uid or 0)
            if rev_owner:
                add_sales_wallet_balance(
                    rev_owner, delta, note=f"کسر دستی کیف پول نماینده {target_uid}",
                )
        return ok, balance
    if delta == 0:
        return ok, balance
    now = int(time.time())
    users = load_json(USERS_PATH)
    tg_uname = (users.get(str(target_uid)) or {}).get("username") or "-"
    rev_owner = get_revenue_owner_uid(env) or int(admin_uid or 0)
    if rev_owner:
        get_sales_wallet_balance(rev_owner, initialize=True)
    with orders_lock:
        orders = load_json(ORDERS_PATH)
        orders[oid] = {
            "id": oid,
            "type": "topup",
            "user_id": int(target_uid),
            "tg_username": tg_uname,
            "gb": 0,
            "months": 0,
            "pay_method": source,
            "tx_key": f"adm:{oid}",
            "total_toman": int(delta),
            "usdt_amount": 0,
            "usdt_rate": 0,
            "status": "approved",
            "created_at": now,
            "panel_username": "",
            "sub_url": "",
            "admin_id": int(admin_uid or 0),
            "credited_revenue_owner": int(rev_owner or 0),
        }
        save_json(ORDERS_PATH, orders)
    if rev_owner:
        add_sales_wallet_balance(
            rev_owner,
            int(delta),
            note=f"شارژ دستی کاربر/نماینده {target_uid} (#{oid})",
            exclude_order_id=oid,
        )
    return ok, balance


def _resolve_wholesale_ppg(parent_dir: Path, owner_s: str, cur_env: dict[str, str]) -> int:
    res_rec = load_json(parent_dir / "resellers.json").get(str(owner_s), {})
    if res_rec.get("price_per_gb"):
        return int(res_rec["price_per_gb"])
    p_set = load_json(parent_dir / "settings.json")
    if p_set.get("reseller_price_per_gb"):
        return int(p_set["reseller_price_per_gb"])
    return int(cur_env.get("WHOLESALE_PPG", "5000") or 5000)


def charge_upstream_chain(data_dir: Path, gb: int, note: str = "", *, rates: list | None = None) -> tuple[bool, str]:
    """Recursively deduct wholesale GB cost up the parent tenant chain."""
    cur_env = load_env_file(data_dir / ".env")
    parent_s = cur_env.get("PARENT_DIR")
    owner_s = cur_env.get("TENANT_OWNER_ID")
    if not parent_s or not owner_s:
        return True, ""
    parent_dir = Path(parent_s)
    ppg = _resolve_wholesale_ppg(parent_dir, owner_s, cur_env)
    cost = int(gb) * ppg
    upstream_rates = [] if rates is None else rates
    ok_up, err_up = charge_upstream_chain(parent_dir, gb, note=note, rates=upstream_rates)
    if not ok_up:
        return False, err_up
    ok_cur, cur_bal = adjust_wallet_balance_at(parent_dir / "users.json", int(owner_s), -cost, note=note or f"کسر عمده {gb}GB", allow_grace=True)
    if not ok_cur:
        refund_upstream_chain(parent_dir, gb, note="برگشت خطای کسر", rates=upstream_rates)
        return False, f"❌ موجودی نمایندگی کافی نیست و مهلت ۲۴ ساعته نیز به پایان رسیده است (موجودی کیف پول بالادستی شما: {fmt_rial(cur_bal)}). لطفاً حساب نمایندگی خود را شارژ کنید."
    upstream_rates.append({"wallet": str(parent_dir / "users.json"), "owner": int(owner_s), "ppg": ppg})
    return True, ""


def missing_upstream_rates(data_dir: Path, rates: list | None) -> bool:
    if rates is not None:
        return False
    env = load_env_file(data_dir / ".env")
    return bool(env.get("PARENT_DIR") and env.get("TENANT_OWNER_ID"))


def refund_upstream_chain(data_dir: Path, gb: int, note: str = "", *, rates: list | None = None) -> None:
    if missing_upstream_rates(data_dir, rates):
        raise RuntimeError("نرخ عمدهٔ زمان خرید ثبت نشده است")
    for entry in reversed(rates or []):
        ok, _ = adjust_wallet_balance_at(
            Path(entry["wallet"]), int(entry["owner"]), int(gb) * int(entry["ppg"]),
            note=note or f"برگشت عمده {gb}GB",
        )
        if not ok:
            raise RuntimeError("برگشت هزینهٔ عمده ثبت نشد")


def is_user_blocked(user_id: int) -> tuple[bool, int]:
    """Returns (blocked, remaining_seconds; 0 means permanent/manual block)."""
    uid = str(user_id)
    now = int(time.time())
    with users_file_lock(USERS_PATH):
        users = load_json(USERS_PATH)
        u = users.get(uid)
        if not u or not u.get("blocked"):
            return False, 0
        until = int(u.get("blocked_until") or 0)
        if until > 0:
            if now >= until:
                u["blocked"] = False
                u["blocked_until"] = 0
                save_json(USERS_PATH, users)
                return False, 0
            return True, until - now
        return True, 0


def get_reseller(user_id: int) -> dict | None:
    with resellers_file_lock():
        rec = load_json(RESELLERS_PATH).get(str(user_id))
        return rec if (rec and rec.get("active")) else None


def deactivate_reseller(user_id: int) -> None:
    if user_id <= 0:
        raise ValueError("آیدی نماینده نامعتبر است")
    with resellers_file_lock():
        record = load_json(RESELLERS_PATH).get(str(user_id))
    if record is None:
        raise ValueError("نماینده پیدا نشد")
    service = record.get("sub_bot_service")
    if service:
        expected = f"sales-bot-t-{user_id}.service"
        if service != expected:
            raise ValueError("سرویس نماینده معتبر نیست")
        try:
            subprocess.run(_systemctl_cmd("disable", "--now", expected), check=True, timeout=15)
        except subprocess.CalledProcessError as exc:
            # The unit may already be gone (e.g. deleted by hand): a
            # read-only `show` through _systemctl_cmd decides. The state
            # query itself must never mask the original disable failure.
            try:
                state = subprocess.run(
                    _systemctl_cmd("show", "--property=LoadState", "--property=ActiveState", expected),
                    capture_output=True, text=True, timeout=5,
                )
            except Exception:
                raise exc
            # A unit with no loaded definition is gone, whatever its
            # ActiveState line says; anything else fails closed.
            if "LoadState=not-found" not in state.stdout.splitlines():
                raise exc
    set_reseller(user_id, active=False)


def set_reseller(user_id: int, active: bool = True, price_per_gb: int | None = None) -> dict:
    uid = str(user_id)
    with resellers_file_lock():
        data = load_json(RESELLERS_PATH)
        rec = data.get(uid, {
            "user_id": user_id,
            "total_gb_sold": 0,
            "accounts_created": 0,
            "created_at": int(time.time()),
        })
        rec["active"] = active
        if active:
            rec.pop("management_removed", None)
        if price_per_gb is not None:
            rec["price_per_gb"] = int(price_per_gb)
        data[uid] = rec
        save_json(RESELLERS_PATH, data)
        return rec


def record_reseller_sale(user_id: int, gb: int, count: int = 1) -> None:
    uid = str(user_id)
    with resellers_file_lock():
        data = load_json(RESELLERS_PATH)
        if uid in data:
            data[uid]["total_gb_sold"] = max(0, int(data[uid].get("total_gb_sold", 0)) + int(gb))
            data[uid]["accounts_created"] = max(0, int(data[uid].get("accounts_created", 0)) + int(count))
            save_json(RESELLERS_PATH, data)


def delete_and_refund_reseller_sub(env: dict[str, str], user_id: int, un: str) -> tuple[bool, str, int, int]:
    """Delete a reseller panel user if usage <= 1 GB (max 2/day) and cleanly reverse all accounting entries."""
    if not get_reseller(user_id):
        return False, "دسترسی نمایندگی ندارید", 0, 0
    now_ts = int(time.time())
    with orders_lock:
        orders = load_json(ORDERS_PATH)
        matched = [
            (oid, o) for oid, o in orders.items()
            if str(o.get("user_id")) == str(user_id)
            and o.get("panel_username") == un
            and o.get("status") == "approved"
            and o.get("type") not in ("topup", "trial")
        ]
    if not matched:
        return False, "اکانت یافت نشد یا قبلاً حذف شده است", 0, 0
    if any(missing_upstream_rates(DATA_DIR, o.get("upstream_rates")) for _, o in matched):
        return False, "نرخ عمدهٔ زمان خرید برای یکی از سفارش‌ها ثبت نشده است", 0, 0
    refund_amt = sum(int(o.get("total_toman") or 0) for _, o in matched)
    refund_gb = sum(int(o.get("gb") or 0) for _, o in matched)
    direct_amt = sum(
        int(o.get("total_toman") or 0)
        for _, o in matched
        if o.get("pay_method") in ("card", "usdt", "card_miniapp", "usdt_miniapp")
    )
    rev_owner = get_revenue_owner_uid(env) if direct_amt > 0 else 0
    reverse_sales = rev_owner > 0 and user_id != rev_owner
    if reverse_sales:
        get_sales_wallet_balance(rev_owner, initialize=True)
    del_reserved = False
    try:
        pu = panel_request(env, f"/api/user/{urllib.parse.quote(un, safe='')}")
        used = int(pu.get("used_traffic") or 0)
        if used > 1024 * 1024 * 1024:
            return False, "بیش از ۱ گیگابایت مصرف شده و قابل حذف و برگشت وجه نیست", 0, 0
        with resellers_file_lock():
            r_data = load_json(RESELLERS_PATH)
            r_rec = r_data.get(str(user_id)) or {}
            recent_dels = [int(ts) for ts in r_rec.get("del_timestamps", []) if now_ts - int(ts) < 86400]
            if len(recent_dels) >= 2:
                return False, "سقف مجاز حذف روزانه (حداکثر ۲ بار در ۲۴ ساعت) تکمیل شده است", 0, 0
            with orders_lock:
                orders = load_json(ORDERS_PATH)
                if any(orders.get(oid, {}).get("status") != "approved" for oid, _ in matched):
                    return False, "وضعیت سفارش تغییر کرده است", 0, 0
                for oid, _ in matched:
                    orders[oid]["status"] = "reverting"
                save_json(ORDERS_PATH, orders)
            r_rec["del_timestamps"] = recent_dels + [now_ts]
            r_data[str(user_id)] = r_rec
            save_json(RESELLERS_PATH, r_data)
            del_reserved = True
        panel_request(env, f"/api/user/{urllib.parse.quote(un, safe='')}", method="DELETE")
    except Exception as e:
        if del_reserved:
            with resellers_file_lock():
                r_data = load_json(RESELLERS_PATH)
                r_rec = r_data.get(str(user_id))
                if r_rec and now_ts in (r_rec.get("del_timestamps") or []):
                    ts_list = list(r_rec.get("del_timestamps") or [])
                    ts_list.remove(now_ts)
                    r_rec["del_timestamps"] = ts_list
                    save_json(RESELLERS_PATH, r_data)
            with orders_lock:
                orders = load_json(ORDERS_PATH)
                for oid, _ in matched:
                    if orders.get(oid, {}).get("status") == "reverting":
                        orders[oid]["status"] = "approved"
                save_json(ORDERS_PATH, orders)
        return False, f"خطا در حذف از پنل: {e}", 0, 0

    refund_shares = {oid: int(o.get("total_toman") or 0) for oid, o in matched if int(o.get("total_toman") or 0) > 0}
    ok, new_bal = adjust_wallet_balance(
        user_id, refund_amt, note=f"حذف و برگشت وجه {un}",
        refund_shares=refund_shares if sum(refund_shares.values()) == refund_amt and refund_amt > 0 else None,
        operation_id=f"reseller-del-refund:{matched[0][0]}" if matched else "",
    )
    if not ok:
        return False, "برگشت وجه نیاز به بررسی دستی دارد", 0, new_bal
    if reverse_sales:
        add_sales_wallet_balance(rev_owner, -direct_amt, note=f"برگشت حذف اکانت نماینده ({un})")
    for _, order in matched:
        order_gb = int(order.get("gb") or 0)
        if order_gb > 0:
            refund_upstream_chain(DATA_DIR, order_gb, note=f"برگشت حذف نماینده ({un})",
                                  rates=order.get("upstream_rates"))
    record_reseller_sale(user_id, -refund_gb, count=-1)
    with orders_lock:
        orders = load_json(ORDERS_PATH)
        for oid, _ in matched:
            if oid in orders:
                orders[oid]["status"] = "refunded"
        save_json(ORDERS_PATH, orders)
    return True, f"✅ اکانت {un} حذف شد و مبلغ {fmt_rial(refund_amt)} به کیف پول شما برگشت", refund_amt, new_bal


def is_dedicated_reseller(user_id: int) -> bool:
    """True when the reseller has their own white-label bot (a tenant dir
    whose .env points back at this bot as its parent)."""
    root = Path(DATA_DIR).resolve()
    child = root / "tenants" / str(user_id)
    if not child.is_dir() or child.is_symlink():
        return False
    env = load_env_file(child / ".env")
    parent = env.get("PARENT_DIR") or ""
    return bool(parent and Path(parent).resolve() == root
                and env.get("TENANT_OWNER_ID") == str(user_id))


def _clean_gb_options(raw) -> list[int]:
    """Sanitise a stored package list: positive ints, sorted, deduped.
    Anything unusable falls back to the default packages."""
    try:
        nums = sorted({int(x) for x in (raw or []) if str(x).isdigit() and 1 <= int(x) <= 10000})
    except (TypeError, ValueError):
        nums = []
    return nums or list(DEFAULT_GB_OPTIONS)


def get_gb_options_for_user(env: dict[str, str], user_id: int | None) -> list[int]:
    """Volume packages (GB) for this user, by group: dedicated resellers
    (own white-label bot) -> gb_options_reseller_dedicated, regular
    resellers -> gb_options_reseller, mother-bot users -> gb_options_user.
    A tenant bot belongs to a dedicated reseller, so its packages come
    from the parent settings."""
    cfg = get_settings(env)
    if is_tenant_bot(env):
        p_cfg = load_json(DATA_DIR.parent.parent / "settings.json")
        return _clean_gb_options(p_cfg.get("gb_options_reseller_dedicated",
                                          cfg.get("gb_options_reseller_dedicated")))
    if user_id and get_reseller(user_id):
        if is_dedicated_reseller(user_id):
            return _clean_gb_options(cfg.get("gb_options_reseller_dedicated"))
        return _clean_gb_options(cfg.get("gb_options_reseller"))
    return _clean_gb_options(cfg.get("gb_options_user"))


def get_min_gb_for_user(env: dict[str, str], user_id: int | None) -> int:
    """Minimum purchasable traffic (GB) for one purchase: the smallest
    entry of the user's group package list."""
    return min(get_gb_options_for_user(env, user_id))


def check_reseller_gb_limit(env: dict[str, str], user_id: int, gb: int) -> tuple[bool, str]:
    """Enforce the minimum purchasable GB (everyone: mother-bot users,
    regular and dedicated resellers, via get_min_gb_for_user) and the
    reseller_max_gb_per_acc cap (resellers and white-label tenant bots)."""
    min_gb = get_min_gb_for_user(env, user_id)
    if gb < min_gb:
        return False, f"حداقل حجم خرید {min_gb} گیگابایت است"
    if not (get_reseller(user_id) or is_tenant_bot(env)):
        return True, ""
    cfg = get_settings(env)
    if is_tenant_bot(env):
        p_cfg = load_json(DATA_DIR.parent.parent / "settings.json")
        max_acc = int(p_cfg.get("reseller_max_gb_per_acc", cfg.get("reseller_max_gb_per_acc", 200)))
    else:
        max_acc = int(cfg.get("reseller_max_gb_per_acc", 200))
    if max_acc > 0 and gb > max_acc:
        return False, f"حداکثر حجم هر اکانت نماینده {max_acc} گیگابایت است"
    return True, ""


def has_related_order_in_other_bot(env: dict[str, str], username: str) -> bool:
    root = Path(env.get("ROOT_DIR") or DATA_DIR).resolve()
    current_orders = ORDERS_PATH.resolve()
    tenant_root = root / "tenants"
    candidate_dirs: dict[Path, Path] = {root: root / "orders.json"}
    if tenant_root.exists() and not tenant_root.is_symlink():
        tenants_resolved = tenant_root.resolve()
        db_name = store.STORE_FILENAME if store is not None else "store.db"
        for pattern in ("orders.json", db_name):
            for p in tenant_root.rglob(pattern):
                if p.is_symlink() or p.parent.is_symlink():
                    continue
                parent_resolved = p.parent.resolve()
                if not parent_resolved.is_relative_to(tenants_resolved):
                    continue
                candidate_dirs.setdefault(parent_resolved, p.parent / "orders.json")
    for path in candidate_dirs.values():
        if path.resolve() == current_orders:
            continue
        # load_json routes through the SQLite store when the other bot has
        # migrated (its orders.json on disk is then a frozen backup); for a
        # missing file it returns {} like the old FileNotFoundError path.
        orders = load_json(path)
        if not isinstance(orders, dict):
            raise ValueError("Invalid order history")
        for order in orders.values():
            if order.get("status") not in ("approved", "processing", "reverting"):
                continue
            if (username == (order.get("panel_username") or order.get("target_username"))
                    or username in (order.get("panel_usernames") or [])):
                return True
    return False


# Ledger notes of negative entries that are definitely not payments for an
# order: reversing a top-up, an admin manual wallet change, a transfer, the
# reversal's own reserve entry, or the old fake-receipt debit. A real order
# payment without order_shares is NOT in this list and still goes to manual
# review.
_NON_ORDER_DEBIT_NOTES = (
    "بازگردانی شارژ #",
    "کسر شارژ جعلی #",
    "رزرو لغو شارژ #",
    "رد شارژ فوری #",
    "انتقال به ",
    "تغییر دستی مدیریت",
    "تغییر دکمه‌ای مدیریت",
)


def _is_non_order_debit_note(note: str) -> bool:
    return any(str(note or "").startswith(prefix) for prefix in _NON_ORDER_DEBIT_NOTES)


def _clear_ledger_note(note: str) -> str:
    """Display-only rewrite of an internal ledger note.

    Stored notes are identifiers matched by code (order ids, anchors), so
    they are NEVER renamed in storage — this only rewrites them at display
    time: what happened, for which order/user, in plain words with units.
    Unknown notes are returned unchanged.
    """
    n = str(note or "").strip()
    if not n:
        return "تراکنش کیف پول"
    m = re.fullmatch(r"پرداخت فاکتور (\d+)GB/(\d+)M", n)
    if m:
        return f"پرداخت فاکتور سفارش: {int(m.group(1)):,} گیگابایت / {int(m.group(2))} ماهه"
    m = re.fullmatch(r"پرداخت فاکتور ترافیک (\d+)GB", n)
    if m:
        return f"پرداخت فاکتور خرید ترافیک: {int(m.group(1)):,} گیگابایت"
    m = re.fullmatch(r"ساخت نماینده (\d+)GB/(\d+)M", n)
    if m:
        return f"ساخت نماینده: {int(m.group(1)):,} گیگابایت / {int(m.group(2))} ماهه"
    m = re.fullmatch(r"ساخت گروهی (\d+)×(\d+)GB", n)
    if m:
        return f"ساخت گروهی نماینده: {int(m.group(1))} سرویس {int(m.group(2)):,} گیگابایت"
    m = re.fullmatch(r"شارژ کیف پول #([0-9A-Z]+)", n)
    if m:
        return f"شارژ کیف پول · سفارش #{m.group(1)}"
    m = re.fullmatch(r"شارژ تتر از مینی‌اپ \(#([0-9A-Z]+)\)", n)
    if m:
        return f"شارژ کیف پول با تتر · سفارش #{m.group(1)}"
    m = re.fullmatch(r"شارژ دستی کاربر/نماینده (\d+) \(#([0-9A-Z]+)\)", n)
    if m:
        return f"شارژ دستی کیف پول کاربر {m.group(1)} · سفارش #{m.group(2)}"
    m = re.fullmatch(r"شارژ کاربر/زیردست (\d+) \(#([0-9A-Z]+)\)", n)
    if m:
        return f"شارژ کیف پول کاربر/زیردست {m.group(1)} · سفارش #{m.group(2)}"
    m = re.fullmatch(r"بازگردانی سفارش #([0-9A-Z]+)", n)
    if m:
        return f"بازگردانی وجه سفارش لغوشده #{m.group(1)}"
    m = re.fullmatch(r"بازگردانی بالادست سفارش #([0-9A-Z]+)", n)
    if m:
        return f"بازگردانی وجه بالادست سفارش #{m.group(1)}"
    m = re.fullmatch(r"بازگردانی شارژ #([0-9A-Z]+)", n)
    if m:
        return f"بازگردانی شارژ ردشده · سفارش #{m.group(1)}"
    m = re.fullmatch(r"کسر شارژ جعلی #([0-9A-Z]+)", n)
    if m:
        return f"کسر شارژ ردشده (فیش جعلی) · سفارش #{m.group(1)}"
    m = re.fullmatch(r"کسر فیش جعلی #([0-9A-Z]+)", n)
    if m:
        return f"کسر درآمد شارژ ردشده (فیش جعلی) · سفارش #{m.group(1)}"
    m = re.fullmatch(r"رزرو لغو شارژ #([0-9A-Z]+)", n)
    if m:
        return f"رزرو مبلغ برای لغو شارژ · سفارش #{m.group(1)}"
    m = re.fullmatch(r"رد شارژ فوری #([0-9A-Z]+)", n)
    if m:
        return f"رد شارژ فوری · سفارش #{m.group(1)}"
    m = re.fullmatch(r"خرید گروهی #([0-9A-Z]+)", n)
    if m:
        return f"خرید گروهی سرویس · فاکتور #{m.group(1)}"
    m = re.fullmatch(r"برگشت خرید گروهی #([0-9A-Z]+)", n)
    if m:
        return f"برگشت وجه خرید گروهی · فاکتور #{m.group(1)}"
    m = re.fullmatch(r"برگشت تمدید تکراری #([0-9A-Z]+)", n)
    if m:
        return f"برگشت وجه تمدید تکراری · سفارش #{m.group(1)}"
    m = re.fullmatch(r"حذف و برگشت وجه (\S+)", n)
    if m:
        return f"حذف اشتراک و برگشت وجه: {m.group(1)}"
    m = re.fullmatch(r"برگشت حذف اکانت نماینده \((\S+)\)", n)
    if m:
        return f"برگشت وجه حذف اکانت نماینده: {m.group(1)}"
    m = re.fullmatch(r"برگشت حذف نماینده \((\S+)\)", n)
    if m:
        return f"برگشت وجه بالادست حذف نماینده: {m.group(1)}"
    m = re.fullmatch(r"هدیه ادمین \+(\d+)GB \((\S+)\)", n)
    if m:
        return f"هدیه ادمین: +{int(m.group(1)):,} گیگابایت ({m.group(2)})"
    m = re.fullmatch(r"برگشت خطای هدیه \((\S+)\)", n)
    if m:
        return f"برگشت وجه خطای هدیه ({m.group(1)})"
    m = re.fullmatch(r"فروش مستقیم #([0-9A-Z]+) \((\S+)\)", n)
    if m:
        return f"فروش مستقیم · سفارش #{m.group(1)} ({m.group(2)})"
    m = re.fullmatch(r"کسر دستی کیف پول نماینده (\d+)", n)
    if m:
        return f"کسر دستی کیف پول نماینده {m.group(1)}"
    m = re.fullmatch(r"انتقال به (\S+)", n)
    if m:
        return f"انتقال کیف پول به کاربر {m.group(1)}"
    m = re.fullmatch(r"خرید/تمدید (\d+)×\((\d+)GB/(\d+)M\) از مینی‌اپ", n)
    if m:
        return (f"خرید/تمدید از مینی‌اپ: {int(m.group(1))} سرویس "
                f"{int(m.group(2)):,} گیگابایت / {int(m.group(3))} ماهه")
    if n == "تنظیم دستی ادمین از مینی‌اپ":
        return "تغییر دستی موجودی توسط ادمین (مینی‌اپ)"
    if n == "تغییر دستی مدیریت":
        return "تغییر دستی موجودی توسط مدیریت"
    if n == "تغییر دکمه‌ای مدیریت":
        return "تغییر دستی موجودی توسط مدیریت (دکمه)"
    if n == "برگشت وجه خطای موجودی بالادست":
        return "برگشت وجه (خطای موجودی بالادست)"
    if n == "برگشت وجه خطای ساخت از مینی‌اپ":
        return "برگشت وجه (خطای ساخت، مینی‌اپ)"
    if n == "برگشت خطای کسر":
        return "برگشت وجه خطای کسر"
    return n


def _ledger_sequence_by_order(uid: int | str) -> dict[str, int]:
    """Map order id -> index of the ledger entry whose withdrawal paid it."""
    seq: dict[str, int] = {}
    try:
        entries = load_json(LEDGER_PATH).get(str(uid), [])
    except Exception:
        return seq
    for index, entry in enumerate(entries):
        shares = entry.get("order_shares")
        if isinstance(shares, dict):
            for oid in shares:
                seq.setdefault(str(oid), index)
    return seq


def _replan_spent_topup_reversal(env: dict, order_id: str, orders: dict) -> None:
    """Roll a reverting top-up with no confirmed panel work back to approved
    and rebuild its reversal plan from the current ledger, so a stale
    snapshot can never strand the reversal forever."""
    topup = orders[order_id]
    plan = topup.get("spent_topup_reversal") or {}
    for item in plan.get("changes", []):
        child = orders.get(item["order_id"])
        if child is not None and child.get("status") == "reverting":
            child["status"] = "approved"
    topup["status"] = "approved"
    topup.pop("spent_topup_reversal", None)
    topup.pop("spent_topup_review_reason", None)
    save_json(ORDERS_PATH, orders)
    queue_spent_topup_reversal(env, order_id, orders)


def reserve_spent_topup_debit(order_id: str, uid: str, plan: dict) -> None:
    operation_id = f"spent-topup-reserve:{order_id}"
    with users_file_lock(USERS_PATH):
        users = load_json(USERS_PATH)
        ledger = load_json(LEDGER_PATH)
        entries = ledger.setdefault(uid, [])
        if any(entry.get("operation_id") == operation_id for entry in entries):
            return
        account = users[uid]
        balance = int(account.get("balance_toman", 0))
        debit = int(plan["wallet_debit"])
        if debit <= 0:
            return
        # The snapshot taken at queue time is only a hint now: a later
        # legitimate top-up must not break the reservation, and a smaller
        # balance is handled by re-planning in the caller, not by failing
        # forever on an exact-equality check.
        if balance < debit:
            raise RuntimeError("Wallet changed before reversal reservation")
        account["balance_toman"] = balance - debit
        entries.append({"ts": int(time.time()), "delta": -debit, "balance": balance - debit,
                        "note": f"رزرو لغو شارژ #{order_id}", "operation_id": operation_id})
        save_wallet_write(USERS_PATH, users, ledger)


def resume_spent_topup_reversal(env: dict, order_id: str, orders: dict) -> None:
    topup = orders[order_id]
    plan = topup["spent_topup_reversal"]
    uid = str(topup["user_id"])
    try:
        reserve_spent_topup_debit(order_id, uid, plan)
    except RuntimeError:
        # A stale snapshot (e.g. a purchase that landed between the old
        # queue-time check and the reservation) must not lock the reversal
        # forever: if no panel change was confirmed and no reserve was
        # recorded, discard the stale plan and rebuild it from the fresh
        # ledger. Anything already confirmed keeps its recorded result.
        with users_file_lock(USERS_PATH):
            reserve_done = any(
                entry.get("operation_id") == f"spent-topup-reserve:{order_id}"
                for entry in load_json(LEDGER_PATH).get(uid, []))
        if reserve_done or any(item.get("panel_confirmed") for item in plan["changes"]):
            raise
        _replan_spent_topup_reversal(env, order_id, orders)
        plan = topup["spent_topup_reversal"]
        reserve_spent_topup_debit(order_id, uid, plan)
    for item in plan["changes"]:
        if item.get("panel_confirmed"):
            continue
        path = item["path"]
        expected = item["expected"]
        current = panel_request(env, path)
        if not all(current.get(key) == value for key, value in expected.items()):
            if not all(current.get(key) == value for key, value in item["before"].items()):
                raise RuntimeError("Subscription changed during wallet reversal")
            panel_request(env, path, method="PUT", body=expected)
            current = panel_request(env, path)
            if not all(current.get(key) == value for key, value in expected.items()):
                raise RuntimeError("Panel did not confirm wallet reversal")
        item["panel_confirmed"] = True
        save_json(ORDERS_PATH, orders)
    # Reverse the reseller sales metrics for the reversed orders, mirroring
    # the non-top-up path. record_reseller_sale is additive, so each item is
    # guarded by its own flag in the persisted plan, like panel_confirmed.
    for item in plan["changes"]:
        if item.get("reseller_metrics_reversed"):
            continue
        child = orders[item["order_id"]]
        child_uid = int(child.get("user_id") or 0)
        if child.get("type", "").startswith("reseller_") or get_reseller(child_uid):
            record_reseller_sale(
                child_uid, -int(item["removed_gb"]),
                count=-1 if (item["action"] == "disable" and child.get("type") in ("buy", "reseller_buy")) else 0)
        item["reseller_metrics_reversed"] = True
        save_json(ORDERS_PATH, orders)
    marker = f"تسویه لغو شارژ #{order_id}"
    operation_id = f"spent-topup-reversal:{order_id}"
    for item in plan["changes"]:
        for index, rate in enumerate(item.get("upstream_rates", [])):
            effect_id = f"{operation_id}:{item['order_id']}:upstream:{index}"
            ok, _ = adjust_wallet_balance_at(
                Path(rate["wallet"]), rate["owner"], item["removed_gb"] * rate["ppg"],
                note=f"بازگردانی بالادست سفارش #{item['order_id']}", operation_id=effect_id,
            )
            if not ok:
                raise RuntimeError("Upstream reversal was not recorded")
    with users_file_lock(USERS_PATH):
        users = load_json(USERS_PATH)
        ledger = load_json(LEDGER_PATH)
        owner = plan["revenue_owner"]
        sales_key = f"sales_{owner}" if owner else ""
        # The settlement writes to two ledger keys (the user's key and the
        # sales key); check both, so a future split of the writes can never
        # apply the refund or the revenue deduction twice.
        already_settled = (
            any(entry.get("operation_id") == operation_id or entry.get("note") == marker
                for entry in ledger.get(uid, []))
            or (bool(sales_key) and any(entry.get("operation_id") == operation_id
                                        for entry in ledger.get(sales_key, []))))
        if not already_settled:
            adjustments = [(uid, uid, "balance_toman", plan["wallet_refund"])]
            owner = plan["revenue_owner"]
            if owner and "sales_balance_toman" in users.get(owner, {}):
                adjustments.append((f"sales_{owner}", owner, "sales_balance_toman", -int(topup["total_toman"])))
            for key, account_id, field, delta in adjustments:
                account = users[account_id]
                account[field] = int(account.get(field, 0)) + delta
                ledger.setdefault(key, []).append({"ts": int(time.time()), "delta": delta,
                                                     "balance": account[field], "note": marker,
                                                     "operation_id": operation_id})
            save_wallet_write(USERS_PATH, users, ledger)
    for item in plan["changes"]:
        orders[item["order_id"]].update(status="reverted", reverted_at=int(time.time()))
    topup.update(status="reverted", reverted_at=int(time.time()))
    save_json(ORDERS_PATH, orders)


def queue_spent_topup_reversal(env: dict, order_id: str, orders: dict) -> None:
    from topup_recovery import plan_topup_recovery

    topup = orders[order_id]
    uid = str(topup["user_id"])
    with users_file_lock(USERS_PATH):
        balance = int(load_json(USERS_PATH)[uid].get("balance_toman", 0))
        entries = load_json(LEDGER_PATH).get(uid, [])
        entry_count = len(entries)
    # The credit entry is the anchor: prefer its operation_id (written since
    # the top-up credit itself carries one), falling back to the note+amount
    # for top-ups credited before that existed. Exactly one anchor must match.
    anchors = [index for index, entry in enumerate(entries)
               if entry.get("operation_id") == f"topup-credit:{order_id}"]
    if not anchors:
        anchors = [index for index, entry in enumerate(entries)
                   if entry.get("note") == f"شارژ کیف پول #{order_id}"
                   and entry.get("delta") == topup["total_toman"]]
    if len(anchors) != 1:
        raise ValueError("بررسی دستی: ثبت شارژ در دفتر کیف پول با هیچ سفارشی تطبیق نمی‌خورد")
    refunded_by_oid: dict[str, int] = {}
    for entry in entries[anchors[0] + 1:]:
        delta = int(entry.get("delta") or 0)
        if delta <= 0:
            continue
        rshares = entry.get("refund_shares")
        if (isinstance(rshares, dict) and rshares
                and all(type(v) is int and v > 0 for v in rshares.values())
                and sum(rshares.values()) == delta):
            for roid, ramt in rshares.items():
                refunded_by_oid[str(roid)] = refunded_by_oid.get(str(roid), 0) + ramt
            continue
        op_id = str(entry.get("operation_id") or "")
        note_s = str(entry.get("note") or "")
        matched_oid = ""
        if op_id.startswith("order-refund:"):
            matched_oid = op_id.split(":", 1)[1]
        else:
            m_ref = re.fullmatch(r"(?:برگشت تمدید تکراری|بازگردانی سفارش|برگشت خطای سفارش) #([0-9A-Z]+)", note_s)
            if m_ref:
                matched_oid = m_ref.group(1)
        if matched_oid:
            ref_item = orders.get(matched_oid, {})
            if not ref_item or (str(ref_item.get("user_id")) == uid and ref_item.get("status") in ("refunded", "reverted", "cancelled") and delta == int(ref_item.get("total_toman") or delta)):
                refunded_by_oid[matched_oid] = refunded_by_oid.get(matched_oid, 0) + delta

    candidates = []
    seq_by_order: dict[str, int] = {}
    seen_orders = set()
    sequence = 0
    has_transfer = False
    for entry_index, entry in enumerate(entries[anchors[0] + 1:], start=anchors[0] + 1):
        delta = int(entry.get("delta") or 0)
        if delta >= 0:
            continue
        shares = entry.get("order_shares")
        if not isinstance(shares, dict) or not shares or any(type(value) is not int or value <= 0 for value in shares.values()) or sum(shares.values()) != -delta:
            # Debits that are definitely not order payments (a manual admin
            # change, reversing another top-up, or this reversal's own
            # reserve) must not block the cancellation. Transfers are tracked
            # so any uncovered shortfall routes to manual review cleanly.
            note_s = str(entry.get("note") or "")
            if note_s.startswith("انتقال به "):
                has_transfer = True
                continue
            if _is_non_order_debit_note(note_s):
                continue
            raise ValueError("بررسی دستی: برداشت کیف پول به هیچ سفارشی وصل نیست")
        for oid, paid in shares.items():
            item = orders.get(oid, {})
            if (oid not in seen_orders and str(item.get("user_id")) == uid and item.get("total_toman") == paid
                    and item.get("status") == "approved"
                    and item.get("pay_method") in ("wallet", "wallet_miniapp", "reseller_wallet", "reseller_miniapp")
                    and item.get("type") in ("buy", "renew", "reseller_buy", "reseller_renew", "traffic")):
                seen_orders.add(oid)
                sequence += 1
                seq_by_order[oid] = entry_index
                candidates.append({"id": oid, "sequence": sequence, "paid": paid,
                                   "gb": int(item["gb"]), "months": float(item.get("months") or 0),
                                   "renewal": item["type"] in ("renew", "reseller_renew"),
                                   "traffic": item["type"] == "traffic"})
            elif refunded_by_oid.get(oid, 0) >= paid and (
                    not item or (str(item.get("user_id")) == uid and item.get("status") in ("refunded", "reverted", "cancelled"))):
                refunded_by_oid[oid] -= paid
                continue
            else:
                raise ValueError("بررسی دستی: مبلغ برداشت کیف پول با مبلغ سفارش تاییدشده برابر نیست")
    plan = plan_topup_recovery(int(topup["total_toman"]), balance, candidates)
    if plan["outstanding"]:
        if has_transfer:
            raise ValueError("بررسی دستی: مبلغ شارژ به کاربر دیگری منتقل شده است")
        raise ValueError("بررسی دستی: سفارش‌های قابل تطبیق برای پوشش کسری کافی نیستند")
    # Running panel state per subscription, so several changes on one shared
    # subscription chain on each other's expected state instead of comparing
    # every item against the same queue-time snapshot.
    planned_oids = {str(item.get("order_id") or "") for item in plan["changes"]}
    disabled_usernames: set[str] = set()
    item_usernames: list[str] = []
    for item in plan["changes"]:
        child = orders[item["order_id"]]
        username = child.get("panel_username") or child.get("target_username")
        if not username:
            raise ValueError("بررسی دستی: نام کاربری اشتراک در سفارش ثبت نشده است")
        rates = child.get("upstream_rates")
        if missing_upstream_rates(DATA_DIR, rates) or (rates is not None and (
                not isinstance(rates, list) or any(not isinstance(rate, dict)
                or not rate.get("wallet") or type(rate.get("owner")) is not int or rate["owner"] <= 0
                or type(rate.get("ppg")) is not int or rate["ppg"] <= 0 for rate in rates))):
            raise ValueError("بررسی دستی: نرخ عمدهٔ بالادست در زمان خرید ثبت نشده است")
        item["upstream_rates"] = rates or []
        item_usernames.append(username)
        is_traffic = item["action"] == "reverse_traffic"
        renewal = item["action"] == "reverse_renewal"
        if renewal and child.get("start_fresh") is True:
            item["action"] = "disable"
        elif not renewal and not is_traffic:
            # Other live orders on the same subscription, in this bot or in
            # another tenant bot, make it shared: only this order's own
            # volume is taken back, the subscription stays active. Sibling
            # orders already being reverted in this same plan are excluded.
            others = [
                (other_id, other) for other_id, other in orders.items()
                if other_id != item["order_id"]
                and other_id not in planned_oids
                and other.get("status") in ("approved", "processing", "reverting")
                and username == (other.get("panel_username") or other.get("target_username"))]
            try:
                shared = bool(others) or has_related_order_in_other_bot(env, username)
            except (OSError, ValueError, AttributeError):
                raise ValueError("بررسی دستی: سابقهٔ سفارش این اشتراک در ربات‌های دیگر قابل بررسی نیست")
            if shared:
                # Order of wallet-paid orders comes from the ledger
                # (seq_by_order), not from created_at. A direct-payment order
                # on the same subscription has no ledger sequence: if its
                # created_at falls in the same second, the order cannot be
                # determined and the case goes to manual review.
                for other_id, other in others:
                    if other_id not in seq_by_order and int(other.get("created_at") or 0) == int(child.get("created_at") or 0):
                        raise ValueError("بررسی دستی: دو سفارش هم‌زمان روی یک اشتراک ثبت شده‌اند؛ ترتیب برداشت آن‌ها مشخص نیست")
                item["action"] = "reduce"
        if item["action"] == "disable":
            disabled_usernames.add(username)
    panel_state: dict[str, dict] = {}
    for item, username in zip(plan["changes"], item_usernames):
        item["path"] = f"/api/user/{urllib.parse.quote(username, safe='')}"
        running = panel_state.get(username)
        if running is None:
            current = panel_request(env, item["path"])
            running = {"data_limit": current.get("data_limit"), "expire": current.get("expire"),
                       "status": current.get("status"), "used_traffic": current.get("used_traffic")}
        if item["action"] == "reverse_renewal":
            limit, expiry = running["data_limit"], running["expire"]
            if (username in disabled_usernames and (
                    not isinstance(limit, int) or not isinstance(expiry, int)
                    or limit - item["removed_gb"] * 1024**3 <= 0
                    or limit - item["removed_gb"] * 1024**3 < int(running.get("used_traffic") or 0))):
                item["action"] = "disable"
            else:
                if not isinstance(limit, int) or not isinstance(expiry, int):
                    raise ValueError("بررسی دستی: حجم یا تاریخ انقضا قابل تطبیق نیست")
                remaining = limit - item["removed_gb"] * 1024**3
                if remaining <= 0 or remaining < int(running.get("used_traffic") or 0):
                    raise ValueError("بررسی دستی: مصرف اشتراک اجازهٔ بازگردانی خودکار حجم را نمی‌دهد")
                new_exp = int(round(float(expiry) - float(item["removed_months"]) * 86400 * 30))
                item["before"] = {"data_limit": limit, "expire": expiry}
                item["expected"] = {"data_limit": remaining, "expire": new_exp}
                running = {"data_limit": remaining, "expire": new_exp,
                           "status": running["status"], "used_traffic": running["used_traffic"]}
        elif item["action"] == "reduce":
            limit, expiry = running["data_limit"], running["expire"]
            if not isinstance(limit, int) or not isinstance(expiry, int):
                raise ValueError("بررسی دستی: حجم یا تاریخ انقضا قابل تطبیق نیست")
            remaining = limit - item["removed_gb"] * 1024**3
            if remaining <= 0 or remaining < int(running.get("used_traffic") or 0):
                raise ValueError("بررسی دستی: مصرف اشتراک اجازهٔ بازگردانی خودکار حجم را نمی‌دهد")
            item["before"] = {"data_limit": limit, "expire": expiry}
            item["expected"] = {"data_limit": remaining, "expire": expiry}
            running = {"data_limit": remaining, "expire": expiry,
                       "status": running["status"], "used_traffic": running["used_traffic"]}
        elif item["action"] == "reverse_traffic":
            limit = running["data_limit"]
            if (username in disabled_usernames and (
                    not isinstance(limit, int)
                    or limit - item["removed_gb"] * 1024**3 <= 0
                    or limit - item["removed_gb"] * 1024**3 < int(running.get("used_traffic") or 0))):
                item["action"] = "disable"
            else:
                if not isinstance(limit, int):
                    raise ValueError("بررسی دستی: حجم اشتراک قابل تطبیق نیست")
                remaining = limit - item["removed_gb"] * 1024**3
                if remaining <= 0 or remaining < int(running.get("used_traffic") or 0):
                    raise ValueError("بررسی دستی: مصرف اشتراک اجازهٔ بازگردانی خودکار حجم را نمی‌دهد")
                item["before"] = {"data_limit": limit}
                item["expected"] = {"data_limit": remaining}
                running = {"data_limit": remaining, "expire": running["expire"],
                           "status": running["status"], "used_traffic": running["used_traffic"]}
        if item["action"] == "disable":
            item["before"] = {"status": running["status"]}
            item["expected"] = {"status": "disabled"}
            running = dict(running, status="disabled")
        panel_state[username] = running
    owner = topup.get("credited_revenue_owner", get_revenue_owner_uid(env))
    # Manual top-ups reverse like any other top-up: the settlement deducts
    # the full top-up from the revenue owner's sales balance, which unwinds
    # the credit the fulfilment recorded — the same as the unspent path
    # already does in revert_approved_order (reverse_revenue).
    plan["revenue_owner"] = str(owner) if owner and str(owner) != str(topup["user_id"]) else ""
    plan["wallet_balance_before"] = balance
    plan["wallet_entries_before"] = entry_count
    plan["wallet_refund"] = sum(item["wallet_refund"] for item in plan["changes"])
    with users_file_lock(USERS_PATH):
        users = load_json(USERS_PATH)
        ledger = load_json(LEDGER_PATH)
        if (int(users[uid].get("balance_toman", 0)) != balance
                or len(ledger.get(uid, [])) != entry_count):
            raise ValueError("موجودی هنگام آماده‌سازی تغییر کرد؛ لغو را دوباره بزنید")
        # Reserve the unspent fake share in the SAME lock that validated the
        # snapshot, so no purchase or top-up can slip between the final check
        # and the reservation and strand the reversal in "reverting".
        debit = int(plan["wallet_debit"])
        reserve_op = f"spent-topup-reserve:{order_id}"
        reserve_entries = ledger.setdefault(uid, [])
        wallet_changed = False
        if debit > 0 and not any(entry.get("operation_id") == reserve_op for entry in reserve_entries):
            cur_bal = int(users[uid].get("balance_toman", 0))
            if cur_bal < debit:
                raise ValueError("موجودی هنگام آماده‌سازی تغییر کرد؛ لغو را دوباره بزنید")
            users[uid]["balance_toman"] = cur_bal - debit
            reserve_entries.append({"ts": int(time.time()), "delta": -debit, "balance": cur_bal - debit,
                                    "note": f"رزرو لغو شارژ #{order_id}", "operation_id": reserve_op})
            wallet_changed = True
        plan["wallet_reserved"] = True
        for item in plan["changes"]:
            orders[item["order_id"]]["status"] = "reverting"
        topup.update(status="reverting", spent_topup_reversal=plan)
        save_json(ORDERS_PATH, orders)
        if wallet_changed:
            save_wallet_write(USERS_PATH, users, ledger)


def revert_approved_order(env: dict[str, str], order_id: str, token: str = "", *, rejected_renewal: bool = False) -> tuple[bool, str]:
    """Revert an approved order and reverse all wallet, revenue, panel, and reseller accounting."""
    with orders_lock:
        orders = load_json(ORDERS_PATH)
        order = orders.get(order_id)
        orig_status = str(order.get("status") or "") if order else ""
        is_pending_renewal_review = (
            rejected_renewal
            and orig_status == "renewal_review"
            and order.get("audit_status") == "pending_review"
        )
        if not order or (orig_status != "approved" and not is_pending_renewal_review):
            return False, "سفارش تاییدشده با این کد پیدا نشد"
        order = dict(order)
        otype = str(order.get("type") or "buy")
        if otype == "topup" and not rejected_renewal:
            balance = get_wallet_balance(int(order["user_id"]))
            if balance < int(order.get("total_toman") or 0):
                try:
                    queue_spent_topup_reversal(env, order_id, orders)
                except (ValueError, OSError, KeyError, TypeError) as exc:
                    if isinstance(exc, ValueError) and str(exc).startswith("بررسی دستی:"):
                        orders[order_id]["spent_topup_review_reason"] = str(exc)
                        save_json(ORDERS_PATH, orders)
                    return False, str(exc)
                try:
                    resume_spent_topup_reversal(env, order_id, orders)
                except Exception:
                    log.exception("Wallet reversal %s scheduled for retry", order_id)
                    return True, "لغو شارژ ثبت شد؛ ربات مراحل باقی‌ماندهٔ برگشت را دوباره بررسی می‌کند"
                return True, "شارژ لغو شد؛ مبلغ خرج‌نشدهٔ آن از کیف پول کسر شد و سفارش‌های ساخته‌شده با آن بررسی شدند"
        is_renewal = otype in ("renew", "reseller_renew")
        if rejected_renewal and (not (is_renewal or otype == "traffic") or order.get("audit_status") != "pending_review"):
            return False, "این تمدید دیگر در انتظار بررسی رسید نیست؛ وضعیت آن عوض شده است"
        uname = str(order.get("panel_username") or order.get("target_username") or "")
        if otype != "topup" and not uname:
            return False, "نام کاربری اشتراک در سفارش ثبت نشده است؛ لغو نیاز به بررسی دستی دارد"
        disable_fresh = rejected_renewal and is_renewal and (order.get("start_fresh") is True or orig_status == "renewal_review")
        if uname and otype not in ("topup", "traffic") and not disable_fresh:
            try:
                shared = has_related_order_in_other_bot(env, uname)
            except (OSError, ValueError, AttributeError):
                return False, "سابقهٔ سفارش این اشتراک در ربات‌های دیگر قابل بررسی نیست؛ لغو نیاز به بررسی دستی دارد"
            if shared:
                return False, "این اشتراک در ربات دیگری هم سفارش دارد؛ لغو نیاز به بررسی دستی دارد"
        if uname and otype != "topup":
            # The order of wallet-paid orders comes from the ledger, not from
            # created_at: two orders created in the same second must not be
            # mistaken for one another. Direct-payment orders have no ledger
            # sequence, so they fall back to created_at, and an equal second
            # goes to manual review instead of being guessed either way.
            seq_map = _ledger_sequence_by_order(int(order.get("user_id") or 0))
            for other_id, other in orders.items():
                if (other_id == order_id or other.get("status") != "approved"
                        or str(other.get("panel_username") or other.get("target_username") or "") != uname):
                    continue
                other_seq = seq_map.get(other_id)
                self_seq = seq_map.get(order_id)
                if other_seq is not None and self_seq is not None:
                    if other_seq > self_seq:
                        return False, "برای این اشتراک سفارش جدیدتری وجود دارد و لغو نیاز به بررسی دستی دارد"
                else:
                    other_ts = int(other.get("created_at") or 0)
                    self_ts = int(order.get("created_at") or 0)
                    if other_ts == self_ts:
                        return False, "دو سفارش هم‌زمان روی یک اشتراک ثبت شده‌اند؛ ترتیب برداشت آن‌ها مشخص نیست و لغو نیاز به بررسی دستی دارد"
                    if other_ts > self_ts:
                        return False, "برای این اشتراک سفارش جدیدتری وجود دارد و لغو نیاز به بررسی دستی دارد"
        if otype not in ("topup", "trial") and int(order.get("gb") or 0) > 0 and missing_upstream_rates(DATA_DIR, order.get("upstream_rates")):
            return False, "نرخ عمدهٔ بالادست در زمان خرید ثبت نشده است و لغو نیاز به بررسی دستی دارد"
        orders[order_id]["status"] = "reverting"
        save_json(ORDERS_PATH, orders)

    amt = int(order.get("total_toman") or 0)
    target_uid = int(order.get("user_id") or 0)
    pm = str(order.get("pay_method") or "")
    gb = int(order.get("gb") or 0)
    # Float on purpose: a custom-days order stores a fractional month
    # (days/30); truncating it here would subtract too little time from
    # the panel sub on reversal.
    months = float(order.get("months") or 0)
    rev_owner = int(order.get("credited_revenue_owner") or 0) or get_revenue_owner_uid(env)
    manual_credit = pm in ("admin_manual", "admin_miniapp")
    if manual_credit and not order.get("credited_revenue_owner") and order.get("admin_id") and not is_tenant_bot(env):
        rev_owner = int(order["admin_id"])
    direct_payment = pm in ("card", "usdt", "card_miniapp", "usdt_miniapp")
    revenue_credited = (
        orig_status != "renewal_review"
        or order.get("revenue_done") is True
        or int(order.get("credited_revenue_owner") or 0) > 0
    )
    reverse_revenue = (
        revenue_credited
        and amt > 0 and rev_owner
        and (direct_payment or otype == "topup")
        and (manual_credit or target_uid != rev_owner)
    )

    side_effect_started = False
    try:
        if otype == "topup":
            if amt > 0 and target_uid > 0:
                side_effect_started = True
                ok, balance = adjust_wallet_balance_at(
                    USERS_PATH, target_uid, -amt,
                    note=f"بازگردانی شارژ #{order_id}",
                )
                if not ok:
                    with orders_lock:
                        orders = load_json(ORDERS_PATH)
                        orders[order_id]["status"] = "approved"
                        save_json(ORDERS_PATH, orders)
                    return False, (
                        f"موجودی کیف پول کاربر ({fmt_rial(balance)}) برای لغو شارژ "
                        f"{fmt_rial(amt)}ی کافی نیست؛ لغو نیاز به بررسی دستی دارد"
                    )
        else:
            if uname:
                user_path = f"/api/user/{urllib.parse.quote(uname, safe='')}"
                if otype == "traffic":
                    # A traffic purchase only added volume (no reset, no
                    # expiry change), so reverting it just takes that
                    # volume back off the panel limit.
                    pu = panel_request(env, user_path)
                    new_limit = int(pu.get("data_limit") or 0) - gb * 1024**3
                    if new_limit <= 0 or new_limit < int(pu.get("used_traffic") or 0):
                        raise RuntimeError("حجم فعلی اشتراک اجازهٔ لغو خودکار این خرید ترافیک را نمی‌دهد")
                    side_effect_started = True
                    panel_request(env, user_path, method="PUT", body={"data_limit": new_limit})
                elif is_renewal and order.get("start_fresh") is not True and not (rejected_renewal and orig_status == "renewal_review"):
                    pu = panel_request(env, user_path)
                    new_limit = int(pu.get("data_limit") or 0) - gb * 1024**3
                    expire = pu.get("expire")
                    if isinstance(expire, str):
                        expire = datetime.fromisoformat(expire.replace("Z", "+00:00")).timestamp()
                    if new_limit <= 0 or new_limit < int(pu.get("used_traffic") or 0) or not expire:
                        raise RuntimeError("حجم یا انقضای فعلی اشتراک اجازهٔ لغو خودکار این تمدید را نمی‌دهد")
                    side_effect_started = True
                    panel_request(env, user_path, method="PUT", body={
                        "data_limit": new_limit,
                        "expire": int(round(float(expire) - months * 30 * 86400)),
                    })
                else:
                    side_effect_started = True
                    panel_request(env, user_path, method="PUT", body={"status": "disabled"})
                    user = panel_request(env, user_path)
                    if user.get("status") != "disabled":
                        raise RuntimeError("پنل غیرفعال شدن اشتراک را تأیید نکرد")
            if pm in ("wallet", "wallet_miniapp", "reseller_wallet", "reseller_miniapp") and amt > 0 and target_uid > 0:
                side_effect_started = True
                ok, _ = adjust_wallet_balance(
                    target_uid, amt, note=f"بازگردانی سفارش #{order_id}",
                    refund_shares={order_id: amt}, operation_id=f"order-refund:{order_id}",
                )
                if not ok:
                    raise RuntimeError("برگشت وجه به کیف پول کاربر انجام نشد")
            if gb > 0 and otype != "trial":
                side_effect_started = True
                refund_upstream_chain(DATA_DIR, gb, note=f"بازگردانی سفارش #{order_id}", rates=order.get("upstream_rates"))
                if orig_status != "renewal_review" and (otype.startswith("reseller_") or get_reseller(target_uid)):
                    record_reseller_sale(target_uid, -gb, count=0 if (is_renewal or otype == "traffic") else -1)
            if is_pending_renewal_review and order.get("coupon_code") and target_uid > 0:
                finish_coupon(str(order.get("coupon_code") or ""), target_uid, str(order.get("coupon_ref") or order_id), used=False)
        if reverse_revenue:
            with users_file_lock(USERS_PATH):
                users = load_json(USERS_PATH)
                initialized = "sales_balance_toman" in (users.get(str(rev_owner)) or {})
            if initialized:
                side_effect_started = True
                add_sales_wallet_balance(rev_owner, -amt, note=f"بازگردانی سفارش #{order_id}")

        with orders_lock:
            orders = load_json(ORDERS_PATH)
            orders[order_id]["status"] = "rejected" if rejected_renewal else "reverted"
            if rejected_renewal:
                orders[order_id]["audit_status"] = "fake"
            orders[order_id]["reverted_at"] = int(time.time())
            save_json(ORDERS_PATH, orders)
        if rejected_renewal and target_uid > 0:
            _flag_card_manual_review(str(target_uid))
    except Exception:
        if not side_effect_started:
            with orders_lock:
                orders = load_json(ORDERS_PATH)
                orders[order_id]["status"] = orig_status
                save_json(ORDERS_PATH, orders)
            log.exception("Order %s reversal stopped before applying changes", order_id)
            return False, f"لغو سفارش #{order_id} اعمال نشد؛ سفارش هنوز تاییدشده است و می‌توانید دوباره بررسی کنید"
        log.exception("Order %s needs reconciliation after a failed reversal", order_id)
        return False, f"لغو سفارش #{order_id} ({fmt_rial(amt)}) نیمه‌تمام ماند و نیاز به بررسی دستی دارد"

    if token and target_uid > 0:
        try:
            if pm in ("wallet", "wallet_miniapp", "reseller_wallet", "reseller_miniapp"):
                refund_line = f"مبلغ <b>{fmt_rial(amt)}</b> به کیف پول شما برگشت خورد.\n"
            elif otype == "topup":
                refund_line = f"مبلغ شارژ <b>{fmt_rial(amt)}</b> از کیف پول شما کسر شد.\n"
            elif direct_payment:
                refund_line = "برای برگشت وجه پرداختی، با پشتیبانی در ارتباط باشید.\n"
            else:
                refund_line = ""
            if otype == "traffic" and uname:
                sub_line = (f"ترافیک اضافه‌شده به اشتراک <code>{html.escape(uname)}</code> لغو شد؛ "
                            f"{gb:,} گیگابایت از حجم آن کم شد.\n")
            elif is_renewal and order.get("start_fresh") is not True and not (rejected_renewal and orig_status == "renewal_review") and uname:
                sub_line = (f"تمدید اشتراک <code>{html.escape(uname)}</code> لغو شد؛ "
                            f"{gb:,} گیگابایت و {months:g} ماه از آن کم شد.\n")
            elif otype not in ("topup", "trial") and uname:
                sub_line = f"اشتراک <code>{html.escape(uname)}</code> در پنل غیرفعال شد.\n"
            else:
                sub_line = ""
            send_message(
                token,
                target_uid,
                f"با سلام و احترام،\n\n"
                f"سفارش شماره <code>#{order_id}</code> (به مبلغ <b>{fmt_rial(amt)}</b>) توسط مدیریت لغو گردید.\n"
                f"{sub_line}"
                f"{refund_line}"
                "در صورت وجود هرگونه سوال یا مشکل، لطفاً با بخش پشتیبانی در ارتباط باشید.",
                env=env,
                user_id=target_uid,
            )
        except Exception:
            pass

    if otype == "topup":
        money_line = f"مبلغ شارژ {fmt_rial(amt)} از کیف پول کاربر کسر شد."
    elif pm in ("wallet", "wallet_miniapp", "reseller_wallet", "reseller_miniapp"):
        money_line = f"مبلغ {fmt_rial(amt)} به کیف پول کاربر برگشت خورد."
    elif direct_payment:
        if reverse_revenue:
            money_line = (f"درآمد {fmt_rial(amt)} از کیف فروش کسر شد؛ "
                          "وجه پرداختی کاربر به‌صورت خودکار برنمی‌گردد، برای برگشت به کارت/تتر با پشتیبانی هماهنگ کنید.")
        else:
            money_line = (
                "درآمدی به کیف فروش واریز نشده بود؛ "
                "وجه پرداختی کاربر به‌صورت خودکار برنمی‌گردد، برای برگشت به کارت/تتر با پشتیبانی هماهنگ کنید."
            )
    else:
        money_line = f"مبلغ سفارش {fmt_rial(amt)} بود."
    if otype == "traffic" and uname:
        sub_line = f"ترافیک اضافه‌شده به اشتراک {uname} لغو شد؛ {gb:,} گیگابایت از حجم آن کم شد."
    elif is_renewal and order.get("start_fresh") is not True and not (rejected_renewal and orig_status == "renewal_review") and uname:
        sub_line = f"تمدید اشتراک {uname} لغو شد؛ {gb:,} گیگابایت و {months:g} ماه از اشتراک کم شد."
    elif otype not in ("topup", "trial") and uname:
        sub_line = f"اشتراک {uname} در پنل غیرفعال شد."
    else:
        sub_line = ""
    return True, f"🚫 سفارش #{order_id} لغو شد.\n{money_line}" + (f"\n{sub_line}" if sub_line else "")


def cancel_pending_order(env: dict[str, str], order_id: str, token: str = "", *, by_admin: bool) -> tuple[bool, str]:
    """Void a still-pending order and tell its owner why.

    A pending order has not been fulfilled: no subscription was created,
    no wallet was credited and no revenue was recorded, so cancelling it
    touches no accounting — it only leaves the pending queue. The owner
    is told whether an admin cancelled it or the system did, and is
    pointed at support. Returns (False, reason) when the order is not
    pending anymore (e.g. already approved, rejected or cancelled).
    """
    now = int(time.time())
    with orders_lock:
        orders = load_json(ORDERS_PATH)
        order = orders.get(order_id)
        if not order or order.get("status") != "pending":
            return False, "سفارش معلق یافت نشد"
        order["status"] = "cancelled"
        order["cancelled_by"] = "admin" if by_admin else "auto"
        order["cancelled_at"] = now
        save_json(ORDERS_PATH, orders)
        owner_id = int(order.get("user_id") or 0)
        amount = int(order.get("total_toman") or 0)
    if owner_id and token:
        if by_admin:
            why = "توسط مدیریت لغو شد"
        else:
            why = "به‌صورت خودکار لغو شد؛ بیش از ۲۴ ساعت در انتظار بررسی ماند"
        try:
            send_message(
                token, owner_id,
                f"🚫 سفارش <code>#{order_id}</code> (به مبلغ {fmt_rial(amount)}) {why}.\n"
                "در صورت سوال به پشتیبانی پیام بدهید.",
                env=env, user_id=owner_id,
            )
        except Exception:
            log.exception("Failed to notify user %s about cancelled order %s", owner_id, order_id)
    return True, f"🚫 سفارش #{order_id} لغو شد"


def cancel_expired_pending_orders(env: dict[str, str], token: str = "", *, now: int | None = None) -> list[str]:
    """Auto-cancel pending orders older than the payment window (24h).

    Only the payment invoice used to expire after 24h; the order itself
    stayed pending forever, so the admin queue never drained on its own.
    This sweep (run from the nightly loop) voids those stale orders and
    notifies each owner that the cancellation was automatic.
    """
    now_ts = int(now if now is not None else time.time())
    cutoff = now_ts - PAYMENT_QUOTE_TTL
    with orders_lock:
        orders = load_json(ORDERS_PATH)
        expired = [oid for oid, o in orders.items()
                   if o.get("status") == "pending" and int(o.get("created_at") or now_ts) <= cutoff]
    cancelled = []
    for oid in expired:
        ok, _ = cancel_pending_order(env, oid, token, by_admin=False)
        if ok:
            cancelled.append(oid)
    return cancelled


TRIAL_CLEANUP_GRACE = 3600  # 1h after expiry before an expired trial is auto-deleted


def cleanup_expired_trials(env: dict[str, str], token: str = "", *, now: int | None = None) -> list[str]:
    """Auto-delete expired trial subscriptions after the 1-hour grace.

    Paid subscriptions are never touched: they stay in the app (compact
    card + renew button) forever. A trial that expired more than an hour
    ago and was not renewed is removed from the panel and its order is
    marked, so it disappears from the user's service list. The order
    record itself is kept (history; the 7-day trial cooldown lives in
    users.json, not in the order), only its panel_username is cleared —
    which is also what stops renewals from finding it. The owner is
    notified. Runs from the backup/report loop (every 10m), so deletion
    lands 1h-1h10m after expiry.
    """
    now_ts = int(now if now is not None else time.time())
    settings = get_settings(env)
    trial_hours = int(settings.get("trial_hours") or 0)
    with orders_lock:
        orders = load_json(ORDERS_PATH)
        cands = [(oid, o) for oid, o in orders.items()
                 if o.get("status") == "approved"
                 and (o.get("type") == "trial"
                      or (not o.get("type") and str(o.get("panel_username") or "").startswith("trial")))
                 and o.get("panel_username")
                 and not o.get("trial_auto_deleted")]
    cleaned = []
    for oid, o in cands:
        un = str(o["panel_username"])
        uid = int(o.get("user_id") or 0)
        # Expiry: prefer the panel's own expire (authoritative); fall
        # back to created_at + trial_hours when the panel already
        # removed the user (404).
        expire_ts = None
        panel_gone = False
        try:
            pu = panel_request(env, f"/api/user/{urllib.parse.quote(un)}")
            exp = pu.get("expire")
            if isinstance(exp, (int, float)):
                expire_ts = int(exp)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                panel_gone = True
            else:
                continue  # panel error: skip this round, never delete blindly
        except Exception:
            continue
        if expire_ts is None:
            created = int(o.get("created_at") or 0)
            if trial_hours > 0 and created:
                expire_ts = created + trial_hours * 3600
        if expire_ts is None or expire_ts + TRIAL_CLEANUP_GRACE > now_ts:
            continue  # still live, or inside the grace hour
        if not panel_gone:
            try:
                panel_request(env, f"/api/user/{urllib.parse.quote(un)}", method="DELETE")
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    continue
            except Exception:
                continue
        with orders_lock:
            orders = load_json(ORDERS_PATH)
            rec = orders.get(oid)
            if not rec or rec.get("trial_auto_deleted"):
                continue
            rec["trial_auto_deleted"] = True
            rec["trial_auto_deleted_at"] = now_ts
            rec["deleted_panel_username"] = un
            rec["panel_username"] = ""
            save_json(ORDERS_PATH, orders)
        cleaned.append(oid)
        if uid and token:
            try:
                send_message(
                    token, uid,
                    "⏰ تست رایگان شما منقضی شد و چون در یک ساعت گذشته تمدید نشد، "
                    "به‌صورت خودکار حذف شد.\n\n"
                    "برای ادامه‌ی استفاده، از بخش خرید یک سرویس جدید بگیرید.",
                    env=env, user_id=uid,
                )
            except Exception:
                pass
    return cleaned


def run_daily_gift_draw(token: str, env: dict[str, str], *, manual: bool = False) -> tuple[bool, str, list[int]]:
    """Daily free-config giveaway: pick N random regular users, gift each a config.

    Pool: regular users only (resellers excluded, admins excluded — the
    people who run the draw never win it), real members (trial_used),
    not blocked (left_bot), and not a winner within gift_cooldown_days. Each winner gets a panel sub (gift_gb GB,
    gift_days days), an approved "gift" order (so it shows in their
    services list), and a Telegram message with the sub link + QR.
    Upstream volume is charged per winner (like trials); a panel
    failure refunds the upstream charge and skips that winner.
    The automatic run (manual=False) is once per Tehran day, guarded
    by meta["last_gift_date"]; a manual draw never touches that guard.
    Returns (ok, message, winner_ids).
    """
    cfg = get_settings(env)
    count = max(1, int(cfg.get("gift_count", 1) or 1))
    gb = max(1, int(cfg.get("gift_gb", 10) or 10))
    days = max(1, int(cfg.get("gift_days", 30) or 30))
    cooldown_days = max(0, int(cfg.get("gift_cooldown_days", 30) or 0))
    now = int(time.time())
    with users_file_lock(USERS_PATH):
        users = load_json(USERS_PATH)
    resellers = load_json(RESELLERS_PATH)
    admins = set(get_admin_ids(env))
    pool = []
    for uid_s, rec in users.items():
        try:
            uid = int(uid_s)
        except (TypeError, ValueError):
            continue
        if uid <= 0:
            continue
        if uid in admins:
            continue  # admins run the draw; they never win it themselves
        rrec = resellers.get(str(uid))
        if rrec and rrec.get("active"):
            continue  # resellers (regular or dedicated) never win
        if rec.get("left_bot"):
            continue  # blocked the bot: the gift message cannot be delivered
        if not rec.get("trial_used"):
            continue  # not a real member yet (never interacted with the bot)
        last_gift = int(rec.get("last_gift_at") or 0)
        if cooldown_days > 0 and last_gift and (now - last_gift) < cooldown_days * 86400:
            continue  # won too recently
        pool.append(uid)
    if not pool:
        return False, "کاربر واجد شرایطی برای قرعه‌کشی نیست.", []
    rng = random.SystemRandom()
    winners = rng.sample(pool, min(count, len(pool)))
    gifted: list[int] = []
    for uid in winners:
        oid = f"GIFT{secrets.token_hex(3).upper()}"
        upstream_rates: list = []
        ok_up, err_up = charge_upstream_chain(DATA_DIR, gb, note=f"هدیه روزانه {uid} ({gb}GB)", rates=upstream_rates)
        if not ok_up:
            log.warning("Gift draw: upstream charge failed for %s: %s", uid, err_up)
            continue
        try:
            pu = create_panel_user(env, oid, uid, gb, 1, "gift", hours=days * 24, custom_prefix=f"gift_{uid}")
            uname = pu["username"]
            sub_url = normalize_sub_url(env, pu.get("subscription_url") or "", is_trial=True)
        except Exception as e:
            refund_upstream_chain(DATA_DIR, gb, note=f"برگشت هدیه روزانه {uid} (خطای پنل)", rates=upstream_rates)
            log.warning("Gift draw: panel create failed for %s: %s", uid, e)
            continue
        with orders_lock:
            orders = load_json(ORDERS_PATH)
            orders[oid] = {
                "id": oid, "user_id": uid,
                "username": users.get(str(uid), {}).get("username", ""),
                "type": "gift", "gb": gb, "months": round(days / 30, 2),
                "gift_days": days, "total_toman": 0, "usdt_amount": 0,
                "pay_method": "gift", "status": "approved",
                "panel_username": uname, "sub_url": sub_url, "created_at": now,
            }
            save_json(ORDERS_PATH, orders)
        with users_file_lock(USERS_PATH):
            users = load_json(USERS_PATH)
            if str(uid) in users:
                users[str(uid)]["last_gift_at"] = now
                save_json(USERS_PATH, users)
        gifted.append(uid)
        if token:
            try:
                caption = (
                    "🎁 <b>تبریک! شما در قرعه‌کشی روزانه برنده شدید!</b>\n\n"
                    f"🆔 نام کاربری: <code>{html.escape(uname)}</code>\n"
                    f"📦 حجم: <b>{gb} گیگابایت</b>\n"
                    f"⏳ اعتبار: <b>{days} روز</b>\n\n"
                    "🔗 <b>لینک سابسکریپشن:</b>\n"
                    f"<code>{html.escape(sub_url)}</code>"
                )
                send_qr_with_sub(token, uid, sub_url, caption, env, uid)
            except Exception:
                pass
    if not gifted:
        return False, "قرعه‌کشی انجام شد ولی هیچ هدیه‌ای ساخته نشد (خطای پنل یا موجودی بالادست).", []
    if not manual:
        today = (datetime.now(timezone.utc) + timedelta(hours=3, minutes=30)).strftime("%Y-%m-%d")
        meta = load_json(META_PATH)
        meta["last_gift_date"] = today
        save_json(META_PATH, meta)
    if token:
        lines = ["🎲 <b>قرعه‌کشی روزانه انجام شد</b>\n"]
        for uid in gifted:
            urec = users.get(str(uid), {})
            uname = urec.get("username")
            lines.append(f"• <code>{uid}</code>" + (f" (@{html.escape(str(uname))})" if uname else ""))
        lines.append(f"\n📦 {gb} گیگابایت / ⏳ {days} روز — {len(gifted)} برنده")
        for adm_id in get_admin_ids(env):
            try:
                send_message(token, adm_id, "\n".join(lines), env=env)
            except Exception:
                pass
    return True, f"قرعه‌کشی انجام شد — {len(gifted)} برنده.", gifted


def get_reseller_price_per_gb(user_id: int, env: dict[str, str]) -> int:
    cfg = get_settings(env)
    rec = get_reseller(user_id)
    if rec and rec.get("price_per_gb"):
        return int(rec["price_per_gb"])
    return int(cfg.get("reseller_price_per_gb", 5000))


def get_reseller_max_months(env: dict[str, str], user_id: int | None = None) -> int:
    """Return max allowed validity months (1..12) for resellers or white-label tenant bots."""
    if is_tenant_bot(env):
        parent_cfg = load_json(Path(env.get("PARENT_DIR") or DATA_DIR.parent.parent) / "settings.json")
        raw = int(parent_cfg.get("reseller_max_months", 3) if "reseller_max_months" in parent_cfg else 3)
        return 12 if raw <= 0 else max(1, min(12, raw))
    if user_id and get_reseller(user_id):
        cfg = get_settings(env)
        raw = int(cfg.get("reseller_max_months", 3) if "reseller_max_months" in cfg else 3)
        return 12 if raw <= 0 else max(1, min(12, raw))
    return 12


def show_reseller_panel(token: str, chat_id: int, env: dict[str, str], user_id: int, message_id: int | None = None) -> None:
    cfg = get_settings(env)
    if is_tenant_bot(env) and user_id in get_admin_ids(env):
        up_bal = get_upstream_balance(env) or 0
        sales_bal = get_sales_wallet_balance(user_id)
        ppg = _safe_int(env.get("WHOLESALE_PPG", "5000"), 5000)
        parent_u = env.get("PARENT_BOT_USERNAME", "")
        txt = (
            "💼 <b>پنل نمایندگی شما (ادمین این ربات)</b>\n\n"
            f"💼 <b>کیف پول بالادستی (اعتبار خرید از بالادست):</b> <b>{fmt_rial(up_bal)}</b> (تعرفه: {fmt_rial(ppg)}/گیگابایت)\n"
            f"💵 <b>کیف پول فروش (دریافتی از زیردست‌ها و مشتریان):</b> <b>{fmt_rial(sales_bal)}</b>\n\n"
            "• وقتی زیردست‌ها خرید/تمدید کنند، هزینهٔ عمده از <b>کیف پول بالادستی</b> شما کسر می‌شود.\n"
            "• برای افزایش اعتبار بالادستی، در ربات بالادست شارژ کنید."
        )
        rows = [[{"text": "💼 مدیریت زیرنمایندگان", "callback_data": "adm_resellers"}]]
        if parent_u:
            rows.append([{"text": f"➕ شارژ کیف پول بالادستی (@{parent_u})", "url": f"https://t.me/{parent_u}"}])
        rows.append([{"text": "🏠 بازگشت به منوی اصلی", "callback_data": "home_back"}])
        kb = {"inline_keyboard": rows}
        if message_id is not None:
            edit_message(token, chat_id, message_id, txt, reply_markup=kb)
        else:
            send_message(token, chat_id, txt, reply_markup=kb)
        return

    rec = get_reseller(user_id)
    if not rec:
        min_gb = int(cfg.get("reseller_min_gb", 500))
        ppg = int(cfg.get("reseller_price_per_gb", 5000))
        min_tmn = min_gb * ppg
        bal = get_wallet_balance(user_id)
        txt = (
            "💼 <b>درخواست پنل نمایندگی</b>\n\n"
            "شما هنوز نماینده نیستید. شرایط دریافت پنل نمایندگی:\n"
            f"• تعرفهٔ ثابت نماینده: <b>{fmt_rial(ppg)}</b> به ازای هر گیگ (بدون افزایش ماهانه)\n"
            f"• حداقل شارژ/خرید اولیه: <b>{min_gb:,} گیگ</b> (معادل <b>{fmt_rial(min_tmn)}</b>)\n"
            f"• موجودی فعلی کیف پول شما: <b>{fmt_rial(bal)}</b>\n\n"
            "پس از شارژ کیف پول یا برای بررسی مدیریت، دکمهٔ زیر را بزنید:"
        )
        kb = {
            "inline_keyboard": [
                [{"text": f"➕ شارژ نمایندگی (حداقل {fmt_rial(min_tmn)})", "callback_data": "reseller_topup"}],
                [{"text": "📩 ارسال درخواست نمایندگی به ادمین", "callback_data": "reseller_apply"}],
                [{"text": "🏠 بازگشت به منوی اصلی", "callback_data": "home_back"}],
            ]
        }
        if message_id is not None:
            edit_message(token, chat_id, message_id, txt, reply_markup=kb)
        else:
            send_message(token, chat_id, txt, reply_markup=kb)
        return

    ppg = get_reseller_price_per_gb(user_id, env)
    bal = get_wallet_balance(user_id)
    est_gb = bal // ppg if ppg > 0 else 0
    max_acc = int(cfg.get("reseller_max_gb_per_acc", 200))
    cap_s = f"{max_acc} گیگ" if max_acc > 0 else "نامحدود"
    txt = (
        "💼 <b>پنل نمایندگی شما</b>\n\n"
        f"💵 تعرفهٔ ثابت شما: <b>{fmt_rial(ppg)} / گیگابایت</b>\n"
        f"👛 موجودی کیف پول شما: <b>{fmt_rial(bal)}</b> (معادل ~<b>{est_gb:,} گیگابایت</b>)\n"
        f"📦 سقف حجم هر اکانت: <b>{cap_s}</b>\n"
        f"📊 اکانت‌های ساخته‌شده توسط شما: <b>{int(rec.get('accounts_created', 0))}</b> اکانت | 📦 کل حجم فروخته‌شده: <b>{int(rec.get('total_gb_sold', 0)):,} گیگابایت</b>"
    )
    kb = {
        "inline_keyboard": [
            [{"text": "📦 ساخت گروهی (Bulk)", "callback_data": "res_bulk"}, {"text": "📋 اکانت‌های من (نمایندگی)", "callback_data": "res_list"}],
            [{"text": "👛 شارژ کیف پول", "callback_data": "wallet_topup"}, {"text": "📜 گزارش تراکنش‌ها", "callback_data": "wallet_ledger"}],
            [{"text": "🧾 تاریخچه خرید", "callback_data": "my_orders_history"}],
            [{"text": "🤖 ربات اختصاصی من (White-Label)", "callback_data": "res_subbot"}],
            [{"text": "🏠 بازگشت به منوی اصلی", "callback_data": "home_back"}],
        ]
    }
    if message_id is not None:
        edit_message(token, chat_id, message_id, txt, reply_markup=kb)
    else:
        send_message(token, chat_id, txt, reply_markup=kb)


def _ensure_tenant_panel_admin(env: dict[str, str], owner_uid: int, sub_uname: str) -> tuple[str, str]:
    """Create or update a dedicated PasarGuard operator admin named after owner_uid."""
    uname = str(owner_uid)
    pwd = secrets.token_urlsafe(12)
    admins_res = panel_request(env, "/api/admins")
    adm_list = admins_res if isinstance(admins_res, list) else admins_res.get("admins", [])
    matches = [a for a in adm_list if isinstance(a, dict) and str(a.get("username")) == uname]
    if matches:
        account = matches[0]
        if (len(matches) != 1 or str(account.get("role_id")) != "3"
                or str(account.get("telegram_id")) != str(owner_uid)):
            raise RuntimeError("حساب موجود پنل با نقش یا مالک نماینده تطبیق ندارد")
        panel_request(env, f"/api/admin/{urllib.parse.quote(uname)}", method="PUT", body={"password": pwd, "is_disabled": False})
    else:
        panel_request(
            env,
            "/api/admin",
            method="POST",
            body={
                "username": uname,
                "password": pwd,
                "role_id": 3,
                "telegram_id": int(owner_uid),
                "note": f"White-Label Reseller {owner_uid} (@{sub_uname})",
                "is_disabled": False,
            },
        )
    return uname, pwd


def provision_tenant_bot(env: dict[str, str], owner_uid: int, bot_token: str) -> tuple[str, str]:
    tok = bot_token.strip()
    if tok == env.get("BOT_TOKEN"):
        raise RuntimeError("نمی‌توانید توکن همین ربات مادر را وارد کنید!")
    me = tg_api(tok, "getMe", timeout=10).get("result", {})
    sub_uname = me.get("username")
    if not sub_uname:
        raise RuntimeError("توکن نامعتبر است")

    t_dir = TENANTS_DIR / str(owner_uid)
    t_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(t_dir, 0o700)
    root_dir = env.get("ROOT_DIR") or str(DATA_DIR)
    ppg = get_reseller_price_per_gb(owner_uid, env)
    parent_u = bot_info_cache.get("username", "")
    if not parent_u:
        try:
            parent_u = tg_api(require_bot_token(env), "getMe", timeout=8).get("result", {}).get("username", "")
        except Exception:
            parent_u = ""
    p_adm_user, p_adm_pass = _ensure_tenant_panel_admin(env, owner_uid, sub_uname)
    panel_admin_lines = f"PANEL_USER={p_adm_user}\nPANEL_PASS={p_adm_pass}\n"
    env_content = (
        f"BOT_TOKEN={tok}\n"
        f"ADMIN_IDS={owner_uid}\n"
        f"TENANT_OWNER_ID={owner_uid}\n"
        f"PARENT_DIR={DATA_DIR}\n"
        f"ROOT_DIR={root_dir}\n"
        f"WHOLESALE_PPG={ppg}\n"
        f"PARENT_BOT_USERNAME={parent_u}\n"
        f"{panel_admin_lines}"
    )
    t_env = t_dir / ".env"
    t_env.write_text(env_content, encoding="utf-8")
    os.chmod(t_env, 0o600)

    svc_name = f"sales-bot-t-{owner_uid}.service"
    svc_path = Path("/etc/systemd/system") / svc_name
    svc_body = (
        "[Unit]\n"
        f"Description=Sales Bot Tenant {owner_uid} (@{sub_uname})\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={t_dir}\n"
        f"Environment=BOT_DATA_DIR={t_dir}\n"
        f"ExecStart={sys.executable} {Path(__file__).resolve()}\n"
        "Restart=always\n"
        "RestartSec=5\n"
        "User=salesbot\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )
    _write_systemd_unit(svc_path, svc_body)
    subprocess.run(_systemctl_cmd("daemon-reload"), check=True, timeout=15)
    subprocess.run(_systemctl_cmd("enable", "--now", svc_name), check=True, timeout=20)
    subprocess.run(_systemctl_cmd("restart", svc_name), check=True, timeout=20)

    with resellers_file_lock():
        data = load_json(RESELLERS_PATH)
        if str(owner_uid) in data:
            data[str(owner_uid)]["sub_bot_username"] = sub_uname
            data[str(owner_uid)]["sub_bot_service"] = svc_name
            save_json(RESELLERS_PATH, data)
    return sub_uname, svc_name


def send_connection_guide(token: str, chat_id: int, env: dict[str, str], user_id: int) -> None:
    txt = (
        "📱 <b>راهنمای سریع اتصال</b>\n\n"
        "۱) ابتدا یکی از برنامه‌های زیر را نصب کنید:\n"
        "• <b>اندروید:</b> <a href=\"https://github.com/2dust/v2rayNG/releases/latest\">v2rayNG</a> یا <a href=\"https://github.com/hiddify/hiddify-app/releases/latest\">Hiddify</a>\n"
        "• <b>آیفون (iOS):</b> <a href=\"https://apps.apple.com/app/streisand/id6450534064\">Streisand</a> یا <a href=\"https://apps.apple.com/app/happ-proxy-utility/id6504287215\">Happ</a>\n"
        "• <b>ویندوز:</b> <a href=\"https://github.com/hiddify/hiddify-app/releases/latest\">Hiddify</a> یا <a href=\"https://github.com/2dust/v2rayN/releases/latest\">v2rayN</a>\n\n"
        "۲) لینک سابسکریپشن ارسال‌شده را کپی کنید (یا QR کد را داخل برنامه اسکن کنید).\n"
        "۳) در برنامه گزینهٔ <b>Import from Clipboard / افزودن از کلیپ‌بورد</b> را بزنید، سپس <b>Update Subscription</b> کنید و دکمهٔ اتصال را بزنید."
    )
    send_message(token, chat_id, txt, env=env, user_id=user_id)


def check_maintenance(token: str, env: dict[str, str], chat_id: int, user_id: int) -> bool:
    cfg = get_settings(env)
    if not cfg.get("maintenance_mode") or user_id in get_admin_ids(env):
        return True
    send_message(token, chat_id, str(cfg.get("maintenance_msg") or "🛠 در حال تعمیر هستیم."), env=env, user_id=user_id)
    return False


def check_force_join(token: str, env: dict[str, str], chat_id: int, user_id: int, *, notify: bool = True) -> bool:
    cfg = get_settings(env)
    if not cfg.get("force_join_enabled") or user_id in get_admin_ids(env):
        return True
    ch = str(cfg.get("force_join_channel") or "").strip()
    if not ch:
        return True
    if not ch.startswith("@") and not ch.lstrip("-").isdigit():
        ch = f"@{ch}"
    try:
        res = tg_api(token, "getChatMember", {"chat_id": ch, "user_id": user_id}, timeout=8).get("result", {})
        if res.get("status") in ("member", "administrator", "creator"):
            return True
    except Exception as e:
        log.warning("Force join check failed for %s: %s", ch, e)
        return False
    if not notify:
        return False
    ch_url = f"https://t.me/{ch.lstrip('@')}" if ch.startswith("@") else "https://t.me"
    kb = {
        "inline_keyboard": [
            [{"text": "📢 عضویت در کانال", "url": ch_url}],
            [{"text": "✅ عضو شدم", "callback_data": "check_join"}],
        ]
    }
    send_message(
        token,
        chat_id,
        f"📢 <b>برای استفاده از این بخش ابتدا در کانال ما عضو شوید:</b>\n{html.escape(ch)}\n\nپس از عضویت روی <b>✅ عضو شدم</b> بزنید.",
        reply_markup=kb,
    )
    return False


# S5: panel credentials must never leave the server inside a backup.
# settings.json holds panel_user / panel_pass / backup_bot_token; the backup
# ZIP is sent over Telegram every hour, so those keys are stripped from
# every settings.json written to it (main dir and tenants). A restore
# therefore needs the panel credentials re-entered afterwards — the
# non-secret settings (prices, trial, ...) are kept, so nothing else is
# lost.
BACKUP_REDACTED_SETTINGS_KEYS = ("panel_pass", "panel_user", "backup_bot_token")


def _redact_settings_for_backup(settings: dict) -> dict:
    redacted = dict(settings or {})
    for key in BACKUP_REDACTED_SETTINGS_KEYS:
        redacted.pop(key, None)
    return redacted


def send_backup_zip(token: str, env: dict[str, str], targets: set[int] | None = None, use_backup_bot: bool = False) -> int:
    cfg = get_settings(env)
    bkp_tok = str(cfg.get("backup_bot_token") or "").strip() if use_backup_bot else ""
    send_tok = bkp_tok or token
    if targets is None:
        raw_cid = str(cfg.get("backup_chat_id") or "").strip()
        if raw_cid.lstrip("-").isdigit():
            targets = {int(raw_cid)}
        else:
            targets = get_admin_ids(env)
    files = [ORDERS_PATH, USERS_PATH, SETTINGS_PATH, COUPONS_PATH, REMINDERS_PATH, AUTO_RENEW_PATH, META_PATH, RESELLERS_PATH, LEDGER_PATH, TICKETS_PATH, INVOICES_PATH, DATA_DIR / "reseller-user-controls.json", DATA_DIR / "idempotency.json"]
    # .env files are NEVER included in a backup: they hold the bot token,
    # the panel password and every tenant token in plain text.
    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
        zip_path = Path(tmp.name)
    sent = 0
    try:
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            def add_store_docs(directory: Path, names, prefix: str = "") -> bool:
                """Write a directory's docs into the zip from its SQLite
                store (one consistent snapshot). Falls back to the JSON
                files for a directory that has no store yet. Returns True
                when the store was used."""
                if store is None:
                    return False
                s = store.get_store(directory)
                if not s.exists():
                    return False
                docs = s.load_all()
                for name in names:
                    data = docs.get(name, {})
                    if name == "settings.json":
                        data = _redact_settings_for_backup(data)
                    if data or (directory / name).exists():
                        zf.writestr(prefix + name, json.dumps(data, ensure_ascii=False, indent=2))
                return True

            def add_wallet_pair(directory: Path) -> None:
                users_path = directory / "users.json"
                with users_file_lock(users_path):
                    prefix = directory.relative_to(DATA_DIR).as_posix() + "/" if directory != DATA_DIR else ""
                    if not add_store_docs(directory, ("users.json", "ledger.json"), prefix):
                        for name in ("users.json", "ledger.json"):
                            path = directory / name
                            if path.exists():
                                zf.write(path, arcname=path.relative_to(DATA_DIR).as_posix())

            def add_plain_file(path: Path, arcname: str) -> None:
                """Write one JSON file into the zip, redacting panel
                credentials when it is a settings.json (S5)."""
                if path.name == "settings.json":
                    try:
                        data = _redact_settings_for_backup(json.loads(path.read_text(encoding="utf-8")))
                    except Exception:
                        data = {}
                    zf.writestr(arcname, json.dumps(data, ensure_ascii=False, indent=2))
                else:
                    zf.write(path, arcname=arcname)

            main_names = [p.name for p in files if p not in (USERS_PATH, LEDGER_PATH)]
            if not add_store_docs(DATA_DIR, main_names):
                for p in files:
                    if p not in (USERS_PATH, LEDGER_PATH) and p.exists():
                        add_plain_file(p, p.name)
            add_wallet_pair(DATA_DIR)
            if TENANTS_DIR.exists() and not TENANTS_DIR.is_symlink():
                tenants_resolved = TENANTS_DIR.resolve()
                db_name = store.STORE_FILENAME if store is not None else "store.db"
                tenant_files = [
                    p for p in TENANTS_DIR.rglob("*.json")
                    if not p.is_symlink() and not p.parent.is_symlink()
                    and p.parent.resolve().is_relative_to(tenants_resolved)
                ]
                store_dbs = [
                    p for p in TENANTS_DIR.rglob(db_name)
                    if not p.is_symlink() and not p.parent.is_symlink()
                    and p.parent.resolve().is_relative_to(tenants_resolved)
                ]
                tenant_wallets = {p.parent for p in tenant_files if p.name in ("users.json", "ledger.json")}
                tenant_wallets.update(
                    p.parent for p in TENANTS_DIR.rglob("users.wallet-pending")
                    if not p.is_symlink() and not p.parent.is_symlink()
                    and p.parent.resolve().is_relative_to(tenants_resolved)
                )
                tenant_wallets.update(p.parent for p in store_dbs)
                for directory in sorted(tenant_wallets):
                    add_wallet_pair(directory)
                tenant_dirs = {p.parent for p in tenant_files} | {p.parent for p in store_dbs}
                for directory in sorted(tenant_dirs):
                    prefix = directory.relative_to(DATA_DIR).as_posix() + "/"
                    disk_others = [
                        p.name for p in directory.glob("*.json")
                        if p.name not in ("users.json", "ledger.json") and not p.is_symlink()
                    ]
                    store_names = list(dict.fromkeys([*main_names, *disk_others]))
                    if not add_store_docs(directory, store_names, prefix):
                        for p in tenant_files:
                            if p.parent == directory and p.name not in ("users.json", "ledger.json"):
                                add_plain_file(p, p.relative_to(DATA_DIR).as_posix())
        now_tehran = _fmt_jalali_dt(datetime.now(timezone.utc) + timedelta(hours=3, minutes=30))
        caption = f"🗄 <b>بکاپ خودکار دیتابیس ربات</b>\n🕒 {now_tehran}"
        for adm_id in targets:
            try:
                tg_send_document(send_tok, adm_id, zip_path, caption=caption)
                sent += 1
            except Exception as e:
                log.warning("Backup send failed for %s: %s", adm_id, e)
    finally:
        zip_path.unlink(missing_ok=True)
    return sent


def _quote_env_value(value: str) -> str:
    """Quote a .env value so it survives the next read (M5): values with
    spaces, '#' or quotes are wrapped in double quotes with escaping."""
    v = str(value)
    if not v or any(ch in v for ch in " \t#\"'"):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return v


def restore_from_backup_zip(zip_path: Path, data_dir: Path, bot_script: Path) -> tuple[int, int]:
    """Safely extract backup zip into data_dir and recreate/restart all tenant systemd services."""
    def valid_tenant_path(parts: tuple[str, ...]) -> bool:
        return len(parts) % 2 == 0 and all(
            part == "tenants" if i % 2 == 0 else part.isascii() and part.isdecimal()
            for i, part in enumerate(parts)
        )

    allowed_ext = (".json",)
    # .env is never restored from a backup zip: a stolen or stale backup
    # must not be able to overwrite the bot token / panel credentials.
    restored_files = 0
    restored_dests: list[Path] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = Path(info.filename)
            if (rel.is_absolute() or ".." in rel.parts or not valid_tenant_path(rel.parts[:-1])
                    or not info.filename.endswith(allowed_ext)
                    or any(ord(char) < 32 or ord(char) == 127 for char in info.filename)):
                continue
            dest = (data_dir / rel).resolve()
            if not dest.is_relative_to(data_dir.resolve()):
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.parent != data_dir:
                os.chmod(dest.parent, 0o700)
            with zf.open(info) as src, open(dest, "wb") as dst:
                dst.write(src.read())
            os.chmod(dest, 0o600)
            restored_files += 1
            restored_dests.append(dest)

    # The store is the source of truth: a restored JSON file is only a
    # backup on disk until it is explicitly imported (loads no longer
    # re-import changed JSON files). Import each restored known file
    # into its own directory's store now, so the restore takes effect
    # immediately and a corrupt file fails here — with its name in the
    # error — instead of breaking the next load. Skipped when the store
    # module is missing (old install running on plain JSON files).
    if store is not None:
        for dest in restored_dests:
            if dest.name in store.KNOWN_FILES:
                store.get_store(dest.parent).import_file(dest)

    tenants_dir = data_dir / "tenants"
    services_started = 0
    if tenants_dir.exists():
        for env_p in tenants_dir.rglob(".env"):
            t_dir = env_p.parent
            t_env = load_env_file(env_p)
            owner_s = t_env.get("TENANT_OWNER_ID")
            if not valid_tenant_path(t_dir.relative_to(data_dir).parts) or owner_s != t_dir.name:
                continue
            # Ensure PARENT_DIR/ROOT_DIR match current server paths
            rel_parent = t_dir.parent.parent if t_dir.parent.name == "tenants" else data_dir
            t_env["PARENT_DIR"] = str(rel_parent)
            t_env["ROOT_DIR"] = str(data_dir)
            env_p.write_text("\n".join(f"{k}={_quote_env_value(v)}" for k, v in t_env.items()) + "\n", encoding="utf-8")
            os.chmod(env_p, 0o600)

            svc_name = f"sales-bot-t-{owner_s}.service"
            svc_path = Path("/etc/systemd/system") / svc_name
            svc_body = (
                "[Unit]\n"
                f"Description=Sales Bot Tenant {owner_s}\n"
                "After=network-online.target\n\n"
                "[Service]\n"
                "Type=simple\n"
                f"WorkingDirectory={t_dir}\n"
                f"Environment=BOT_DATA_DIR={t_dir}\n"
                f"ExecStart={sys.executable} {bot_script}\n"
                "Restart=always\n"
                "RestartSec=5\n"
                "User=salesbot\n\n"
                "[Install]\n"
                "WantedBy=multi-user.target\n"
            )
            _write_systemd_unit(svc_path, svc_body)
            services_started += 1

        if services_started > 0:
            subprocess.run(_systemctl_cmd("daemon-reload"), check=False, timeout=15)
            for env_p in tenants_dir.rglob(".env"):
                owner_s = load_env_file(env_p).get("TENANT_OWNER_ID")
                if owner_s and owner_s.isdigit():
                    svc_name = f"sales-bot-t-{owner_s}.service"
                    subprocess.run(_systemctl_cmd("enable", "--now", svc_name), check=False, timeout=15)
                    subprocess.run(_systemctl_cmd("restart", svc_name), check=False, timeout=15)

    return restored_files, services_started


def build_sales_report(start_ts: int, end_ts: int, title: str, admin_id: int) -> str:
    orders = load_json(ORDERS_PATH)
    users = load_json(USERS_PATH)
    buys, renews, topups = 0, 0, 0
    total_tmn = get_sales_wallet_balance(admin_id) + get_wallet_balance(admin_id)
    total_usdt = 0.0
    for o in orders.values():
        if o.get("status") != "approved":
            continue
        ts = int(o.get("created_at") or 0)
        if not (start_ts <= ts < end_ts):
            continue
        otype = o.get("type", "buy")
        if otype == "topup" and o.get("pay_method") in ("admin_manual", "admin_miniapp"):
            continue
        if otype == "topup":
            topups += 1
        elif otype == "renew":
            renews += 1
        else:
            buys += 1
        if o.get("pay_method") == "usdt":
            total_usdt += float(o.get("usdt_amount") or 0)
    trials = sum(1 for u in users.values() if start_ts <= int(u.get("last_trial_at") or 0) < end_ts)
    new_users = sum(1 for u in users.values() if start_ts <= int(u.get("first_seen") or 0) < end_ts)
    return (
        f"📊 <b>{title}</b>\n\n"
        f"👥 کاربران جدید در همین بازه: <b>{new_users}</b> نفر | 🎁 تست رایگان در همین بازه: <b>{trials}</b> مورد\n"
        f"🛒 خرید جدید در همین بازه: <b>{buys}</b> سفارش | 🔄 تمدید در همین بازه: <b>{renews}</b> سفارش | 👛 شارژ کیف‌پول در همین بازه: <b>{topups}</b> مورد\n"
        f"💰 موجودی فعلی کیف پول‌ها: <b>{fmt_rial(total_tmn)}</b>\n"
        f"این مبلغ، موجودی فعلی کیف پول فروش شما + کیف پول شخصی شماست؛ جمع فروش همین بازه نیست.\n"
        f"🪙 مبلغ پرداخت‌شده با تتر در همین بازه: <code>{round(total_usdt, 2)} USDT</code>"
    )


def send_qr_with_sub(token: str, chat_id: int, sub_url: str, caption: str, env: dict[str, str], user_id: int) -> None:
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        subprocess.run(["qrencode", "-o", str(tmp_path), "-s", "10", "-m", "2", "--", sub_url], check=True, timeout=10)
        miniapp_base = (env.get("MINIAPP_URL") or "").strip().rstrip("/")
        rows = []
        if sub_url.startswith(("http://", "https://")) and miniapp_base.startswith(("http://", "https://")):
            go_base = f"{miniapp_base}/go"
            enc_u = urllib.parse.quote(sub_url, safe="")
            rows.append([{"text": "🚀 افزودن به Hiddify", "url": f"{go_base}?app=hiddify&url={enc_u}"}])
            rows.append([{"text": "📲 افزودن به v2rayNG", "url": f"{go_base}?app=v2rayng&url={enc_u}"}])
            rows.append([{"text": "🍏 افزودن به Streisand", "url": f"{go_base}?app=streisand&url={enc_u}"}])
            rows.append([{"text": "📦 افزودن به V2Box", "url": f"{go_base}?app=v2box&url={enc_u}"}])
            rows.append([{"text": "📱 آموزش اتصال", "callback_data": "conn_guide"}, {"text": "🏠 بازگشت به منو", "callback_data": "home_back"}])
        else:
            rows.append([{"text": "📱 آموزش اتصال", "callback_data": "conn_guide"}, {"text": "🏠 بازگشت به منوی اصلی", "callback_data": "home_back"}])
        kb = {"inline_keyboard": rows}
        tg_send_photo(token, chat_id, tmp_path, caption=caption, reply_markup=kb)
    finally:
        tmp_path.unlink(missing_ok=True)


def fa_num(value) -> str:
    """Persian-digit number for display (12.5 -> ۱۲٫۵, 50.0 -> ۵۰)."""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "۰"
    text = f"{num:.2f}".rstrip("0").rstrip(".")
    return text.translate(str.maketrans("0123456789.", "۰۱۲۳۴۵۶۷۸۹٫"))


def sub_import_rows(env: dict[str, str], sub_url: str) -> list:
    """The four one-tap app-import buttons for a subscription link."""
    miniapp_base = (env.get("MINIAPP_URL") or "").strip().rstrip("/")
    if not (sub_url.startswith(("http://", "https://")) and miniapp_base.startswith(("http://", "https://"))):
        return []
    go_base = f"{miniapp_base}/go"
    enc_u = urllib.parse.quote(sub_url, safe="")
    return [
        [{"text": "🚀 افزودن به Hiddify", "url": f"{go_base}?app=hiddify&url={enc_u}"}],
        [{"text": "📲 افزودن به v2rayNG", "url": f"{go_base}?app=v2rayng&url={enc_u}"}],
        [{"text": "🍏 افزودن به Streisand", "url": f"{go_base}?app=streisand&url={enc_u}"}],
        [{"text": "📦 افزودن به V2Box", "url": f"{go_base}?app=v2box&url={enc_u}"}],
    ]


def build_sub_share_result(env: dict[str, str], user_id: int, uname: str) -> dict | None:
    """Inline result that sends a subscription exactly like the chat does:
    the QR photo, every detail in the caption (link in monospace <code>),
    and the app-import buttons. Only a user who already has this sub in
    their list (an approved order carrying it) or an admin may send it."""
    miniapp_base = (env.get("MINIAPP_URL") or "").strip().rstrip("/")
    if not miniapp_base.startswith(("http://", "https://")):
        return None
    if is_demo_mode(env):
        if not uname.startswith("demo_"):
            return None
        sub_url = "https://demo-sub.example.com/sub/demo12345"
        caption = (
            f"🆔 <code>{html.escape(uname)}</code> (۵۰GB / ۱ ماه)\n"
            "📊 وضعیت: فعال\n"
            "📦 مصرف: ۱۲٫۵ از ۵۰ گیگابایت\n"
            "📊 باقی‌مانده: ۳۷٫۵ گیگابایت\n"
            "⏳ انقضا: 1405-10-26 (۳۰ روز باقی‌مانده)\n\n"
            f"🔗 لینک اشتراک:\n<code>{html.escape(sub_url)}</code>"
        )
    else:
        orders = load_json(ORDERS_PATH)
        mine = [o for o in orders.values()
                if o.get("status") == "approved" and o.get("panel_username") == uname
                and str(o.get("user_id")) == str(user_id)]
        if not mine and user_id not in get_admin_ids(env):
            return None
        latest = latest_approved_order_for_sub(uname, user_id) or latest_approved_order_for_sub(uname)
        if latest is None:
            return None
        is_tr = latest.get("type") == "trial" or (not latest.get("type") and str(uname).startswith("trial"))
        alias = subscription_display_names(user_id, orders).get(uname) or ""
        limit_gb = float(latest.get("gb") or 0)
        used_gb = 0.0
        status = "active"
        expire_text = "نامشخص"
        rem_days = None
        sub_url = str(latest.get("sub_url") or "")
        try:
            pu = panel_request(env, f"/api/user/{urllib.parse.quote(uname, safe='')}")
            used_gb = round((pu.get("used_traffic") or 0) / (1024 ** 3), 2)
            lim_b = int(pu.get("data_limit") or 0)
            limit_gb = round(lim_b / (1024 ** 3), 2) if lim_b > 0 else 0.0
            status = str(pu.get("status") or "active")
            exp = pu.get("expire")
            if exp:
                if isinstance(exp, (int, float)):
                    expire_text = _fmt_jalali_dt(
                        datetime.fromtimestamp(int(exp), timezone.utc) + timedelta(hours=3, minutes=30))
                    rem_days = max(0, (int(exp) - int(time.time()) + 86399) // 86400)
                else:
                    expire_text = str(exp)[:10]
            else:
                expire_text = "نامحدود"
            sub_url = str(pu.get("subscription_url") or sub_url)
        except Exception:
            pass
        sub_url = normalize_sub_url(env, sub_url, is_trial=is_tr)
        if not sub_url:
            return None
        months = latest.get("months")
        if months:
            dur = f"{fa_num(months)} ماه" if float(months).is_integer() else f"{fa_num(round(float(months) * 30))} روز"
        else:
            dur = ""
        pkg_parts = []
        if limit_gb > 0:
            pkg_parts.append(f"{fa_num(limit_gb)}GB")
        if dur:
            pkg_parts.append(dur)
        pkg = f" ({' / '.join(pkg_parts)})" if pkg_parts else ""
        labels = {"active": "فعال", "disabled": "غیرفعال", "expired": "منقضی",
                  "limited": "اتمام حجم", "on_hold": "در انتظار فعال‌سازی"}
        rem_gb = round(max(0.0, limit_gb - used_gb), 2)
        lines = []
        if alias:
            lines.append(f"🏷 {html.escape(alias)}")
        lines.append(f"🆔 <code>{html.escape(uname)}</code>{pkg}")
        lines.append(f"📊 وضعیت: {labels.get(status, status)}")
        lines.append(f"📦 مصرف: {fa_num(used_gb)} از {fa_num(limit_gb) if limit_gb > 0 else '∞'} گیگابایت")
        lines.append(f"📊 باقی‌مانده: {fa_num(rem_gb) + ' گیگابایت' if limit_gb > 0 else 'نامحدود'}")
        lines.append(f"⏳ انقضا: {expire_text}" + (f" ({fa_num(rem_days)} روز باقی‌مانده)" if rem_days is not None else ""))
        caption = "\n".join(lines) + f"\n\n🔗 لینک اشتراک:\n<code>{html.escape(sub_url)}</code>"
    qr_url = f"{miniapp_base}/api/qr?text={urllib.parse.quote(sub_url, safe='')}"
    result = {
        "type": "photo",
        "id": f"sub:{uname}"[:64],
        "photo_url": qr_url,
        "thumbnail_url": qr_url,
        "caption": caption,
        "parse_mode": "HTML",
    }
    rows = sub_import_rows(env, sub_url)
    if rows:
        result["reply_markup"] = {"inline_keyboard": rows}
    return result


def handle_inline_query(token: str, env: dict[str, str], iq: dict) -> None:
    """Answer the MiniApp's share switch: query "sub:<username>" returns the
    QR photo + full-info caption for that subscription (owner/admin only)."""
    results = []
    try:
        query = str(iq.get("query") or "").strip()
        user_id = int((iq.get("from") or {}).get("id") or 0)
        if query.startswith("sub:") and user_id:
            result = build_sub_share_result(env, user_id, query[4:].strip())
            if result:
                results = [result]
    except Exception:
        log.exception("inline share query failed")
        results = []
    try:
        tg_api(token, "answerInlineQuery", {
            "inline_query_id": iq.get("id"),
            "results": results,
            "cache_time": 0,
            "is_personal": True,
        }, timeout=10)
    except Exception:
        log.exception("answerInlineQuery failed")


def send_subscription_price(token: str, chat_id: int, order_id: str, username: str,
                            total_toman: int, duration_fee: str = "") -> None:
    try:
        send_message(
            token, chat_id,
            f"🧾 <b>مبلغ اشتراک</b> · سفارش <code>{html.escape(order_id)}</code>\n"
            f"🆔 <code>{html.escape(username)}</code>\n"
            f"{duration_fee}💵 مبلغ بسته: <b>{fmt_rial(total_toman)}</b>",
        )
    except Exception:
        log.exception("Price message delivery failed for order %s", order_id)


def send_purchase_subscription(
    token: str, chat_id: int, env: dict[str, str], user_id: int,
    order_id: str, username: str, sub_url: str, gb: int, months: int,
    price: dict, is_renewal: bool = False,
    alias: str = "",
) -> None:
    heading = "✅ <b>اشتراک تمدید شد</b>\n" if is_renewal else ""
    if alias:
        heading += f"🏷 <b>{html.escape(alias)}</b>\n"
    duration_fee = ""
    if not price["is_reseller_rate"]:
        duration_fee = f"📈 سود ماهانه (افزایش مدت): <b>{price['surcharge_pct']}٪</b>\n"
    caption = (
        f"{heading}"
        f"🧾 سفارش: <code>{html.escape(order_id)}</code>\n"
        f"🆔 نام کاربری: <code>{html.escape(username)}</code>\n"
        f"📦 حجم بسته: <b>{gb} گیگابایت</b>\n"
        f"⏳ مدت بسته: <b>{months} ماه</b>\n"
        f"🔗 لینک ساب:\n<code>{html.escape(sub_url)}</code>"
    )
    try:
        send_qr_with_sub(token, chat_id, sub_url, caption, env, user_id)
    except Exception:
        log.warning("QR delivery failed for order %s", order_id, exc_info=True)
        try:
            send_message(token, chat_id, caption, env=env, user_id=user_id)
        except Exception:
            log.exception("Subscription delivery failed for order %s", order_id)
    send_subscription_price(token, chat_id, order_id, username, price["total_toman"], duration_fee)


def build_gb_keyboard(prefix: str = "buy", env: dict[str, str] | None = None, user_id: int | None = None) -> dict:
    gb_list = get_gb_options_for_user(env or load_env(), user_id)
    rows = [
        [{"text": f"📦 {g} گیگ", "callback_data": f"{prefix}_gb:{g}"} for g in gb_list[i:i+3]]
        for i in range(0, len(gb_list), 3)
    ]
    rows.append([{"text": "✏️ حجم دلخواه", "callback_data": f"{prefix}_gb:custom"}])
    rows.append([{"text": "🏠 بازگشت به منوی اصلی", "callback_data": "home_back"}])
    return {"inline_keyboard": rows}


def build_month_keyboard(gb: int, env: dict[str, str] | None = None, prefix: str = "buy", user_id: int | None = None) -> dict:
    eff_env = env or load_env()
    cfg = get_settings(eff_env)
    max_m = get_reseller_max_months(eff_env, user_id)
    reseller = is_tenant_bot(eff_env) or (user_id is not None and bool(get_reseller(user_id)))
    threshold = int(cfg["bulk_threshold_gb"])
    pct = float(cfg["pct_over_threshold"]) if gb >= threshold else float(cfg["pct_under_threshold"])
    pct_s = int(pct) if pct == int(pct) else pct
    opts = [
        (1, "۱ ماهه"),
        (2, "۲ ماهه"),
        (3, "۳ ماهه"),
        (6, "۶ ماهه"),
        (12, "۱۲ ماهه / ۱ سال"),
    ]
    allowed = []
    for months, label in opts:
        if months > max_m:
            continue
        if not reseller:
            surcharge = (months - 1) * pct
            label += " (۰٪)" if months == 1 else f" (+{surcharge:g}٪)"
        allowed.append({"text": label, "callback_data": f"{prefix}_m:{gb}:{months}"})
    rows = [allowed[i:i+2] for i in range(0, len(allowed), 2)]
    duration_actions = [{"text": "🔙 تغییر حجم", "callback_data": f"{prefix}_restart"}]
    if not reseller:
        duration_actions.insert(0, {"text": f"✏️ مدت دلخواه ({pct_s}٪ هر ماه)", "callback_data": f"{prefix}_m:{gb}:custom"})
    rows.extend([
        duration_actions,
        [{"text": "🏠 بازگشت به منوی اصلی", "callback_data": "home_back"}],
    ])
    return {"inline_keyboard": rows}


def show_admin_wallet_user(token: str, chat_id: int, env: dict[str, str], target_uid: int, message_id: int | None = None) -> None:
    bal = get_wallet_balance(target_uid)
    with users_file_lock(USERS_PATH):
        u_rec = load_json(USERS_PATH).get(str(target_uid), {})
    uname = u_rec.get("username") or "-"
    txt = (
        f"👛 <b>مدیریت کیف پول کاربر</b>\n\n"
        f"👤 کاربر: <code>{target_uid}</code> (@{html.escape(str(uname))})\n"
        f"💵 موجودی فعلی: <b>{fmt_rial(bal)}</b>\n\n"
        "یکی از گزینه‌های زیر را انتخاب کنید:"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": "➕ ۵۰ هزار", "callback_data": f"adm_w_do:{target_uid}:50000"},
                {"text": "➕ ۱۰۰ هزار", "callback_data": f"adm_w_do:{target_uid}:100000"},
            ],
            [
                {"text": "➕ ۵۰۰ هزار", "callback_data": f"adm_w_do:{target_uid}:500000"},
                {"text": "➕ ۲.۵ میلیون", "callback_data": f"adm_w_do:{target_uid}:2500000"},
            ],
            [
                {"text": "➖ کسر ۵۰ هزار", "callback_data": f"adm_w_do:{target_uid}:-50000"},
                {"text": "🗑 صفر کردن کیف پول", "callback_data": f"adm_w_zero:{target_uid}"},
            ],
            [
                {"text": "✏️ مبلغ دلخواه (+/-)", "callback_data": f"adm_w_custom:{target_uid}"},
                {"text": "🔙 بازگشت", "callback_data": "adm_wallet"},
            ],
        ]
    }
    if message_id is not None:
        edit_message(token, chat_id, message_id, txt, reply_markup=kb)
    else:
        send_message(token, chat_id, txt, reply_markup=kb)


def reseller_account_stats(uid: str, orders: dict) -> dict:
    approved = [order for order in orders.values()
                if str(order.get("user_id")) == uid and order.get("status") == "approved"]
    purchases = [order for order in approved if order.get("type") not in ("topup", "trial")]
    subscriptions = {
        name for order in purchases
        for name in [order.get("panel_username"), *(order.get("panel_usernames") or [])]
        if name
    }
    child = TENANTS_DIR / uid
    child_users = {}
    child_orders = {}
    if uid.isascii() and uid.isdecimal() and child.is_dir() and not child.is_symlink():
        child_users = load_json(child / "users.json")
        child_orders = load_json(child / "orders.json")
    return {
        "topup_toman": sum(int(order.get("total_toman") or 0) for order in approved if order.get("type") == "topup"),
        "accounts_created": len(subscriptions),
        "total_gb_sold": sum(int(order.get("gb") or 0) for order in purchases),
        "total_spent_toman": sum(int(order.get("total_toman") or 0) for order in purchases),
        "sub_bot_users_count": sum(str(user).isdecimal() for user in child_users),
        "sub_bot_sales_toman": sum(int(order.get("total_toman") or 0) for order in child_orders.values()
                                   if order.get("status") == "approved" and order.get("type") not in ("topup", "trial")),
    }


def reseller_user_controls() -> dict:
    return load_json(DATA_DIR / "reseller-user-controls.json")


def set_reseller_users_status(env: dict, reseller_id: int, status: str) -> str:
    key = str(reseller_id)
    with resellers_file_lock():
        resellers_known = key in load_json(RESELLERS_PATH)
    if status not in ("active", "disabled") or not resellers_known:
        raise ValueError("نماینده یا وضعیت معتبر نیست")
    state_path = DATA_DIR / "reseller-user-controls.json"
    with state_path.with_suffix(".lock").open("a+") as lock:
        if fcntl is not None:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        state = reseller_user_controls()
        tracked = state.setdefault(key, {})
        usernames = set()

        def collect(orders, owner=None):
            for order in orders.values():
                if order.get("status") != "approved" or (owner is not None and str(order.get("user_id")) != owner):
                    continue
                if order.get("panel_username"):
                    usernames.add(str(order["panel_username"]))
                if isinstance(order.get("panel_usernames"), list):
                    usernames.update(str(name) for name in order["panel_usernames"] if name)

        collect(load_json(ORDERS_PATH), key)
        child = TENANTS_DIR / key
        if child.is_dir() and not child.is_symlink():
            collect(load_json(child / "orders.json"))
        targets = sorted(usernames if status == "disabled" else tracked)
        updated = failed = 0
        for username in targets:
            path = f"/api/user/{urllib.parse.quote(username, safe='')}"
            if status == "active" and username not in usernames:
                tracked.pop(username)
                save_json(state_path, state)
                continue
            try:
                actual = panel_request(env, path).get("status")
                if status == "disabled" and actual in ("active", "on_hold"):
                    panel_request(env, path, method="PUT", body={"status": "disabled"})
                    tracked[username] = actual
                elif status == "active":
                    if actual == "disabled":
                        panel_request(env, path, method="PUT", body={"status": tracked[username]})
                    tracked.pop(username)
                else:
                    continue
                save_json(state_path, state)
                updated += 1
            except Exception:
                log.exception("Could not change reseller user status")
                failed += 1
        if status == "disabled":
            return (f"غیرفعال‌سازی کاربران نماینده {key}: {updated} اشتراک در پنل غیرفعال شد، "
                    f"{failed} اشتراک با خطا مواجه شد")
        return (f"بازگردانی وضعیت کاربران نماینده {key}: {updated} اشتراک به وضعیت قبلی برگشت، "
                f"{failed} اشتراک با خطا مواجه شد")


def finance_review_orders(orders: dict) -> list[dict]:
    labels = {
        "processing": "پرداخت یا تحویل نیمه‌تمام",
        "crediting": "ثبت شارژ نیمه‌تمام",
        "renewal_review": "نتیجهٔ تمدید از صفر نیازمند بررسی پنل است",
        "reverting": "برگشت وجه نیمه‌تمام",
    }
    _tehran = timezone(timedelta(hours=3, minutes=30))
    rows = []
    for oid, o in sorted(orders.items(), key=lambda pair: int(pair[1].get("created_at") or 0), reverse=True):
        if o.get("status") not in labels and not (o.get("status") == "approved" and o.get("spent_topup_review_reason")):
            continue
        created = int(o.get("created_at") or 0)
        rows.append({
            "id": str(oid), "user_id": o.get("user_id"), "type": o.get("type"),
            "total_toman": int(o.get("total_toman") or 0),
            "reason": o.get("spent_topup_review_reason") or o.get("review_reason") or labels[o["status"]],
            "pay_method": str(o.get("pay_method") or ""),
            "tx_hash": str(o.get("tx_hash") or o.get("tx_key") or ""),
            "time_text": _fmt_jalali_dt(datetime.fromtimestamp(created, _tehran)) if created else "-",
        })
    return rows


def admin_sales_totals(orders: dict, settings: dict, resellers: dict) -> dict[str, int]:
    result = {"user_total_toman": 0, "reseller_total_toman": 0,
              "user_approved_count": 0, "reseller_approved_count": 0}
    sales_since = int(settings.get("sales_reset_at") or 0)
    count_since = int(settings.get("approved_reset_at") or 0)
    for order in orders.values():
        if order.get("status") not in ("approved", "reverting") or order.get("type") in ("topup", "trial", "gift"):
            continue
        is_reseller = (str(order.get("user_id") or "") in resellers
                       or str(order.get("type") or "").startswith("reseller_"))
        prefix = "reseller" if is_reseller else "user"
        created = int(order.get("created_at") or 0)
        if created >= sales_since:
            result[f"{prefix}_total_toman"] += int(order.get("total_toman") or 0)
        if created >= count_since:
            result[f"{prefix}_approved_count"] += 1
    return result


def admin_sales_report(directory: Path, settings: dict) -> tuple[dict[str, int], list[dict]]:
    """Report the current bot and the reseller branches stored beneath it."""
    directory = directory.resolve()
    rows = []

    def visit(current: Path, depth: int) -> dict[str, int]:
        orders = load_json(current / "orders.json")
        resellers = load_json(current / "resellers.json")
        totals = admin_sales_totals(orders, settings, resellers)
        local_users = load_json(current / "users.json")
        rows_by_owner = {}
        orders_by_owner = {}
        for key, order in orders.items():
            owner = str(order.get("user_id") or "")
            if owner in resellers or str(order.get("type") or "").startswith("reseller_"):
                orders_by_owner.setdefault(owner, {})[key] = order
        for owner in sorted(resellers.keys() | orders_by_owner.keys()):
            if not owner.isascii() or not owner.isdecimal():
                continue
            own_orders = orders_by_owner.get(owner, {})
            counts = admin_sales_totals(own_orders, settings, {owner: resellers.get(owner, {})})
            row = {
                "user_id": owner, "username": str(local_users.get(owner, {}).get("username") or ""),
                "depth": depth, "dedicated": False,
                "total_toman": counts["reseller_total_toman"],
                "approved_count": counts["reseller_approved_count"],
            }
            rows_by_owner[owner] = row
        children = current / "tenants"
        if children.is_dir() and not children.is_symlink():
            for child in sorted(children.iterdir()):
                owner = child.name
                if not owner.isascii() or not owner.isdecimal() or child.is_symlink() or not child.is_dir():
                    continue
                env = load_env_file(child / ".env")
                parent = env.get("PARENT_DIR")
                if not parent or Path(parent).resolve() != current or env.get("TENANT_OWNER_ID") != owner:
                    continue
                row = rows_by_owner.get(owner)
                if row is None:
                    row = {"user_id": owner, "username": "", "depth": depth, "total_toman": 0, "approved_count": 0}
                    rows_by_owner[owner] = row
                row["dedicated"] = True

        for owner, row in rows_by_owner.items():
            rows.append(row)
            if row["dedicated"]:
                child = visit(children / owner, depth + 1)
                child_sales = child["user_total_toman"] + child["reseller_total_toman"]
                child_count = child["user_approved_count"] + child["reseller_approved_count"]
                row["branch_total_toman"] = child_sales
                row["branch_approved_count"] = child_count
                totals["reseller_total_toman"] += child_sales
                totals["reseller_approved_count"] += child_count
        return totals

    return visit(directory, 0), rows


def show_admin_panel(token: str, chat_id: int, env: dict[str, str], message_id: int | None = None) -> None:
    cfg = get_settings(env)
    orders = load_json(ORDERS_PATH)
    users = load_json(USERS_PATH)
    coupons = load_json(COUPONS_PATH)
    pending = sum(1 for o in orders.values() if o.get("status") == "pending")
    approved = [o for o in orders.values() if o.get("status") == "approved"]
    bot_subs = len({o.get("panel_username") for o in approved if o.get("panel_username")})
    totals, _ = admin_sales_report(DATA_DIR, cfg)
    total_tmn = totals["user_total_toman"] + totals["reseller_total_toman"]
    approved_cnt = totals["user_approved_count"] + totals["reseller_approved_count"]
    # Display only: the sales totals count from the last reset (if any),
    # so say so — otherwise "فروش کل" looks like today's sales.
    _tehran = timezone(timedelta(hours=3, minutes=30))
    _sales_reset = int(cfg.get("sales_reset_at") or 0)
    _appr_reset = int(cfg.get("approved_reset_at") or 0)
    sales_period = ("از " + _fmt_jalali_date(datetime.fromtimestamp(_sales_reset, _tehran))
                    if _sales_reset else "از ابتدای کار ربات")
    appr_period = ("از " + _fmt_jalali_date(datetime.fromtimestamp(_appr_reset, _tehran))
                   if _appr_reset else "از ابتدای کار ربات")
    tenant = is_tenant_bot(env)
    if tenant:
        up_bal = get_upstream_balance(env)
        up_s = f"{fmt_rial(up_bal)}" if up_bal is not None else "-"
        sales_s = f"{fmt_rial(get_sales_wallet_balance(_safe_int(env.get('TENANT_OWNER_ID'), 0)))}"
        panel_stats_s = f"📦 اشتراک‌های ساخته‌شده در این ربات: <b>{bot_subs:,}</b> اشتراک | 💼 موجودی بالادستی شما: <b>{up_s}</b> | 💵 موجودی کیف فروش شما: <b>{sales_s}</b>"
    else:
        try:
            sys_info = panel_request(env, "/api/system")
            panel_stats_s = f"📦 اشتراک‌های ساخته‌شده در این ربات: <b>{bot_subs:,}</b> | 🟢 فعال پنل: <b>{int(sys_info.get('active_users', 0)):,}</b> | 🌐 آنلاین: <b>{int(sys_info.get('online_users', 0)):,}</b>"
        except Exception:
            panel_stats_s = f"📦 اشتراک‌های ساخته‌شده در این ربات: <b>{bot_subs:,}</b>"
    try:
        rate = get_usdt_toman_rate()
        rate_s = f"{fmt_rial(rate)}"
    except Exception:
        rate_s = "خطا"
    trial_s = f"فعال ({cfg['trial_gb']}GB / {cfg['trial_hours']}h / هر {cfg['trial_cooldown_days']} روز)" if cfg.get("trial_enabled", True) else "غیرفعال"
    gift_s = f"فعال ({cfg['gift_count']} برنده / {cfg['gift_gb']}GB / {cfg['gift_days']} روز / ساعت {cfg['gift_hour']} تهران / فاصله {cfg['gift_cooldown_days']} روز)" if cfg.get("gift_enabled", False) else "غیرفعال"
    fj_s = f"فعال ({cfg['force_join_channel']})" if cfg.get("force_join_enabled") else "غیرفعال"
    cm_map = {"all": "فوری برای همه + بررسی بعدی", "trusted": "فوری فقط مشتریان قدیمی", "off": "تایید دستی"}
    cm_s = cm_map.get(str(cfg.get("card_instant_mode", "all")), "فوری برای همه + بررسی بعدی")
    maint_s = "🔴 فعال (فروش متوقف)" if cfg.get("maintenance_mode") else "🟢 غیرفعال"
    bkp_s = f"فعال (هر {cfg['backup_interval_hours']}h)" if cfg.get("backup_enabled", True) else "غیرفعال"
    bkp_tok_s = "تنظیم‌شده" if str(cfg.get("backup_bot_token") or "").strip() else "ربات اصلی"
    panel_info_line = "" if tenant else (
        f"• بکاپ خودکار: <code>{bkp_s}</code> | ارسال به: <code>{bkp_tok_s}</code>\n"
        f"• پنل: <code>{html.escape(str(cfg['panel_url']))}</code> (یوزر: <code>{html.escape(str(cfg['panel_user']))}</code> | گروه پنل: <code>{cfg['group_id']}</code>)\n"
        "💡 <i>آیدی گروه پنل مشخص می‌کند کاربران جدید عضو کدام گروه PasarGuard شوند (در پنل‌های تک‌گروهه همان 1 است).</i>\n"
    )
    if is_demo_mode(env):
        d_users = random.randint(420, 1850)
        d_coupons = random.randint(4, 18)
        d_active = random.randint(180, 640)
        d_pending = random.randint(1, 9)
        d_approved = random.randint(310, 1290)
        d_total = random.randint(45, 290) * 1_000_000
        d_rate = random.randint(82000, 96000)
        txt = (
            "🧪 <b>پنل مدیریت ربات فروش (حالت تست و نمایشی)</b>\n"
            "⚠️ <i>این ربات در حالت تست تبلیغاتی است؛ ارقام به‌صورت تصادفی نمایش داده می‌شوند و بخش‌های تغییر تنظیمات غیرفعال هستند.</i>\n\n"
            f"👥 کل کاربران: <b>{d_users:,}</b> | 🎟 کدهای تخفیف: <b>{d_coupons}</b>\n"
            f"🌐 ساب‌های پنل: <b>{d_users + 120:,}</b> (فعال: <b>{d_active}</b>)\n"
            f"⏳ سفارش‌های در انتظار: <b>{d_pending}</b> | ✅ تاییدشده: <b>{d_approved:,}</b>\n"
            f"💰 فروش کل: <b>{fmt_rial(d_total)}</b>\n"
            f"💵 نرخ لحظه‌ای تتر: <code>{fmt_rial(d_rate)}</code>\n\n"
            "⚙️ <b>تنظیمات فعلی (نمونه نمایشی):</b>\n"
            f"• قیمت پایه هر گیگ: <code>{random.choice([12000, 15000, 18000]) * 10:,}</code> ریال\n"
            "• سود ماهانه زیر 100GB: <code>2.0٪</code> | 100GB+: <code>1.0٪</code>\n"
            "• تخفیف تمدید: <code>10٪</code> | کمپین همگانی: <code>5٪</code> | رفرال: <code>20٪</code>\n"
            "• تست رایگان: <code>فعال (1GB / 24h)</code> | قفل کانال: <code>غیرفعال (حالت تست)</code>\n"
            "• حالت کارت‌به‌کارت: <code>فوری برای همه</code> | بکاپ خودکار: <code>غیرفعال در حالت تست</code>\n"
            "• پنل متصل: <code>https://demo-panel.example.com:8443</code> <i>(غیرفعال در حالت تست)</i>\n"
            "• کارت و ولت: <code>6037-99**-****-1234</code> / <code>0xDEMO...TEST</code> <i>(نمایشی)</i>\n\n"
            "🔒 <i>تغییر متغیرها و تنظیمات حساس در نسخه نمایشی غیرفعال است.</i>"
        )
    else:
        txt = (
            "👑 <b>پنل مدیریت ربات فروش</b>\n\n"
            f"👥 کل کاربران: <b>{len(users)}</b> | 🎟 کدهای تخفیف: <b>{len(coupons)}</b>\n"
            f"{panel_stats_s}\n"
            f"⏳ سفارش‌های در انتظار (الان): <b>{pending}</b> | ✅ سفارش‌های تاییدشده {appr_period}: <b>{approved_cnt}</b>\n"
            f"💰 فروش کل {sales_period}: <b>{fmt_rial(total_tmn)}</b>\n"
            f"💵 نرخ لحظه‌ای تتر: <code>{rate_s}</code>\n\n"
            "⚙️ <b>تنظیمات فعلی:</b>\n"
            f"• قیمت پایه هر گیگ: <code>{int(cfg['base_price_per_gb']) * 10:,}</code> ریال\n"
            f"• سود ماهانه زیر {cfg['bulk_threshold_gb']}GB: <code>{cfg['pct_under_threshold']}٪</code> | {cfg['bulk_threshold_gb']}GB+: <code>{cfg['pct_over_threshold']}٪</code>\n"
            f"• تخفیف تمدید: <code>{cfg['renew_discount_pct']}٪</code> | کمپین همگانی: <code>{cfg['global_discount_pct']}٪</code> | رفرال: <code>{cfg['referral_reward_pct']}٪</code>\n"
            f"• تست رایگان: <code>{trial_s}</code>\n"
            f"• قرعه‌کشی روزانه: <code>{gift_s}</code>\n"
            f"• قفل کانال: <code>{html.escape(fj_s)}</code> | سقف سفارش در انتظار: <code>{cfg['max_pending_orders']}</code>\n"
            f"• حالت کارت‌به‌کارت: <code>{cm_s}</code> | حالت تعمیر: <code>{maint_s}</code> | هشدار معوق: <code>{cfg['pending_alert_minutes']}m</code>\n"
            f"• نمایندگی: هر گیگ <code>{int(cfg['reseller_price_per_gb']):,}</code> ت | کف <code>{cfg['reseller_min_gb']}</code> GB | سقف تک‌اکانت <code>{cfg['reseller_max_gb_per_acc']}</code> GB | سقف اعتبار <code>{cfg.get('reseller_max_months', 3) or 'نامحدود'}</code> ماه\n"
            f"• بسته‌های حجم: کاربر <code>{', '.join(str(x) for x in _clean_gb_options(cfg.get('gb_options_user')))}</code> | نماینده عادی <code>{', '.join(str(x) for x in _clean_gb_options(cfg.get('gb_options_reseller')))}</code> | نماینده اختصاصی <code>{', '.join(str(x) for x in _clean_gb_options(cfg.get('gb_options_reseller_dedicated')))}</code>\n"
            f"• یادآور تمدید: <code>{cfg['reminder_days']} روز</code> مانده یا زیر <code>{cfg['reminder_pct']}٪</code> حجم\n"
            f"• کارت: <code>{html.escape(str(cfg['card_number']))}</code> ({html.escape(str(cfg['card_owner']))})\n"
            f"• تتر BEP20: <code>{html.escape(str(cfg['usdt_bep20']))}</code>\n"
            f"{panel_info_line}\n"
            "برای تغییر هر مورد روی دکمهٔ مربوطه بزنید:"
        )
    kb_rows = [
        [{"text": "📊 گزارش پلکانی فروش نماینده‌ها", "callback_data": "adm_sales_tree"}],
        [{"text": "🔎 بررسی مالی سفارش‌های نیمه‌تمام", "callback_data": "adm_finance_review"}],
        [{"text": "⏳ سفارش‌های در انتظار", "callback_data": "adm_pending_orders"}, {"text": "💳 فاکتورهای باز", "callback_data": "adm_open_quotes"}],
        [{"text": "🚫 برگشت سفارش تاییدشده", "callback_data": "adm_revert"}, {"text": "🧾 فعالیت ادمین‌ها", "callback_data": "adm_activity"}],
        [{"text": "💵 قیمت هر گیگ", "callback_data": "adm_set:base_price_per_gb"}, {"text": "🎯 آستانه عمده", "callback_data": "adm_set:bulk_threshold_gb"}],
        [{"text": "📉 سود زیر آستانه (٪)", "callback_data": "adm_set:pct_under_threshold"}, {"text": "📈 سود بالای آستانه (٪)", "callback_data": "adm_set:pct_over_threshold"}],
        [{"text": "🎁 تخفیف تمدید (٪)", "callback_data": "adm_set:renew_discount_pct"}, {"text": "🏷 تخفیف همگانی (٪)", "callback_data": "adm_set:global_discount_pct"}],
        [{"text": "🤝 پاداش رفرال (٪)", "callback_data": "adm_set:referral_reward_pct"}, {"text": "🛡 سقف سفارش در انتظار", "callback_data": "adm_set:max_pending_orders"}],
        [{"text": "🎁 روشن/خاموش تست", "callback_data": "adm_toggle_trial"}, {"text": "📦 حجم تست (GB)", "callback_data": "adm_set:trial_gb"}],
        [{"text": "⏱ مدت تست (ساعت)", "callback_data": "adm_set:trial_hours"}, {"text": "📆 فاصله تست (روز)", "callback_data": "adm_set:trial_cooldown_days"}],
        [{"text": "🎲 قرعه‌کشی هدیه الان", "callback_data": "adm_gift_draw"}, {"text": "🎁 روشن/خاموش قرعه‌کشی", "callback_data": "adm_toggle_gift"}],
        [{"text": "👥 تعداد برنده (روزانه)", "callback_data": "adm_set:gift_count"}, {"text": "📦 حجم هدیه (GB)", "callback_data": "adm_set:gift_gb"}],
        [{"text": "⏳ اعتبار هدیه (روز)", "callback_data": "adm_set:gift_days"}, {"text": "🕛 ساعت قرعه‌کشی", "callback_data": "adm_set:gift_hour"}],
        [{"text": "📆 فاصله برنده‌شدن مجدد (روز)", "callback_data": "adm_set:gift_cooldown_days"}],
        [{"text": "⏳ روز یادآور انقضا", "callback_data": "adm_set:reminder_days"}, {"text": "📉 درصد حجم یادآور", "callback_data": "adm_set:reminder_pct"}],
        [{"text": "📢 روشن/خاموش قفل کانال", "callback_data": "adm_toggle_force_join"}, {"text": "📢 آیدی کانال قفل", "callback_data": "adm_set:force_join_channel"}],
        [{"text": "💳 تغییر شماره کارت", "callback_data": "adm_set:card_number"}, {"text": "👤 تغییر صاحب کارت", "callback_data": "adm_set:card_owner"}],
        [{"text": "🪙 آدرس تتر BEP20", "callback_data": "adm_set:usdt_bep20"}, {"text": "🎟 مدیریت کد تخفیف", "callback_data": "adm_coupons"}],
    ]
    if not tenant:
        kb_rows.extend([
            [{"text": "🌐 آدرس پنل", "callback_data": "adm_set:panel_url"}, {"text": "👤 یوزر پنل", "callback_data": "adm_set:panel_user"}],
            [{"text": "🔑 رمز پنل", "callback_data": "adm_set:panel_pass"}, {"text": "👥 آیدی گروه پنل", "callback_data": "adm_set:group_id"}],
        ])
    kb_rows.extend([
        [{"text": "🔍 مدیریت کاربر", "callback_data": "adm_find_user"}, {"text": "👛 شارژ دستی کیف‌پول", "callback_data": "adm_wallet"}],
        [{"text": "💼 مدیریت نمایندگان", "callback_data": "adm_resellers"}, {"text": "💵 قیمت گیگ نماینده", "callback_data": "adm_set:reseller_price_per_gb"}],
        [{"text": "📦 حداقل گیگ نمایندگی", "callback_data": "adm_set:reseller_min_gb"}, {"text": "🎯 سقف گیگ اکانت نماینده", "callback_data": "adm_set:reseller_max_gb_per_acc"}],
        [{"text": "📦 بسته‌های کاربر (ربات مادر)", "callback_data": "adm_set:gb_options_user"}, {"text": "📦 بسته‌های نماینده عادی", "callback_data": "adm_set:gb_options_reseller"}],
        [{"text": "📦 بسته‌های نماینده اختصاصی", "callback_data": "adm_set:gb_options_reseller_dedicated"}],
        [{"text": "📢 پیام همگانی", "callback_data": "adm_broadcast"}],
    ])
    if not tenant:
        kb_rows.extend([
            [{"text": "🗓 سقف ماه اعتبار نماینده", "callback_data": "adm_set:reseller_max_months"}],
            [{"text": "🗄 بکاپ فوری", "callback_data": "adm_backup"}, {"text": "♻️ بازیابی بکاپ (Restore)", "callback_data": "adm_restore"}],
            [{"text": "🔄 آپدیت ربات از گیت‌هاب", "callback_data": "adm_update_bot"}, {"text": "🗄 روشن/خاموش بکاپ", "callback_data": "adm_toggle_backup"}],
            [{"text": "⏱ بازه بکاپ (ساعت)", "callback_data": "adm_set:backup_interval_hours"}, {"text": "🤖 توکن ربات بکاپ", "callback_data": "adm_set:backup_bot_token"}],
            [{"text": "🆔 آیدی مقصد بکاپ", "callback_data": "adm_set:backup_chat_id"}],
        ])
    kb_rows.extend([
        [{"text": "⚡ حالت کارت‌به‌کارت", "callback_data": "adm_cycle_card_mode"}],
        [{"text": "🏅 حداقل خرید مشتری قدیمی", "callback_data": "adm_set:trusted_min_orders"}],
        [{"text": "🛠 روشن/خاموش تعمیر", "callback_data": "adm_toggle_maint"}, {"text": "📝 متن پیام تعمیر", "callback_data": "adm_set:maintenance_msg"}],
        [{"text": "⏰ هشدار سفارش معوق", "callback_data": "adm_set:pending_alert_minutes"}],
        [{"text": f"🎛 حالت منو: { {'both': 'کیبورد + شیشه‌ای', 'inline': 'فقط شیشه‌ای', 'keyboard': 'فقط کیبوردی'}.get(get_user_menu_mode(0, env), 'فقط شیشه‌ای') }", "callback_data": "menu_mode"}],
    ])
    kb_rows.append([{"text": "🔄 بروزرسانی پنل", "callback_data": "adm_refresh"}])
    kb_rows.append([{"text": "🏠 بازگشت به منوی اصلی", "callback_data": "home_back"}])
    kb = {"inline_keyboard": kb_rows}
    if message_id is not None:
        edit_message(token, chat_id, message_id, txt, reply_markup=kb)
    else:
        send_message(token, chat_id, txt, reply_markup=kb)


def renewal_preview(user: dict, gb: int, months: int | float, *, breakdown: bool = False) -> str:
    """Preview of a renewal. Every renewal starts from scratch now (the
    "add to remaining" mode is gone), so the preview always shows the new
    period only and notes that the previous volume/time do not carry over."""
    now = int(time.time())
    tz = timezone(timedelta(hours=3, minutes=30))
    date = lambda ts: _fmt_jalali_dt(datetime.fromtimestamp(ts, tz))
    days = int(round(float(months) * 30))
    return (f"📦 حجم دورهٔ جدید: {gb} گیگابایت\n"
            f"⏳ اعتبار دورهٔ جدید: {days} روز از زمان تمدید\n"
            f"📅 انقضای جدید: {date(now + days * 86400)}\n"
            "ماندهٔ حجم و اعتبار دورهٔ قبلی به دورهٔ جدید منتقل نمی‌شود.")


def show_invoice(
    token: str,
    chat_id: int,
    gb: int,
    months: int,
    message_id: int | None = None,
    env: dict[str, str] | None = None,
    target_username: str = "",
    coupon_code: str = "",
    coupon_pct: float = 0.0,
    inv_id: str | None = None,
    is_traffic: bool = False,
) -> None:
    # Traffic is priced as a plain 1-month volume purchase (no surcharge,
    # no renew discount); the expiry never changes and the invoice stores
    # months=0 with kind="traffic" so the pay/receipt flows create a
    # "traffic" order instead of a renew/buy order.
    is_renew = bool(target_username) and not is_traffic
    if inv_id and not is_traffic:
        # Re-showing a stored invoice (coupon, alias, quantity): derive the
        # kind from the stored invoice so a traffic invoice is never
        # re-rendered as a renewal.
        if (get_invoice(inv_id) or {}).get("kind") == "traffic":
            is_traffic = True
            is_renew = False
    coupon_allowed = can_use_coupon(chat_id, env)
    if not coupon_allowed:
        coupon_code, coupon_pct = "", 0.0
    qty = 1 if is_renew or is_traffic or not inv_id else int((get_invoice(inv_id) or {}).get("qty", 1))
    price_months = 1 if is_traffic else months
    p = calc_price(gb, price_months, env=env, is_renew=is_renew, coupon_pct=coupon_pct, user_id=chat_id,
                   renew_username=target_username if is_renew else "")
    if not inv_id:
        proof = chat_renew_link_proofs.get(chat_id)
        link_proof = proof[1] if proof and proof[0] == target_username and proof[2] > time.monotonic() else ""
        # The payable USDT amount is made unique once, here, and stored on
        # the invoice — the pay handler reuses this stored amount, never a
        # fresh calc_price value, so the user pays exactly what they see.
        quoted_usdt = unique_usdt_amount(max(0.01, float(p["usdt_amount"]))) if p["usdt_amount"] is not None else None
        inv_id = save_invoice({
            "gb": gb,
            "user_id": chat_id,
            "qty": 1,
            "months": 0 if is_traffic else months,
            "kind": "traffic" if is_traffic else ("renew" if is_renew else "buy"),
            "target_username": target_username,
            "renew_link_proof": link_proof,
            "coupon_code": coupon_code,
            "coupon_pct": coupon_pct,
            "usdt_amount": quoted_usdt,
        })
    else:
        inv_old = get_invoice(inv_id) or {}
        quoted_usdt = inv_old.get("usdt_amount")
        if quoted_usdt is None and p["usdt_amount"] is not None:
            # Old invoice created before the unique amount existed (or the
            # rate was down then): fix a unique amount now and store it so
            # the pay handler and the invoice text agree.
            quoted_usdt = unique_usdt_amount(max(0.01, float(p["usdt_amount"])))
            update_invoice(inv_id, {"usdt_amount": quoted_usdt})
    p["usdt_amount"] = quoted_usdt
    invoice = get_invoice(inv_id) or {}
    default_alias = get_default_purchase_alias(chat_id) if not is_renew and not is_traffic else ""
    if not is_renew and not is_traffic and "subscription_alias" not in invoice:
        text = "🏷 <b>نام سرویس چه باشد؟</b>"
        choices = [
            {"text": "خودکار", "callback_data": f"purchase_auto:{inv_id}"},
            {"text": "دلخواه", "callback_data": f"purchase_alias:{inv_id}"},
        ]
        rows = [[{"text": default_alias, "callback_data": f"purchase_saved:{inv_id}"}], choices] if default_alias else [choices]
        keyboard = {"inline_keyboard": rows}
        if message_id is None:
            send_message(token, chat_id, text, reply_markup=keyboard)
        else:
            edit_message(token, chat_id, message_id, text, reply_markup=keyboard)
        return
    purchase_alias = invoice.get("subscription_alias") or ""
    if is_traffic:
        title = f"📦 <b>پیش‌فاکتور خرید ترافیک ({html.escape(target_username)})</b>"
        plan_lines = f"📦 حجم اضافه: <b>{gb} گیگابایت</b>\n"
        try:
            traf_user = panel_request(env, f"/api/user/{urllib.parse.quote(target_username, safe='')}")
            plan_lines = html.escape(traffic_preview(traf_user, gb)) + "\n"
        except Exception:
            pass
        plan_lines += "📅 تاریخ انقضا بدون تغییر می‌ماند.\n"
    else:
        title = f"🔄 <b>پیش‌فاکتور تمدید ({html.escape(target_username)})</b>" if is_renew else "🧾 <b>پیش‌فاکتور اشتراک جدید</b>"
        plan_lines = f"📦 حجم: <b>{gb} گیگابایت</b>\n⏳ مدت اعتبار: <b>{months:g} ماه</b> ({int(round(float(months) * 30))} روز)\n"
    if is_renew:
        preview_user = None
        try:
            proof = str((get_invoice(inv_id) or {}).get("renew_link_proof") or "")
            if can_renew_subscription(env, chat_id, target_username, proof):
                preview_user = panel_request(env, f"/api/user/{urllib.parse.quote(target_username, safe='')}")
        except Exception:
            pass
        snapshot = chat_renew_link_proofs.get(chat_id)
        if preview_user is None and snapshot and snapshot[0] == target_username and snapshot[2] > time.monotonic():
            preview_user = snapshot[3]
            title += "\nبر اساس آخرین استعلام این لینک:"
        if preview_user is not None:
            plan_lines = html.escape(renewal_preview(preview_user, gb, months, breakdown=True)) + "\n"
        else:
            title += "\nاطلاعات فعلی اشتراک در دسترس نیست. لینک ساب را دوباره وارد کنید."
    if not is_renew and not is_traffic and purchase_alias:
        plan_lines += f"🏷 نام این سرویس: <b>{html.escape(purchase_alias)}</b>\n"
    disc_lines = []
    if is_renew and p["discount_pct"] > 0:
        disc_lines.append(f"🎁 تخفیف تمدید: <b>{p['discount_pct']}٪</b>")
    if p["global_discount_pct"] > 0:
        disc_lines.append(f"🏷 تخفیف ویژه کمپین: <b>{p['global_discount_pct']}٪</b>")
    if coupon_code and p["coupon_pct"] > 0:
        disc_lines.append(f"🎟 کد تخفیف <code>{html.escape(coupon_code)}</code>: <b>{p['coupon_pct']}٪</b>")
    disc_block = ""
    if disc_lines:
        disc_block = "\n".join(disc_lines) + f"\n💸 جمع قبل از تخفیف: <s>{p['raw_total_toman'] * 10:,}</s> ریال\n"
    prefix = "traf" if is_traffic else ("ren" if is_renew else "buy")
    duration_fee = "" if p["is_reseller_rate"] or is_traffic else (
        f"📈 سود ماهانه (افزایش مدت): <b>{p['surcharge_pct']}٪</b> (هر گیگ: <code>{p['per_gb'] * 10:,}</code> ریال)\n"
    )
    txt = (
        f"{title}\n\n"
        f"{plan_lines}"
        f"{duration_fee}"
        f"{disc_block}"
    )
    total = p["total_toman"] * qty
    bal = get_wallet_balance(chat_id)
    if qty > 1:
        txt += (
            f"\nتعداد اشتراک: <b>{qty}</b>\n"
            f"قیمت هر اشتراک: <b>{fmt_rial(p['total_toman'])}</b>\n"
            f"مبلغ قابل پرداخت: <b>{fmt_rial(total)}</b>\n"
            f"موجودی کیف پول: <b>{fmt_rial(bal)}</b>\n"
        )
        if bal < total:
            txt += f"کسری کیف پول: <b>{fmt_rial(total - bal)}</b>\n"
        txt += "پرداخت گروهی از کیف پول انجام می‌شود."
    else:
        rate_line = (
            f"💵 نرخ لحظه‌ای تتر: <code>{p['usdt_rate'] * 10:,}</code> ریال\n\n"
            if p["usdt_rate"] else "💵 نرخ لحظه‌ای تتر در حال حاضر در دسترس نیست؛ پرداخت تتر فعلاً ممکن نیست.\n\n"
        )
        usdt_line = (
            f"🪙 <b>مبلغ قابل پرداخت (تتر BEP20):</b> <code>{p['usdt_amount']:.6f}</code> USDT\n\n"
            if p["usdt_amount"] is not None else ""
        )
        txt += (
            rate_line
            + f"💳 <b>مبلغ قابل پرداخت (ریال):</b> <code>{total * 10:,}</code> ریال\n"
            + usdt_line
            + "روش پرداخت را انتخاب کنید:"
        )
    pay_rows = []
    if bal >= total:
        pay_rows.append([{"text": f"👛 پرداخت آنی از کیف پول (موجودی: {fmt_rial(bal)})", "callback_data": f"pay:wallet:{inv_id}", "style": "success"}])
    elif qty > 1:
        pay_rows.append([{"text": "➕ شارژ کیف پول", "callback_data": "wallet_topup"}])
    if not is_renew and not is_traffic:
        pay_rows.append([
            {"text": f"{n} عدد", "callback_data": f"shopqty:{inv_id}:{n}"}
            for n in (1, 2, 5, 10, 20)
        ])
    if qty == 1:
        card_lbl = "💳 پرداخت کارت‌به‌کارت (فعال‌سازی آنی)" if is_card_instant_eligible(env or {}, chat_id) else "💳 پرداخت کارت‌به‌کارت"
        pay_rows.append([{"text": card_lbl, "callback_data": f"pay:card:{inv_id}", "style": "primary"}])
        if p["usdt_amount"] is not None:
            pay_rows.append([{"text": "🪙 پرداخت تتر (BEP20 - تایید خودکار)", "callback_data": f"pay:usdt:{inv_id}", "style": "success"}])
        if coupon_allowed:
            pay_rows.append([{"text": "🎟 اعمال کد تخفیف", "callback_data": f"coupon:{inv_id}"}])
    if is_traffic:
        pay_rows.append([{"text": "🔙 تغییر حجم", "callback_data": f"traf_pick:{target_username}"}, {"text": "🏠 بازگشت به منوی اصلی", "callback_data": "home_back"}])
    else:
        pay_rows.append([{"text": "🔙 تغییر مدت", "callback_data": f"{prefix}_gb:{gb}"}, {"text": "🏠 بازگشت به منوی اصلی", "callback_data": "home_back"}])
    kb = {"inline_keyboard": pay_rows}
    if message_id is not None:
        edit_message(token, chat_id, message_id, txt, reply_markup=kb)
    else:
        send_message(token, chat_id, txt, reply_markup=kb)


def extract_tx_key(m: dict) -> str:
    txt = (m.get("text") or m.get("caption") or "").strip()
    if not txt:
        return ""
    match = re.search(r"0x[a-fA-F0-9]{64}", txt)
    if match:
        return match.group(0).lower()
    cleaned = re.sub(r"\s+", " ", txt)
    if len(cleaned) >= 8 and re.search(r"[0-9a-zA-Z]{6,}", cleaned):
        return cleaned.lower()
    return ""


def grant_referral_reward(token: str, env: dict[str, str], buyer_id: int) -> None:
    uid = str(buyer_id)
    with users_file_lock(USERS_PATH):
        users = load_json(USERS_PATH)
        u = users.get(uid)
        if not u or u.get("referral_rewarded") or not u.get("referred_by"):
            return
        ref_id = int(u["referred_by"])
        u["referral_rewarded"] = True
        ref_key = str(ref_id)
        if ref_key in users:
            users[ref_key]["referrals_count"] = int(users[ref_key].get("referrals_count", 0)) + 1
        save_json(USERS_PATH, users)

    cfg = get_settings(env)
    pct = float(cfg.get("referral_reward_pct", 20.0))
    if pct <= 0:
        return
    code = f"REF{secrets.token_hex(3).upper()}"
    create_coupon(code, pct, max_uses=1, owner_uid=ref_id)
    try:
        send_message(
            token,
            ref_id,
            f"🎉 <b>پاداش دعوت دوستان!</b>\n\n"
            f"یکی از دوستان شما با لینک دعوتتان خرید کرد.\n"
            f"🎁 کد تخفیف اختصاصی <b>{int(pct) if pct == int(pct) else pct}٪</b> برای شما:\n"
            f"<code>{code}</code>\n\n"
            "می‌توانید این کد را در پیش‌فاکتور خرید یا تمدید بعدی اعمال کنید.",
            env=env,
            user_id=ref_id,
        )
    except Exception as e:
        log.warning("Failed to notify referrer %s: %s", ref_id, e)


def is_card_instant_eligible(env: dict[str, str], user_id: int, exclude_order_id: str = "",
                             *, orders: dict | None = None) -> bool:
    user = load_json(USERS_PATH).get(str(user_id), {})
    if user.get("card_manual_review") or _safe_int(user.get("fake_count"), 0) > 0:
        return False
    cfg = get_settings(env)
    mode = str(cfg.get("card_instant_mode", "all"))
    if mode not in ("all", "trusted"):
        return False
    if orders is None:
        orders = load_json(ORDERS_PATH)
    own_orders = [order for key, order in orders.items()
                  if key != exclude_order_id and str(order.get("user_id")) == str(user_id)]
    if any(order.get("audit_status") in ("pending_review", "rejecting_topup", "fake") for order in own_orders):
        return False
    if mode == "all":
        return True
    return sum(order.get("status") == "approved" and order.get("type") != "trial"
               and order.get("audit_status") != "fake" for order in own_orders) >= max(1, int(cfg.get("trusted_min_orders", 1)))


def has_used_instant_topup(orders: dict, user_id: int) -> bool:
    return any(
        str(order.get("user_id")) == str(user_id)
        and order.get("type") == "topup"
        and order.get("audit_status") in ("pending_review", "verified", "rejecting_topup", "fake")
        for order in orders.values()
    )


def wallet_topup_message(amount: int, balance: int) -> str:
    greeting = random.choice((
        "از اعتماد شما سپاسگزاریم. شارژ کیف پولتان با موفقیت انجام شد.",
        "کاربر گرامی، مبلغ شارژ به کیف پول شما اضافه شد. از همراهی‌تان متشکریم.",
        "شارژ کیف پول شما با موفقیت ثبت شد. خوشحالیم که همراه ما هستید.",
        "اعتبار کیف پول شما افزایش یافت. از اینکه ما را انتخاب کردید سپاسگزاریم.",
        "مبلغ شارژ در کیف پول شما ثبت شد. از همراهی شما قدردانی می‌کنیم.",
    ))
    return f"{greeting}\nمبلغ شارژ {fmt_rial(amount)} | موجودی فعلی {fmt_rial(balance)}"


def credit_delayed_usdt_renewal(token: str, env: dict[str, str], order_id: str) -> str:
    with orders_lock:
        orders = load_json(ORDERS_PATH)
        order = orders[order_id]
        if order.get("status") != "processing" or order.get("pay_method") not in ("usdt", "usdt_miniapp"):
            raise RuntimeError("پرداخت تتر قابل ثبت مجدد نیست")
        order.update(type="topup", gb=0, months=0, delayed_renewal=True)
        save_json(ORDERS_PATH, orders)
    return fulfill_approved_order(token, env, order_id, order)


def fulfill_approved_order(token: str, env: dict[str, str], order_id: str, order: dict) -> str:
    if order.get("type") == "topup":
        amt = int(order["total_toman"])
        with orders_lock:
            orders = load_json(ORDERS_PATH)
            if orders[order_id]["status"] != "processing":
                raise RuntimeError("Order is not processing")
            orders[order_id]["status"] = "crediting"
            save_json(ORDERS_PATH, orders)
        _, new_bal = adjust_wallet_balance(
            order["user_id"], amt, note=f"شارژ کیف پول #{order_id}",
            operation_id=f"topup-credit:{order_id}")
        credited_at = int(time.time())
        rev_owner = get_revenue_owner_uid(env)
        if rev_owner and str(order["user_id"]) != str(rev_owner):
            get_sales_wallet_balance(rev_owner, initialize=True)
            add_sales_wallet_balance(rev_owner, amt, note=f"شارژ کاربر/زیردست {order['user_id']} (#{order_id})", exclude_order_id=order_id)
        with orders_lock:
            orders = load_json(ORDERS_PATH)
            orders[order_id]["status"] = "approved"
            orders[order_id]["credited_at"] = credited_at
            orders[order_id]["credited_revenue_owner"] = (
                rev_owner if rev_owner and str(order["user_id"]) != str(rev_owner) else 0
            )
            # S3: the sales-wallet revenue step for this top-up is done
            # (credited above, or not applicable when there is no revenue
            # owner / the buyer is the owner). recover_crediting_topups
            # relies on this marker for normally fulfilled orders.
            orders[order_id]["revenue_done"] = True
            save_json(ORDERS_PATH, orders)
        try:
            send_message(
                token,
                order["user_id"],
                wallet_topup_message(amt, new_bal),
                env=env,
                user_id=order["user_id"],
            )
        except Exception:
            pass
        return f"wallet+{amt}"

    target = order.get("target_username")
    if target and not can_renew_subscription(env, order["user_id"], target, str(order.get("renew_link_proof") or "")):
        raise ValueError("مالکیت اشتراک برای تمدید تأیید نشد")
    coupon_code = order.get("coupon_code", "")
    coupon_ref = order.get("coupon_ref") or order_id
    if not reserve_coupon(coupon_code, order["user_id"], coupon_ref, float(order.get("coupon_pct") or 0)):
        raise RuntimeError("ظرفیت کد تخفیف تکمیل شده یا درصد آن تغییر کرده است")
    panel_base = get_panel_config(env)["panel_url"].rstrip("/")
    order_gb = int(order.get("gb") or 0)
    upstream_rates = []
    ok_up, err_up = charge_upstream_chain(DATA_DIR, order_gb, rates=upstream_rates)
    if not ok_up:
        finish_coupon(coupon_code, order["user_id"], coupon_ref, used=False)
        raise RuntimeError(err_up)
    try:
        if order.get("type") == "traffic" and order.get("target_username"):
            u = add_traffic_to_panel_user(env, order["target_username"], order["gb"],
                                          actor=str(order.get("username") or order.get("tg_username") or ""))
            full_sub = normalize_sub_url(env, u.get("subscription_url") or "")
            uname = u["username"]
            new_gb = round((u.get("data_limit") or 0) / (1024**3), 2)
            caption = (
                f"✅ <b>ترافیک به اشتراک شما اضافه شد!</b>\n\n"
                f"🆔 نام کاربری: <code>{html.escape(uname)}</code>\n"
                f"📦 حجم اضافه‌شده: <b>+{order['gb']} گیگابایت</b>\n"
                f"📦 حجم کل جدید: <b>{new_gb} گیگابایت</b>\n"
                f"📅 انقضا بدون تغییر\n\n"
                f"🔗 <b>لینک سابسکریپشن:</b>\n<code>{html.escape(full_sub)}</code>"
            )
        elif order.get("type") == "renew" and order.get("target_username"):
            u = renew_panel_user(env, order["target_username"], order["gb"], order["months"],
                                 actor=str(order.get("username") or order.get("tg_username") or ""))
            full_sub = normalize_sub_url(env, u.get("subscription_url") or "")
            uname = u["username"]
            new_gb = round((u.get("data_limit") or 0) / (1024**3), 2)
            caption = (
                f"✅ <b>اشتراک شما تمدید شد!</b>\n\n"
                f"🆔 نام کاربری: <code>{html.escape(uname)}</code>\n"
                f"📦 حجم جدید کل: <b>{new_gb} گیگابایت</b>\n"
                f"⏳ مدت اضافه شده: <b>+{order['months']} ماه</b>\n\n"
                f"🔗 <b>لینک سابسکریپشن:</b>\n<code>{html.escape(full_sub)}</code>"
            )
        else:
            brand = str(order.get("subscription_alias") or "")
            u = create_panel_user(env, order_id, order["user_id"], order["gb"], order["months"], order["pay_method"],
                                  name_candidates=branded_panel_names(brand))
            full_sub = normalize_sub_url(env, u.get("subscription_url") or "", is_trial=(order.get("type") == "trial"))
            uname = u["username"]
            caption = (
                f"🎉 <b>اشتراک شما آماده است!</b>\n\n"
                f"🆔 نام کاربری: <code>{html.escape(uname)}</code>\n"
                f"📦 حجم: <b>{order['gb']} گیگابایت</b>\n"
                f"⏳ مدت: <b>{order['months']} ماه</b>\n\n"
                f"🔗 <b>لینک سابسکریپشن (برای کپی لمس کنید):</b>\n<code>{html.escape(full_sub)}</code>"
            )
    except FreshRenewalNeedsReview as exc:
        with orders_lock:
            orders = load_json(ORDERS_PATH)
            orders[order_id].update(status="renewal_review", review_reason=str(exc), upstream_rates=upstream_rates)
            save_json(ORDERS_PATH, orders)
        raise
    except RenewalCooldownError:
        refund_upstream_chain(DATA_DIR, order_gb, rates=upstream_rates)
        finish_coupon(coupon_code, order["user_id"], coupon_ref, used=False)
        if order.get("pay_method") == "usdt":
            return credit_delayed_usdt_renewal(token, env, order_id)
        raise
    except Exception:
        refund_upstream_chain(DATA_DIR, order_gb, rates=upstream_rates)
        finish_coupon(coupon_code, order["user_id"], coupon_ref, used=False)
        raise

    rev_owner = get_revenue_owner_uid(env)
    credits_sales = (
        rev_owner > 0
        and order.get("pay_method") in ("card", "usdt", "card_miniapp", "usdt_miniapp")
        and str(order["user_id"]) != str(rev_owner)
    )
    if credits_sales:
        get_sales_wallet_balance(rev_owner, initialize=True)

    with orders_lock:
        orders = load_json(ORDERS_PATH)
        orders[order_id]["status"] = "approved"
        orders[order_id]["upstream_rates"] = upstream_rates
        orders[order_id]["credited_revenue_owner"] = rev_owner if credits_sales else 0
        # A traffic order is not a new subscription: it only adds volume to
        # an existing one, so it must not carry a panel_username, or the
        # services list would show the same sub twice (and a trial sub
        # could be mislabelled, since a traffic order is never a trial).
        if order.get("type") != "traffic":
            orders[order_id]["panel_username"] = uname
        if not target and order.get("subscription_alias"):
            orders[order_id]["subscription_alias"] = uname
        orders[order_id]["sub_url"] = full_sub
        if target and order.get("renew_link_proof") and order.get("type") != "traffic":
            orders[order_id]["renewed_by_link"] = True
        save_json(ORDERS_PATH, orders)

    finish_coupon(coupon_code, order["user_id"], coupon_ref, used=True)

    if credits_sales:
        add_sales_wallet_balance(
            rev_owner,
            int(order.get("total_toman") or 0),
            note=f"فروش مستقیم #{order_id} ({uname})",
            exclude_order_id=order_id,
        )

    send_qr_with_sub(token, order["user_id"], full_sub, caption, env, order["user_id"])
    send_subscription_price(token, order["user_id"], order_id, uname, int(order.get("total_toman") or 0))
    grant_referral_reward(token, env, order["user_id"])
    return uname


def bank_tracking_code(value: str) -> str:
    code = value.strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    return code if re.fullmatch(r"[0-9]{6,25}", code) else ""


def handle_receipt_submission(token: str, env: dict[str, str], m: dict, st: dict) -> None:
    sender = m.get("from") or {}
    user_id = sender.get("id")
    if not user_id:
        log.warning("Receipt submission without a sender; update ignored")
        return
    username = sender.get("username") or "-"
    is_topup = bool(st.get("is_topup"))
    gb = st.get("gb", 0)
    months = st.get("months", 0)
    pay_method = st["pay_method"]
    target_username = st.get("target_username", "")
    coupon_code = st.get("coupon_code", "")
    coupon_pct = float(st.get("coupon_pct", 0.0) or 0.0)
    is_traffic = st.get("kind") == "traffic"
    is_renew = bool(target_username) and not is_traffic
    tx_key = extract_tx_key(m)
    if pay_method == "card":
        tx_key = bank_tracking_code(m.get("text") or m.get("caption") or "")
        document = m.get("document") or {}
        if not m.get("photo") and not str(document.get("mime_type") or "").startswith("image/"):
            user_states[user_id] = st
            send_message(token, m["chat"]["id"], "📎 فقط عکس فیش بانکی را بفرستید. هنوز رسیدی ثبت نشده است.")
            return
    if is_topup:
        try:
            rate = int(st.get("usdt_rate") or get_usdt_toman_rate())
        except Exception:
            rate = 0
        amt_tmn = int(st.get("card_toman") or st["topup_toman"])
        usdt_amount = float(st.get("usdt_amount") or (round(amt_tmn / rate, 2) if rate else 0))
        p = {"total_toman": amt_tmn, "usdt_rate": rate, "usdt_amount": usdt_amount}
    else:
        price_months = 1 if is_traffic else months
        p = calc_price(gb, price_months, env=env, is_renew=is_renew, coupon_pct=coupon_pct, user_id=user_id,
                       renew_username=target_username if is_renew else "")
        if pay_method == "card" and st.get("card_toman"):
            p["total_toman"] = int(st["card_toman"])
        if pay_method == "usdt" and st.get("usdt_amount"):
            p["usdt_amount"] = float(st["usdt_amount"])
            if st.get("quoted_total_toman") is not None:
                p["total_toman"] = int(st["quoted_total_toman"])
                p["usdt_rate"] = int(st["usdt_rate"])
    if pay_method == "usdt":
        if not re.fullmatch(r"0x[a-fA-F0-9]{64}", tx_key or ""):
            user_states[user_id] = st
            send_message(token, m["chat"]["id"], "هش معتبر تراکنش BEP20 را بفرستید.")
            return
        cfg = get_settings(env)
        ok, message, paid_usdt = verify_bsc_usdt_tx(tx_key, cfg["usdt_bep20"], p["usdt_amount"], strict=True)
        if not ok:
            if paid_usdt > 0:
                # Money arrived but the amount does not match: never cancel
                # the invoice automatically; flag it for admin review and
                # keep the payment reference so the admin can reconcile it.
                user_states.pop(user_id, None)
                if st.get("payment_ref"):
                    update_invoice(st["payment_ref"], {"review_reason": message, "review_tx": tx_key})
            else:
                user_states[user_id] = st
            send_message(token, m["chat"]["id"], html.escape(message))
            return
    order_id = secrets.token_hex(4).upper()

    with orders_lock:
        orders = load_json(ORDERS_PATH)
        max_pend = int(get_settings(env).get("max_pending_orders", 2))
        if user_id not in get_admin_ids(env):
            pend_cnt = sum(1 for o in orders.values() if o.get("user_id") == user_id and o.get("status") == "pending")
            if pend_cnt >= max_pend:
                send_message(
                    token,
                    m["chat"]["id"],
                    f"⏳ شما هم‌اکنون <b>{pend_cnt}</b> سفارش در انتظار تایید دارید. لطفاً تا بررسی مدیریت صبر کنید.",
                    env=env,
                    user_id=user_id,
                )
                return
        if tx_key:
            for existing_id, existing in orders.items():
                existing_keys = (existing.get("tx_key"), existing.get("tx_hash"))
                duplicate = any(str(key or "").lower() == tx_key for key in existing_keys)
                blocking_statuses = ("pending", "processing", "approved", "reverting", "reverted", "crediting")
                if duplicate and (pay_method == "usdt" or existing.get("status") in blocking_statuses):
                    send_message(
                        token,
                        m["chat"]["id"],
                        f"❌ این هش تراکنش / کد پیگیری قبلاً در سفارش <code>#{existing_id}</code> ثبت شده و قابل استفادهٔ مجدد نیست.",
                        env=env,
                        user_id=user_id,
                    )
                    return

        payment_ref = st.get("payment_ref")
        if payment_ref:
            invoices = load_json(INVOICES_PATH)
            payment = invoices.get(payment_ref)
            if (not payment or payment.get("paid") or payment.get("cancelled")
                    or time.time() - int(payment.get("ts") or 0) >= PAYMENT_QUOTE_TTL):
                send_message(token, m["chat"]["id"], "فاکتور معتبر نیست؛ اگر پرداخت کرده‌اید به پشتیبانی پیام بدهید.")
                return
            payment["paid"] = True
            save_json(INVOICES_PATH, invoices)

        order = {
            "id": order_id,
            "type": "topup" if is_topup else ("traffic" if is_traffic else ("renew" if is_renew else "buy")),
            "start_fresh": is_renew,
            "subscription_alias": st.get("subscription_alias", "") if not is_renew and not is_topup and not is_traffic else "",
            "target_username": target_username,
            "renew_link_proof": st.get("renew_link_proof", ""),
            "user_id": user_id,
            "tg_username": username,
            "gb": gb,
            "months": 0 if is_traffic else months,
            "pay_method": pay_method,
            "coupon_code": coupon_code,
            "coupon_pct": coupon_pct,
            "tx_key": tx_key,
            "total_toman": p["total_toman"],
            "usdt_amount": p["usdt_amount"],
            "usdt_rate": p["usdt_rate"],
            "status": "processing" if pay_method == "usdt" else "pending",
            "created_at": int(time.time()),
            "panel_username": target_username if is_renew else "",
            "sub_url": "",
        }
        orders[order_id] = order
        save_json(ORDERS_PATH, orders)

    auto_note = ""
    if pay_method == "card":
        with orders_lock:
            orders = load_json(ORDERS_PATH)
            if orders.get(order_id, {}).get("status") != "pending":
                return
            is_trusted = (
                is_card_instant_eligible(env, user_id, order_id, orders=orders)
                and (not is_topup or not has_used_instant_topup(orders, user_id))
            )
            if is_trusted:
                orders[order_id]["status"] = "processing"
                orders[order_id]["audit_status"] = "pending_review"
                save_json(ORDERS_PATH, orders)
        if is_trusted:
            try:
                uname = fulfill_approved_order(token, env, order_id, order)
                type_label = "👛 شارژ کیف پول" if is_topup else (f"📦 خرید ترافیک ({html.escape(target_username)})" if is_traffic else (f"🔄 تمدید (<code>{html.escape(target_username)}</code>)" if is_renew else "🛒 خرید جدید"))
                plan_line = "📦 پلن: <b>شارژ کیف پول</b>\n" if is_topup else (f"📦 پلن: <b>خرید ترافیک {gb} گیگ</b>\n" if is_traffic else f"📦 پلن: <b>{gb} گیگ / {months} ماه</b>\n")
                audit_cap = (
                    f"⚡ <b>فعال‌سازی فوری کارت‌به‌کارت #{order_id} (نیازمند بررسی واریز)</b>\n\n"
                    f"📌 نوع: {type_label}\n"
                    f"👤 کاربر: <code>{user_id}</code> (@{html.escape(username)})\n"
                    f"🆔 اکانت: <code>{html.escape(uname)}</code>\n"
                    f"{plan_line}"
                    f"💵 مبلغ یکتای واریزی: <b>{fmt_rial(p['total_toman'])}</b>"
                )
                audit_kb = {
                    "inline_keyboard": [[
                        {"text": "✅ واریز تایید شد", "callback_data": f"adm_audit_ok:{order_id}"},
                        {"text": "🚫 فیش جعلی (قطع اکانت)", "callback_data": f"adm_audit_fake:{order_id}"},
                    ]]
                }
                for adm_id in get_admin_ids(env):
                    try:
                        if "photo" in m and m["photo"]:
                            tg_api(token, "sendPhoto", {"chat_id": adm_id, "photo": m["photo"][-1]["file_id"], "caption": audit_cap, "parse_mode": "HTML", "reply_markup": audit_kb})
                        elif "document" in m:
                            tg_api(token, "sendDocument", {"chat_id": adm_id, "document": m["document"]["file_id"], "caption": audit_cap, "parse_mode": "HTML", "reply_markup": audit_kb})
                        else:
                            send_message(token, adm_id, f"{audit_cap}\n\n📝 کد پیگیری:\n<code>{html.escape(m.get('text') or '')}</code>", reply_markup=audit_kb)
                    except Exception:
                        pass
                return
            except Exception as e:
                with orders_lock:
                    orders = load_json(ORDERS_PATH)
                    cur_ord = orders.get(order_id, {})
                    cur_st = cur_ord.get("status")
                    if cur_st != "processing":
                        log.exception("Order %s failed after leaving processing (status=%s)", order_id, cur_st)
                        if cur_st in ("crediting", "renewal_review") and cur_ord.get("audit_status") == "pending_review":
                            # Wallet was credited or panel was reset; still send audit alert so receipt is not orphaned.
                            audit_cap = (
                                f"⚡ <b>فعال‌سازی فوری کارت‌به‌کارت #{order_id} (نیازمند بررسی واریز — {html.escape(str(cur_st))})</b>\n\n"
                                f"👤 کاربر: <code>{user_id}</code> (@{html.escape(username)})\n"
                                f"💵 مبلغ یکتای واریزی: <b>{fmt_rial(p['total_toman'])}</b>\n"
                                f"⚠️ خطا در تکمیل خودکار: {html.escape(str(e))}"
                            )
                            audit_kb = {
                                "inline_keyboard": [[
                                    {"text": "✅ واریز تایید شد", "callback_data": f"adm_audit_ok:{order_id}"},
                                    {"text": "🚫 فیش جعلی (قطع اکانت)", "callback_data": f"adm_audit_fake:{order_id}"},
                                ]]
                            }
                            for adm_id in get_admin_ids(env):
                                try:
                                    if "photo" in m and m["photo"]:
                                        tg_api(token, "sendPhoto", {"chat_id": adm_id, "photo": m["photo"][-1]["file_id"], "caption": audit_cap, "parse_mode": "HTML", "reply_markup": audit_kb})
                                    elif "document" in m:
                                        tg_api(token, "sendDocument", {"chat_id": adm_id, "document": m["document"]["file_id"], "caption": audit_cap, "parse_mode": "HTML", "reply_markup": audit_kb})
                                    else:
                                        send_message(token, adm_id, audit_cap, reply_markup=audit_kb)
                                except Exception:
                                    pass
                        return
                    orders[order_id]["status"] = "pending"
                    orders[order_id].pop("audit_status", None)
                    save_json(ORDERS_PATH, orders)
                auto_note = f"\n⚠️ خطا در فعال‌سازی فوری: {html.escape(str(e))}"

    if pay_method == "usdt":
        try:
            fulfill_approved_order(token, env, order_id, order)
        except Exception:
            log.exception("Verified USDT order needs review")
            send_message(token, m["chat"]["id"], f"پرداخت سفارش #{order_id} تأیید شد و تحویل آن نیازمند بررسی پشتیبانی است.")
        return

    send_message(
        token,
        m["chat"]["id"],
        f"✅ رسید سفارش <code>#{order_id}</code> دریافت شد و برای تایید مدیریت ارسال گردید.\n"
        "بلافاصله پس از تایید، نتیجه و لینک اشتراک برای شما ارسال می‌شود.",
        env=env,
        user_id=user_id,
    )

    method_label = "💳 کارت‌به‌کارت" if pay_method == "card" else "🪙 تتر (BEP20)"
    if is_topup:
        type_label = "👛 شارژ کیف پول"
    elif is_renew:
        type_label = f"🔄 تمدید (<code>{html.escape(target_username)}</code>)"
    else:
        type_label = "🛒 خرید جدید"
    coupon_info = f"\n🎟 کد تخفیف: <code>{html.escape(coupon_code)}</code> ({coupon_pct}٪)" if coupon_code else ""
    plan_line = f"📦 پلن: <b>شارژ کیف پول</b>\n" if is_topup else f"📦 پلن: <b>{gb} گیگ / {months} ماه</b>\n"
    admin_caption = (
        f"🆕 <b>سفارش جدید</b>\nکد سفارش <code>\u2066#{order_id}\u2069</code>\n\n"
        f"📌 نوع: {type_label}\n"
        f"👤 کاربر: <code>{user_id}</code> (@{html.escape(username)})\n"
        f"{plan_line}"
        f"💰 روش: {method_label}\n"
        f"💵 مبلغ: <b>{fmt_rial(p['total_toman'])}</b>" + (f" (<code>{p['usdt_amount']} USDT</code>)" if p.get("usdt_amount") else "") + f"{coupon_info}{auto_note}"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": "✅ تایید و ساخت خودکار", "callback_data": f"adm_ok:{order_id}", "style": "success"},
                {"text": "❌ رد سفارش", "callback_data": f"adm_no:{order_id}", "style": "danger"},
            ],
            [
                {"text": "🚫 لغو سفارش", "callback_data": f"adm_cancel:{order_id}"},
            ],
        ]
    }
    for adm_id in get_admin_ids(env):
        try:
            if "photo" in m and m["photo"]:
                tg_api(
                    token,
                    "sendPhoto",
                    {
                        "chat_id": adm_id,
                        "photo": m["photo"][-1]["file_id"],
                        "caption": admin_caption,
                        "parse_mode": "HTML",
                        "reply_markup": kb,
                    },
                )
            elif "document" in m:
                tg_api(
                    token,
                    "sendDocument",
                    {
                        "chat_id": adm_id,
                        "document": m["document"]["file_id"],
                        "caption": admin_caption,
                        "parse_mode": "HTML",
                        "reply_markup": kb,
                    },
                )
            else:
                txt_receipt = html.escape(m.get("text") or "")
                send_message(token, adm_id, f"{admin_caption}\n\n📝 پیام/کد پیگیری:\n<code>{txt_receipt}</code>", reply_markup=kb)
        except Exception as e:
            log.warning("Failed to notify admin %s: %s", adm_id, e)


def pending_chat_receipts(user_id: int) -> dict:
    with orders_lock:
        invoices = load_json(INVOICES_PATH)
    cutoff = time.time() - PAYMENT_QUOTE_TTL
    return {
        key: quote for key, quote in invoices.items()
        if str(quote.get("user_id")) == str(user_id)
        and isinstance(quote.get("receipt_state"), dict)
        and not quote.get("paid") and not quote.get("cancelled")
        and int(quote.get("ts") or 0) > cutoff
    }


def show_receipt_requests(token: str, chat_id: int, user_id: int, page: int = 0, ref: str = "") -> None:
    requests = pending_chat_receipts(user_id)
    if ref and ref not in requests:
        quote = get_invoice(ref)
        if quote and str(quote.get("user_id")) == str(user_id) and quote.get("paid"):
            send_message(token, chat_id, "✅ رسید این پرداخت قبلاً ثبت شده است.")
            return
    if not requests or (ref and ref not in requests):
        send_message(token, chat_id, "درخواست پرداخت قابل ارسال پیدا نشد. اگر قبلاً واریز کرده‌اید، دوباره پرداخت نکنید و به پشتیبانی پیام بدهید.")
        return
    if ref or len(requests) == 1:
        key = ref or next(iter(requests))
        quote = requests[key]
        state = {**quote["receipt_state"], "step": "await_receipt", "payment_ref": key,
                 "pay_method": quote["method"], "card_toman": quote.get("card_toman", 0)}
        user_states[user_id] = state
        if quote["method"] == "card":
            amount = f"{fmt_rial(quote['card_toman'])}"
            instruction = "عکس رسید (مبلغ و کد پیگیری خوانا باشد) را در همین چت بفرستید."
        else:
            amount = f"{state['usdt_amount']:.6f} USDT"
            instruction = "هش تراکنش تتر را همینجا بفرستید."
        send_message(
            token, chat_id,
            f"📎 <b>ارسال رسید پرداخت</b>\n\n"
            f"شمارهٔ فاکتور: <code>#{key[-8:]}</code>\n"
            f"مبلغ: <b>{amount}</b>\n\n"
            f"{instruction}\n"
            "مهلت ارسال رسید: ۲۴ ساعت از زمان صدور فاکتور.\n\n"
            "⚠️ اگر مبلغ را واریز کرده‌اید، فقط رسید را بفرستید و دوباره پرداخت نکنید."
        )
        return

    newest = sorted(requests.items(), key=lambda item: item[1]["ts"], reverse=True)
    page_size = 8
    page = max(0, min(page, (len(newest) - 1) // page_size))
    rows = []
    for key, quote in newest[page * page_size:(page + 1) * page_size]:
        amount = (f"{fmt_rial(quote['card_toman'])}" if quote["method"] == "card"
                  else f"{quote['receipt_state']['usdt_amount']:.6f} USDT")
        rows.append([{"text": f"{amount} · #{key[-8:]}", "callback_data": f"receipt:pick:{key}"}])
    nav = []
    if page:
        nav.append({"text": "قبلی", "callback_data": f"receipt:page:{page - 1}"})
    if (page + 1) * page_size < len(newest):
        nav.append({"text": "بعدی", "callback_data": f"receipt:page:{page + 1}"})
    if nav:
        rows.append(nav)
    send_message(token, chat_id, "📎 مبلغی که واریز کرده‌اید را انتخاب کنید و بعد رسیدش را بفرستید.",
                 reply_markup={"inline_keyboard": rows})


def build_sub_card_keyboard(uname: str, is_trial: bool, auto_renew: bool = False) -> dict:
    """Inline keyboard for one of the user's own subs (chat subs list).
    Trials never get the auto-renew toggle row."""
    rows = [
        [
            {"text": "📊 وضعیت لحظه‌ای", "callback_data": f"sub_status:{uname}"},
            {"text": "📱 QR و لینک", "callback_data": f"sub_qr:{uname}"},
        ],
        [
            {"text": "🔄 تمدید", "callback_data": f"ren_pick:{uname}"},
            {"text": "🔑 تغییر لینک ساب", "callback_data": f"sub_revoke:{uname}"},
        ],
        [{"text": "✏️ نام دلخواه", "callback_data": f"sub_alias:{uname}"}],
    ]
    if not is_trial:
        state = "✅ فعال" if auto_renew else "❌ غیرفعال"
        rows.append([{"text": f"🔄 تمدید خودکار: {state}", "callback_data": f"sub_autorenew:{uname}"}])
    return {"inline_keyboard": rows}


def handle_text(token: str, env: dict[str, str], m: dict) -> None:
    chat_id = m["chat"]["id"]
    user_id = (m.get("from") or {}).get("id")
    if not user_id:
        log.warning("Text message without a sender; update ignored")
        return
    t = m["text"].strip()

    if user_id not in get_admin_ids(env):
        if load_json(USERS_PATH).get(str(user_id), {}).get("silent_block"):
            return
        blk, rem = is_user_blocked(user_id)
        if blk:
            if rem > 0:
                hrs = max(1, (rem + 3599) // 3600)
                send_message(token, chat_id, f"⛔ حساب شما به دلیل ارسال رسید نامعتبر به مدت <b>{hrs} ساعت</b> دیگر مسدود است.")
            else:
                send_message(token, chat_id, "⛔ حساب شما توسط مدیریت مسدود شده است.")
            return

    if t in ("/help", BTN_HELP, "/guide", "❓ راهنما"):
        user_states.pop(user_id, None)
        send_connection_guide(token, chat_id, env, user_id)
        return

    if t == BTN_SEND_RECEIPT:
        show_receipt_requests(token, chat_id, user_id)
        return

    if t in (BTN_WALLET, "/wallet", "👛 کیف پول"):
        user_states.pop(user_id, None)
        if is_tenant_bot(env) and user_id in get_admin_ids(env):
            up_bal = get_upstream_balance(env) or 0
            sales_bal = get_sales_wallet_balance(user_id)
            parent_u = env.get("PARENT_BOT_USERNAME", "")
            rows = [[{"text": "📜 گزارش تراکنش‌های فروش", "callback_data": "sales_ledger"}], [{"text": "🧾 تاریخچه خرید", "callback_data": "my_orders_history"}], [{"text": "🏠 بازگشت به منوی اصلی", "callback_data": "home_back"}]]
            if parent_u:
                rows.insert(0, [{"text": f"➕ شارژ کیف پول بالادستی (@{parent_u})", "url": f"https://t.me/{parent_u}"}])
            send_message(
                token,
                chat_id,
                f"👛 <b>کیف پول‌های شما (نماینده)</b>\n"
                f"🆔 آیدی عددی شما: <code>{user_id}</code>\n\n"
                f"💼 <b>کیف پول بالادستی (خرید از بالادست):</b> <b>{fmt_rial(up_bal)}</b>\n"
                f"💵 <b>کیف پول فروش (واریزی زیردست‌ها و مشتریان):</b> <b>{fmt_rial(sales_bal)}</b>\n\n"
                "• هنگام خرید/تمدید مشتریان و زیردست‌ها، هزینهٔ عمده از <b>کیف پول بالادستی</b> کسر می‌شود.\n"
                "• مبلغی که زیردست‌ها واریز می‌کنند به <b>کیف پول فروش</b> شما اضافه می‌گردد.",
                reply_markup={"inline_keyboard": rows},
            )
            return
        bal = get_wallet_balance(user_id)
        is_adm = user_id in get_admin_ids(env)
        rows = [
            [{"text": "➕ شارژ کیف پول", "callback_data": "wallet_topup"}, {"text": "💸 انتقال موجودی", "callback_data": "wallet_transfer"}],
            [{"text": "📜 گزارش تراکنش‌ها", "callback_data": "wallet_ledger"}, {"text": "🧾 تاریخچه خرید", "callback_data": "my_orders_history"}],
        ]
        extra_sales = ""
        if is_adm:
            sales_bal = get_sales_wallet_balance(user_id)
            extra_sales = f"\n💵 کیف پول درآمد (فروش و شارژ دستی): <b>{fmt_rial(sales_bal)}</b>"
            rows.append([{"text": "📜 گزارش تراکنش‌های درآمد", "callback_data": "sales_ledger"}])
        rows.append([{"text": "🏠 بازگشت به منوی اصلی", "callback_data": "home_back"}])
        kb = {"inline_keyboard": rows}
        send_message(
            token,
            chat_id,
            f"👛 <b>کیف پول شما</b>\n"
            f"🆔 آیدی عددی شما: <code>{user_id}</code>\n"
            f"💰 موجودی فعلی: <b>{fmt_rial(bal)}</b>{extra_sales}",
            reply_markup=kb,
        )
        return

    if t in (BTN_RESELLER, "/reseller", "🤝 پنل نمایندگی"):
        user_states.pop(user_id, None)
        show_reseller_panel(token, chat_id, env, user_id)
        return

    if t in (BTN_SUPPORT, "/support", "👨\u200d💻 پشتیبانی"):
        user_states[user_id] = {"step": "await_support"}
        send_message(
            token,
            chat_id,
            "👨‍💻 <b>پشتیبانی مستقیم</b>\n\nپیام، سوال یا اسکرین‌شات خود را همینجا بفرستید تا مستقیماً برای مدیریت ارسال شود:",
            reply_markup={"inline_keyboard": [
                [{"text": "🎫 تیکت‌های من", "callback_data": "my_tickets"}],
            ]},
            env=env,
            user_id=user_id,
        )
        return

    if t == BTN_MENU_MODE:
        if user_id not in get_admin_ids(env):
            return
        user_states.pop(user_id, None)
        cur = get_user_menu_mode(user_id, env)
        nxt = {"both": "inline", "inline": "keyboard", "keyboard": "both"}.get(cur, "both")
        set_user_menu_mode(user_id, nxt)
        lbl = {"both": "کیبورد + شیشه‌ای", "inline": "فقط شیشه‌ای", "keyboard": "فقط کیبوردی"}[nxt]
        send_message(token, chat_id, f"✅ حالت منوی ربات برای همه کاربران به <b>{lbl}</b> تغییر یافت.", env=env, user_id=user_id)
        if nxt in ("both", "inline"):
            send_message(token, chat_id, home_menu_text(user_id, env), reply_markup=build_home_inline_keyboard(user_id, env))
        return

    if t in ("/app", "/miniapp"):
        miniapp_url = (env.get("MINIAPP_URL") or "").strip()
        if miniapp_url and not is_tenant_bot(env):
            send_message(
                token,
                chat_id,
                "🚀 برای ورود به پنل کاربری پیشرفته روی دکمه زیر بزنید:",
                reply_markup={"inline_keyboard": [[{"text": "🚀 پنل شیشه‌ای پیشرفته (مینی‌اپ)", "web_app": {"url": miniapp_url}, "style": "primary"}]]},
            )
        return

    if t == "/start" or t.startswith("/start ") or t == "/menu":
        user_states.pop(user_id, None)
        mode = get_user_menu_mode(user_id, env)
        demo_hdr = "🧪 <b>نسخه تست و نمایشی تبلیغاتی (Demo)</b>\n<i>ارقام به‌صورت تصادفی نمایش داده می‌شوند و پنل ادمین نیز برای تست باز است.</i>\n\n" if is_demo_mode(env) else ""
        send_message(
            token,
            chat_id,
            f"{demo_hdr}👋 <b>به ربات فروش اشتراک خوش آمدید!</b>\n\n"
            "• خرید و تمدید فوری با حجم و مدت دلخواه\n"
            "• پرداخت کارت‌به‌کارت آنی و تتر خودکار (BEP20)\n"
            "• تست رایگان، کیف پول، معرفی دوستان و پشتیبانی\n\n"
            f"🆔 آیدی عددی شما (برای کپی لمس کنید): <code>{user_id}</code>",
            env=env,
            user_id=user_id,
        )
        if mode in ("both", "inline"):
            send_message(
                token,
                chat_id,
                home_menu_text(user_id, env),
                reply_markup=build_home_inline_keyboard(user_id, env),
            )
        return

    # The trial button label is dynamic (G5: it shows the cooldown), so
    # match any label starting with the trial prefix, not just BTN_TRIAL.
    if t == BTN_TRIAL or t == "/trial" or t.startswith("🎁 تست رایگان"):
        user_states.pop(user_id, None)
        if not check_maintenance(token, env, chat_id, user_id):
            return
        if not check_force_join(token, env, chat_id, user_id):
            return
        cfg = get_settings(env)
        if not cfg.get("trial_enabled", True):
            send_message(token, chat_id, "⛔ بخش تست رایگان در حال حاضر غیرفعال است.", env=env, user_id=user_id)
            return
        cooldown_days = int(cfg.get("trial_cooldown_days", 7))
        cooldown_sec = cooldown_days * 86400
        now = int(time.time())
        with users_file_lock(USERS_PATH):
            users = load_json(USERS_PATH)
            u_rec = users.get(str(user_id), {})
            prev_trial_at = int(u_rec.get("last_trial_at") or (u_rec.get("last_seen", 0) if u_rec.get("trial_used") else 0))
            if prev_trial_at > 0 and (now - prev_trial_at) < cooldown_sec:
                rem_sec = cooldown_sec - (now - prev_trial_at)
                rem_days = rem_sec // 86400
                rem_hours = (rem_sec % 86400) // 3600
                wait_s = f"{rem_days} روز و {rem_hours} ساعت" if rem_days > 0 else f"{max(1, rem_hours)} ساعت"
                send_message(
                    token,
                    chat_id,
                    f"⚠️ شما در {cooldown_days} روز گذشته تست رایگان گرفته‌اید.\n⏳ تا تست بعدی: <b>{wait_s}</b> باقی مانده است.",
                    env=env,
                    user_id=user_id,
                )
                return
            u_rec["trial_used"] = True
            u_rec["last_trial_at"] = now
            users[str(user_id)] = u_rec
            save_json(USERS_PATH, users)
        trial_gb = int(cfg.get("trial_gb", 1))
        trial_hours = int(cfg.get("trial_hours", 24))
        upstream_rates = []
        ok_up, err_up = charge_upstream_chain(DATA_DIR, trial_gb, rates=upstream_rates)
        if not ok_up:
            with users_file_lock(USERS_PATH):
                users = load_json(USERS_PATH)
                if str(user_id) in users:
                    users[str(user_id)]["last_trial_at"] = prev_trial_at
                    if prev_trial_at == 0:
                        users[str(user_id)]["trial_used"] = False
                    save_json(USERS_PATH, users)
            send_message(token, chat_id, err_up, env=env, user_id=user_id)
            return
        try:
            trial_oid = f"TR{secrets.token_hex(3).upper()}"
            u = create_panel_user(
                env,
                trial_oid,
                user_id,
                trial_gb,
                1,
                "trial",
                hours=trial_hours,
                custom_prefix=f"trial_{user_id}",
            )
            full_sub = normalize_sub_url(env, u.get("subscription_url") or "", is_trial=True)
            uname = u["username"]
            with orders_lock:
                orders = load_json(ORDERS_PATH)
                orders[trial_oid] = {
                    "id": trial_oid,
                    "user_id": user_id,
                    "username": (m.get("from") or {}).get("username") or "",
                    "type": "trial",
                    "gb": trial_gb,
                    "months": 0,
                    "total_toman": 0,
                    "usdt_amount": 0,
                    "pay_method": "trial",
                    "status": "approved",
                    "upstream_rates": upstream_rates,
                    "panel_username": uname,
                    "sub_url": full_sub,
                    "created_at": now,
                }
                save_json(ORDERS_PATH, orders)
            caption = (
                f"🎁 <b>اشتراک تست رایگان شما آماده است!</b>\n\n"
                f"🆔 نام کاربری: <code>{html.escape(uname)}</code>\n"
                f"📦 حجم: <b>{trial_gb} گیگابایت</b>\n"
                f"⏳ اعتبار: <b>{trial_hours} ساعت</b>\n\n"
                f"🔗 <b>لینک سابسکریپشن:</b>\n<code>{html.escape(full_sub)}</code>"
            )
            send_qr_with_sub(token, chat_id, full_sub, caption, env, user_id)
        except Exception as e:
            refund_upstream_chain(DATA_DIR, trial_gb, rates=upstream_rates)
            with users_file_lock(USERS_PATH):
                users = load_json(USERS_PATH)
                if str(user_id) in users:
                    users[str(user_id)]["last_trial_at"] = prev_trial_at
                    if prev_trial_at == 0:
                        users[str(user_id)]["trial_used"] = False
                    save_json(USERS_PATH, users)
            send_message(token, chat_id, f"❌ خطا در ساخت تست رایگان: {html.escape(str(e))}", env=env, user_id=user_id)
        return

    if t in (BTN_REFERRAL, "/ref", "🤝 دعوت دوستان"):
        user_states.pop(user_id, None)
        cfg = get_settings(env)
        pct = cfg.get("referral_reward_pct", 20.0)
        bot_u = bot_info_cache.get("username")
        if not bot_u:
            try:
                bot_u = tg_api(token, "getMe", timeout=8).get("result", {}).get("username", "")
                if bot_u:
                    bot_info_cache["username"] = bot_u
            except Exception:
                bot_u = ""
        ref_link = f"https://t.me/{bot_u}?start=ref_{user_id}" if bot_u else "نام کاربری ربات در دسترس نیست"
        with users_file_lock(USERS_PATH):
            cnt = int(load_json(USERS_PATH).get(str(user_id), {}).get("referrals_count", 0))
        send_message(
            token,
            chat_id,
            f"🤝 <b>دعوت از دوستان و دریافت تخفیف</b>\n\n"
            f"لینک دعوت اختصاصی شما را برای دوستانتان بفرستید.\n"
            f"به ازای اولین خرید موفق هر دوست، یک <b>کد تخفیف {int(pct) if float(pct) == int(pct) else pct}٪</b> اختصاصی دریافت می‌کنید!\n\n"
            f"👥 تعداد دعوت‌های موفق شما: <b>{cnt} نفر</b>\n\n"
            f"🔗 <b>لینک دعوت شما:</b>\n<code>{ref_link}</code>",
            env=env,
            user_id=user_id,
        )
        return

    if t in (BTN_WINNERS, "/winners"):
        user_states.pop(user_id, None)
        if user_id not in get_admin_ids(env):
            send_message(token, chat_id, "❌ دسترسی ندارید.", env=env, user_id=user_id)
            return
        send_message(token, chat_id, gift_winners_text(env), env=env, user_id=user_id)
        return

    if t in (BTN_BUY, "/buy", "🛒 خرید اشتراک"):
        user_states.pop(user_id, None)
        if not check_maintenance(token, env, chat_id, user_id):
            return
        if not check_force_join(token, env, chat_id, user_id):
            return
        send_message(token, chat_id, "📦 <b>مرحله ۱:</b> حجم مورد نظر (به گیگابایت) را انتخاب کنید:", reply_markup=build_gb_keyboard("buy", env, user_id))
        return

    if t in (BTN_RENEW, "/renew", "🔄 تمدید اشتراک"):
        user_states.pop(user_id, None)
        if not check_maintenance(token, env, chat_id, user_id):
            return
        if not check_force_join(token, env, chat_id, user_id):
            return
        cfg = get_settings(env)
        disc = 0 if get_reseller(user_id) else float(cfg["renew_discount_pct"])
        discount_label = f" (با {disc:g}٪ تخفیف ویژه)" if disc > 0 else ""
        orders = load_json(ORDERS_PATH)
        my_unames = []
        seen_u = set()
        for o in sorted(orders.values(), key=lambda x: x.get("created_at", 0), reverse=True):
            un = o.get("panel_username")
            if o.get("user_id") == user_id and o.get("status") == "approved" and un and un not in seen_u:
                seen_u.add(un)
                my_unames.append(un)
        buttons = [[{"text": f"🔄 {un}", "callback_data": f"ren_pick:{un}"}] for un in my_unames[:8]]
        buttons.append([{"text": "✏️ وارد کردن لینک سابسکریپشن", "callback_data": "ren_custom"}])
        buttons.append([{"text": "🏠 بازگشت به منوی اصلی", "callback_data": "home_back"}])
        renew_help = (
            "• سرویس‌های خودتان را از لیست پایین انتخاب کنید.\n"
            "• اگر ساب شما قدیمی است یا از جای دیگری آمده، «✏️ وارد کردن لینک سابسکریپشن» را بزنید و لینک کامل آن را بفرستید.\n"
            "لینک را از برنامه‌تان کپی کنید (در Hiddify و V2RayNG از بخش اشتراک‌ها، گزینه‌ی «کپی لینک»)."
        )
        if disc > 0:
            renew_help += (
                f"\nتخفیف {disc:g}٪ تمدید فقط برای سرویس‌هایی است که با همین حساب در همین ربات ساخته شده‌اند؛ "
                "ساب‌های قدیمیِ خارج از ربات شامل تخفیف نمی‌شوند."
            )
        send_message(
            token,
            chat_id,
            f"🔄 <b>تمدید اشتراک{discount_label}</b>\n\n{renew_help}",
            reply_markup={"inline_keyboard": buttons},
        )
        return

    if t in (BTN_TRAFFIC, "/traffic", "📦 خرید ترافیک"):
        user_states.pop(user_id, None)
        if not check_maintenance(token, env, chat_id, user_id):
            return
        if not check_force_join(token, env, chat_id, user_id):
            return
        orders = load_json(ORDERS_PATH)
        my_unames = []
        seen_u = set()
        for o in sorted(orders.values(), key=lambda x: x.get("created_at", 0), reverse=True):
            un = o.get("panel_username")
            if o.get("user_id") == user_id and o.get("status") == "approved" and un and un not in seen_u:
                seen_u.add(un)
                my_unames.append(un)
        buttons = [[{"text": f"📦 {un}", "callback_data": f"traf_pick:{un}"}] for un in my_unames[:8]]
        buttons.append([{"text": "✏️ وارد کردن لینک سابسکریپشن", "callback_data": "traf_custom"}])
        buttons.append([{"text": "🏠 بازگشت به منوی اصلی", "callback_data": "home_back"}])
        traffic_help = (
            "• حجم اضافه به اشتراک فعلی شما اضافه می‌شود؛ تاریخ انقضا هیچ تغییری نمی‌کند.\n"
            "• سرویس‌های خودتان را از لیست پایین انتخاب کنید.\n"
            "• اگر ساب شما قدیمی است یا از جای دیگری آمده، «✏️ وارد کردن لینک سابسکریپشن» را بزنید و لینک کامل آن را بفرستید.\n"
            "لینک را از برنامه‌تان کپی کنید (در Hiddify و V2RayNG از بخش اشتراک‌ها، گزینه‌ی «کپی لینک»)."
        )
        send_message(
            token,
            chat_id,
            f"📦 <b>خرید ترافیک — افزودن حجم به سرویس فعلی</b>\n\n{traffic_help}",
            reply_markup={"inline_keyboard": buttons},
        )
        return

    if t in (BTN_MY_SUBS, "📦 اشتراک‌های من"):
        user_states.pop(user_id, None)
        orders = load_json(ORDERS_PATH)
        mine = [o for o in orders.values() if o.get("user_id") == user_id and o.get("status") == "approved" and o.get("panel_username")]
        if not mine:
            send_message(token, chat_id, "📭 هنوز اشتراک تاییدشده‌ای ندارید.", env=env, user_id=user_id)
            return
        seen_u = set()
        unique_subs = []
        for o in sorted(mine, key=lambda x: x.get("created_at", 0), reverse=True):
            un = o["panel_username"]
            if un not in seen_u:
                seen_u.add(un)
                unique_subs.append(o)
        send_message(token, chat_id, "📦 <b>اشتراک‌های شما:</b>\nبرای مشاهدهٔ وضعیت لحظه‌ای، دریافت QR یا تمدید هر اشتراک روی دکمه‌های زیرش بزنید:", env=env, user_id=user_id)
        aliases = subscription_display_names(user_id, orders)
        for o in unique_subs[:8]:
            uname = o["panel_username"]
            is_tr = o.get("type") == "trial" or (not o.get("type") and str(uname).startswith("trial"))
            sub = normalize_sub_url(env, o.get("sub_url", ""), is_trial=is_tr)
            kb = build_sub_card_keyboard(uname, is_tr, bool(get_auto_renew(uname).get("enabled")))
            alias = aliases.get(uname)
            heading = f"🏷 <b>{html.escape(alias)}</b>\n" if alias else ""
            send_message(
                token,
                chat_id,
                f"{heading}🆔 <code>{html.escape(uname)}</code> ({o['gb']}GB / {o['months']} ماه)\n<code>{html.escape(sub)}</code>",
                reply_markup=kb,
            )
        return

    if t == BTN_CHECK:
        user_states[user_id] = {"step": "await_check"}
        send_message(token, chat_id, "📊 نام کاربری اشتراک (مثلاً <code>u_a1b2c3d4</code>) را بفرستید:", env=env, user_id=user_id)
        return

    if t == BTN_ADMIN and (user_id in get_admin_ids(env) or is_demo_mode(env)):
        user_states.pop(user_id, None)
        show_admin_panel(token, chat_id, env)
        return

    st = user_states.get(user_id)
    if st:
        step = st.get("step")
        if step == "await_renew_user":
            user_states.pop(user_id, None)
            try:
                chat_renew_link_proofs.pop(user_id, None)
                u, proof = validate_renewal_link(env, t)
                uname = u["username"]
                snapshot = {key: u.get(key) for key in ("data_limit", "used_traffic", "expire")}
                chat_renew_link_proofs[user_id] = (uname, proof, time.monotonic() + PAYMENT_QUOTE_TTL, snapshot)
                user_states[user_id] = {"step": "renew_selected", "target_username": uname}
                send_message(
                    token,
                    chat_id,
                    f"✅ اشتراک <code>{html.escape(uname)}</code> پیدا شد.\nحجم تمدید را انتخاب کنید:",
                    reply_markup=build_gb_keyboard("ren", env, user_id),
                )
            except Exception:
                user_states[user_id] = st
                send_message(token, chat_id, "❌ اعتبار لینک اشتراک تأیید نشد. لینک کامل و فعلی را از برنامه‌تان (بخش اشتراک‌ها ← کپی لینک) کپی کنید و دوباره بفرستید:", env=env, user_id=user_id)
            return

        if step == "await_traffic_user":
            user_states.pop(user_id, None)
            try:
                chat_renew_link_proofs.pop(user_id, None)
                u, proof = validate_renewal_link(env, t)
                uname = u["username"]
                validate_panel_user_for_traffic(u)
                snapshot = {key: u.get(key) for key in ("data_limit", "used_traffic", "expire")}
                chat_renew_link_proofs[user_id] = (uname, proof, time.monotonic() + PAYMENT_QUOTE_TTL, snapshot)
                user_states[user_id] = {"step": "traffic_selected", "target_username": uname}
                send_message(
                    token,
                    chat_id,
                    f"✅ اشتراک <code>{html.escape(uname)}</code> پیدا شد.\nحجم اضافه را انتخاب کنید:",
                    reply_markup=build_gb_keyboard("traf", env, user_id),
                )
            except ValueError as e:
                user_states[user_id] = st
                send_message(token, chat_id, f"❌ {e}\nاین سرویس برای افزودن حجم مناسب نیست؛ برای تمدید آن از «♻️ تمدید سرویس» استفاده کنید.", env=env, user_id=user_id)
            except Exception:
                user_states[user_id] = st
                send_message(token, chat_id, "❌ اعتبار لینک اشتراک تأیید نشد. لینک کامل و فعلی را از برنامه‌تان (بخش اشتراک‌ها ← کپی لینک) کپی کنید و دوباره بفرستید:", env=env, user_id=user_id)
            return

        if step == "await_custom_traffic_gb":
            if not t.isdigit() or int(t) < 1 or int(t) > 5000:
                send_message(token, chat_id, "❌ لطفاً یک عدد معتبر بین ۱ تا ۵۰۰۰ بفرستید:", env=env, user_id=user_id)
                return
            gb = int(t)
            ok_lim, msg_lim = check_reseller_gb_limit(env, user_id, gb)
            if not ok_lim:
                send_message(token, chat_id, msg_lim, env=env, user_id=user_id)
                return
            target_username = st.get("target_username", "")
            if not target_username:
                user_states.pop(user_id, None)
                send_message(token, chat_id, "❌ ابتدا سرویس را انتخاب کنید.", env=env, user_id=user_id)
                return
            user_states[user_id] = {"step": "traffic_selected", "target_username": target_username}
            show_invoice(token, chat_id, gb, 0, env=env, target_username=target_username, is_traffic=True)
            return

        if step == "await_custom_gb":
            if not t.isdigit() or int(t) < 1 or int(t) > 10000:
                send_message(token, chat_id, "❌ لطفاً یک عدد معتبر بین ۱ تا ۱۰۰۰۰ بفرستید:", env=env, user_id=user_id)
                return
            gb = int(t)
            ok_lim, msg_lim = check_reseller_gb_limit(env, user_id, gb)
            if not ok_lim:
                send_message(token, chat_id, msg_lim, env=env, user_id=user_id)
                return
            target_username = st.get("target_username", "")
            prefix = "ren" if target_username else "buy"
            user_states[user_id] = {"step": "renew_selected", "target_username": target_username} if target_username else {}
            if not target_username:
                user_states.pop(user_id, None)
            send_message(token, chat_id, "⏳ مدت زمان را انتخاب کنید:", reply_markup=build_month_keyboard(gb, env=env, prefix=prefix, user_id=user_id))
            return

        if step == "await_custom_month":
            if is_tenant_bot(env) or get_reseller(user_id):
                user_states.pop(user_id, None)
                prefix = "ren" if st.get("target_username") else "buy"
                if st.get("target_username"):
                    user_states[user_id] = {"target_username": st["target_username"]}
                send_message(token, chat_id, "یکی از مدت‌های موجود را انتخاب کنید.",
                             reply_markup=build_month_keyboard(st["gb"], env=env, prefix=prefix, user_id=user_id))
                return
            # Custom duration: 1–36 is a month count (as before); 37–720 is
            # a day count, converted to fractional months (days/30) exactly
            # like the MiniApp's custom-days input. 30–36 days are
            # unreachable here because those numbers already mean months.
            if not t.isdigit():
                send_message(token, chat_id, "❌ لطفاً یک عدد معتبر بفرستید: ۱ تا ۳۶ برای ماه، یا ۳۷ تا ۷۲۰ برای روز:", env=env, user_id=user_id)
                return
            try:
                months = custom_duration_months(int(t))
            except ValueError:
                send_message(token, chat_id, "❌ لطفاً یک عدد معتبر بفرستید: ۱ تا ۳۶ برای ماه، یا ۳۷ تا ۷۲۰ برای روز:", env=env, user_id=user_id)
                return
            max_m = get_reseller_max_months(env, user_id)
            if months > max_m:
                send_message(token, chat_id, f"❌ حداکثر مدت مجاز برای نماینده <b>{max_m} ماه</b> است. دوباره بفرستید:", env=env, user_id=user_id)
                return
            gb = st["gb"]
            target_username = st.get("target_username", "")
            user_states.pop(user_id, None)
            show_invoice(token, chat_id, gb, months, env=env, target_username=target_username)
            return

        if step == "await_purchase_alias":
            inv_id = st["inv_id"]
            invoice = get_invoice(inv_id)
            if (not invoice or invoice.get("user_id") != user_id or invoice.get("paid") or invoice.get("target_username")
                    or time.time() - int(invoice.get("ts") or 0) >= PAYMENT_QUOTE_TTL):
                user_states.pop(user_id, None)
                send_message(token, chat_id, "فاکتور قابل تغییر نیست.")
                return
            try:
                alias = normalize_purchase_alias(t)
            except ValueError as error:
                send_message(token, chat_id, html.escape(str(error)))
                return
            new_id = save_invoice({**invoice, "subscription_alias": alias})
            user_states.pop(user_id, None)
            if get_default_purchase_alias(user_id):
                show_invoice(token, chat_id, invoice["gb"], invoice["months"], env=env, inv_id=new_id,
                             coupon_code=invoice.get("coupon_code", ""), coupon_pct=invoice.get("coupon_pct", 0))
                return
            send_message(
                token, chat_id,
                f"🏷 نام انتخاب‌شده <code>{html.escape(alias)}</code> است. برای خریدهای بعدی هم ذخیره شود؟",
                reply_markup={"inline_keyboard": [
                    [{"text": "بله، ذخیره شود", "callback_data": f"purchase_default:{new_id}"}],
                    [{"text": "نه، فقط برای این خرید", "callback_data": f"purchase_once:{new_id}"}],
                ]},
            )
            return

        if step == "await_subscription_alias":
            try:
                alias = set_subscription_alias(user_id, st["username"], "" if t == "-" else t)
            except ValueError as error:
                send_message(token, chat_id, html.escape(str(error)))
                return
            user_states.pop(user_id, None)
            send_message(token, chat_id, f"✅ نام اشتراک ذخیره شد: <b>{html.escape(alias)}</b>" if alias else "✅ نام دلخواه حذف شد.")
            return

        if step == "await_receipt":
            user_states.pop(user_id, None)
            handle_receipt_submission(token, env, m, st)
            return

        if step in ("await_topup_amount", "await_reseller_topup"):
            clean = t.replace(",", "").strip()
            cfg = get_settings(env)
            min_amt = 10000
            if step == "await_reseller_topup":
                min_gb = int(cfg.get("reseller_min_gb", 500))
                ppg = int(cfg.get("reseller_price_per_gb", 5000))
                min_amt = min_gb * ppg
            # The user types Rial; the minimum/maximum are Toman internally.
            max_topup = _safe_int(cfg.get("topup_max_toman"), 10_000_000)
            max_rial = min(2000000000, max_topup * 10) if step == "await_topup_amount" else 2000000000
            if not clean.isdigit() or int(clean) < min_amt * 10 or int(clean) > max_rial:
                send_message(token, chat_id, f"❌ مبلغ باید بین <b>{fmt_rial(min_amt)}</b> تا <b>{fmt_rial(max_rial // 10)}</b> باشد (مثلاً <code>{min_amt * 10}</code>). دوباره بفرستید:", env=env, user_id=user_id)
                return
            user_states.pop(user_id, None)
            amt = rial_to_toman(clean)
            try:
                rate = get_usdt_toman_rate()
            except Exception:
                rate = None
            card_lbl = "💳 شارژ کارت‌به‌کارت"
            rows = [[{"text": card_lbl, "callback_data": f"topup_pay:card:{amt}"}]]
            usdt_note = ""
            if rate:
                usdt_amt = max(0.01, round(amt / rate, 2))
                usdt_note = f" (<code>{usdt_amt} USDT</code>)"
                rows.append([{"text": "🪙 شارژ تتر (BEP20 - تایید خودکار)", "callback_data": f"topup_pay:usdt:{amt}"}])
            kb = {"inline_keyboard": rows}
            send_message(
                token,
                chat_id,
                f"👛 <b>فاکتور شارژ کیف پول</b>\n\n💵 مبلغ: <b>{fmt_rial(amt)}</b>{usdt_note}\nروش پرداخت را انتخاب کنید:",
                reply_markup=kb,
            )
            return

        if step == "await_wallet_transfer":
            parts = t.split()
            if len(parts) != 2 or not parts[1].replace(",", "").isdigit():
                send_message(token, chat_id, "❌ فرمت صحیح:\n<code>@username 500000</code> یا <code>123456789 500000</code>\nدوباره بفرستید:", env=env, user_id=user_id)
                return
            t_uid = resolve_tg_user_id(parts[0])
            if t_uid is None:
                send_message(token, chat_id, "❌ کاربری با این آیدی یا @یوزرنیم در ربات پیدا نشد (طرف مقابل باید حداقل یک بار ربات را استارت زده باشد). دوباره بفرستید:", env=env, user_id=user_id)
                return
            amt = rial_to_toman(parts[1].replace(",", ""))
            if t_uid == user_id or amt < 10000:
                send_message(token, chat_id, "❌ مقصد نباید خودتان باشد و حداقل مبلغ انتقال <b>۱۰۰,۰۰۰ ریال</b> است. دوباره بفرستید:", env=env, user_id=user_id)
                return
            try:
                ok_bal, new_bal, rec_bal = transfer_wallet_balance(user_id, t_uid, amt)
            except ValueError as e:
                send_message(token, chat_id, f"❌ {e}\nدوباره بفرستید:", env=env, user_id=user_id)
                return
            if not ok_bal:
                send_message(token, chat_id, f"❌ موجودی کیف پول کافی نیست (موجودی: <b>{fmt_rial(new_bal)}</b>). مبلغ دیگری بفرستید:", env=env, user_id=user_id)
                return
            user_states.pop(user_id, None)
            send_message(token, chat_id, f"✅ مبلغ <b>{fmt_rial(amt)}</b> به کاربر <code>{t_uid}</code> منتقل شد.\n👛 موجودی فعلی شما: <b>{fmt_rial(new_bal)}</b>", env=env, user_id=user_id)
            try:
                send_message(token, t_uid, f"💸 مبلغ <b>{fmt_rial(amt)}</b> از طرف کاربر <code>{user_id}</code> به کیف پول شما منتقل شد.\n👛 موجودی فعلی: <b>{fmt_rial(rec_bal)}</b>", env=env, user_id=t_uid)
            except Exception:
                pass
            return

        if step == "await_sales_search":
            st = dict(user_states.get(user_id) or {})
            st.pop("step", None)
            st["sales_query"] = t.strip()
            st["sales_page"] = 0
            user_states[user_id] = st
            _render_sales_ledger(token, chat_id, env, user_id)
            return

        if step == "await_revert_order":
            user_states.pop(user_id, None)
            oid = t.strip().upper().lstrip("#")
            orders = load_json(ORDERS_PATH)
            o = orders.get(oid)
            if not o:
                send_message(token, chat_id, f"❌ سفارش با کد <code>#{html.escape(oid)}</code> پیدا نشد. کد را دوباره بفرستید:", env=env, user_id=user_id)
                user_states[user_id] = {"step": "await_revert_order"}
                return
            if o.get("status") != "approved":
                st_lbl = {"pending": "در انتظار", "processing": "در حال پردازش", "rejected": "ردشده", "reverted": "لغوشده", "cancelled": "لغوشده", "refunded": "برگشت وجه"}.get(str(o.get("status")), str(o.get("status")))
                send_message(token, chat_id, f"❌ سفارش <code>#{oid}</code> در وضعیت «{st_lbl}» است؛ فقط سفارش تاییدشده قابل برگشت است.", env=env, user_id=user_id)
                return
            plan = "شارژ کیف پول" if o.get("type") == "topup" else f"{int(o.get('gb') or 0)} گیگ" + (f" / {fmt_order_duration(o.get('months'))}" if o.get("months") else "")
            target = o.get("target_username") or o.get("panel_username") or ""
            target_s = f"\n🆔 اشتراک: <code>{html.escape(str(target))}</code>" if target else ""
            dt = _fmt_jalali_dt(datetime.fromtimestamp(int(o.get("created_at") or 0), timezone.utc) + timedelta(hours=3, minutes=30))
            kb = {"inline_keyboard": [
                [{"text": "✅ برگشت و بازپرداخت", "callback_data": f"adm_revert_confirm:{oid}"}],
                [{"text": "🔙 انصراف", "callback_data": "adm_refresh"}],
            ]}
            send_message(
                token, chat_id,
                f"🚫 <b>برگشت سفارش تاییدشده <code>#{oid}</code></b>\n\n"
                f"👤 کاربر: <code>{o.get('user_id')}</code>\n"
                f"📦 پلن: {plan}{target_s}\n"
                f"💵 مبلغ: <b>{fmt_rial(int(o.get('total_toman') or 0))}</b>\n"
                f"🕐 تاریخ: {dt}\n\n"
                "با تایید، حجم/شارژ برگردانده می‌شود و مبلغ به کیف پول کاربر برمی‌گردد.",
                reply_markup=kb, env=env, user_id=user_id,
            )
            return

        if step == "await_order_search":
            user_states.pop(user_id, None)
            q = t.strip()
            orders = load_json(ORDERS_PATH)
            mine = sorted(
                (o for o in orders.values() if str(o.get("user_id")) == str(user_id) and o.get("type") != "trial"),
                key=lambda x: int(x.get("created_at") or 0),
                reverse=True,
            )
            hits = []
            for o in mine:
                if order_search_matches(o, q):
                    hits.append(o)
            if not hits:
                send_message(token, chat_id, f"🔍 موردی با «{html.escape(q)}» در تاریخچهٔ شما پیدا نشد.", env=env, user_id=user_id)
                return
            lines = [format_order_history_line(o) for o in hits[:15]]
            kb = {"inline_keyboard": [
                [{"text": "🔍 جستجوی دیگر", "callback_data": "my_orders_search"}],
                [{"text": "🧾 تاریخچه کامل", "callback_data": "my_orders_history"}],
            ]}
            send_message(token, chat_id, f"🔍 <b>نتایج جستجو برای «{html.escape(q)}» ({len(hits)} مورد)</b>\n\n" + "\n".join(lines), reply_markup=kb, env=env, user_id=user_id)
            return

        if step == "await_support":
            user_states.pop(user_id, None)
            uname_tg = m["from"].get("username") or "-"
            now = int(time.time())
            # A reply from a ticket thread carries the ticket id: append to
            # THAT ticket (not just the newest one), and reopen it if the
            # user had closed it. Otherwise fall back to the newest ticket.
            chosen_tid = str(st.get("ticket_id") or "")
            with tickets_file_lock():
                tickets = load_json(TICKETS_PATH)
                tk = tickets.get(chosen_tid) if chosen_tid else None
                if tk is not None and int(tk.get("user_id") or 0) != user_id:
                    tk = None
                if tk is None:
                    existing = sorted(
                        (tk for tk in tickets.values() if int(tk.get("user_id") or 0) == user_id),
                        key=lambda x: int(x.get("updated_at") or 0),
                        reverse=True,
                    )
                    tk = existing[0] if existing else None
                if tk is not None:
                    tid = tk["id"]
                    was_closed = tk.get("status") == "closed"
                    tk["username"] = uname_tg
                    tk["status"] = "waiting_admin"
                    tk["updated_at"] = now
                    tk.setdefault("messages", []).append({"sender": "user", "text": t, "ts": now})
                    is_new = False
                else:
                    tid = f"T{secrets.token_hex(3).upper()}"
                    tickets[tid] = {
                        "id": tid, "user_id": user_id, "username": uname_tg,
                        "subject": (t[:60] + "...") if len(t) > 60 else t,
                        "category": "پشتیبانی ربات", "status": "waiting_admin",
                        "created_at": now, "updated_at": now,
                        "messages": [{"sender": "user", "text": t, "ts": now}],
                    }
                    is_new = True
                    was_closed = False
                save_json(TICKETS_PATH, tickets)
            kb = {
                "inline_keyboard": [[
                    {"text": f"↩️ پاسخ به #{tid}", "callback_data": f"adm_tk_reply:{tid}"},
                    {"text": "🔒 بستن تیکت", "callback_data": f"adm_tk_close:{tid}"},
                ]]
            }
            adm_head = "🎫 <b>تیکت پشتیبانی جدید</b>" if is_new else (
                "🎫 <b>پاسخ جدید در تیکت (باز شد)</b>" if was_closed else "🎫 <b>پاسخ جدید در تیکت</b>")
            for adm_id in get_admin_ids(env):
                try:
                    send_message(
                        token,
                        adm_id,
                        f"{adm_head} <code>#{tid}</code>\n👤 کاربر: <code>{user_id}</code> (@{html.escape(uname_tg)})\n\n💬 پیام:\n{html.escape(t)}",
                        reply_markup=kb,
                    )
                except Exception:
                    pass
            send_message(token, chat_id, f"✅ تیکت <code>#{tid}</code> ثبت و برای پشتیبانی ارسال شد. پاسخ از طریق همین ربات و مینی‌اپ نمایش داده می‌شود.", env=env, user_id=user_id)
            return

        if step == "await_tk_reply" and user_id in get_admin_ids(env):
            user_states.pop(user_id, None)
            tid = st.get("ticket_id", "")
            with tickets_file_lock():
                tickets = load_json(TICKETS_PATH)
                tk = tickets.get(tid)
                if not tk:
                    send_message(token, chat_id, "❌ تیکت یافت نشد.", env=env, user_id=user_id)
                    return
                now = int(time.time())
                tk.setdefault("messages", []).append({"sender": "admin", "text": t, "ts": now})
                tk["status"] = "answered"
                tk["updated_at"] = now
                save_json(TICKETS_PATH, tickets)
            t_uid = int(tk["user_id"])
            try:
                tk_kb = {"inline_keyboard": [[{"text": f"↩️ پاسخ به تیکت #{tid}", "callback_data": f"usr_tk_reply:{tid}"}]]}
                send_message(token, t_uid, f"🎫 <b>پاسخ پشتیبانی به تیکت <code>#{tid}</code></b>\n📌 {html.escape(tk['subject'])}\n\n💬 {html.escape(t)}", reply_markup=tk_kb)
            except Exception:
                pass
            send_message(token, chat_id, f"✅ پاسخ تیکت <code>#{tid}</code> ثبت و برای کاربر ارسال شد.", env=env, user_id=user_id)
            return

        if step == "await_admin_reply" and user_id in get_admin_ids(env):
            user_states.pop(user_id, None)
            target_uid = st["target_uid"]
            try:
                send_message(token, target_uid, f"📩 <b>پاسخ پشتیبانی:</b>\n\n{html.escape(t)}", env=env, user_id=target_uid)
                send_message(token, chat_id, f"✅ پاسخ شما به کاربر <code>{target_uid}</code> ارسال شد.", env=env, user_id=user_id)
            except Exception as e:
                send_message(token, chat_id, f"❌ خطا در ارسال پاسخ: {html.escape(str(e))}", env=env, user_id=user_id)
            return

        if step == "await_admin_wallet_user" and user_id in get_admin_ids(env):
            t_uid = resolve_tg_user_id(t)
            if t_uid is None:
                send_message(token, chat_id, "❌ کاربر با این آیدی یا @یوزرنیم پیدا نشد. دوباره بفرستید:", env=env, user_id=user_id)
                return
            user_states.pop(user_id, None)
            show_admin_wallet_user(token, chat_id, env, t_uid)
            return

        if step == "await_admin_wallet_amt" and user_id in get_admin_ids(env):
            t_uid = int(st["target_uid"])
            clean = t.replace(",", "").strip()
            try:
                delta = rial_to_toman(int(clean))
            except Exception:
                send_message(token, chat_id, "❌ فقط یک عدد بفرستید (مثلاً <code>1000000</code> یا <code>-500000</code>). دوباره بفرستید:", env=env, user_id=user_id)
                return
            ok, new_bal = adjust_admin_wallet(env, t_uid, delta, admin_uid=user_id, note="تغییر دستی مدیریت")
            if not ok:
                send_message(token, chat_id, "❌ موجودی کاربر کافی نیست تا این مقدار کسر شود. عدد دیگری بفرستید:", env=env, user_id=user_id)
                return
            user_states.pop(user_id, None)
            send_message(token, chat_id, f"✅ موجودی کاربر <code>{t_uid}</code> به <b>{fmt_rial(new_bal)}</b> تغییر یافت.", env=env, user_id=user_id)
            if delta > 0:
                try:
                    send_message(token, t_uid, wallet_topup_message(delta, new_bal), env=env, user_id=t_uid)
                except Exception:
                    pass
            show_admin_wallet_user(token, chat_id, env, t_uid)
            return

        if step == "await_admin_wallet" and user_id in get_admin_ids(env):
            parts = t.split()
            if len(parts) != 2:
                send_message(token, chat_id, "❌ فرمت صحیح: <code>@username 100000</code> یا <code>USER_ID AMOUNT</code> (دوباره بفرستید):", env=env, user_id=user_id)
                return
            t_uid = resolve_tg_user_id(parts[0])
            if t_uid is None:
                send_message(token, chat_id, "❌ کاربر با این آیدی یا @یوزرنیم پیدا نشد. دوباره بفرستید:", env=env, user_id=user_id)
                return
            try:
                delta = int(parts[1].replace(",", ""))
                ok, new_bal = adjust_admin_wallet(env, t_uid, delta, admin_uid=user_id, note="")
                if not ok:
                    send_message(token, chat_id, "❌ موجودی کاربر کافی نیست تا این مقدار کسر شود. دوباره بفرستید:", env=env, user_id=user_id)
                    return
                user_states.pop(user_id, None)
                send_message(token, chat_id, f"✅ موجودی کاربر <code>{t_uid}</code> به <b>{fmt_rial(new_bal)}</b> تغییر یافت.", env=env, user_id=user_id)
                if delta > 0:
                    try:
                        send_message(token, t_uid, wallet_topup_message(delta, new_bal), env=env, user_id=t_uid)
                    except Exception:
                        pass
            except Exception as e:
                send_message(token, chat_id, f"❌ خطا: {html.escape(str(e))}", env=env, user_id=user_id)
            return

        if step == "await_coupon":
            inv_id = st["inv_id"]
            inv = get_invoice(inv_id)
            if not inv:
                user_states.pop(user_id, None)
                send_message(token, chat_id, "❌ پیش‌فاکتور منقضی شده است، لطفاً دوباره انتخاب کنید.", env=env, user_id=user_id)
                return
            ok, err_msg, pct = validate_coupon(t, user_id)
            if not ok:
                send_message(token, chat_id, f"{err_msg}\nکد دیگری بفرستید:", env=env, user_id=user_id)
                return
            user_states.pop(user_id, None)
            code = t.strip().upper()
            inv = update_invoice(inv_id, {"coupon_code": code, "coupon_pct": pct})
            send_message(token, chat_id, f"✅ کد تخفیف <code>{html.escape(code)}</code> ({pct}٪) اعمال شد!", env=env, user_id=user_id)
            show_invoice(
                token,
                chat_id,
                inv["gb"],
                inv["months"],
                env=env,
                target_username=inv.get("target_username", ""),
                coupon_code=code,
                coupon_pct=pct,
                inv_id=inv_id,
                is_traffic=inv.get("kind") == "traffic",
            )
            return

        if step == "await_personal_coupon" and user_id in get_admin_ids(env):
            parts = t.split()
            try:
                if len(parts) not in (2, 3):
                    raise ValueError("آیدی، درصد و در صورت تمایل کد دلخواه را بفرستید")
                item = create_personal_coupon(int(parts[0]), float(parts[1]), parts[2] if len(parts) == 3 else "")
            except (ValueError, OverflowError) as exc:
                send_message(token, chat_id, html.escape(str(exc)), env=env, user_id=user_id)
                return
            user_states.pop(user_id, None)
            send_message(token, chat_id,
                         f"🎟 کد تک‌مصرف <code>{html.escape(item['code'])}</code> | {item['pct']:g}٪\n"
                         f"مخصوص آیدی <code>{item['owner_uid']}</code>",
                         env=env, user_id=user_id)
            return

        if step == "await_admin_coupon" and user_id in get_admin_ids(env):
            parts = t.split()
            if len(parts) < 2:
                send_message(token, chat_id, "❌ فرمت صحیح: <code>CODE PERCENT [MAX_USES]</code>\nمثلاً: <code>OFF20 20 50</code> (دوباره بفرستید):", env=env, user_id=user_id)
                return
            try:
                code = parts[0].strip().upper()
                if not re.fullmatch(r"[A-Z0-9_-]{2,24}", code):
                    raise ValueError("کد تخفیف باید ۲ تا ۲۴ حرف انگلیسی، عدد، خط تیره یا زیرخط باشد")
                pct = float(parts[1].replace("%", ""))
                max_uses = int(parts[2]) if len(parts) >= 3 else 1
                if pct <= 0 or pct > 90 or max_uses < 1:
                    raise ValueError("درصد باید بین ۱ تا ۹۰ و تعداد حداقل ۱ باشد")
                user_states.pop(user_id, None)
                create_coupon(code, pct, max_uses=max_uses)
                send_message(token, chat_id, f"✅ کد تخفیف <code>{html.escape(code)}</code> ({pct}٪، ظرفیت {max_uses}) ساخته شد.", env=env, user_id=user_id)
                show_admin_panel(token, chat_id, env)
            except Exception as e:
                send_message(token, chat_id, f"❌ خطا: {html.escape(str(e))}", env=env, user_id=user_id)
            return

        if step == "await_broadcast" and user_id in get_admin_ids(env):
            user_states[user_id] = {"step": "confirm_broadcast", "text": m.get("text") or ""}
            users_cnt = len(load_json(USERS_PATH))
            kb = {
                "inline_keyboard": [
                    [
                        {"text": f"✅ ارسال به {users_cnt} کاربر", "callback_data": "adm_broadcast_go"},
                        {"text": "❌ لغو", "callback_data": "adm_broadcast_cancel"},
                    ]
                ]
            }
            send_message(token, chat_id, f"📢 <b>پیش‌نمایش پیام همگانی:</b>\n\n{html.escape(t)}\n\nآیا ارسال شود؟", reply_markup=kb)
            return

        if step == "await_find_user" and user_id in get_admin_ids(env):
            user_states.pop(user_id, None)
            q = t.strip()
            orders = load_json(ORDERS_PATH)
            users = load_json(USERS_PATH)
            target_uid = resolve_tg_user_id(q) if (q.isdigit() or q.startswith("@")) else None
            target_uname = "" if target_uid is not None else q
            if target_uid is None:
                for o in orders.values():
                    if o.get("panel_username") == target_uname:
                        target_uid = o.get("user_id")
                        break
            else:
                for o in sorted(orders.values(), key=lambda x: x.get("created_at", 0), reverse=True):
                    if o.get("user_id") == target_uid and o.get("panel_username"):
                        target_uname = o["panel_username"]
                        break

            lines = [f"🔍 <b>نتیجه جستجو:</b> <code>{html.escape(q)}</code>\n"]
            kb_rows = []
            if target_uid is not None:
                u_rec = users.get(str(target_uid), {})
                u_orders = [o for o in orders.values() if o.get("user_id") == target_uid]
                app_cnt = sum(1 for o in u_orders if o.get("status") == "approved")
                blk, rem = is_user_blocked(target_uid)
                blk_s = f"⛔ مسدود ({max(1, (rem + 3599)//3600)} ساعت مانده)" if (blk and rem > 0) else ("⛔ مسدود دستی" if blk else "🟢 آزاد")
                lines.append(
                    f"👤 تلگرام: <code>{target_uid}</code> (@{html.escape(str(u_rec.get('username') or '-'))})\n"
                    f"👛 کیف پول: <b>{fmt_rial(int(u_rec.get('balance_toman', 0)))}</b> | سفارش موفق: <b>{app_cnt}</b>\n"
                    f"🛡 وضعیت ربات: <b>{blk_s}</b>"
                )
                blk_btn_txt = "🔓 رفع مسدودیت ربات" if blk else "⛔ مسدود در ربات"
                kb_rows.append([
                    {"text": "👛 تغییر کیف پول", "callback_data": f"adm_u_wallet:{target_uid}"},
                    {"text": blk_btn_txt, "callback_data": f"adm_u_botblock:{target_uid}"},
                ])
                kb_rows.append([{"text": "📜 گزارش تراکنش‌ها", "callback_data": f"adm_u_ledger:{target_uid}"}])
            if target_uname:
                try:
                    pu = panel_request(env, f"/api/user/{urllib.parse.quote(target_uname)}")
                    used_gb = round((pu.get("used_traffic") or 0) / (1024**3), 2)
                    lim_gb = round((pu.get("data_limit") or 0) / (1024**3), 2)
                    st_p = pu.get("status", "?")
                    lines.append(
                        f"\n🆔 اکانت پنل: <code>{html.escape(target_uname)}</code>\n"
                        f"• وضعیت: <b>{html.escape(str(st_p))}</b> | مصرف: <b>{used_gb}/{lim_gb} GB</b>"
                    )
                    tog_txt = "⏸ غیرفعال‌سازی" if st_p == "active" else "▶️ فعال‌سازی"
                    kb_rows.append([
                        {"text": "➕ ۵ گیگ هدیه", "callback_data": f"adm_u_addgb:{target_uname}:5"},
                        {"text": "⏳ ۳۰ روز هدیه", "callback_data": f"adm_u_adddays:{target_uname}:30"},
                    ])
                    kb_rows.append([{"text": tog_txt, "callback_data": f"adm_u_toggle:{target_uname}"}])
                except Exception as e:
                    lines.append(f"\n⚠️ اکانت پنل <code>{html.escape(target_uname)}</code> یافت نشد: {html.escape(str(e))}")
            if not kb_rows:
                send_message(token, chat_id, "❌ موردی پیدا نشد. آیدی یا نام کاربری دیگری بفرستید:", env=env, user_id=user_id)
                return
            send_message(token, chat_id, "\n".join(lines), reply_markup={"inline_keyboard": kb_rows}, env=env, user_id=user_id)
            return

        if step == "await_res_subbot_token":
            if not get_reseller(user_id):
                user_states.pop(user_id, None)
                return
            if ":" not in t or len(t.strip()) < 25:
                send_message(token, chat_id, "❌ فرمت توکن صحیح نیست. توکن را از @BotFather بگیرید و دوباره بفرستید:", env=env, user_id=user_id)
                return
            try:
                sub_uname, _ = provision_tenant_bot(env, user_id, t.strip())
                user_states.pop(user_id, None)
                send_message(
                    token,
                    chat_id,
                    f"🎉 <b>ربات اختصاصی شما (@{html.escape(sub_uname)}) راه‌اندازی شد!</b>\n\n"
                    f"• همین الان وارد @{html.escape(sub_uname)} شوید و <code>/start</code> بزنید.\n"
                    "• تمام امکانات <b>👑 پنل ادمین</b> (تغییر قیمت‌ها، شماره کارت، ولت، تست رایگان، کد تخفیف و حتی دادن نمایندگی) برای شما فعال است.\n"
                    "• هزینهٔ عمده هر ساخت/تمدید به‌صورت خودکار از موجودی کیف پول نمایندگی شما کسر می‌شود.",
                    env=env,
                    user_id=user_id,
                )
            except Exception as e:
                send_message(token, chat_id, f"❌ خطا در راه‌اندازی ربات: {html.escape(str(e))}\nتوکن صحیح را دوباره بفرستید:", env=env, user_id=user_id)
            return

        if step == "await_res_bulk":
            if not get_reseller(user_id):
                user_states.pop(user_id, None)
                return
            parts = t.split()
            if len(parts) != 3 or not all(p.isdigit() for p in parts):
                send_message(token, chat_id, "❌ فرمت صحیح: <code>COUNT GB MONTHS</code>\nمثال: <code>5 30 1</code> (دوباره بفرستید):", env=env, user_id=user_id)
                return
            cnt, gb, months = int(parts[0]), int(parts[1]), int(parts[2])
            cfg = get_settings(env)
            max_acc = int(cfg.get("reseller_max_gb_per_acc", 200))
            max_m = get_reseller_max_months(env, user_id)
            if cnt < 1 or cnt > 30 or gb < 1 or months < 1 or months > max_m:
                send_message(token, chat_id, f"❌ تعداد بین ۱ تا ۳۰، حجم از ۱ گیگ و مدت بین ۱ تا {max_m} ماه مجاز است. دوباره بفرستید:", env=env, user_id=user_id)
                return
            if max_acc > 0 and gb > max_acc:
                send_message(token, chat_id, f"❌ حداکثر حجم هر اکانت نماینده <b>{max_acc} گیگابایت</b> است. دوباره بفرستید:", env=env, user_id=user_id)
                return
            user_states.pop(user_id, None)
            ppg = get_reseller_price_per_gb(user_id, env)
            cost = cnt * gb * ppg
            bal = get_wallet_balance(user_id)
            if bal < cost:
                send_message(token, chat_id, f"❌ موجودی کیف پول کافی نیست.\nمبلغ: <b>{fmt_rial(cost)}</b> | موجودی: <b>{fmt_rial(bal)}</b>", env=env, user_id=user_id)
                return
            brand = get_default_purchase_alias(user_id)
            inv_id = save_invoice({"res_bulk": True, "cnt": cnt, "gb": gb, "months": months,
                                   "cost": cost, "subscription_alias": brand})
            brand_line = f"\n• نام سرویس‌ها: <code>{html.escape(batch_purchase_alias(brand, 1, cnt))}</code> …" if brand else ""
            kb = {"inline_keyboard": [[{"text": f"✅ تایید و ساخت {cnt} اکانت ({fmt_rial(cost)})", "callback_data": f"res_do_bulk:{inv_id}"}]]}
            send_message(
                token,
                chat_id,
                f"📦 <b>پیش‌نمایش ساخت گروهی نماینده</b>\n\n"
                f"• تعداد: <b>{cnt} اکانت</b>\n"
                f"• هر اکانت: <b>{gb} گیگ / {months} ماه</b>\n"
                f"• هزینهٔ کل ({fmt_rial(ppg)}/گیگ): <b>{fmt_rial(cost)}</b>\n"
                f"• موجودی فعلی: <b>{fmt_rial(bal)}</b>{brand_line}",
                reply_markup=kb,
            )
            return

        if step == "await_res_username":
            user_states.pop(user_id, None)
            if not get_reseller(user_id):
                return
            gb = int(st["gb"])
            months = int(st["months"])
            custom_u = "" if t in ("-", "خودکار", "auto") else re.sub(r"[^A-Za-z0-9_]", "", t.strip())
            if t not in ("-", "خودکار", "auto") and len(custom_u) < 3:
                send_message(token, chat_id, "❌ نام کاربری باید حداقل ۳ کاراکتر انگلیسی/عدد باشد (یا <code>-</code> بفرستید):", env=env, user_id=user_id)
                user_states[user_id] = st
                return
            ppg = get_reseller_price_per_gb(user_id, env)
            cost = gb * ppg
            bal = get_wallet_balance(user_id)
            if bal < cost:
                send_message(token, chat_id, f"❌ موجودی کیف پول کافی نیست.\nمبلغ: <b>{fmt_rial(cost)}</b> | موجودی: <b>{fmt_rial(bal)}</b>", env=env, user_id=user_id)
                return
            inv_id = save_invoice({"res_single": True, "gb": gb, "months": months, "custom_u": custom_u, "cost": cost})
            u_label = custom_u if custom_u else "تولید خودکار"
            kb = {"inline_keyboard": [[{"text": f"✅ پرداخت از کیف پول و ساخت ({fmt_rial(cost)})", "callback_data": f"res_do_single:{inv_id}"}]]}
            send_message(
                token,
                chat_id,
                f"🧾 <b>تایید ساخت اکانت نماینده</b>\n\n"
                f"🆔 نام کاربری: <code>{html.escape(u_label)}</code>\n"
                f"📦 حجم: <b>{gb} گیگ</b> | ⏳ مدت: <b>{months} ماه</b>\n"
                f"💵 هزینه ({fmt_rial(ppg)}/گیگ): <b>{fmt_rial(cost)}</b>",
                reply_markup=kb,
            )
            return

        if step == "await_res_custom_gb":
            if not get_reseller(user_id):
                user_states.pop(user_id, None)
                return
            if not t.isdigit() or int(t) < 1:
                send_message(token, chat_id, "❌ عدد معتبر وارد کنید:", env=env, user_id=user_id)
                return
            gb = int(t)
            cfg = get_settings(env)
            max_acc = int(cfg.get("reseller_max_gb_per_acc", 200))
            if max_acc > 0 and gb > max_acc:
                send_message(token, chat_id, f"❌ سقف حجم هر اکانت نماینده <b>{max_acc} گیگابایت</b> است. عدد دیگری بفرستید:", env=env, user_id=user_id)
                return
            user_states.pop(user_id, None)
            renew_u = st.get("renew_uname", "")
            max_m = get_reseller_max_months(env, user_id)
            m_btns = [{"text": f"{m} ماهه", "callback_data": f"res_m:{gb}:{m}:{renew_u}"} for m in (1, 2, 3, 6, 12) if m <= max_m]
            rows = [m_btns[i:i+3] for i in range(0, len(m_btns), 3)]
            send_message(token, chat_id, f"⏳ حجم: <b>{gb} گیگ</b>\nمدت زمان را انتخاب کنید:", reply_markup={"inline_keyboard": rows})
            return

        if step == "await_admin_reseller_add" and user_id in get_admin_ids(env):
            parts = t.split()
            if not parts:
                send_message(token, chat_id, "❌ فرمت صحیح: <code>@username [PRICE]</code> یا <code>USER_ID [PRICE]</code> (دوباره بفرستید):", env=env, user_id=user_id)
                return
            t_uid = resolve_tg_user_id(parts[0])
            if t_uid is None:
                send_message(token, chat_id, "❌ کاربر با این آیدی یا @یوزرنیم پیدا نشد. دوباره بفرستید:", env=env, user_id=user_id)
                return
            user_states.pop(user_id, None)
            ppg = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
            set_reseller(t_uid, active=True, price_per_gb=ppg)
            send_message(token, chat_id, f"✅ کاربر <code>{t_uid}</code> به عنوان نماینده فعال شد.", env=env, user_id=user_id)
            try:
                send_message(token, t_uid, "🎉 <b>پنل نمایندگی برای شما فعال شد!</b>\nاز دکمهٔ <b>💼 پنل نمایندگی</b> در منو استفاده کنید.", env=env, user_id=t_uid)
            except Exception:
                pass
            return

        if step == "await_admin_setting" and user_id in get_admin_ids(env):
            user_states.pop(user_id, None)
            key = st["key"]
            if is_tenant_bot(env) and key in TENANT_LOCKED_SETTINGS:
                send_message(token, chat_id, "این تنظیم در ربات مادر مدیریت می‌شود.", env=env, user_id=user_id)
                return
            try:
                if key in ("base_price_per_gb", "bulk_threshold_gb", "trial_gb", "trial_hours", "trial_cooldown_days", "reminder_days", "group_id", "max_pending_orders", "reseller_price_per_gb", "reseller_min_gb", "pending_alert_minutes", "backup_interval_hours", "gift_count", "gift_gb", "gift_days"):
                    val = int(t.replace(",", "").strip())
                    if val <= 0:
                        raise ValueError("باید مثبت باشد")
                    # Price-per-GB keys are typed in Rial, stored in Toman.
                    if key in RIAL_SETTING_KEYS:
                        val = rial_to_toman(val)
                        if val <= 0:
                            raise ValueError("حداقل مبلغ ۱٬۰۰۰ ریال است")
                elif key == "gift_hour":
                    val = int(t.replace(",", "").strip())
                    if val < 0 or val > 23:
                        raise ValueError("باید بین ۰ تا ۲۳ باشد (ساعت تهران)")
                elif key == "gift_cooldown_days":
                    val = int(t.replace(",", "").strip())
                    if val < 0:
                        raise ValueError("نباید منفی باشد (0 یعنی بدون فاصله)")
                elif key == "reseller_max_gb_per_acc":
                    val = int(t.replace(",", "").strip())
                    if val < 0:
                        raise ValueError("نباید منفی باشد (0 برای نامحدود)")
                elif key == "reseller_max_months":
                    val = int(t.replace(",", "").strip())
                    if val < 0 or val > 12:
                        raise ValueError("باید بین 0 تا 12 باشد (0 برای نامحدود)")
                elif key == "reminder_pct":
                    val = int(t.replace("%", "").strip())
                    if val < 1 or val > 90:
                        raise ValueError("باید بین ۱ تا ۹۰ باشد")
                elif key in ("gb_options_user", "gb_options_reseller", "gb_options_reseller_dedicated"):
                    nums = sorted({int(x) for x in re.split(r"[\s,،]+", t.strip()) if x.isdigit() and 1 <= int(x) <= 10000})
                    if not nums:
                        raise ValueError("حداقل یک عدد معتبر بین ۱ تا ۱۰۰۰۰ وارد کنید")
                    val = nums
                elif key in ("pct_under_threshold", "pct_over_threshold", "renew_discount_pct", "global_discount_pct", "referral_reward_pct"):
                    val = float(t.replace("%", "").strip())
                    max_pct = 90 if key in ("renew_discount_pct", "global_discount_pct") else 100
                    if val < 0 or val > max_pct:
                        raise ValueError(f"باید بین ۰ تا {max_pct} باشد")
                elif key == "notice_banner":
                    val = "" if t.strip() in ("", "-") else t.strip()
                else:
                    val = t.strip()
                    if not val:
                        raise ValueError("نباید خالی باشد")
                update_setting(env, key, val)
                shown = fmt_rial(val) if key in RIAL_SETTING_KEYS else html.escape(str(val))
                send_message(token, chat_id, f"✅ پارامتر <code>{key}</code> با موفقیت به <code>{shown}</code> تغییر یافت.", env=env, user_id=user_id)
                show_admin_panel(token, chat_id, env)
            except Exception as e:
                user_states[user_id] = st
                send_message(token, chat_id, f"❌ مقدار نامعتبر: {html.escape(str(e))}\nدوباره بفرستید:", env=env, user_id=user_id)
            return

        if step == "await_check":
            user_states.pop(user_id, None)
            uname = t.strip()
            orders = load_json(ORDERS_PATH)
            owns = owns_subscription(orders, user_id, uname)
            if not owns and user_id not in get_admin_ids(env):
                send_message(token, chat_id, "❌ این نام کاربری متعلق به شما نیست یا پیدا نشد.", env=env, user_id=user_id)
                return
            try:
                u = panel_request(env, f"/api/user/{urllib.parse.quote(uname)}")
                used_gb = round((u.get("used_traffic") or 0) / (1024**3), 2)
                limit_gb = round((u.get("data_limit") or 0) / (1024**3), 2)
                exp = u.get("expire") or "نامحدود"
                send_message(
                    token,
                    chat_id,
                    f"📊 <b>وضعیت اشتراک {html.escape(uname)}</b>\n\n"
                    f"• وضعیت: <b>{html.escape(str(u.get('status')))}</b>\n"
                    f"• مصرف‌شده: <b>{used_gb} GB</b> از <b>{limit_gb} GB</b>\n"
                    f"• انقضا: <code>{html.escape(str(exp))}</code>",
                    env=env,
                    user_id=user_id,
                )
            except Exception as e:
                send_message(token, chat_id, f"❌ خطا در استعلام: {html.escape(str(e))}", env=env, user_id=user_id)
            return

    send_message(token, chat_id, "❌ دستور یافت نشد، از منوی زیر انتخاب کنید:", reply_markup=build_home_inline_keyboard(user_id, env))


def _render_sales_ledger(token: str, chat_id: int, env: dict[str, str], user_id: int, message_id: int | None = None) -> None:
    """The admin sales-wallet ledger with kind filters, search and
    pagination — the chat mirror of the MiniApp admin sales card.
    The view state (filter/query/page) lives in user_states[user_id]."""
    st = user_states.get(user_id) or {}
    kind = str(st.get("sales_filter") or "all")
    query = str(st.get("sales_query") or "")
    page = int(st.get("sales_page") or 0)
    with users_file_lock(USERS_PATH):
        entries = list(load_json(LEDGER_PATH).get(f"sales_{user_id}", []))
    entries = list(reversed(entries))
    if kind != "all":
        entries = [e for e in entries if sales_entry_kind(str(e.get("note", ""))) == kind]
    if query:
        q_low = query.lower()
        q_digits = "".join(ch for ch in query if ch.isdigit())
        kept = []
        for e in entries:
            note = str(e.get("note", ""))
            if q_low and q_low in note.lower():
                kept.append(e)
            elif q_digits and (q_digits in str(abs(int(e.get("delta") or 0))) or q_digits in str(int(e.get("balance") or 0))):
                kept.append(e)
        entries = kept
    per_page = 10
    pages = max(1, (len(entries) + per_page - 1) // per_page)
    page = max(0, min(pages - 1, page))
    st["sales_page"] = page
    user_states[user_id] = st
    kind_labels = {"all": "همه", "sale": "فروش", "topup": "شارژ دستی", "refund": "برگشت", "deduct": "کسر"}
    title = f"📜 <b>گزارش تراکنش‌های کیف فروش شما</b> — {kind_labels.get(kind, kind)}"
    if query:
        title += f" | 🔍 «{html.escape(query)}»"
    title += f" ({len(entries)} مورد، صفحه {page + 1} از {pages}):\n"
    if not entries:
        lines = [title, "📭 با این فیلتر موردی پیدا نشد."]
    else:
        lines = [title]
        for e in entries[page * per_page:(page + 1) * per_page]:
            dt_s = _fmt_jalali_dt(datetime.fromtimestamp(int(e["ts"]), timezone.utc) + timedelta(hours=3, minutes=30))
            d = int(e["delta"])
            direction = f"واریز {fmt_rial(d)}" if d > 0 else f"برداشت {fmt_rial(abs(d))}"
            lines.append(f"• <code>{dt_s}</code> | <b>{direction}</b> | موجودی بعد: <code>{int(e['balance']) * 10:,}</code> ریال | {html.escape(_clear_ledger_note(str(e.get('note', ''))))}")
    filter_row = [
        {"text": ("✅ " if kind == k else "") + lbl, "callback_data": f"sales_ledger_kind:{k}"}
        for k, lbl in kind_labels.items()
    ]
    rows = [filter_row[i:i + 3] for i in range(0, len(filter_row), 3)]
    search_row = [{"text": "🔍 جستجو", "callback_data": "sales_ledger_search"}]
    if query:
        search_row.append({"text": "✖️ حذف جستجو", "callback_data": "sales_ledger_clear"})
    rows.append(search_row)
    nav = []
    if page > 0:
        nav.append({"text": "◀️ قبلی", "callback_data": f"sales_ledger_page:{page - 1}"})
    if page < pages - 1:
        nav.append({"text": "بعدی ▶️", "callback_data": f"sales_ledger_page:{page + 1}"})
    if nav:
        rows.append(nav)
    rows.append([{"text": "🏠 بازگشت به منوی اصلی", "callback_data": "home_back"}])
    kb = {"inline_keyboard": rows}
    if message_id is not None:
        edit_message(token, chat_id, message_id, "\n".join(lines), reply_markup=kb)
    else:
        send_message(token, chat_id, "\n".join(lines), reply_markup=kb, env=env, user_id=user_id)


def handle_callback(token: str, env: dict[str, str], cb: dict) -> None:
    cb_id = cb["id"]
    user_id = cb["from"]["id"]
    data = cb.get("data", "")
    msg = cb.get("message")
    if not msg:
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        return
    chat_id = msg["chat"]["id"]
    msg_id = msg["message_id"]

    if user_id not in get_admin_ids(env):
        if load_json(USERS_PATH).get(str(user_id), {}).get("silent_block"):
            return
        blk, rem = is_user_blocked(user_id)
        if blk:
            txt_b = f"حساب شما تا {max(1, (rem + 3599)//3600)} ساعت دیگر مسدود است" if rem > 0 else "حساب شما توسط مدیریت مسدود است"
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": txt_b, "show_alert": True})
            return

    if data.startswith("receipt:"):
        _, action, value = data.split(":", 2)
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        if action == "pick":
            show_receipt_requests(token, chat_id, user_id, ref=value)
        elif action == "page" and value.isascii() and value.isdecimal():
            show_receipt_requests(token, chat_id, user_id, page=int(value))
        return

    if data == "home_clear_purchase_alias":
        set_default_purchase_alias(user_id, "")
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "نام پیش‌فرض حذف شد."})
        edit_message(token, chat_id, msg_id, home_menu_text(user_id, env), reply_markup=build_home_inline_keyboard(user_id, env))
        return

    if data == "home_back":
        user_states.pop(user_id, None)
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        mode = get_user_menu_mode(user_id, env)
        if mode in ("both", "inline"):
            if cb.get("message", {}).get("text"):
                edit_message(token, chat_id, msg_id, home_menu_text(user_id, env), reply_markup=build_home_inline_keyboard(user_id, env))
            else:
                send_message(token, chat_id, home_menu_text(user_id, env), reply_markup=build_home_inline_keyboard(user_id, env))
        else:
            send_message(token, chat_id, "🏠 <b>منوی اصلی:</b>", env=env, user_id=user_id)
        return

    if data == "menu_mode":
        if user_id not in get_admin_ids(env):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "⛔ این گزینه فقط برای ادمین است.", "show_alert": True})
            return
        cur = get_user_menu_mode(user_id, env)
        nxt = {"both": "inline", "inline": "keyboard", "keyboard": "both"}.get(cur, "inline")
        set_user_menu_mode(user_id, nxt)
        lbl = {"both": "کیبورد + شیشه‌ای", "inline": "فقط شیشه‌ای", "keyboard": "فقط کیبوردی"}[nxt]
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": f"🎛 حالت منو: {lbl}"})
        show_admin_panel(token, chat_id, env, message_id=msg_id)
        send_message(token, chat_id, f"✅ حالت منوی ربات برای همه کاربران به <b>{lbl}</b> تغییر یافت.", env=env, user_id=user_id)
        return

    if data.startswith("home:") or data == "adm_open":
        if data == "home:winners" and user_id not in get_admin_ids(env):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "❌ دسترسی ندارید.", "show_alert": True})
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        cmd_map = {
            "home:buy": BTN_BUY,
            "home:renew": BTN_RENEW,
            "home:traffic": BTN_TRAFFIC,
            "home:subs": BTN_MY_SUBS,
            "home:wallet": BTN_WALLET,
            "home:ref": BTN_REFERRAL,
            "home:support": BTN_SUPPORT,
            "home:trial": BTN_TRIAL,
            "home:winners": BTN_WINNERS,
            "home:check": BTN_CHECK,
            "adm_open": BTN_ADMIN,
        }
        mapped = cmd_map.get(data)
        if mapped:
            handle_text(token, env, {"chat": {"id": chat_id}, "from": cb["from"], "text": mapped})
        return

    if is_demo_mode(env) and (data.startswith("adm_") or data == "menu_mode"):
        if data == "adm_refresh":
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "🔄 ارقام رندوم بروزرسانی شد"})
            show_admin_panel(token, chat_id, env, message_id=msg_id)
            return
        if data == "adm_nodes":
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
            send_message(
                token,
                chat_id,
                f"📡 <b>وضعیت سرورها (حالت تست رندوم)</b>\n\n"
                f"🟢 آلمان-۱: آنلاین | پینگ <code>{random.randint(22, 45)}ms</code> | کاربر: <b>{random.randint(80, 210)}</b>\n"
                f"🟢 هلند-۱: آنلاین | پینگ <code>{random.randint(28, 52)}ms</code> | کاربر: <b>{random.randint(60, 170)}</b>\n"
                f"🟢 ترکیه-۱: آنلاین | پینگ <code>{random.randint(35, 65)}ms</code> | کاربر: <b>{random.randint(40, 130)}</b>",
                env=env,
                user_id=user_id,
            )
            return
        if data == "adm_report_today":
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
            send_message(
                token,
                chat_id,
                f"📊 <b>گزارش فروش امروز (حالت تست رندوم)</b>\n\n"
                f"👥 کاربران جدید: <b>{random.randint(15, 65)}</b> | 🎁 تست رایگان: <b>{random.randint(10, 40)}</b>\n"
                f"🛒 خرید جدید: <b>{random.randint(12, 48)}</b> | 🔄 تمدید: <b>{random.randint(8, 30)}</b>\n"
                f"💰 جمع فروش امروز: <b>{fmt_rial(random.randint(4, 25) * 1000000)}</b>",
                env=env,
                user_id=user_id,
            )
            return
        tg_api(
            token,
            "answerCallbackQuery",
            {
                "callback_query_id": cb_id,
                "text": "🧪 این ربات در حالت تست و نمایشی است و تغییر این بخش غیرفعال می‌باشد.",
                "show_alert": True,
            },
        )
        return

    if data == "buy_restart":
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        edit_message(token, chat_id, msg_id, "📦 <b>مرحله ۱:</b> حجم مورد نظر (به گیگابایت) را انتخاب کنید:", reply_markup=build_gb_keyboard("buy", env, user_id))
        return

    if data == "ren_restart":
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        edit_message(token, chat_id, msg_id, "🔄 حجم تمدید را انتخاب کنید:", reply_markup=build_gb_keyboard("ren", env, user_id))
        return

    if data == "ren_custom":
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_renew_user"}
        send_message(token, chat_id, "✏️ لینک کامل سابسکریپشن خود را بفرستید:", env=env, user_id=user_id)
        return

    if data == "traf_custom":
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_traffic_user"}
        send_message(token, chat_id, "✏️ لینک کامل سابسکریپشن خود را بفرستید:", env=env, user_id=user_id)
        return

    if data.startswith("traf_pick:"):
        uname = data.split(":", 1)[1]
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        # Traffic only makes sense on a live sub: validate the panel user
        # now so an expired/disabled sub is caught before the user pays.
        try:
            panel_user = panel_request(env, f"/api/user/{urllib.parse.quote(uname, safe='')}")
            validate_panel_user_for_traffic(panel_user)
        except Exception as e:
            send_message(token, chat_id, f"❌ {e}\nاین سرویس برای افزودن حجم مناسب نیست؛ برای تمدید آن از «♻️ تمدید سرویس» استفاده کنید.", env=env, user_id=user_id)
            return
        user_states[user_id] = {"step": "traffic_selected", "target_username": uname}
        edit_message(token, chat_id, msg_id, f"📦 خرید ترافیک برای اشتراک <code>{html.escape(uname)}</code>\nحجم اضافه را انتخاب کنید:", reply_markup=build_gb_keyboard("traf", env, user_id))
        return

    if data.startswith("ren_pick:"):
        uname = data.split(":", 1)[1]
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "renew_selected", "target_username": uname}
        edit_message(token, chat_id, msg_id, f"🔄 تمدید اشتراک <code>{html.escape(uname)}</code>\nحجم تمدید را انتخاب کنید:", reply_markup=build_gb_keyboard("ren", env, user_id))
        return

    if data.startswith("traf_gb:"):
        val = data.split(":", 1)[1]
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        target_username = (user_states.get(user_id) or {}).get("target_username", "")
        if not target_username:
            send_message(token, chat_id, "❌ ابتدا سرویس را انتخاب کنید.", env=env, user_id=user_id)
            return
        if val == "custom":
            user_states[user_id] = {"step": "await_custom_traffic_gb", "target_username": target_username}
            send_message(token, chat_id, "✏️ حجم دلخواه خود را به عدد (گیگابایت) بفرستید:", env=env, user_id=user_id)
            return
        gb = int(val)
        ok_lim, msg_lim = check_reseller_gb_limit(env, user_id, gb)
        if not ok_lim:
            send_message(token, chat_id, f"❌ {msg_lim}", env=env, user_id=user_id)
            return
        show_invoice(token, chat_id, gb, 0, message_id=msg_id, env=env, target_username=target_username, is_traffic=True)
        return

    if data.startswith("buy_gb:") or data.startswith("ren_gb:"):
        prefix = "ren" if data.startswith("ren_gb:") else "buy"
        val = data.split(":", 1)[1]
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        target_username = (user_states.get(user_id) or {}).get("target_username", "") if prefix == "ren" else ""
        if val == "custom":
            user_states[user_id] = {"step": "await_custom_gb", "target_username": target_username}
            send_message(token, chat_id, "✏️ حجم دلخواه خود را به عدد (گیگابایت) بفرستید:", env=env, user_id=user_id)
            return
        gb = int(val)
        ok_lim, msg_lim = check_reseller_gb_limit(env, user_id, gb)
        if not ok_lim:
            send_message(token, chat_id, f"❌ {msg_lim}", env=env, user_id=user_id)
            return
        edit_message(token, chat_id, msg_id, "⏳ مدت زمان را انتخاب کنید:", reply_markup=build_month_keyboard(gb, env=env, prefix=prefix, user_id=user_id))
        return

    if data.startswith("buy_m:") or data.startswith("ren_m:"):
        prefix = "ren" if data.startswith("ren_m:") else "buy"
        _, gb_s, m_s = data.split(":", 2)
        gb = int(gb_s)
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        target_username = (user_states.get(user_id) or {}).get("target_username", "") if prefix == "ren" else ""
        if m_s == "custom":
            if is_tenant_bot(env) or get_reseller(user_id):
                edit_message(token, chat_id, msg_id, "یکی از مدت‌های موجود را انتخاب کنید.",
                             reply_markup=build_month_keyboard(gb, env=env, prefix=prefix, user_id=user_id))
                return
            user_states[user_id] = {"step": "await_custom_month", "gb": gb, "target_username": target_username}
            send_message(token, chat_id, f"✏️ مدت دلخواه برای <b>{gb} گیگ</b> را به عدد بفرستید:\n• <b>۱ تا ۳۶</b> یعنی تعداد ماه (مثلاً ۲)\n• <b>۳۷ تا ۷۲۰</b> یعنی تعداد روز (مثلاً ۴۵ = ۴۵ روز)", env=env, user_id=user_id)
            return
        max_m = get_reseller_max_months(env, user_id)
        if int(m_s) > max_m:
            send_message(token, chat_id, f"❌ حداکثر مدت مجاز برای نماینده <b>{max_m} ماه</b> است.", env=env, user_id=user_id)
            return
        show_invoice(token, chat_id, gb, int(m_s), message_id=msg_id, env=env, target_username=target_username)
        return

    if data == "res_panel":
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        show_reseller_panel(token, chat_id, env, user_id, message_id=msg_id)
        return

    if data == "res_subbot":
        rec = get_reseller(user_id)
        if not rec:
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "دسترسی نمایندگی ندارید", "show_alert": True})
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        svc = rec.get("sub_bot_service")
        sub_u = rec.get("sub_bot_username")
        if svc and sub_u:
            st_out = subprocess.run(_systemctl_cmd("is-active", svc), capture_output=True, text=True).stdout.strip()
            st_lbl = "🟢 فعال" if st_out == "active" else f"🔴 متوقف ({st_out})"
            txt = (
                f"🤖 <b>ربات اختصاصی شما: @{html.escape(sub_u)}</b>\n\n"
                f"• وضعیت سرویس: <b>{st_lbl}</b>\n"
                "• می‌توانید قیمت‌ها، شماره کارت، ولت، تست رایگان و حتی زیرنماینده‌های خودتان را داخل همان ربات مدیریت کنید."
            )
            kb = {
                "inline_keyboard": [
                    [{"text": "🔄 ری‌استارت ربات من", "callback_data": "res_subbot_restart"}, {"text": "⏹ توقف ربات", "callback_data": "res_subbot_stop"}],
                    [{"text": "🔑 تغییر توکن ربات", "callback_data": "res_subbot_set"}, {"text": "🔙 بازگشت", "callback_data": "res_panel"}],
                ]
            }
        else:
            txt = (
                "🤖 <b>راه‌اندازی ربات اختصاصی (White-Label)</b>\n\n"
                "با ثبت توکن ربات تلگرام خودتان (از @BotFather):\n"
                "• ربات اختصاصی شما با برند و کارت بانکی/تتر خودتان راه‌اندازی می‌شود.\n"
                "• تمام امکانات <b>👑 پنل ادمین</b> (به جز مشخصات پنل اصلی) در اختیار شماست و حتی می‌توانید زیرنماینده بگیرید.\n"
                "• هنگام هر فروش، هزینهٔ عمدهٔ حجم به‌صورت خودکار از کیف پول نمایندگی شما کسر می‌شود."
            )
            kb = {
                "inline_keyboard": [
                    [{"text": "➕ ثبت توکن ربات و راه‌اندازی", "callback_data": "res_subbot_set"}],
                    [{"text": "🔙 بازگشت", "callback_data": "res_panel"}],
                ]
            }
        edit_message(token, chat_id, msg_id, txt, reply_markup=kb)
        return

    if data == "res_subbot_set":
        if not get_reseller(user_id):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_res_subbot_token"}
        send_message(token, chat_id, "🤖 توکن ربات جدید را از @BotFather گرفته و همینجا بفرستید:", env=env, user_id=user_id)
        return

    if data in ("res_subbot_restart", "res_subbot_stop"):
        rec = get_reseller(user_id)
        if not rec or not rec.get("sub_bot_service"):
            return
        svc = rec["sub_bot_service"]
        # The service name must be exactly this reseller's tenant unit —
        # never trust a stored value blindly (it is passed to systemctl,
        # via sudo when running as salesbot).
        if svc != f"sales-bot-t-{user_id}.service":
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "❌ سرویس نماینده معتبر نیست", "show_alert": True})
            return
        cmd = "restart" if data == "res_subbot_restart" else "stop"
        res = subprocess.run(_systemctl_cmd(cmd, svc), check=False, timeout=15)
        if res.returncode != 0:
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "❌ دستور روی ربات اعمال نشد؛ با ادمین تماس بگیرید", "show_alert": True})
            edit_message(token, chat_id, msg_id, f"❌ دستور <code>{cmd}</code> روی ربات شما اعمال نشد. لطفاً با ادمین تماس بگیرید.", reply_markup={"inline_keyboard": [[{"text": "🔙 بازگشت", "callback_data": "res_subbot"}]]})
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "✅ انجام شد"})
        edit_message(token, chat_id, msg_id, f"✅ دستور <code>{cmd}</code> روی ربات شما اعمال شد.", reply_markup={"inline_keyboard": [[{"text": "🔙 بازگشت", "callback_data": "res_subbot"}]]})
        return

    if data == "reseller_topup":
        cfg = get_settings(env)
        min_gb = int(cfg.get("reseller_min_gb", 500))
        ppg = int(cfg.get("reseller_price_per_gb", 5000))
        min_tmn = min_gb * ppg
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_reseller_topup"}
        send_message(
            token,
            chat_id,
            f"💵 مبلغ شارژ اولیه نمایندگی را به ریال وارد کنید\n"
            f"(حداقل <b>{fmt_rial(min_tmn)}</b> معادل {min_gb:,} گیگ):",
            env=env,
            user_id=user_id,
        )
        return

    if data == "reseller_apply":
        cfg = get_settings(env)
        bal = get_wallet_balance(user_id)
        min_gb = int(cfg.get("reseller_min_gb", 500))
        min_tmn = min_gb * int(cfg.get("reseller_price_per_gb", 5000))
        if bal < min_tmn:
            tg_api(
                token,
                "answerCallbackQuery",
                {
                    "callback_query_id": cb_id,
                    "text": f"ابتدا باید حداقل {fmt_rial(min_tmn)} ({min_gb} گیگ) کیف پول خود را شارژ کنید",
                    "show_alert": True,
                },
            )
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "✅ درخواست ارسال شد"})
        uname_tg = cb["from"].get("username") or "-"
        kb = {
            "inline_keyboard": [[
                {"text": "✅ تایید و فعال‌سازی نماینده", "callback_data": f"adm_res_ok:{user_id}"},
                {"text": "❌ رد درخواست", "callback_data": f"adm_res_no:{user_id}"},
            ]]
        }
        for adm_id in get_admin_ids(env):
            try:
                send_message(
                    token,
                    adm_id,
                    f"💼 <b>درخواست نمایندگی جدید</b>\n\n"
                    f"👤 کاربر: <code>{user_id}</code> (@{html.escape(uname_tg)})\n"
                    f"👛 موجودی کیف پول: <b>{fmt_rial(bal)}</b> (کف پیشنهادی: {fmt_rial(min_tmn)})",
                    reply_markup=kb,
                )
            except Exception:
                pass
        edit_message(token, chat_id, msg_id, "✅ درخواست نمایندگی شما برای مدیریت ارسال شد. پس از بررسی اطلاع‌رسانی می‌شود.")
        return

    if data == "res_create" or data.startswith("res_renew:"):
        if not get_reseller(user_id):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "دسترسی نمایندگی ندارید", "show_alert": True})
            return
        if not check_maintenance(token, env, chat_id, user_id):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
            return
        renew_u = data.split(":", 1)[1] if data.startswith("res_renew:") else ""
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        cfg = get_settings(env)
        max_acc = int(cfg.get("reseller_max_gb_per_acc", 200))
        opts = [g for g in [20, 30, 50, 100, 200] if max_acc <= 0 or g <= max_acc]
        rows = [[{"text": f"{g} گیگ", "callback_data": f"res_gb:{g}:{renew_u}"} for g in opts[i:i+3]] for i in range(0, len(opts), 3)]
        rows.append([{"text": "✏️ حجم دلخواه", "callback_data": f"res_gb:custom:{renew_u}"}])
        title = f"🔄 تمدید اکانت نماینده (<code>{html.escape(renew_u)}</code>)" if renew_u else "➕ ساخت اکانت جدید نماینده"
        send_message(token, chat_id, f"<b>{title}</b>\nحجم را انتخاب کنید:", reply_markup={"inline_keyboard": rows})
        return

    if data.startswith("res_gb:"):
        if not get_reseller(user_id):
            return
        _, gb_s, renew_u = data.split(":", 2)
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        if gb_s == "custom":
            user_states[user_id] = {"step": "await_res_custom_gb", "renew_uname": renew_u}
            send_message(token, chat_id, "✏️ حجم دلخواه را به عدد (گیگابایت) بفرستید:", env=env, user_id=user_id)
            return
        gb = int(gb_s)
        max_m = get_reseller_max_months(env, user_id)
        m_btns = [{"text": f"{m} ماهه", "callback_data": f"res_m:{gb}:{m}:{renew_u}"} for m in (1, 2, 3, 6, 12) if m <= max_m]
        rows = [m_btns[i:i+3] for i in range(0, len(m_btns), 3)]
        edit_message(token, chat_id, msg_id, f"⏳ حجم: <b>{gb} گیگ</b>\nمدت زمان را انتخاب کنید:", reply_markup={"inline_keyboard": rows})
        return

    if data.startswith("res_m:"):
        if not get_reseller(user_id):
            return
        _, gb_s, m_s, renew_u = data.split(":", 3)
        gb, months = int(gb_s), int(m_s)
        max_m = get_reseller_max_months(env, user_id)
        if months < 1 or months > max_m:
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": f"حداکثر مدت مجاز برای نماینده {max_m} ماه است", "show_alert": True})
            return
        if not renew_u:
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
            user_states[user_id] = {"step": "await_res_username", "gb": gb, "months": months}
            send_message(token, chat_id, "✏️ نام کاربری دلخواه (انگلیسی) را بفرستید یا <code>-</code> بزنید تا خودکار ساخته شود:", env=env, user_id=user_id)
            return
        ppg = get_reseller_price_per_gb(user_id, env)
        cost = gb * ppg
        order_id = secrets.token_hex(4).upper()
        ok_bal, new_bal = adjust_wallet_balance(user_id, -cost, order_shares={order_id: cost})
        if not ok_bal:
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": f"موجودی کافی نیست (نیاز: {fmt_rial(cost)})", "show_alert": True})
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "⏳ در حال تمدید..."})
        upstream_rates = []
        ok_up, err_up = charge_upstream_chain(DATA_DIR, gb, rates=upstream_rates)
        if not ok_up:
            adjust_wallet_balance(
                user_id, cost, note=f"برگشت خطای موجودی بالادست (#{order_id})",
                refund_shares={order_id: cost}, operation_id=f"order-refund:{order_id}",
            )
            send_message(token, chat_id, err_up, env=env, user_id=user_id)
            return
        try:
            u = renew_panel_user(env, renew_u, gb, months)
            full_sub = normalize_sub_url(env, u.get("subscription_url") or "", is_trial=False)
            with orders_lock:
                orders = load_json(ORDERS_PATH)
                orders[order_id] = {
                    "id": order_id, "type": "reseller_renew", "target_username": renew_u,
                    "user_id": user_id, "tg_username": cb["from"].get("username") or "-",
                    "gb": gb, "months": months, "pay_method": "reseller_wallet",
                    "upstream_rates": upstream_rates, "tx_key": f"res:{order_id}", "total_toman": cost, "usdt_amount": 0, "usdt_rate": 0,
                    "status": "approved", "created_at": int(time.time()), "panel_username": renew_u, "sub_url": full_sub,
                }
                save_json(ORDERS_PATH, orders)
            record_reseller_sale(user_id, gb, count=0)
        except FreshRenewalNeedsReview as e:
            with orders_lock:
                orders = load_json(ORDERS_PATH)
                orders[order_id] = {
                    "id": order_id, "type": "reseller_renew", "target_username": renew_u,
                    "user_id": user_id, "tg_username": cb["from"].get("username") or "-",
                    "gb": gb, "months": months, "pay_method": "reseller_wallet",
                    "upstream_rates": upstream_rates, "tx_key": f"res:{order_id}", "total_toman": cost, "usdt_amount": 0, "usdt_rate": 0,
                    "status": "renewal_review", "review_reason": str(e),
                    "created_at": int(time.time()), "panel_username": renew_u, "sub_url": "",
                }
                save_json(ORDERS_PATH, orders)
            send_message(
                token, chat_id,
                f"⚠️ سفارش <code>#{order_id}</code> نیازمند بررسی دستی پنل است؛ لطفاً دوباره پرداخت نکنید.\n{html.escape(str(e))}",
                env=env, user_id=user_id,
            )
        except Exception as e:
            refund_upstream_chain(DATA_DIR, gb, rates=upstream_rates)
            adjust_wallet_balance(
                user_id, cost, note=f"برگشت خطای سفارش #{order_id}",
                refund_shares={order_id: cost}, operation_id=f"order-refund:{order_id}",
            )
            send_message(token, chat_id, f"❌ خطا در تمدید (مبلغ برگشت خورد): {html.escape(str(e))}", env=env, user_id=user_id)
        else:
            try:
                send_qr_with_sub(token, chat_id, full_sub, f"✅ <b>تمدید نماینده انجام شد!</b>\n🆔 <code>{html.escape(renew_u)}</code> (+{gb}GB / +{months} ماه)\n<code>{html.escape(full_sub)}</code>", env, user_id)
                send_subscription_price(token, chat_id, order_id, renew_u, cost)
            except Exception:
                log.exception("Reseller order notification failed")
        return

    if data.startswith("res_do_single:"):
        if not get_reseller(user_id):
            return
        inv_id = data.split(":", 1)[1]
        inv = claim_invoice(inv_id)
        if not inv or not inv.get("res_single"):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "منقضی یا قبلاً پرداخت شده", "show_alert": True})
            return
        gb, months, cost = int(inv["gb"]), int(inv["months"]), int(inv["cost"])
        custom_u = inv.get("custom_u", "")
        order_id = secrets.token_hex(4).upper()
        ok_bal, new_bal = adjust_wallet_balance(user_id, -cost, note=f"ساخت نماینده {gb}GB/{months}M",
                                               order_shares={order_id: cost})
        if not ok_bal:
            update_invoice(inv_id, {"paid": False})
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "موجودی کافی نیست", "show_alert": True})
            return
        upstream_rates = []
        ok_up, err_up = charge_upstream_chain(DATA_DIR, gb, rates=upstream_rates)
        if not ok_up:
            adjust_wallet_balance(
                user_id, cost, note=f"برگشت خطای سفارش #{order_id}",
                refund_shares={order_id: cost}, operation_id=f"order-refund:{order_id}",
            )
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "موجودی بالادست کافی نیست", "show_alert": True})
            send_message(token, chat_id, err_up, env=env, user_id=user_id)
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "⏳ در حال ساخت..."})
        prefix_u = custom_u if custom_u else f"r_{str(user_id)[-4:]}_{order_id.lower()}"
        try:
            u = create_panel_user(env, order_id, user_id, gb, months, "reseller_wallet", custom_prefix=prefix_u)
            uname = u["username"]
            full_sub = normalize_sub_url(env, u.get("subscription_url") or "", is_trial=False)
            with orders_lock:
                orders = load_json(ORDERS_PATH)
                orders[order_id] = {
                    "id": order_id, "type": "reseller_buy", "target_username": "",
                    "user_id": user_id, "tg_username": cb["from"].get("username") or "-",
                    "gb": gb, "months": months, "pay_method": "reseller_wallet",
                    "upstream_rates": upstream_rates, "tx_key": f"res:{order_id}", "total_toman": cost, "usdt_amount": 0, "usdt_rate": 0,
                    "status": "approved", "created_at": int(time.time()), "panel_username": uname, "sub_url": full_sub,
                }
                save_json(ORDERS_PATH, orders)
            record_reseller_sale(user_id, gb, count=1)
        except Exception as e:
            refund_upstream_chain(DATA_DIR, gb, rates=upstream_rates)
            adjust_wallet_balance(
                user_id, cost, note=f"برگشت خطای سفارش #{order_id}",
                refund_shares={order_id: cost}, operation_id=f"order-refund:{order_id}",
            )
            send_message(token, chat_id, f"❌ خطا در ساخت (مبلغ برگشت خورد): {html.escape(str(e))}", env=env, user_id=user_id)
        else:
            try:
                edit_message(token, chat_id, msg_id, f"✅ اکانت <code>{html.escape(uname)}</code> ساخته شد (موجودی: <b>{fmt_rial(new_bal)}</b>).")
                send_qr_with_sub(token, chat_id, full_sub, f"🎉 <b>اکانت نماینده آماده است!</b>\n🆔 <code>{html.escape(uname)}</code>\n📦 {gb}GB / {months} ماه\n\n<code>{html.escape(full_sub)}</code>", env, user_id)
                send_subscription_price(token, chat_id, order_id, uname, cost)
            except Exception:
                log.exception("Reseller order notification failed")
        return

    if data == "res_bulk":
        if not get_reseller(user_id):
            return
        if not check_maintenance(token, env, chat_id, user_id):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_res_bulk"}
        send_message(token, chat_id, "📦 تعداد، حجم و مدت را با فاصله بفرستید:\n<code>COUNT GB MONTHS</code>\nمثال: <code>5 30 1</code> (۵ اکانت ۳۰ گیگ ۱ ماهه)", env=env, user_id=user_id)
        return

    if data.startswith("res_do_bulk:"):
        if not get_reseller(user_id):
            return
        inv_id = data.split(":", 1)[1]
        inv = claim_invoice(inv_id)
        if not inv or not inv.get("res_bulk"):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "منقضی یا قبلاً پرداخت شده", "show_alert": True})
            return
        cnt, gb, months, cost = int(inv["cnt"]), int(inv["gb"]), int(inv["months"]), int(inv["cost"])
        order_ids = [secrets.token_hex(4).upper() for _ in range(cnt)]
        unit_cost = cost // cnt
        ok_bal, new_bal = adjust_wallet_balance(user_id, -cost, note=f"ساخت گروهی {cnt}×{gb}GB",
                                               order_shares=dict.fromkeys(order_ids, unit_cost))
        if not ok_bal:
            update_invoice(inv_id, {"paid": False})
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "موجودی کافی نیست", "show_alert": True})
            return
        upstream_rates = []
        ok_up, err_up = charge_upstream_chain(DATA_DIR, cnt * gb, rates=upstream_rates)
        if not ok_up:
            adjust_wallet_balance(
                user_id, cost, note=f"برگشت خرید گروهی #{inv_id}",
                refund_shares=dict.fromkeys(order_ids, unit_cost),
                operation_id=f"bulk-refund:{inv_id}:up",
            )
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "موجودی بالادست کافی نیست", "show_alert": True})
            send_message(token, chat_id, err_up, env=env, user_id=user_id)
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "⏳ در حال ساخت گروهی..."})
        edit_message(token, chat_id, msg_id, f"⏳ در حال ساخت {cnt} اکانت...")
        created_items = []
        created_ok = 0
        succeeded_oids = set()
        brand = str(inv.get("subscription_alias") or "")
        names = branded_panel_names(brand, numbered=cnt > 1)
        for oid in order_ids:
            pref = f"r_{str(user_id)[-4:]}_{oid.lower()}"
            try:
                u = create_panel_user(env, oid, user_id, gb, months, "reseller_wallet", custom_prefix=pref, name_candidates=names)
                uname = u["username"]
                alias = uname if brand else ""
                full_sub = normalize_sub_url(env, u.get("subscription_url") or "")
                with orders_lock:
                    orders = load_json(ORDERS_PATH)
                    orders[oid] = {
                        "id": oid, "type": "reseller_buy", "target_username": "",
                        "subscription_alias": alias,
                        "user_id": user_id, "tg_username": cb["from"].get("username") or "-",
                        "gb": gb, "months": months, "pay_method": "reseller_wallet",
                        "upstream_rates": upstream_rates, "tx_key": f"res:{oid}", "total_toman": unit_cost, "usdt_amount": 0, "usdt_rate": 0,
                        "status": "approved", "created_at": int(time.time()), "panel_username": uname, "sub_url": full_sub,
                    }
                    save_json(ORDERS_PATH, orders)
                created_ok += 1
                succeeded_oids.add(oid)
                created_items.append((oid, uname, full_sub, alias))
            except Exception as e:
                log.exception("Bulk creation failed for order %s", oid)
        if created_ok < cnt:
            refund_upstream_chain(DATA_DIR, (cnt - created_ok) * gb, rates=upstream_rates)
            refund = (cnt - created_ok) * unit_cost
            failed_oids = [oid for oid in order_ids if oid not in succeeded_oids]
            _, new_bal = adjust_wallet_balance(
                user_id, refund, note=f"برگشت خرید گروهی #{inv_id}",
                refund_shares=dict.fromkeys(failed_oids, unit_cost),
                operation_id=f"bulk-refund:{inv_id}",
            )
        if created_ok > 0:
            record_reseller_sale(user_id, created_ok * gb, count=created_ok)
        send_message(token, chat_id, f"✅ <b>{created_ok} از {cnt} اکانت ساخته شد</b> (موجودی: <b>{fmt_rial(new_bal)}</b>)\n\n", env=env, user_id=user_id)
        price = {"is_reseller_rate": True, "total_toman": unit_cost}
        for oid, uname, sub_url, alias in created_items:
            send_purchase_subscription(
                token, chat_id, env, user_id, oid, uname, sub_url, gb, months,
                price, alias=alias,
            )
        return

    if data == "res_list":
        if not get_reseller(user_id):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        orders = load_json(ORDERS_PATH)
        seen = set()
        mine = []
        for o in sorted(orders.values(), key=lambda x: x.get("created_at", 0), reverse=True):
            un = o.get("panel_username")
            if o.get("user_id") == user_id and o.get("type", "").startswith("reseller_") and un and un not in seen:
                seen.add(un)
                mine.append(o)
        if not mine:
            send_message(token, chat_id, "📭 هنوز اکانتی در پنل نمایندگی نساخته‌اید.", env=env, user_id=user_id)
            return
        for o in mine[:10]:
            un = o["panel_username"]
            kb = {
                "inline_keyboard": [
                    [{"text": "📊 وضعیت", "callback_data": f"sub_status:{un}"}, {"text": "🔄 تمدید", "callback_data": f"res_renew:{un}"}],
                    [{"text": "🔑 تغییر ساب", "callback_data": f"sub_revoke:{un}"}, {"text": "⏸ قطع/وصل", "callback_data": f"res_toggle:{un}"}],
                    [{"text": "🗑 حذف و برگشت مبلغ", "callback_data": f"res_del:{un}"}],
                ]
            }
            send_message(token, chat_id, f"🆔 <code>{html.escape(un)}</code> ({o['gb']}GB / {o['months']} ماه)\n<code>{html.escape(o.get('sub_url', ''))}</code>", reply_markup=kb)
        return

    if data.startswith("res_toggle:"):
        if not get_reseller(user_id):
            return
        un = data.split(":", 1)[1]
        orders = load_json(ORDERS_PATH)
        owns = owns_subscription(orders, user_id, un)
        if not owns:
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "دسترسی ندارید", "show_alert": True})
            return
        try:
            pu = panel_request(env, f"/api/user/{urllib.parse.quote(un)}")
            new_st = "disabled" if pu.get("status") == "active" else "active"
            panel_request(env, f"/api/user/{urllib.parse.quote(un)}", method="PUT", body={"status": new_st})
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": f"وضعیت: {new_st}"})
            send_message(token, chat_id, f"✅ وضعیت اکانت <code>{html.escape(un)}</code> به <b>{new_st}</b> تغییر یافت.", env=env, user_id=user_id)
        except Exception as e:
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "خطا", "show_alert": True})
            send_message(token, chat_id, f"❌ خطا: {html.escape(str(e))}", env=env, user_id=user_id)
        return

    if data.startswith("res_del:"):
        if not get_reseller(user_id):
            return
        un = data.split(":", 1)[1]
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        kb = {
            "inline_keyboard": [[
                {"text": "✅ بله، حذف و برگشت مبلغ", "callback_data": f"res_del_yes:{un}"},
                {"text": "❌ انصراف", "callback_data": "res_list"},
            ]]
        }
        send_message(
            token,
            chat_id,
            f"⚠️ آیا از حذف اکانت <code>{html.escape(un)}</code> مطمئن هستید؟\n<i>(فقط در صورتی که کمتر از ۱ گیگابایت مصرف شده باشد و تا سقف ۲ بار در روز قابل حذف و برگشت وجه است)</i>",
            reply_markup=kb,
        )
        return

    if data.startswith("res_del_yes:"):
        if not get_reseller(user_id):
            return
        un = data.split(":", 1)[1]
        ok_del, msg_del, refund_amt, new_bal = delete_and_refund_reseller_sub(env, user_id, un)
        if not ok_del:
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": msg_del[:180], "show_alert": True})
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "✅ حذف و برگشت وجه انجام شد"})
        edit_message(token, chat_id, msg_id, f"✅ اکانت <code>{html.escape(un)}</code> حذف شد و مبلغ <b>{fmt_rial(refund_amt)}</b> به کیف پول شما برگشت.\n👛 موجودی فعلی: <b>{fmt_rial(new_bal)}</b>")
        return

    if data == "my_orders_history":
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        orders = load_json(ORDERS_PATH)
        my_ords = sorted(
            (o for o in orders.values() if str(o.get("user_id")) == str(user_id) and o.get("type") != "trial"),
            key=lambda x: int(x.get("created_at") or 0),
            reverse=True,
        )[:15]
        if not my_ords:
            send_message(token, chat_id, "🧾 هنوز هیچ خرید یا سفارشی برای شما ثبت نشده است.", env=env, user_id=user_id)
            return
        lines = [format_order_history_line(o) for o in my_ords]
        kb = {"inline_keyboard": [
            [{"text": "🔍 جستجو در تاریخچه", "callback_data": "my_orders_search"}],
            [{"text": "🏠 بازگشت به منوی اصلی", "callback_data": "home_back"}],
        ]}
        send_message(token, chat_id, "🧾 <b>تاریخچه خرید و سفارش‌های شما (۱۵ مورد اخیر)</b>\n\n" + "\n".join(lines), reply_markup=kb, env=env, user_id=user_id)
        return

    if data == "my_orders_search":
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_order_search"}
        send_message(token, chat_id, "🔍 عبارت جستجو را بفرستید (کد سفارش، نام اشتراک، یا مبلغ):", env=env, user_id=user_id)
        return

    if data == "sales_ledger":
        if user_id not in get_admin_ids(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"sales_filter": "all", "sales_query": "", "sales_page": 0}
        _render_sales_ledger(token, chat_id, env, user_id, message_id=msg_id)
        return

    if data.startswith("sales_ledger_kind:"):
        if user_id not in get_admin_ids(env):
            return
        kind = data.split(":", 1)[1]
        if kind not in ("all", "sale", "topup", "refund", "deduct"):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        st = dict(user_states.get(user_id) or {})
        st["sales_filter"] = kind
        st["sales_page"] = 0
        user_states[user_id] = st
        _render_sales_ledger(token, chat_id, env, user_id, message_id=msg_id)
        return

    if data.startswith("sales_ledger_page:"):
        if user_id not in get_admin_ids(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        try:
            page = int(data.split(":", 1)[1])
        except ValueError:
            return
        st = dict(user_states.get(user_id) or {})
        st["sales_page"] = page
        user_states[user_id] = st
        _render_sales_ledger(token, chat_id, env, user_id, message_id=msg_id)
        return

    if data == "sales_ledger_search":
        if user_id not in get_admin_ids(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        st = dict(user_states.get(user_id) or {})
        st["step"] = "await_sales_search"
        user_states[user_id] = st
        send_message(token, chat_id, "🔍 عبارت جستجو را بفرستید (متن یادداشت یا مبلغ):", env=env, user_id=user_id)
        return

    if data == "sales_ledger_clear":
        if user_id not in get_admin_ids(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        st = dict(user_states.get(user_id) or {})
        st["sales_query"] = ""
        st["sales_page"] = 0
        user_states[user_id] = st
        _render_sales_ledger(token, chat_id, env, user_id, message_id=msg_id)
        return

    if data == "wallet_ledger" or data.startswith("adm_u_ledger:"):
        target_uid = int(data.split(":", 1)[1]) if data.startswith("adm_u_ledger:") else user_id
        if data.startswith("adm_u_ledger:") and user_id not in get_admin_ids(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        ledger_key = str(target_uid)
        with users_file_lock(USERS_PATH):
            entries = load_json(LEDGER_PATH).get(ledger_key, [])
        if not entries:
            send_message(token, chat_id, "📭 هنوز تراکنشی برای این حساب ثبت نشده است.", env=env, user_id=user_id)
            return
        if data.startswith("adm_u_ledger:"):
            title = f"📜 <b>گزارش تراکنش‌های کیف پول کاربر <code>{target_uid}</code> (۱۵ مورد آخر):</b>\n"
        else:
            title = "📜 <b>گزارش تراکنش‌های کیف پول شخصی شما (۱۵ مورد آخر):</b>\n"
        lines = [title]
        for e in reversed(entries[-15:]):
            dt_s = _fmt_jalali_dt(datetime.fromtimestamp(int(e["ts"]), timezone.utc) + timedelta(hours=3, minutes=30))
            d = int(e["delta"])
            direction = f"واریز {fmt_rial(d)}" if d > 0 else f"برداشت {fmt_rial(abs(d))}"
            lines.append(f"• <code>{dt_s}</code> | <b>{direction}</b> | موجودی بعد: <code>{int(e['balance']) * 10:,}</code> ریال | {html.escape(_clear_ledger_note(str(e.get('note', ''))))}")
        send_message(token, chat_id, "\n".join(lines), env=env, user_id=user_id)
        return

    if data == "wallet_transfer":
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_wallet_transfer"}
        send_message(
            token,
            chat_id,
            "💸 <b>@یوزرنیم</b> یا <b>آیدی عددی</b> مقصد را همراه با مبلغ (به ریال) بفرستید:\n"
            "• <code>@username 500000</code>\n"
            "• <code>123456789 500000</code>",
            env=env,
            user_id=user_id,
        )
        return

    if data == "check_join":
        if check_force_join(token, env, chat_id, user_id):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "✅ عضویت تایید شد!"})
            edit_message(token, chat_id, msg_id, "✅ عضویت شما تایید شد! حالا می‌توانید از دکمه‌های منو استفاده کنید.")
        else:
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "❌ هنوز عضو کانال نشده‌اید", "show_alert": True})
        return

    if data == "conn_guide":
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        send_connection_guide(token, chat_id, env, user_id)
        return

    if data == "wallet_topup":
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_topup_amount"}
        send_message(token, chat_id, "💵 مبلغ شارژ کیف پول را به ریال وارد کنید (مثلاً <code>2000000</code>):", env=env, user_id=user_id)
        return

    if data.startswith("topup_pay:"):
        _, method, amt_s = data.split(":", 2)
        amt = int(amt_s)
        try:
            rate = get_usdt_toman_rate()
        except Exception:
            rate = None
        if method == "usdt" and rate is None:
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "نرخ لحظه‌ای تتر در دسترس نیست؛ لطفاً دقایقی دیگر تلاش کنید", "show_alert": True})
            return
        usdt_amt = unique_usdt_amount(round(amt / rate, 2)) if rate else 0
        cfg = get_settings(env)
        if method == "card" and str(cfg["card_number"]).strip("0") == "":
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "شماره کارت هنوز توسط مدیریت تنظیم نشده است", "show_alert": True})
            return
        if method == "usdt" and str(cfg["usdt_bep20"]).lower().startswith("0x000000000"):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "آدرس تتر هنوز توسط مدیریت تنظیم نشده است", "show_alert": True})
            return
        receipt_state = {
            "is_topup": True,
            "topup_toman": amt,
            "usdt_rate": rate,
            "usdt_amount": usdt_amt,
        }
        payment_ref, quote = save_payment_quote(
            {"user_id": user_id, "method": method, "total_toman": amt, "receipt_state": receipt_state},
            card_base=amt if method == "card" else None)
        card_amt = quote.get("card_toman", amt)
        user_states[user_id] = {**receipt_state, "step": "await_receipt", "payment_ref": payment_ref,
                                "pay_method": method, "card_toman": card_amt}
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        if method == "card":
            instant_note = "📸 پس از واریز، عکس فیش را برای تأیید مدیریت بفرستید."
            txt = (
                "💳 <b>شارژ کیف پول (کارت‌به‌کارت — بررسی مدیریت)</b>\n\n"
                f"شماره کارت: <code>{html.escape(str(cfg['card_number']))}</code>\n"
                f"به نام: <b>{html.escape(str(cfg['card_owner']))}</b>\n"
                f"مبلغ دقیق و یکتا: <code>{card_amt * 10:,}</code> ریال\n"
                f"شمارهٔ فاکتور: <code>#{payment_ref[-8:]}</code>\n"
                "<i>(عدد رندوم برای شناسایی خودکار واریز شما اضافه شده است)</i>\n\n"
                f"{instant_note}"
            )
        else:
            txt = (
                "🪙 <b>شارژ کیف پول (تتر BEP20 — تایید خودکار)</b>\n\n"
                f"آدرس ولت BEP20:\n<code>{html.escape(str(cfg['usdt_bep20']))}</code>\n\n"
                f"مبلغ دقیق: <code>{usdt_amt:.6f}</code> USDT\n"
                "<i>(چند رقم رندوم برای شناسایی خودکار واریز شما به مبلغ اضافه شده است؛ دقیقاً همین مبلغ را واریز کنید)</i>\n\n"
                "⚡ پس از انتقال، <b>هش تراکنش (0x...)</b> را بفرستید تا بلافاصله کیف پولتان شارژ شود:"
            )
        edit_message(token, chat_id, msg_id, txt, reply_markup={"inline_keyboard": [[
            {"text": BTN_SEND_RECEIPT, "callback_data": f"receipt:pick:{payment_ref}", "style": "primary"},
        ]]})
        return

    if data.startswith("sub_alias:"):
        username = data.split(":", 1)[1]
        user_states[user_id] = {"step": "await_subscription_alias", "username": username}
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        send_message(token, chat_id, "✏️ نام دلخواه این اشتراک را بفرستید. برای حذف نام، یک خط تیره (-) بفرستید.",
                     reply_markup={"inline_keyboard": [[{"text": "بازگشت به منو", "callback_data": "home_back"}]]})
        return

    if data.startswith("sub_autorenew:"):
        uname = data.split(":", 1)[1]
        if is_demo_mode(env):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "در حالت نمایشی در دسترس نیست", "show_alert": True})
            return
        cur = bool(get_auto_renew(uname).get("enabled"))
        ok, err = set_auto_renew(uname, user_id, not cur)
        if not ok:
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": err, "show_alert": True})
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id,
               "text": "✅ تمدید خودکار فعال شد" if not cur else "تمدید خودکار غیرفعال شد"})
        latest = latest_approved_order_for_sub(uname, user_id)
        if latest is not None:
            is_tr = latest.get("type") == "trial" or (not latest.get("type") and str(uname).startswith("trial"))
            sub = normalize_sub_url(env, latest.get("sub_url", ""), is_trial=is_tr)
            aliases = subscription_display_names(user_id, load_json(ORDERS_PATH))
            alias = aliases.get(uname)
            heading = f"🏷 <b>{html.escape(alias)}</b>\n" if alias else ""
            state_line = ("\n🔄 تمدید خودکار از کیف پول: <b>✅ فعال</b> — ۲۴ ساعت پیش از انقضا با همین حجم و مدت تمدید می‌شود"
                          if not cur else "\n🔄 تمدید خودکار از کیف پول: <b>❌ غیرفعال</b>")
            try:
                edit_message(token, chat_id, msg_id,
                             f"{heading}🆔 <code>{html.escape(uname)}</code> ({latest['gb']}GB / {latest['months']} ماه)\n<code>{html.escape(sub)}</code>{state_line}",
                             reply_markup=build_sub_card_keyboard(uname, is_tr, not cur))
            except Exception:
                pass
        return

    if data.startswith("sub_status:") or data.startswith("sub_qr:") or data.startswith("sub_revoke:"):
        action, uname = data.split(":", 1)
        orders = load_json(ORDERS_PATH)
        owns = owns_subscription(orders, user_id, uname)
        if not owns and action != "sub_revoke":
            try:
                owns = can_renew_subscription(env, user_id, uname)
            except Exception:
                owns = False
        if not owns and user_id not in get_admin_ids(env):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "دسترسی ندارید", "show_alert": True})
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        cfg = get_settings(env)
        try:
            if action == "sub_revoke":
                u = panel_request(env, f"/api/user/{urllib.parse.quote(uname, safe='')}/revoke_sub", method="POST")
                is_tr = any(o.get("panel_username") == uname and (o.get("type") == "trial" or (not o.get("type") and str(uname).startswith("trial"))) for o in orders.values())
                full_sub = normalize_sub_url(env, u.get("subscription_url") or "", is_trial=is_tr)
                with orders_lock:
                    orders = load_json(ORDERS_PATH)
                    for o in orders.values():
                        if o.get("panel_username") == uname:
                            o["sub_url"] = full_sub
                            if o.get("renewed_by_link"):
                                o.pop("renew_link_proof", None)
                                o["renewed_by_link"] = False
                    save_json(ORDERS_PATH, orders)
                send_qr_with_sub(
                    token,
                    chat_id,
                    full_sub,
                    f"🔑 <b>لینک اشتراک {html.escape(uname)} تغییر یافت!</b>\nلینک قبلی باطل شد.\n\n🔗 <b>لینک جدید:</b>\n<code>{html.escape(full_sub)}</code>",
                    env,
                    user_id,
                )
                return
            u = panel_request(env, f"/api/user/{urllib.parse.quote(uname, safe='')}")
            if action == "sub_status":
                used_gb = round((u.get("used_traffic") or 0) / (1024**3), 2)
                limit_gb = round((u.get("data_limit") or 0) / (1024**3), 2)
                rem_gb = round(max(0.0, limit_gb - used_gb), 2)
                exp = u.get("expire") or "نامحدود"
                send_message(
                    token,
                    chat_id,
                    f"📊 <b>وضعیت اشتراک {html.escape(uname)}</b>\n\n"
                    f"• وضعیت: <b>{html.escape(str(u.get('status')))}</b>\n"
                    f"• مصرف‌شده: <b>{used_gb} GB</b> از <b>{limit_gb} GB</b>\n"
                    f"• باقیمانده: <b>{rem_gb} GB</b>\n"
                    f"• انقضا: <code>{html.escape(str(exp))}</code>",
                    env=env,
                    user_id=user_id,
                )
            else:
                is_tr = any(o.get("panel_username") == uname and (o.get("type") == "trial" or (not o.get("type") and str(uname).startswith("trial"))) for o in orders.values())
                full_sub = normalize_sub_url(env, u.get("subscription_url") or "", is_trial=is_tr)
                send_qr_with_sub(
                    token,
                    chat_id,
                    full_sub,
                    f"📱 <b>QR و لینک اشتراک {html.escape(uname)}</b>\n\n<code>{html.escape(full_sub)}</code>",
                    env,
                    user_id,
                )
        except Exception as e:
            send_message(token, chat_id, f"❌ خطا در دریافت اطلاعات: {html.escape(str(e))}", env=env, user_id=user_id)
        return

    if data.startswith("coupon:"):
        if not can_use_coupon(user_id, env):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "کد تخفیف فقط برای کاربران عادی است.", "show_alert": True})
            return
        inv_id = data.split(":", 1)[1]
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_coupon", "inv_id": inv_id}
        send_message(token, chat_id, "🎟 کد تخفیف خود را وارد کنید:", env=env, user_id=user_id)
        return

    if data.startswith("shopqty:"):
        _, inv_id, qty_s = data.split(":", 2)
        inv = get_invoice(inv_id)
        if (not inv or inv.get("user_id") != user_id or inv.get("target_username")
                or inv.get("paid") or qty_s not in {"1", "2", "5", "10", "20"}):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "پیش‌فاکتور معتبر نیست", "show_alert": True})
            return
        update_invoice(inv_id, {"qty": int(qty_s)})
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        show_invoice(token, chat_id, inv["gb"], inv["months"], message_id=msg_id, env=env,
                     coupon_code=inv.get("coupon_code", ""), coupon_pct=inv.get("coupon_pct", 0), inv_id=inv_id)
        return

    if data.startswith(("purchase_alias:", "purchase_auto:", "purchase_default:", "purchase_default_clear:", "purchase_once:", "purchase_saved:")):
        action, inv_id = data.split(":", 1)
        invoice = get_invoice(inv_id)
        if (not invoice or invoice.get("user_id") != user_id or invoice.get("paid")
                or invoice.get("target_username") or time.time() - int(invoice.get("ts") or 0) >= PAYMENT_QUOTE_TTL):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "فاکتور قابل تغییر نیست."})
            return
        if action == "purchase_once":
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
            show_invoice(token, chat_id, invoice["gb"], invoice["months"], message_id=msg_id, env=env, inv_id=inv_id,
                         coupon_code=invoice.get("coupon_code", ""), coupon_pct=invoice.get("coupon_pct", 0))
            return
        if action in ("purchase_default", "purchase_default_clear"):
            alias = str(invoice.get("subscription_alias") or "") if action == "purchase_default" else ""
            if action == "purchase_default" and (not alias or get_default_purchase_alias(user_id)):
                notice = "نام پیش‌فرض قبلاً تنظیم شده است." if alias else "نامی برای ذخیره وجود ندارد."
            else:
                set_default_purchase_alias(user_id, alias)
                notice = "✅ نام برای خریدهای بعدی ذخیره شد." if alias else "✅ نام ذخیره‌شده حذف شد."
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": notice})
            show_invoice(token, chat_id, invoice["gb"], invoice["months"], message_id=msg_id, env=env, inv_id=inv_id,
                         coupon_code=invoice.get("coupon_code", ""), coupon_pct=invoice.get("coupon_pct", 0))
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        if action in ("purchase_auto", "purchase_saved"):
            alias = get_default_purchase_alias(user_id) if action == "purchase_saved" else ""
            if action == "purchase_saved" and not alias:
                show_invoice(token, chat_id, invoice["gb"], invoice["months"], message_id=msg_id, env=env, inv_id=inv_id,
                             coupon_code=invoice.get("coupon_code", ""), coupon_pct=invoice.get("coupon_pct", 0))
                return
            user_states.pop(user_id, None)
            new_id = save_invoice({**invoice, "subscription_alias": alias})
            show_invoice(token, chat_id, invoice["gb"], invoice["months"], message_id=msg_id, env=env, inv_id=new_id,
                         coupon_code=invoice.get("coupon_code", ""), coupon_pct=invoice.get("coupon_pct", 0))
        else:
            user_states[user_id] = {"step": "await_purchase_alias", "inv_id": inv_id}
            send_message(token, chat_id, "✏️ نام یا برندتان را به انگلیسی بفرستید. عدد هم می‌توانید وارد کنید.\nمثلاً <code>fast vpn</code> به <code>fast_vpn</code> تبدیل می‌شود.",
                         reply_markup={"inline_keyboard": [[{"text": "نام خودکار", "callback_data": f"purchase_auto:{inv_id}"}]]})
        return

    if data.startswith("pay:"):
        _, method, inv_id = data.split(":", 2)
        inv = get_invoice(inv_id)
        if not inv or inv.get("user_id", user_id) != user_id or inv.get("paid") or inv.get("cancelled"):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "پیش‌فاکتور منقضی یا قبلاً پرداخت شده است", "show_alert": True})
            return
        gb = int(inv["gb"])
        raw_m = float(inv["months"])
        months = int(raw_m) if raw_m == int(raw_m) else raw_m
        target_username = inv.get("target_username", "")
        is_traffic = inv.get("kind") == "traffic"
        is_renew = bool(target_username) and not is_traffic
        # Every renewal starts from scratch now (no "add to remaining" mode).
        # Traffic never resets anything, so start_fresh is False for it.
        start_fresh = bool(target_username) and not is_traffic
        purchase_alias = str(inv.get("subscription_alias") or "") if not target_username else ""
        link_proof = str(inv.get("renew_link_proof") or "")
        if target_username and not can_renew_subscription(env, user_id, target_username, link_proof):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "اشتراک متعلق به این حساب نیست", "show_alert": True})
            return
        coupon_code = inv.get("coupon_code", "")
        coupon_pct = float(inv.get("coupon_pct", 0.0) or 0.0)
        if not can_use_coupon(user_id, env):
            coupon_code, coupon_pct = "", 0.0
        price_months = 1 if is_traffic else months
        p = calc_price(gb, price_months, env=env, is_renew=is_renew, coupon_pct=coupon_pct, user_id=user_id,
                       renew_username=target_username if is_renew else "")
        qty = 1 if target_username else int(inv.get("qty", 1))
        if qty > 1 and method != "wallet":
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "پرداخت گروهی فقط از کیف پول است", "show_alert": True})
            return
        if method == "usdt" and p["usdt_amount"] is None:
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "نرخ لحظه‌ای تتر در دسترس نیست؛ لطفاً دقایقی دیگر تلاش کنید", "show_alert": True})
            return
        if method == "wallet":
            claimed = claim_invoice(inv_id)
            if not claimed:
                tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "این پیش‌فاکتور قبلاً پرداخت شده یا منقضی شده است", "show_alert": True})
                return
            if not reserve_coupon(coupon_code, user_id, inv_id, coupon_pct):
                update_invoice(inv_id, {"paid": False})
                tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "کد تخفیف دیگر قابل استفاده نیست", "show_alert": True})
                return
            if qty > 1:
                unit_cost = p["total_toman"]
                order_ids = [secrets.token_hex(4).upper() for _ in range(qty)]
                ok, _ = adjust_wallet_balance(user_id, -qty * unit_cost, note=f"خرید گروهی #{inv_id}",
                                              order_shares=dict.fromkeys(order_ids, unit_cost))
                if not ok:
                    finish_coupon(coupon_code, user_id, inv_id, used=False)
                    update_invoice(inv_id, {"paid": False})
                    tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "موجودی کیف پول کافی نیست", "show_alert": True})
                    return
                tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": f"در حال ساخت {qty} اشتراک"})
                created = 0
                names = branded_panel_names(purchase_alias, numbered=True)
                for oid in order_ids:
                    upstream_rates = []
                    ok_up, _ = charge_upstream_chain(DATA_DIR, gb, rates=upstream_rates)
                    if not ok_up:
                        break
                    try:
                        user = create_panel_user(env, oid, user_id, gb, months, "wallet", name_candidates=names)
                    except Exception:
                        refund_upstream_chain(DATA_DIR, gb, rates=upstream_rates)
                        log.exception("Chat bulk order %s failed", oid)
                        break
                    username = user["username"]
                    sub_url = normalize_sub_url(env, user.get("subscription_url") or "")
                    with orders_lock:
                        orders = load_json(ORDERS_PATH)
                        orders[oid] = {
                            "id": oid, "type": "buy", "user_id": user_id, "gb": gb, "upstream_rates": upstream_rates,
                            "subscription_alias": username if purchase_alias else "",
                            "months": months, "pay_method": "wallet", "total_toman": unit_cost,
                            "status": "approved", "panel_username": username, "sub_url": sub_url,
                            "created_at": int(time.time()),
                        }
                        save_json(ORDERS_PATH, orders)
                    created += 1
                    send_purchase_subscription(token, chat_id, env, user_id, oid, username, sub_url,
                                               gb, months, p, alias=username if purchase_alias else "")
                if created < qty:
                    failed_ids = order_ids[created:]
                    adjust_wallet_balance(
                        user_id, (qty - created) * unit_cost,
                        note=f"برگشت خرید گروهی #{inv_id}",
                        refund_shares=dict.fromkeys(failed_ids, unit_cost),
                        operation_id=f"bulk-refund:{inv_id}",
                    )
                finish_coupon(coupon_code, user_id, inv_id, used=bool(created))
                if created:
                    if get_reseller(user_id):
                        record_reseller_sale(user_id, created * gb, count=created)
                    grant_referral_reward(token, env, user_id)
                bulk_msg = (
                    f"✅ {created} از {qty} اشتراک ساخته شد."
                    if created == qty
                    else f"⚠️ {created} از {qty} اشتراک ساخته شد و مبلغ {qty - created} مورد به کیف پول برگشت."
                )
                edit_message(token, chat_id, msg_id, bulk_msg)
                return
            order_id = secrets.token_hex(4).upper()
            pay_note = f"پرداخت فاکتور ترافیک {gb}GB" if is_traffic else f"پرداخت فاکتور {gb}GB/{months}M"
            ok_bal, new_bal = adjust_wallet_balance(user_id, -p["total_toman"], note=pay_note,
                                                    order_shares={order_id: p["total_toman"]})
            if not ok_bal:
                finish_coupon(coupon_code, user_id, inv_id, used=False)
                update_invoice(inv_id, {"paid": False})
                tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "موجودی کیف پول کافی نیست", "show_alert": True})
                return
            order = {
                "id": order_id,
                "type": "traffic" if is_traffic else ("renew" if target_username else "buy"),
                "start_fresh": start_fresh,
                "subscription_alias": purchase_alias,
                "target_username": target_username,
                "renew_link_proof": link_proof,
                "user_id": user_id,
                "tg_username": cb["from"].get("username") or "-",
                "gb": gb,
                "months": 0 if is_traffic else months,
                "pay_method": "wallet",
                "coupon_code": coupon_code,
                "coupon_ref": inv_id,
                "coupon_pct": coupon_pct,
                "tx_key": f"wallet:{order_id}",
                "total_toman": p["total_toman"],
                "usdt_amount": p["usdt_amount"],
                "usdt_rate": p["usdt_rate"],
                "status": "processing",
                "created_at": int(time.time()),
                "panel_username": target_username if target_username and not is_traffic else "",
                "sub_url": "",
            }
            with orders_lock:
                orders = load_json(ORDERS_PATH)
                orders[order_id] = order
                save_json(ORDERS_PATH, orders)
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "✅ از کیف پول پرداخت شد"})
            try:
                uname = fulfill_approved_order(token, env, order_id, order)
            except FreshRenewalNeedsReview as e:
                log.exception("Wallet renewal %s needs panel reconciliation", order_id)
                send_message(
                    token, chat_id,
                    f"⚠️ سفارش <code>#{order_id}</code> نیازمند بررسی دستی پنل است؛ لطفاً دوباره پرداخت نکنید.\n{html.escape(str(e))}",
                    env=env, user_id=user_id,
                )
                return
            except Exception as e:
                with orders_lock:
                    orders = load_json(ORDERS_PATH)
                    if orders.get(order_id, {}).get("status") != "processing":
                        log.exception("Wallet order %s failed after leaving processing", order_id)
                        send_message(token, chat_id, f"⚠️ سفارش <code>#{order_id}</code> در وضعیت نیمه‌تمام است و نیازمند بررسی پشتیبانی است.", env=env, user_id=user_id)
                        return
                    orders[order_id]["status"] = "refunded"
                    save_json(ORDERS_PATH, orders)
                finish_coupon(coupon_code, user_id, inv_id, used=False)
                adjust_wallet_balance(
                    user_id, p["total_toman"],
                    note=f"برگشت خطای سفارش #{order_id}",
                    refund_shares={order_id: p["total_toman"]},
                    operation_id=f"order-refund:{order_id}",
                )
                send_message(token, chat_id, f"❌ خطا در ساخت اشتراک (مبلغ به کیف پول برگشت خورد): {html.escape(str(e))}", env=env, user_id=user_id)
                return
            if is_traffic:
                edit_message(token, chat_id, msg_id, f"✅ پرداخت از کیف پول انجام شد (موجودی باقیمانده: <b>{fmt_rial(new_bal)}</b>). <b>{gb} گیگابایت</b> به اشتراک <code>{html.escape(uname)}</code> اضافه شد؛ تاریخ انقضا بدون تغییر ماند.")
            else:
                edit_message(token, chat_id, msg_id, f"✅ پرداخت از کیف پول انجام شد (موجودی باقیمانده: <b>{fmt_rial(new_bal)}</b>). اشتراک <code>{html.escape(uname)}</code> ارسال شد.")
            return
        cfg = get_settings(env)
        if method == "card" and str(cfg["card_number"]).strip("0") == "":
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "شماره کارت هنوز توسط مدیریت تنظیم نشده است", "show_alert": True})
            return
        if method == "usdt" and str(cfg["usdt_bep20"]).lower().startswith("0x000000000"):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "آدرس تتر هنوز توسط مدیریت تنظیم نشده است", "show_alert": True})
            return
        # The payable USDT amount is the invoice's stored unique amount
        # (fixed in show_invoice), not a fresh calc_price value — the user
        # pays exactly what the invoice showed. Fall back to a fresh unique
        # amount only if the invoice somehow has none.
        stored_usdt = inv.get("usdt_amount")
        if stored_usdt:
            usdt_amt = max(0.01, float(stored_usdt))
        elif p["usdt_amount"] is not None:
            usdt_amt = unique_usdt_amount(max(0.01, float(p["usdt_amount"])))
        else:
            usdt_amt = 0.0
        receipt_state = {
            "gb": gb,
            "months": 0 if is_traffic else months,
            "kind": "traffic" if is_traffic else ("renew" if is_renew else "buy"),
            "target_username": target_username,
            "renew_link_proof": link_proof,
            "coupon_code": coupon_code,
            "coupon_pct": coupon_pct,
            "quoted_total_toman": p["total_toman"],
            "subscription_alias": purchase_alias,
            "start_fresh": start_fresh,
            "usdt_rate": p["usdt_rate"],
            "usdt_amount": usdt_amt,
        }
        payment_ref, quote = save_payment_quote(
            {"user_id": user_id, "method": method, "receipt_state": receipt_state},
            card_base=p["total_toman"] if method == "card" else None)
        card_amt = quote.get("card_toman", p["total_toman"])
        user_states[user_id] = {**receipt_state, "step": "await_receipt", "payment_ref": payment_ref,
                                "pay_method": method, "card_toman": card_amt}
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        if method == "card":
            instant_note = "⚡ پس از واریز، <b>عکس فیش</b> را همینجا بفرستید تا اشتراک شما <b>بلافاصله و خودکار</b> فعال شود:" if is_card_instant_eligible(env, user_id) else "📸 پس از واریز، <b>عکس فیش</b> را همینجا بفرستید:"
            txt = (
                "💳 <b>پرداخت کارت‌به‌کارت (فعال‌سازی آنی و خودکار)</b>\n\n"
                f"شماره کارت: <code>{html.escape(str(cfg['card_number']))}</code>\n"
                f"به نام: <b>{html.escape(str(cfg['card_owner']))}</b>\n"
                f"مبلغ دقیق و یکتا: <code>{card_amt * 10:,}</code> ریال\n"
                f"شمارهٔ فاکتور: <code>#{payment_ref[-8:]}</code>\n"
                "<i>(عدد رندوم برای شناسایی خودکار واریز شما اضافه شده است)</i>\n\n"
                f"{instant_note}"
            )
        else:
            txt = (
                "🪙 <b>پرداخت تتر (شبکه BEP20 / BSC — تایید خودکار)</b>\n\n"
                f"آدرس ولت BEP20:\n<code>{html.escape(str(cfg['usdt_bep20']))}</code>\n\n"
                f"مبلغ دقیق: <code>{usdt_amt:.6f}</code> USDT\n"
                "<i>(چند رقم رندوم برای شناسایی خودکار واریز شما به مبلغ اضافه شده است؛ دقیقاً همین مبلغ را واریز کنید)</i>\n"
                "<i>(در صورت واریز کمتر یا بیشتر، به پشتیبانی پیام بدهید)</i>\n"
                f"(معادل {fmt_rial(p['total_toman'])} با نرخ {p['usdt_rate']:,})\n\n"
                "⚡ پس از انتقال، <b>فقط هش تراکنش (0x...) یا لینک تراکنش</b> را بفرستید تا بلافاصله تایید شود:"
            )
        edit_message(token, chat_id, msg_id, txt, reply_markup={"inline_keyboard": [[
            {"text": BTN_SEND_RECEIPT, "callback_data": f"receipt:pick:{payment_ref}", "style": "primary"},
        ]]})
        return

    if data == "adm_sales_tree":
        if user_id not in get_admin_ids(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        _, rows = admin_sales_report(DATA_DIR, get_settings(env))
        lines = []
        for row in rows:
            label = f"@{html.escape(row['username'].lstrip('@'))} ({row['user_id']})" if row["username"] else row["user_id"]
            mode = "اختصاصی (ربات اختصاصی دارد)" if row["dedicated"] else "عادی (بدون ربات اختصاصی)"
            line = (f"{'↳ ' * row['depth']}<b>{label}</b> ({mode}) | "
                    f"فروش مستقیم این نماینده در ربات اصلی: {fmt_rial(row['total_toman'])} | {row['approved_count']} سفارش تاییدشده")
            if row["dedicated"]:
                line += (f" | فروش ربات اختصاصی زیرمجموعهٔ این نماینده: {fmt_rial(row['branch_total_toman'])} | "
                         f"{row['branch_approved_count']} سفارش تاییدشده")
            lines.append(line)
        if not lines:
            lines.append("نماینده‌ای در این شاخه ثبت نشده است.")
        header = ("📊 <b>گزارش پلکانی فروش</b>\n"
                  "<i>فروش مستقیم = سفارش‌های ثبت‌شده در همین ربات؛ فروش شاخه = فروش ربات اختصاصی زیرمجموعهٔ آن نماینده.</i>\n\n")
        for start in range(0, len(lines), 10):
            send_message(token, chat_id, header + "\n".join(lines[start:start + 10]))
        return


    if data == "adm_finance_review":
        if user_id not in get_admin_ids(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        rows = finance_review_orders(load_json(ORDERS_PATH))
        if not rows:
            send_message(token, chat_id, "سفارش مالی نیمه‌تمامی وجود ندارد.")
            return
        _type_labels = {"buy": "خرید سرویس", "renew": "تمدید", "topup": "شارژ کیف پول",
                        "reseller_buy": "ساخت سرویس (نماینده)", "reseller_renew": "تمدید (نماینده)",
                        "trial": "تست"}
        _pay_labels = {"wallet": "کیف پول", "wallet_miniapp": "کیف پول (مینی‌اپ)",
                       "card": "کارت‌به‌کارت", "card_miniapp": "کارت‌به‌کارت (مینی‌اپ)",
                       "usdt": "تتر", "usdt_miniapp": "تتر (مینی‌اپ)",
                       "admin_manual": "شارژ دستی ادمین", "admin_miniapp": "شارژ دستی ادمین (مینی‌اپ)"}
        for row in rows:
            reason = str(row["reason"])
            reason_line = (f"دلیل بررسی دستی: {html.escape(reason[len('بررسی دستی:'):].strip())}"
                           if reason.startswith("بررسی دستی:") else f"وضعیت: {html.escape(reason)}")
            tx_line = f"\nشناسه پرداخت: <code>{html.escape(row['tx_hash'])}</code>" if row["tx_hash"] else ""
            send_message(token, chat_id,
                         f"🧾 <code>#{html.escape(row['id'])}</code> | {_type_labels.get(str(row.get('type') or ''), 'سفارش')} | کاربر {row['user_id']} | {fmt_rial(row['total_toman'])}\n"
                         f"روش پرداخت: {_pay_labels.get(str(row.get('pay_method') or ''), str(row.get('pay_method') or '-'))} | تاریخ ثبت سفارش: {row['time_text']}\n"
                         f"{reason_line}{tx_line}")
        return

    if data == "adm_refresh":
        if user_id not in get_admin_ids(env):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "🔄 بروزرسانی شد"})
        show_admin_panel(token, chat_id, env, message_id=msg_id)
        return

    if data == "adm_reset_sales_ask":
        if user_id not in get_admin_ids(env) or is_tenant_bot(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        kb = {
            "inline_keyboard": [[
                {"text": "✅ بله، ریست شود", "callback_data": "adm_reset_sales"},
                {"text": "❌ انصراف", "callback_data": "adm_refresh"},
            ]]
        }
        edit_message(token, chat_id, msg_id, "⚠️ <b>آیا مطمئن هستید که می‌خواهید آمار فروش کل را به ۰ ریست کنید؟</b>\n<i>(هر زمان بخواهید می‌توانید با دکمه «بازگردانی فروش» آمار قبلی را برگردانید.)</i>", reply_markup=kb)
        return

    if data == "adm_reset_sales":
        if user_id not in get_admin_ids(env) or is_tenant_bot(env):
            return
        with settings_file_lock(exclusive=True):
            cur_cfg = load_json(SETTINGS_PATH)
            cur_cfg["prev_sales_reset_at"] = int(cur_cfg.get("sales_reset_at") or 0)
            cur_cfg["sales_reset_at"] = int(time.time())
            save_json(SETTINGS_PATH, cur_cfg)
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "✅ آمار فروش کل ریست شد"})
        show_admin_panel(token, chat_id, env, message_id=msg_id)
        return

    if data == "adm_restore_sales":
        if user_id not in get_admin_ids(env) or is_tenant_bot(env):
            return
        with settings_file_lock(exclusive=True):
            cur_cfg = load_json(SETTINGS_PATH)
            cur_cfg["sales_reset_at"] = int(cur_cfg.get("prev_sales_reset_at") or 0)
            cur_cfg["prev_sales_reset_at"] = 0
            save_json(SETTINGS_PATH, cur_cfg)
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "↩️ آمار فروش قبلی بازگردانی شد"})
        show_admin_panel(token, chat_id, env, message_id=msg_id)
        return

    if data == "my_tickets":
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        with tickets_file_lock():
            mine = sorted(
                (tk for tk in load_json(TICKETS_PATH).values() if int(tk.get("user_id") or 0) == user_id),
                key=lambda x: int(x.get("updated_at") or 0),
                reverse=True,
            )
        if not mine:
            send_message(token, chat_id, "🎫 هنوز تیکتی ثبت نکرده‌اید. پیام خود را همینجا بفرستید تا تیکت جدید ساخته شود.", env=env, user_id=user_id)
            user_states[user_id] = {"step": "await_support"}
            return
        st_map = {"waiting_admin": "⏳ در انتظار پاسخ", "answered": "💬 پاسخ داده شد", "closed": "🔒 بسته‌شده"}
        rows = []
        for tk in mine[:8]:
            subj = str(tk.get("subject") or "تیکت پشتیبانی")[:40]
            rows.append([{"text": f"{st_map.get(tk.get('status'), tk.get('status'))} #{tk['id']} • {subj}", "callback_data": f"usr_tk_view:{tk['id']}"}])
        rows.append([{"text": "✏️ تیکت جدید", "callback_data": "my_tickets_new"}])
        rows.append([{"text": "🏠 بازگشت به منوی اصلی", "callback_data": "home_back"}])
        edit_message(token, chat_id, msg_id, "🎫 <b>تیکت‌های شما</b>\n\nبرای خواندن گفت‌وگو روی یک تیکت بزنید:", reply_markup={"inline_keyboard": rows})
        return

    if data == "my_tickets_new":
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_support"}
        send_message(token, chat_id, "✏️ پیام، سوال یا اسکرین‌شات خود را بفرستید تا تیکت جدید ساخته شود:", env=env, user_id=user_id)
        return

    if data.startswith("usr_tk_view:"):
        tid = data.split(":", 1)[1]
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        with tickets_file_lock():
            tk = load_json(TICKETS_PATH).get(tid)
        if not tk or int(tk.get("user_id") or 0) != user_id:
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "تیکت یافت نشد", "show_alert": True})
            return
        txt, kb = render_user_ticket_thread(tk)
        edit_message(token, chat_id, msg_id, txt, reply_markup=kb)
        return

    if data.startswith("usr_tk_close:") or data.startswith("usr_tk_reopen:"):
        reopen = data.startswith("usr_tk_reopen:")
        tid = data.split(":", 1)[1]
        with tickets_file_lock():
            tickets = load_json(TICKETS_PATH)
            tk = tickets.get(tid)
            if not tk or int(tk.get("user_id") or 0) != user_id:
                tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "تیکت یافت نشد", "show_alert": True})
                return
            tk["status"] = "waiting_admin" if reopen else "closed"
            tk["updated_at"] = int(time.time())
            save_json(TICKETS_PATH, tickets)
        verb = "باز شد" if reopen else "بسته شد"
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": f"تیکت #{tid} {verb}"})
        for adm_id in get_admin_ids(env):
            try:
                send_message(token, adm_id, f"🎫 کاربر <code>{user_id}</code> تیکت <code>#{tid}</code> را {'باز کرد' if reopen else 'بست'}.")
            except Exception:
                pass
        # Re-render the thread so the buttons match the new state.
        txt, kb = render_user_ticket_thread(tk)
        edit_message(token, chat_id, msg_id, txt, reply_markup=kb)
        return

    if data.startswith("usr_tk_reply:"):
        tid = data.split(":", 1)[1]
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_support", "ticket_id": tid}
        send_message(token, chat_id, f"↩️ پاسخ خود برای تیکت <code>#{html.escape(tid)}</code> را بنویسید:", env=env, user_id=user_id)
        return

    if data.startswith("adm_tk_reply:"):
        if user_id not in get_admin_ids(env):
            return
        tid = data.split(":", 1)[1]
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_tk_reply", "ticket_id": tid}
        send_message(token, chat_id, f"↩️ پاسخ خود برای تیکت <code>#{html.escape(tid)}</code> را بنویسید:", env=env, user_id=user_id)
        return

    if data.startswith("adm_tk_close:"):
        if user_id not in get_admin_ids(env):
            return
        tid = data.split(":", 1)[1]
        with tickets_file_lock():
            tickets = load_json(TICKETS_PATH)
            tk = tickets.get(tid)
            if tk:
                tk["status"] = "closed"
                tk["updated_at"] = int(time.time())
                save_json(TICKETS_PATH, tickets)
            try:
                send_message(
                    token,
                    int(tk["user_id"]),
                    f"🔒 <b>تیکت پشتیبانی <code>#{tid}</code> بسته شد.</b>\n"
                    "از همراهی شما سپاسگزاریم؛ در صورت بروز هرگونه مشکل یا پرسش دیگر، می‌توانید تیکت جدیدی ثبت فرمایید.",
                )
            except Exception:
                pass
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": f"تیکت #{tid} بسته شد"})
        return

    if data.startswith("adm_reply:"):
        if user_id not in get_admin_ids(env):
            return
        target_uid = int(data.split(":", 1)[1])
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_admin_reply", "target_uid": target_uid}
        send_message(token, chat_id, f"↩️ پاسخ خود برای کاربر <code>{target_uid}</code> را بنویسید:", env=env, user_id=user_id)
        return

    if data == "adm_wallet":
        if user_id not in get_admin_ids(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        with users_file_lock(USERS_PATH):
            users = load_json(USERS_PATH)
        recent = sorted(
            [(int(k), v) for k, v in users.items() if k.isdigit()],
            key=lambda kv: int(kv[1].get("last_seen") or 0),
            reverse=True,
        )[:8]
        kb_rows = []
        for uid_i, rec in recent:
            un = rec.get("username") or str(uid_i)
            bal_i = int(rec.get("balance_toman") or 0)
            kb_rows.append([{"text": f"👤 @{un} ({fmt_rial(bal_i)})", "callback_data": f"adm_w_pick:{uid_i}"}])
        kb_rows.append([{"text": "✏️ وارد کردن آیدی یا @یوزرنیم", "callback_data": "adm_w_search"}])
        kb_rows.append([{"text": "🔙 بازگشت به پنل", "callback_data": "adm_refresh"}])
        edit_message(token, chat_id, msg_id, "👛 <b>شارژ/تغییر دستی کیف پول</b>\n\nکاربر مورد نظر را انتخاب کنید:", reply_markup={"inline_keyboard": kb_rows})
        return

    if data == "adm_backup":
        if user_id not in get_admin_ids(env) or is_tenant_bot(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "⏳ در حال ساخت بکاپ..."})
        send_backup_zip(token, env, targets={user_id}, use_backup_bot=False)
        return

    if data == "adm_restore":
        if user_id not in get_admin_ids(env) or is_tenant_bot(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_restore_zip"}
        send_message(
            token,
            chat_id,
            "♻️ <b>بازیابی کامل از بکاپ (Restore)</b>\n\n"
            "فایل زیپ بکاپ (<code>.zip</code>) را همینجا ارسال کنید تا دیتابیس و تنظیمات ربات اصلی و <b>تمام ربات‌های نماینده</b> به‌صورت خودکار بازیابی و راه‌اندازی شوند.",
            env=env,
            user_id=user_id,
        )
        return

    if data == "adm_toggle_backup":
        if user_id not in get_admin_ids(env) or is_tenant_bot(env):
            return
        cur = bool(get_settings(env).get("backup_enabled", True))
        update_setting(env, "backup_enabled", not cur)
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "✅ وضعیت بکاپ خودکار تغییر یافت"})
        show_admin_panel(token, chat_id, env, message_id=msg_id)
        return

    if data == "adm_report_today":
        if user_id not in get_admin_ids(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        now_utc = datetime.now(timezone.utc)
        tehran_now = now_utc + timedelta(hours=3, minutes=30)
        tehran_midnight = tehran_now.replace(hour=0, minute=0, second=0, microsecond=0)
        start_ts = int((tehran_midnight - timedelta(hours=3, minutes=30)).timestamp())
        rep = build_sales_report(start_ts, int(time.time()) + 1, f"گزارش فروش امروز ({_fmt_jalali_date(tehran_now)})", user_id)
        send_message(token, chat_id, rep, env=env, user_id=user_id)
        return

    if data.startswith(("adm_rst_ask:", "adm_rst_off:", "adm_rst_on:")):
        if user_id not in get_admin_ids(env):
            return
        action, reseller = data.split(":", 1)
        with resellers_file_lock():
            reseller_known = reseller in load_json(RESELLERS_PATH)
        if not reseller.isascii() or not reseller.isdecimal() or not reseller_known:
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        if action == "adm_rst_ask":
            edit_message(token, chat_id, msg_id, f"آیا همهٔ اشتراک‌های ساخته‌شده توسط نماینده <code>{reseller}</code> در پنل غیرفعال شوند؟ (اشتراک‌های ربات اختصاصی او هم شامل می‌شوند.)",
                         reply_markup={"inline_keyboard": [[
                             {"text": "⛔ تأیید غیرفعال‌سازی", "callback_data": f"adm_rst_off:{reseller}"},
                             {"text": "انصراف", "callback_data": f"adm_res_view:{reseller}"},
                         ]]})
            return
        try:
            result = set_reseller_users_status(env, int(reseller), "active" if action == "adm_rst_on" else "disabled")
        except (ValueError, OSError) as exc:
            result = str(exc)
        edit_message(token, chat_id, msg_id, html.escape(result), reply_markup={"inline_keyboard": [[
            {"text": "بازگشت به نماینده", "callback_data": f"adm_res_view:{reseller}"},
        ]]})
        return


    if data.startswith("adm_res_view:"):
        if user_id not in get_admin_ids(env):
            return
        uid = data.split(":", 1)[1]
        with resellers_file_lock():
            record = load_json(RESELLERS_PATH).get(uid)
        if not uid.isascii() or not uid.isdecimal() or not record:
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        stats = reseller_account_stats(uid, load_json(ORDERS_PATH))
        username = load_json(USERS_PATH).get(uid, {}).get("username")
        title = f"@{html.escape(username)} · " if username else ""
        balance = get_wallet_balance(int(uid))
        rate = record.get("price_per_gb") or get_settings(env)["reseller_price_per_gb"]
        suspended = len(reseller_user_controls().get(uid) or {})
        status = "فعال" if record.get("active") else "غیرفعال"
        lines = [
            f"💼 <b>{title}{uid}</b> | {status}",
            f"\n<b>حساب مالی این نماینده</b>\nموجودی کیف پول این نماینده: {fmt_rial(balance)}\nمجموع شارژهای تاییدشدهٔ کیف پول این نماینده: {fmt_rial(stats['topup_toman'])}",
            f"مجموع هزینهٔ خرید اشتراک توسط این نماینده: {fmt_rial(stats['total_spent_toman'])}\nتعرفهٔ این نماینده: {fmt_rial(int(rate))} به ازای هر گیگابایت",
            f"\n<b>کاربران و اشتراک‌ها</b>\nاشتراک‌های ساخته‌شده توسط این نماینده: {stats['accounts_created']:,} اشتراک\nکاربران تعلیق‌شده توسط مدیریت: {suspended:,} کاربر",
        ]
        if record.get("sub_bot_username"):
            lines.append(f"ربات اختصاصی این نماینده: @{html.escape(record['sub_bot_username'])}\nکاربران ربات اختصاصی: {stats['sub_bot_users_count']:,} کاربر\nفروش ربات اختصاصی (سفارش‌های تاییدشدهٔ مشتریان آن ربات): {fmt_rial(stats['sub_bot_sales_toman'])}")
        rows = [
            [{"text": "⛔ غیرفعال‌سازی کاربران", "callback_data": f"adm_rst_ask:{uid}"}],
            [{"text": "✅ فعال‌سازی کاربران", "callback_data": f"adm_rst_on:{uid}"}],
        ]
        if record.get("active"):
            rows.append([{"text": "لغو نمایندگی", "callback_data": f"adm_res_off:{uid}"}])
        rows.append([{"text": "بازگشت به نمایندگان", "callback_data": "adm_resellers"}])
        edit_message(token, chat_id, msg_id, "\n".join(lines), reply_markup={"inline_keyboard": rows})
        return

    if data == "adm_resellers" or data.startswith("adm_resellers:"):
        if user_id not in get_admin_ids(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        with resellers_file_lock():
            res_all = load_json(RESELLERS_PATH)
        users = load_json(USERS_PATH)
        entries = sorted((uid for uid in res_all if uid.isascii() and uid.isdecimal()),
                         key=lambda uid: (not res_all[uid].get("active"), uid))
        active_count = sum(bool(res_all[uid].get("active")) for uid in entries)
        page_count = max(1, (len(entries) + 7) // 8)
        page = min(page_count - 1, int(data.partition(":")[2] or 0))
        kb_rows = [[{"text": "➕ افزودن نماینده با آیدی", "callback_data": "adm_res_add"}]]
        for uid in entries[page * 8:(page + 1) * 8]:
            username = users.get(uid, {}).get("username")
            marker = "🟢" if res_all[uid].get("active") else "⚪"
            label = f"@{username} · {uid}" if username else uid
            kb_rows.append([{"text": f"{marker} {label}", "callback_data": f"adm_res_view:{uid}"}])
        navigation = []
        if page > 0:
            navigation.append({"text": "قبلی", "callback_data": f"adm_resellers:{page - 1}"})
        if page + 1 < page_count:
            navigation.append({"text": "بعدی", "callback_data": f"adm_resellers:{page + 1}"})
        if navigation:
            kb_rows.append(navigation)
        kb_rows.append([{"text": "🔙 بازگشت به پنل", "callback_data": "adm_refresh"}])
        title = f"💼 <b>مدیریت نمایندگان</b>\n\nفعال: {active_count} | غیرفعال: {len(entries) - active_count}"
        if page_count > 1:
            title += f"\nصفحه {page + 1} از {page_count}"
        edit_message(token, chat_id, msg_id, title, reply_markup={"inline_keyboard": kb_rows})
        return

    if data == "adm_res_add":
        if user_id not in get_admin_ids(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_admin_reseller_add"}
        send_message(token, chat_id, "💼 آیدی عددی تلگرام نماینده را بفرستید (اختیاری: قیمت هر گیگ):\n<code>USER_ID [PRICE]</code>\nمثال: <code>123456789 5000</code>", env=env, user_id=user_id)
        return

    if data.startswith("adm_res_ok:") or data.startswith("adm_res_no:") or data.startswith("adm_res_off:"):
        if user_id not in get_admin_ids(env):
            return
        act, t_uid_s = data.split(":", 1)
        t_uid = int(t_uid_s)
        if act == "adm_res_ok":
            set_reseller(t_uid, active=True)
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "✅ نماینده فعال شد"})
            try:
                tg_api(token, "editMessageReplyMarkup", {"chat_id": chat_id, "message_id": msg_id, "reply_markup": {"inline_keyboard": []}})
            except Exception:
                pass
            send_message(token, chat_id, f"✅ کاربر <code>{t_uid}</code> به عنوان نماینده فعال شد (تعرفه: {fmt_rial(get_reseller_price_per_gb(t_uid, env))} به ازای هر گیگابایت).")
            try:
                send_message(token, t_uid, "🎉 <b>درخواست نمایندگی شما تایید شد!</b>\nاز دکمهٔ <b>💼 پنل نمایندگی</b> در منو استفاده کنید.", env=env, user_id=t_uid)
            except Exception:
                pass
        elif act == "adm_res_no":
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "❌ رد شد"})
            try:
                tg_api(token, "editMessageReplyMarkup", {"chat_id": chat_id, "message_id": msg_id, "reply_markup": {"inline_keyboard": []}})
            except Exception:
                pass
            send_message(token, chat_id, f"❌ درخواست نمایندگی <code>{t_uid}</code> رد شد.")
            try:
                send_message(token, t_uid, "❌ درخواست نمایندگی شما تایید نشد.", env=env, user_id=t_uid)
            except Exception:
                pass
        else:
            deactivate_reseller(t_uid)
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": f"🚫 نمایندگی کاربر {t_uid} لغو شد"})
            show_admin_panel(token, chat_id, env, message_id=msg_id)
        return

    if data == "adm_cycle_card_mode":
        if user_id not in get_admin_ids(env):
            return
        cur = str(get_settings(env).get("card_instant_mode", "all"))
        nxt = {"all": "trusted", "trusted": "off", "off": "all"}.get(cur, "all")
        update_setting(env, "card_instant_mode", nxt)
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": f"✅ حالت کارت‌به‌کارت: {nxt}"})
        show_admin_panel(token, chat_id, env, message_id=msg_id)
        return

    if data.startswith("adm_audit_ok:") or data.startswith("adm_audit_fake:"):
        if user_id not in get_admin_ids(env):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "فقط ادمین مجاز است", "show_alert": True})
            return
        act, order_id = data.split(":", 1)
        audit_order = load_json(ORDERS_PATH).get(order_id, {})
        if act == "adm_audit_fake" and audit_order.get("type") in ("renew", "reseller_renew", "traffic"):
            ok, message = revert_approved_order(env, order_id, token=token, rejected_renewal=True)
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": message[:180], "show_alert": not ok})
            if ok:
                _flag_card_manual_review(str(audit_order["user_id"]))
                try:
                    tg_api(token, "editMessageReplyMarkup", {"chat_id": chat_id, "message_id": msg_id, "reply_markup": {"inline_keyboard": []}})
                except Exception:
                    pass
            return
        with orders_lock:
            orders = load_json(ORDERS_PATH)
            order = orders.get(order_id)
            valid_order_status = (
                bool(order)
                and (
                    order.get("status") == "approved"
                    or (act == "adm_audit_ok" and order.get("status") == "renewal_review")
                )
            )
            valid_audit_status = (
                bool(order)
                and (
                    order.get("audit_status") == "pending_review"
                    or (act == "adm_audit_fake" and order.get("audit_status") == "rejecting_topup")
                )
            )
            if not valid_order_status or not valid_audit_status:
                tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "این سفارش در انتظار بررسی رسید نیست", "show_alert": True})
                return
            if act == "adm_audit_ok":
                order["audit_status"] = "verified"
                save_json(ORDERS_PATH, orders)
                tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "✅ واریز تایید نهایی شد"})
                try:
                    tg_api(token, "editMessageReplyMarkup", {"chat_id": chat_id, "message_id": msg_id, "reply_markup": {"inline_keyboard": []}})
                except Exception:
                    pass
                send_message(token, chat_id, f"✅ واریز سفارش <code>#{order_id}</code> (مبلغ <code>{order['total_toman'] * 10:,}</code> ریال) تایید نهایی شد.")
                try:
                    send_message(token, int(order["user_id"]), f"✅ رسید سفارش <code>#{order_id}</code> به تأیید نهایی مدیریت رسید.")
                except Exception:
                    log.exception("Could not notify customer of verified receipt %s", order_id)
                return
            if order.get("type") == "topup" and "credited_revenue_owner" in order:
                # Ledger-based fake-top-up reversal (replaces the old
                # created_at-based rejection_subscriptions + full-amount
                # debit): the unspent fake share is deducted first,
                # wallet-paid orders are reversed newest-to-oldest from the
                # withdrawal ledger, and only the healthy share is refunded.
                order["audit_status"] = "rejecting_topup"
                save_json(ORDERS_PATH, orders)
                target_uid = str(order["user_id"])
                try:
                    done, message = reverse_rejected_topup(env, order_id, orders, token)
                except Exception:
                    log.exception("Could not finish rejecting wallet top-up %s", order_id)
                    tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "رد رسید ثبت شد؛ ربات مراحل باقی‌ماندهٔ برگشت شارژ را خودکار دوباره بررسی می‌کند.", "show_alert": True})
                    return
                if done:
                    tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": f"رسید رد شد؛ شارژ #{order_id} لغو شد. کاربر مسدود نشد."})
                    try:
                        tg_api(token, "editMessageReplyMarkup", {"chat_id": chat_id, "message_id": msg_id, "reply_markup": {"inline_keyboard": []}})
                    except Exception:
                        pass
                    send_message(token, chat_id, f"🚫 رسید شارژ <code>#{order_id}</code> به مبلغ {fmt_rial(int(order.get('total_toman') or 0))} رد شد و برگشت خورد.")
                    send_message(token, int(target_uid), f"رسید شارژ #{order_id} به مبلغ {fmt_rial(int(order['total_toman'] or 0))} تأیید نشد. اعتبار آن از کیف پول شما کسر شد و رسیدهای بعدی کارت‌به‌کارت نیاز به تأیید دستی دارند.")
                else:
                    tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": message[:180], "show_alert": True})
                return
            order_copy = dict(order)
            if order_copy.get("type") == "topup":
                order["status"] = "rejected"
                order["audit_status"] = "fake"
                save_json(ORDERS_PATH, orders)
            else:
                gb_chk = int(order_copy.get("gb") or 0)
                if gb_chk > 0 and missing_upstream_rates(DATA_DIR, order_copy.get("upstream_rates")):
                    tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "نرخ عمدهٔ زمان خرید ثبت نشده است؛ نیاز به بررسی دستی", "show_alert": True})
                    return
                order["status"] = "reverting"
                save_json(ORDERS_PATH, orders)

        target_uid = order_copy["user_id"]
        action_note = ""
        rev_owner = int(order_copy.get("credited_revenue_owner") or 0) or get_revenue_owner_uid(env)
        if order_copy.get("type") == "topup":
            _flag_card_manual_review(str(target_uid))
            _, rem_b = adjust_wallet_balance_at(USERS_PATH, target_uid, -int(order_copy["total_toman"]), note=f"کسر شارژ جعلی #{order_id}", allow_grace=True)
            if rev_owner and str(target_uid) != str(rev_owner):
                add_sales_wallet_balance(rev_owner, -int(order_copy["total_toman"]), note=f"کسر فیش جعلی #{order_id}", exclude_order_id=order_id)
            disabled_cnt = 0
            with orders_lock:
                recent_subs = [
                    o.get("panel_username") for o in load_json(ORDERS_PATH).values()
                    if str(o.get("user_id")) == str(target_uid)
                    and o.get("status") == "approved"
                    and o.get("type") in ("buy", "reseller_buy")
                    and o.get("panel_username")
                    and int(o.get("created_at") or 0) >= int(order_copy.get("credited_at") or order_copy.get("created_at") or 0) - 1
                ]
            for un_s in set(recent_subs):
                try:
                    panel_request(env, f"/api/user/{urllib.parse.quote(un_s, safe='')}", method="PUT", body={"status": "disabled"})
                    disabled_cnt += 1
                except Exception:
                    pass
            action_note = (f"مبلغ شارژ {fmt_rial(int(order_copy['total_toman'] or 0))} از کیف پول کاربر کسر شد "
                           f"(موجودی بعد: {fmt_rial(rem_b)})؛ اشتراک‌های غیرفعال‌شده: {disabled_cnt} اشتراک")
        else:
            panel_uname = str(order_copy.get("panel_username") or "")
            if panel_uname:
                user_path = f"/api/user/{urllib.parse.quote(panel_uname, safe='')}"
                try:
                    panel_request(env, user_path, method="PUT", body={"status": "disabled"})
                    pu_chk = panel_request(env, user_path)
                    if pu_chk.get("status") != "disabled":
                        raise RuntimeError("پنل غیرفعال شدن اشتراک را تأیید نکرد")
                    action_note = f"اشتراک <code>{html.escape(panel_uname)}</code> در پنل غیرفعال شد"
                except Exception as e:
                    with orders_lock:
                        orders = load_json(ORDERS_PATH)
                        if orders.get(order_id, {}).get("status") == "reverting":
                            orders[order_id]["status"] = "approved"
                            save_json(ORDERS_PATH, orders)
                    tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": f"خطا در غیرفعال‌سازی: {str(e)[:140]}", "show_alert": True})
                    return
            gb_val = int(order_copy.get("gb") or 0)
            if gb_val > 0:
                refund_upstream_chain(DATA_DIR, gb_val, note=f"کسر فیش جعلی #{order_id}", rates=order_copy.get("upstream_rates"))
                if (order_copy.get("type") or "").startswith("reseller_") or get_reseller(int(target_uid)):
                    record_reseller_sale(int(target_uid), -gb_val, count=-1)
            if rev_owner and str(target_uid) != str(rev_owner) and order_copy.get("pay_method") in ("card", "usdt", "card_miniapp", "usdt_miniapp"):
                add_sales_wallet_balance(rev_owner, -int(order_copy.get("total_toman") or 0), note=f"کسر فیش جعلی #{order_id}", exclude_order_id=order_id)
            with orders_lock:
                orders = load_json(ORDERS_PATH)
                if order_id in orders:
                    orders[order_id]["status"] = "rejected"
                    orders[order_id]["audit_status"] = "fake"
                    save_json(ORDERS_PATH, orders)
            _flag_card_manual_review(str(target_uid))

        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "🚫 رسید رد شد"})
        try:
            tg_api(token, "editMessageReplyMarkup", {"chat_id": chat_id, "message_id": msg_id, "reply_markup": {"inline_keyboard": []}})
        except Exception:
            pass
        send_message(token, chat_id, f"🚫 رسید سفارش <code>#{order_id}</code> به مبلغ {fmt_rial(int(order_copy.get('total_toman') or 0))} رد شد.\n• {action_note}\n• رسیدهای بعدی کارت‌به‌کارت کاربر <code>{target_uid}</code> نیاز به تأیید دستی دارند.")
        try:
            send_message(token, target_uid, f"🚫 سفارش <code>#{order_id}</code> به دلیل تأیید نشدن واریز لغو شد. رسیدهای بعدی کارت‌به‌کارت شما پس از بررسی مدیریت تأیید می‌شوند.")
        except Exception:
            pass
        return

    if data == "adm_toggle_maint":
        if user_id not in get_admin_ids(env):
            return
        cur = bool(get_settings(env).get("maintenance_mode", False))
        update_setting(env, "maintenance_mode", not cur)
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "✅ حالت تعمیر تغییر یافت"})
        show_admin_panel(token, chat_id, env, message_id=msg_id)
        return

    if data == "adm_toggle_force_join":
        if user_id not in get_admin_ids(env):
            return
        cur = bool(get_settings(env).get("force_join_enabled", False))
        update_setting(env, "force_join_enabled", not cur)
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "✅ وضعیت قفل کانال تغییر یافت"})
        show_admin_panel(token, chat_id, env, message_id=msg_id)
        return

    if data == "adm_find_user":
        if user_id not in get_admin_ids(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_find_user"}
        send_message(token, chat_id, "🔍 آیدی عددی تلگرام کاربر یا نام کاربری اکانت پنل (مثلاً <code>u_a1b2c3d4</code>) را بفرستید:", env=env, user_id=user_id)
        return

    if data.startswith("adm_u_botblock:"):
        if user_id not in get_admin_ids(env):
            return
        t_uid = int(data.split(":", 1)[1])
        blk, _ = is_user_blocked(t_uid)
        with users_file_lock(USERS_PATH):
            users = load_json(USERS_PATH)
            u_rec = users.setdefault(str(t_uid), {"first_seen": int(time.time()), "last_seen": int(time.time())})
            u_rec["blocked"] = not blk
            u_rec["blocked_until"] = 0
            save_json(USERS_PATH, users)
        if blk:
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "🔓 مسدودیت رفع شد"})
            send_message(token, chat_id, f"🔓 مسدودیت کاربر <code>{t_uid}</code> در ربات رفع شد.", env=env, user_id=user_id)
            try:
                send_message(token, t_uid, "✅ مسدودیت حساب شما توسط مدیریت رفع شد و می‌توانید دوباره از ربات استفاده کنید.", env=env, user_id=t_uid)
            except Exception:
                pass
        else:
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "⛔ کاربر مسدود شد"})
            send_message(token, chat_id, f"⛔ کاربر <code>{t_uid}</code> به‌صورت دستی در ربات مسدود شد.", env=env, user_id=user_id)
            try:
                send_message(token, t_uid, "⛔ دسترسی شما به ربات توسط مدیریت مسدود شد.")
            except Exception:
                pass
        return

    if data.startswith("adm_u_wallet:"):
        if user_id not in get_admin_ids(env):
            return
        t_uid = int(data.split(":", 1)[1])
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        show_admin_wallet_user(token, chat_id, env, t_uid, message_id=msg_id)
        return

    if data == "adm_w_search":
        if user_id not in get_admin_ids(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_admin_wallet_user"}
        send_message(token, chat_id, "✏️ آیدی عددی یا <code>@username</code> کاربر را بفرستید:", env=env, user_id=user_id)
        return

    if data.startswith("adm_w_pick:"):
        if user_id not in get_admin_ids(env):
            return
        t_uid = int(data.split(":", 1)[1])
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        show_admin_wallet_user(token, chat_id, env, t_uid, message_id=msg_id)
        return

    if data.startswith("adm_w_custom:"):
        if user_id not in get_admin_ids(env):
            return
        t_uid = int(data.split(":", 1)[1])
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_admin_wallet_amt", "target_uid": t_uid}
        send_message(token, chat_id, f"✏️ مبلغ تغییر کیف پول برای <code>{t_uid}</code> را بفرستید:\n(مثلاً <code>1000000</code> برای افزایش یا <code>-500000</code> برای کسر)", env=env, user_id=user_id)
        return

    if data.startswith("adm_w_do:") or data.startswith("adm_w_zero:"):
        if user_id not in get_admin_ids(env):
            return
        if data.startswith("adm_w_zero:"):
            t_uid = int(data.split(":", 1)[1])
            cur_b = get_wallet_balance(t_uid)
            delta = -cur_b
        else:
            _, uid_s, d_s = data.split(":", 2)
            t_uid, delta = int(uid_s), int(d_s)
        if delta != 0:
            ok, new_bal = adjust_admin_wallet(env, t_uid, delta, admin_uid=user_id, note="تغییر دکمه‌ای مدیریت")
            if not ok:
                tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "موجودی کافی برای کسر نیست", "show_alert": True})
                return
            if delta > 0:
                try:
                    send_message(token, t_uid, wallet_topup_message(delta, new_bal), env=env, user_id=t_uid)
                except Exception:
                    pass
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "✅ انجام شد"})
        show_admin_wallet_user(token, chat_id, env, t_uid, message_id=msg_id)
        return

    if data.startswith("adm_u_addgb:") or data.startswith("adm_u_adddays:") or data.startswith("adm_u_toggle:"):
        if user_id not in get_admin_ids(env):
            return
        parts = data.split(":")
        act, uname = parts[0], parts[1]
        try:
            pu = panel_request(env, f"/api/user/{urllib.parse.quote(uname)}")
            if act == "adm_u_addgb":
                add_gb = int(parts[2])
                upstream_rates = []
                ok_up, err_up = charge_upstream_chain(DATA_DIR, add_gb, note=f"هدیه ادمین +{add_gb}GB ({uname})", rates=upstream_rates)
                if not ok_up:
                    tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "موجودی بالادست کافی نیست", "show_alert": True})
                    send_message(token, chat_id, err_up, env=env, user_id=user_id)
                    return
                try:
                    add_b = add_gb * 1024 * 1024 * 1024
                    new_lim = int(pu.get("data_limit") or 0) + add_b
                    panel_request(env, f"/api/user/{urllib.parse.quote(uname)}", method="PUT", body={"data_limit": new_lim})
                except Exception:
                    refund_upstream_chain(DATA_DIR, add_gb, note=f"برگشت خطای هدیه ({uname})", rates=upstream_rates)
                    raise
                msg_ok = f"✅ +{parts[2]} گیگ به <code>{html.escape(uname)}</code> اضافه شد."
            elif act == "adm_u_adddays":
                now_ts = int(time.time())
                cur_exp = pu.get("expire")
                base_ts = cur_exp if isinstance(cur_exp, (int, float)) and cur_exp > now_ts else now_ts
                new_exp = int(base_ts) + int(parts[2]) * 86400
                panel_request(env, f"/api/user/{urllib.parse.quote(uname)}", method="PUT", body={"expire": new_exp, "status": "active"})
                msg_ok = f"✅ +{parts[2]} روز به <code>{html.escape(uname)}</code> اضافه شد."
            else:
                new_st = "disabled" if pu.get("status") == "active" else "active"
                panel_request(env, f"/api/user/{urllib.parse.quote(uname)}", method="PUT", body={"status": new_st})
                msg_ok = f"✅ وضعیت <code>{html.escape(uname)}</code> به <b>{new_st}</b> تغییر یافت."
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "✅ انجام شد"})
            send_message(token, chat_id, msg_ok, env=env, user_id=user_id)
        except Exception as e:
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "❌ خطا", "show_alert": True})
            send_message(token, chat_id, f"❌ خطا: {html.escape(str(e))}", env=env, user_id=user_id)
        return

    if data == "adm_update_bot":
        if user_id not in get_admin_ids(env) or is_tenant_bot(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "⏳ در حال بررسی آپدیت..."})
        try:
            changed = update_installed_bot(env)
            message = "✅ نسخه دریافت شد. درخواست راه‌اندازی مجدد ثبت شد." if changed else "✅ آخرین نسخه نصب است."
        except Exception as e:
            message = f"❌ خطا در آپدیت از گیت‌هاب: {html.escape(str(e))}"
        send_message(token, chat_id, message, env=env, user_id=user_id)
        return

    if data == "adm_toggle_trial":
        if user_id not in get_admin_ids(env):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
            return
        cur = get_settings(env).get("trial_enabled", True)
        update_setting(env, "trial_enabled", not cur)
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "✅ وضعیت تست تغییر یافت"})
        show_admin_panel(token, chat_id, env, message_id=msg_id)
        return

    if data == "adm_toggle_gift":
        if user_id not in get_admin_ids(env):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
            return
        cur = get_settings(env).get("gift_enabled", False)
        update_setting(env, "gift_enabled", not cur)
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "✅ وضعیت قرعه‌کشی تغییر یافت"})
        show_admin_panel(token, chat_id, env, message_id=msg_id)
        return

    if data == "adm_gift_draw":
        if user_id not in get_admin_ids(env):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "🎲 در حال قرعه‌کشی…"})
        ok_g, msg_g, _w = run_daily_gift_draw(token, env, manual=True)
        send_message(token, chat_id, f"{'✅' if ok_g else '⚠️'} {msg_g}", env=env, user_id=user_id)
        return

    if data == "adm_coupons":
        if user_id not in get_admin_ids(env):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        with coupons_file_lock():
            coupons = load_json(COUPONS_PATH)
        lines = ["🎟 <b>مدیریت کدهای تخفیف:</b>\n"]
        kb_rows = [[{"text": "➕ ساخت کد تخفیف جدید", "callback_data": "adm_coupon_add"}]]
        kb_rows.append([{"text": "🎯 ساخت تخفیف اختصاصی کاربر", "callback_data": "adm_coupon_personal"}])
        if not coupons:
            lines.append("هنوز کد تخفیفی ساخته نشده است.")
        else:
            for code, item in list(coupons.items())[-12:]:
                used_cnt = len(item.get("used_by", []))
                pct_v = item.get("pct") if item.get("pct") is not None else item.get("percent", 0)
                max_v = item.get("max_uses", "∞")
                owner = item.get("owner_uid")
                owner_label = f" | آیدی {html.escape(str(owner))}" if owner else ""
                lines.append(f"• <code>{html.escape(code)}</code> — {pct_v}٪ (مصرف: {used_cnt}/{max_v}){owner_label}")
                kb_rows.append([{"text": f"🗑 حذف {code}", "callback_data": f"adm_coupon_del:{code}"}])
        kb_rows.append([{"text": "🔙 بازگشت به پنل", "callback_data": "adm_refresh"}])
        edit_message(token, chat_id, msg_id, "\n".join(lines), reply_markup={"inline_keyboard": kb_rows})
        return

    if data == "adm_coupon_personal":
        if user_id not in get_admin_ids(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_personal_coupon"}
        send_message(token, chat_id, "آیدی عددی و درصد تخفیف را بفرستید\nمثال <code>123456789 20</code>\n"
                     "برای تعیین کد دلخواه، آن را در انتها اضافه کنید.", env=env, user_id=user_id)
        return

    if data == "adm_coupon_add":
        if user_id not in get_admin_ids(env):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_admin_coupon"}
        send_message(
            token,
            chat_id,
            "🎟 کد تخفیف جدید را به فرمت زیر بفرستید:\n<code>CODE PERCENT MAX_USES</code>\n\nمثال: <code>OFF20 20 50</code> (کد OFF20 با ۲۰٪ تخفیف برای ۵۰ نفر)",
            env=env,
            user_id=user_id,
        )
        return

    if data.startswith("adm_coupon_del:"):
        if user_id not in get_admin_ids(env):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
            return
        code = data.split(":", 1)[1]
        with coupons_file_lock():
            coupons = load_json(COUPONS_PATH)
            coupons.pop(code, None)
            save_json(COUPONS_PATH, coupons)
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": f"🗑 {code} حذف شد"})
        show_admin_panel(token, chat_id, env, message_id=msg_id)
        return

    if data == "adm_broadcast":
        if user_id not in get_admin_ids(env):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_broadcast"}
        send_message(token, chat_id, "📢 متن پیام همگانی را بفرستید تا پیش‌نمایش آن نمایش داده شود:", env=env, user_id=user_id)
        return

    if data == "adm_broadcast_cancel":
        if user_id not in get_admin_ids(env):
            return
        user_states.pop(user_id, None)
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "لغو شد"})
        edit_message(token, chat_id, msg_id, "❌ ارسال همگانی لغو شد.")
        return

    if data == "adm_broadcast_go":
        if user_id not in get_admin_ids(env):
            return
        st = user_states.pop(user_id, None)
        if not st or st.get("step") != "confirm_broadcast":
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "پیامی در انتظار نیست", "show_alert": True})
            return
        msg_text = st["text"]
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "⏳ در حال ارسال..."})
        edit_message(token, chat_id, msg_id, "⏳ در حال ارسال پیام همگانی...")
        with users_file_lock(USERS_PATH):
            all_uids = [int(k) for k in load_json(USERS_PATH).keys() if k.isdigit()]
        sent_ok, sent_fail = 0, 0
        for uid in all_uids:
            try:
                send_message(token, uid, f"📢 <b>اطلاعیه:</b>\n\n{html.escape(msg_text)}")
                sent_ok += 1
            except Exception:
                sent_fail += 1
            time.sleep(0.05)
        send_message(token, chat_id, f"✅ پیام همگانی ارسال شد.\n• موفق: <b>{sent_ok}</b>\n• ناموفق: <b>{sent_fail}</b>", env=env, user_id=user_id)
        return

    if data.startswith("adm_set:"):
        if user_id not in get_admin_ids(env):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
            return
        key = data.split(":", 1)[1]
        if is_tenant_bot(env) and key in TENANT_LOCKED_SETTINGS:
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "این بخش در ربات نماینده قفل است", "show_alert": True})
            return
        labels = {
            "base_price_per_gb": "قیمت پایه هر گیگ (به ریال، مثلاً 150000)",
            "bulk_threshold_gb": "آستانه حجم عمده (به گیگ، مثلاً 100)",
            "pct_under_threshold": "درصد سود ماهانه زیر آستانه (مثلاً 2)",
            "pct_over_threshold": "درصد سود ماهانه بالای آستانه (مثلاً 1)",
            "renew_discount_pct": "درصد تخفیف تمدید (مثلاً 10)",
            "global_discount_pct": "درصد تخفیف همگانی کمپین (مثلاً 15 و برای غیرفعال 0)",
            "referral_reward_pct": "درصد کد تخفیف پاداش رفرال (مثلاً 20)",
            "max_pending_orders": "حداکثر سفارش در انتظار همزمان برای هر کاربر (مثلاً 2)",
            "force_join_channel": "آیدی کانال قفل اجباری (مثلاً @MyChannel)",
            "trial_gb": "حجم تست رایگان به گیگابایت (مثلاً 1)",
            "trial_hours": "مدت تست رایگان به ساعت (مثلاً 24)",
            "trial_cooldown_days": "فاصله زمانی بین هر تست رایگان به روز (مثلاً 7)",
            "gift_count": "تعداد برنده‌های قرعه‌کشی روزانه (مثلاً 1)",
            "gift_gb": "حجم کانفیگ هدیه قرعه‌کشی به گیگابایت (مثلاً 10)",
            "gift_days": "اعتبار کانفیگ هدیه قرعه‌کشی به روز (مثلاً 30)",
            "gift_hour": "ساعت قرعه‌کشی خودکار به وقت تهران (0 تا 23، مثلاً 12)",
            "gift_cooldown_days": "فاصله برنده‌شدن مجدد یک کاربر به روز (مثلاً 30، صفر یعنی بدون فاصله)",
            "reminder_days": "چند روز مانده به انقضا یادآوری ارسال شود (مثلاً 3)",
            "reminder_pct": "حجم باقیمانده کمتر از چند درصد باشد یادآوری ارسال شود (مثلاً 10)",
            "card_number": "شماره کارت جدید",
            "card_owner": "نام صاحب کارت جدید",
            "usdt_bep20": "آدرس تتر BEP20 جدید",
            "panel_url": "آدرس پنل (مثلاً https://panel.example.com:8443)",
            "panel_user": "نام کاربری ادمین پنل",
            "panel_pass": "رمز عبور ادمین پنل",
            "group_id": "آیدی عددی گروه در پنل PasarGuard که کاربران جدید عضو آن می‌شوند (در پنل‌های تک‌گروهه همان 1 است)",
            "reseller_price_per_gb": "قیمت هر گیگ برای نماینده به ریال (مثلاً 50000)",
            "reseller_min_gb": "حداقل گیگ شرط دریافت نمایندگی (مثلاً 500)",
            "gb_options_user": "بسته‌های حجم کاربر (ربات مادر) را با کاما جدا کنید (مثلاً: 20,30,50,100,200)",
            "gb_options_reseller": "بسته‌های حجم نماینده عادی را با کاما جدا کنید (مثلاً: 10,20,50,100)",
            "gb_options_reseller_dedicated": "بسته‌های حجم نماینده اختصاصی را با کاما جدا کنید (مثلاً: 5,10,20,50)",
            "reseller_max_gb_per_acc": "حداکثر حجم هر تک‌اکانت نماینده به گیگ (0 = نامحدود)",
            "reseller_max_months": "حداکثر مدت اعتبار هر اکانت نماینده به ماه (1 تا 12، 0 = نامحدود)",
            "maintenance_msg": "متن پیام نمایش‌داده‌شده در حالت تعمیر و نگهداری",
            "pending_alert_minutes": "یادآوری سفارش معوق بعد از چند دقیقه به ادمین ارسال شود (مثلاً 30)",
            "backup_interval_hours": "فاصله زمانی بکاپ خودکار به ساعت (مثلاً 24)",
            "backup_bot_token": "توکن ربات تلگرام مخصوص دریافت بکاپ خودکار",
            "backup_chat_id": "آیدی عددی چت/کانال مقصد بکاپ (یا آیدی ادمین)",
            "trusted_min_orders": "حداقل خرید موفق قبلی برای مشتری قدیمی (جهت فعال‌شدن تایید فوری کارت‌به‌کارت در حالت «مشتری قدیمی»، مثلاً 1 یا 2)",
            "notice_banner": "متن بنر اطلاعیه بالای داشبورد مینی‌اپ (برای مخفی‌کردن، عبارت - یا خالی بفرستید)",
        }
        cur_val = get_settings(env).get(key, "-")
        cur_shown = fmt_rial(cur_val) if key in RIAL_SETTING_KEYS and isinstance(cur_val, (int, float)) else html.escape(str(cur_val))
        user_states[user_id] = {"step": "await_admin_setting", "key": key}
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        send_message(token, chat_id, f"✏️ مقدار جدید برای <b>{labels.get(key, key)}</b> را بفرستید:\n\n📌 مقدار فعلی: <code>{cur_shown}</code>", env=env, user_id=user_id)
        return

    if data == "adm_open_quotes" or data.startswith("adm_open_quotes:"):
        if user_id not in get_admin_ids(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        page = int(data.split(":", 1)[1]) if ":" in data else 0
        quotes = _open_quotes()
        per_page = 5
        pages = max(1, (len(quotes) + per_page - 1) // per_page)
        page = max(0, min(pages - 1, page))
        if not quotes:
            edit_message(token, chat_id, msg_id, "💳 هیچ فاکتور بازی (پرداخت‌نشده) وجود ندارد.", reply_markup={"inline_keyboard": [[{"text": "🔙 پنل ادمین", "callback_data": "adm_refresh"}]]})
            return
        kind_map = {"buy": "🛒 خرید", "topup": "👛 شارژ کیف", "traffic": "📦 ترافیک"}
        lines = [f"💳 <b>فاکتورهای باز (پرداخت‌نشده) — {len(quotes)} مورد، صفحه {page + 1} از {pages}</b>\n"]
        rows = []
        for q in quotes[page * per_page:(page + 1) * per_page]:
            qid = q["quote_id"]
            amt = int(q.get("card_toman") or q.get("total_toman") or 0)
            plan = "شارژ کیف پول" if q["kind"] == "topup" else f"{int(q.get('gb') or 0)} گیگ" + (f" / {fmt_order_duration(q.get('months'))}" if q.get("months") else "")
            target = f" → <code>{html.escape(str(q.get('target_username') or ''))}</code>" if q.get("target_username") else ""
            age = _fmt_jalali_dt(datetime.fromtimestamp(int(q.get("ts") or 0), timezone.utc) + timedelta(hours=3, minutes=30))
            lines.append(f"• <code>#{qid[-8:]}</code> | {kind_map.get(q['kind'], q['kind'])} {q['method']} | کاربر <code>{q.get('user_id')}</code> | {plan}{target} | <b>{fmt_rial(amt)}</b> | {age}")
            rows.append([{"text": f"🚫 لغو فاکتور #{qid[-8:]}", "callback_data": f"adm_quote_cancel:{qid}"}])
        nav = []
        if page > 0:
            nav.append({"text": "◀️ قبلی", "callback_data": f"adm_open_quotes:{page - 1}"})
        if page < pages - 1:
            nav.append({"text": "بعدی ▶️", "callback_data": f"adm_open_quotes:{page + 1}"})
        if nav:
            rows.append(nav)
        rows.append([{"text": "🔙 پنل ادمین", "callback_data": "adm_refresh"}])
        edit_message(token, chat_id, msg_id, "\n".join(lines), reply_markup={"inline_keyboard": rows})
        return

    if data.startswith("adm_quote_cancel:"):
        if user_id not in get_admin_ids(env):
            return
        qid = data.split(":", 1)[1]
        open_q = [q for q in _open_quotes() if q["quote_id"] == qid]
        if not open_q:
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "فاکتور باز یافت نشد", "show_alert": True})
            return
        update_invoice(qid, {"cancelled": True})
        owner = int(open_q[0].get("user_id") or 0)
        if owner:
            try:
                send_message(token, owner, f"🚫 فاکتور پرداخت <code>#{qid[-8:]}</code> توسط مدیریت لغو شد.\nدر صورت سوال به پشتیبانی پیام بدهید.", env=env, user_id=owner)
            except Exception:
                pass
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": f"فاکتور #{qid[-8:]} لغو شد"})
        # Re-render the list (first page) so the cancelled quote is gone.
        quotes = _open_quotes()
        if not quotes:
            edit_message(token, chat_id, msg_id, "💳 هیچ فاکتور بازی (پرداخت‌نشده) وجود ندارد.", reply_markup={"inline_keyboard": [[{"text": "🔙 پنل ادمین", "callback_data": "adm_refresh"}]]})
            return
        kind_map = {"buy": "🛒 خرید", "topup": "👛 شارژ کیف", "traffic": "📦 ترافیک"}
        lines = [f"💳 <b>فاکتورهای باز (پرداخت‌نشده) — {len(quotes)} مورد</b>\n"]
        rows = []
        for q in quotes[:5]:
            qid2 = q["quote_id"]
            amt = int(q.get("card_toman") or q.get("total_toman") or 0)
            plan = "شارژ کیف پول" if q["kind"] == "topup" else f"{int(q.get('gb') or 0)} گیگ" + (f" / {fmt_order_duration(q.get('months'))}" if q.get("months") else "")
            target = f" → <code>{html.escape(str(q.get('target_username') or ''))}</code>" if q.get("target_username") else ""
            age = _fmt_jalali_dt(datetime.fromtimestamp(int(q.get("ts") or 0), timezone.utc) + timedelta(hours=3, minutes=30))
            lines.append(f"• <code>#{qid2[-8:]}</code> | {kind_map.get(q['kind'], q['kind'])} {q['method']} | کاربر <code>{q.get('user_id')}</code> | {plan}{target} | <b>{fmt_rial(amt)}</b> | {age}")
            rows.append([{"text": f"🚫 لغو فاکتور #{qid2[-8:]}", "callback_data": f"adm_quote_cancel:{qid2}"}])
        if len(quotes) > 5:
            rows.append([{"text": "بعدی ▶️", "callback_data": "adm_open_quotes:1"}])
        rows.append([{"text": "🔙 پنل ادمین", "callback_data": "adm_refresh"}])
        edit_message(token, chat_id, msg_id, "\n".join(lines), reply_markup={"inline_keyboard": rows})
        return

    if data == "adm_pending_orders" or data.startswith("adm_pending_orders:"):
        if user_id not in get_admin_ids(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        page = int(data.split(":", 1)[1]) if ":" in data else 0
        orders = load_json(ORDERS_PATH)
        pend = sorted((o for o in orders.values() if o.get("status") == "pending"),
                      key=lambda x: int(x.get("created_at") or 0), reverse=True)
        per_page = 5
        pages = max(1, (len(pend) + per_page - 1) // per_page)
        page = max(0, min(pages - 1, page))
        if not pend:
            edit_message(token, chat_id, msg_id, "⏳ هیچ سفارش در انتظاری وجود ندارد.", reply_markup={"inline_keyboard": [[{"text": "🔙 پنل ادمین", "callback_data": "adm_refresh"}]]})
            return
        lines = [f"⏳ <b>سفارش‌های در انتظار — {len(pend)} مورد، صفحه {page + 1} از {pages}</b>\n"]
        rows = []
        for o in pend[page * per_page:(page + 1) * per_page]:
            oid = o.get("id", "")
            plan = "شارژ کیف پول" if o.get("type") == "topup" else f"{int(o.get('gb') or 0)} گیگ" + (f" / {fmt_order_duration(o.get('months'))}" if o.get("months") else "")
            target = o.get("target_username") or o.get("panel_username") or ""
            target_s = f" → <code>{html.escape(str(target))}</code>" if target else ""
            dt = _fmt_jalali_dt(datetime.fromtimestamp(int(o.get("created_at") or 0), timezone.utc) + timedelta(hours=3, minutes=30))
            lines.append(f"• <code>#{oid}</code> | {plan}{target_s} | کاربر <code>{o.get('user_id')}</code> | <b>{fmt_rial(int(o.get('total_toman') or 0))}</b> | {dt}")
            rows.append([
                {"text": f"✅ تایید #{oid}", "callback_data": f"adm_ok:{oid}"},
                {"text": "❌ رد", "callback_data": f"adm_no:{oid}"},
                {"text": "🚫 لغو", "callback_data": f"adm_cancel:{oid}"},
            ])
        nav = []
        if page > 0:
            nav.append({"text": "◀️ قبلی", "callback_data": f"adm_pending_orders:{page - 1}"})
        if page < pages - 1:
            nav.append({"text": "بعدی ▶️", "callback_data": f"adm_pending_orders:{page + 1}"})
        if nav:
            rows.append(nav)
        rows.append([{"text": "🔙 پنل ادمین", "callback_data": "adm_refresh"}])
        edit_message(token, chat_id, msg_id, "\n".join(lines), reply_markup={"inline_keyboard": rows})
        return

    if data == "adm_revert":
        if user_id not in get_admin_ids(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        user_states[user_id] = {"step": "await_revert_order"}
        send_message(token, chat_id, "🚫 کد سفارش تاییدشده را بفرستید (مثلاً <code>E072B3AC</code>):", env=env, user_id=user_id)
        return

    if data.startswith("adm_revert_confirm:"):
        if user_id not in get_admin_ids(env):
            return
        oid = data.split(":", 1)[1]
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "⏳ در حال برگشت سفارش..."})
        ok_r, msg_r = revert_approved_order(env, oid, token=token)
        if ok_r:
            edit_message(token, chat_id, msg_id, f"✅ سفارش <code>#{oid}</code> برگشت خورد.\n{html.escape(msg_r)}", reply_markup={"inline_keyboard": [[{"text": "🔙 پنل ادمین", "callback_data": "adm_refresh"}]]})
        else:
            edit_message(token, chat_id, msg_id, f"❌ برگشت سفارش <code>#{oid}</code> انجام نشد:\n{html.escape(msg_r)}", reply_markup={"inline_keyboard": [[{"text": "🔙 پنل ادمین", "callback_data": "adm_refresh"}]]})
        return

    if data == "adm_activity":
        if user_id not in get_admin_ids(env):
            return
        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id})
        orders = load_json(ORDERS_PATH)
        users = load_json(USERS_PATH)
        recent = sorted(
            (o for o in orders.values()
             if o.get("admin_id") and o.get("pay_method") in ("admin_manual", "admin_miniapp")),
            key=lambda o: int(o.get("created_at") or 0), reverse=True,
        )
        if not recent:
            edit_message(token, chat_id, msg_id, "🧾 فعالیتی برای ادمین‌ها ثبت نشده است.", reply_markup={"inline_keyboard": [[{"text": "🔙 پنل ادمین", "callback_data": "adm_refresh"}]]})
            return
        by_admin: dict[str, list] = {}
        for o in recent:
            by_admin.setdefault(str(o.get("admin_id")), []).append(o)
        owner_id = str(get_revenue_owner_uid(env))
        lines = ["🧾 <b>فعالیت ثبت‌شدهٔ ادمین‌ها (شارژ دستی کیف پول)</b>\n"]
        for admin_id, entries in by_admin.items():
            role = "صاحب ربات" if admin_id == owner_id else "ادمین"
            lines.append(f"<b>{role} · {admin_id}</b> — {len(entries)} شارژ دستی")
            for o in entries[:8]:
                dt = _fmt_jalali_dt(datetime.fromtimestamp(int(o.get("created_at") or 0), timezone.utc) + timedelta(hours=3, minutes=30))
                lines.append(f"• #{o.get('id')} | کاربر <code>{o.get('user_id')}</code> | <b>{fmt_rial(int(o.get('total_toman') or 0))}</b> | {o.get('status')} | {dt}")
            lines.append("")
        txt = "\n".join(lines)
        if len(txt) > 3800:
            txt = txt[:3800] + "\n…"
        edit_message(token, chat_id, msg_id, txt, reply_markup={"inline_keyboard": [[{"text": "🔙 پنل ادمین", "callback_data": "adm_refresh"}]]})
        return

    if data.startswith("adm_ok:") or data.startswith("adm_no:") or data.startswith("adm_cancel:"):
        if user_id not in get_admin_ids(env):
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "فقط ادمین مجاز است", "show_alert": True})
            return
        action, order_id = data.split(":", 1)
        if action == "adm_cancel":
            ok_c, msg_c = cancel_pending_order(env, order_id, token, by_admin=True)
            tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": msg_c, "show_alert": not ok_c})
            if ok_c:
                try:
                    tg_api(token, "editMessageReplyMarkup", {"chat_id": chat_id, "message_id": msg_id, "reply_markup": {"inline_keyboard": []}})
                except Exception:
                    pass
                send_message(token, chat_id, f"🚫 سفارش <code>#{order_id}</code> لغو شد؛ به کاربر اطلاع داده شد.")
            return
        with orders_lock:
            orders = load_json(ORDERS_PATH)
            order = orders.get(order_id)
            if not order:
                tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "سفارش با این کد پیدا نشد", "show_alert": True})
                return
            if order["status"] != "pending":
                _st_lbl = {"pending": "در انتظار", "approved": "تاییدشده", "rejected": "ردشده", "reverted": "لغوشده", "cancelled": "لغوشده", "processing": "در حال پردازش", "reverting": "در حال لغو", "crediting": "در حال ثبت شارژ"}.get(str(order["status"]), str(order["status"]))
                tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": f"وضعیت این سفارش دیگر «در انتظار» نیست؛ وضعیت فعلی: {_st_lbl}", "show_alert": True})
                return
            if action == "adm_ok" and order.get("pay_method") in ("usdt", "usdt_miniapp"):
                tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "پرداخت تتر باید روی شبکه تأیید شود", "show_alert": True})
                return
            if action == "adm_no":
                order["status"] = "rejected"
                save_json(ORDERS_PATH, orders)
                tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "❌ رد شد"})
                try:
                    tg_api(token, "editMessageReplyMarkup", {"chat_id": chat_id, "message_id": msg_id, "reply_markup": {"inline_keyboard": []}})
                except Exception:
                    pass
                send_message(token, chat_id, f"❌ سفارش <code>#{order_id}</code> (به مبلغ {fmt_rial(int(order.get('total_toman') or 0))}) رد شد؛ هیچ اشتراکی برای آن ساخته نشد.")
                send_message(token, order["user_id"], f"❌ سفارش <code>#{order_id}</code> (به مبلغ {fmt_rial(int(order.get('total_toman') or 0))}) توسط مدیریت رد شد؛ اشتراکی برای آن ساخته نشد. در صورت نیاز با پشتیبانی تماس بگیرید.", env=env, user_id=order["user_id"])
                return
            order["status"] = "processing"
            save_json(ORDERS_PATH, orders)

        tg_api(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "⏳ در حال اعمال در پنل..."})
        try:
            uname = fulfill_approved_order(token, env, order_id, order)
            try:
                tg_api(token, "editMessageReplyMarkup", {"chat_id": chat_id, "message_id": msg_id, "reply_markup": {"inline_keyboard": []}})
            except Exception:
                pass
            if order.get("type") == "topup":
                send_message(token, chat_id, f"✅ شارژ کیف پول <code>#{order_id}</code> (به مبلغ {fmt_rial(int(order.get('total_toman') or 0))}) تایید شد و به کیف پول مشتری اضافه شد.")
            else:
                send_message(token, chat_id, f"✅ سفارش <code>#{order_id}</code> (به مبلغ {fmt_rial(int(order.get('total_toman') or 0))}) تایید شد و اشتراک <code>{html.escape(uname)}</code> برای مشتری ارسال گردید.")
        except Exception as e:
            with orders_lock:
                orders = load_json(ORDERS_PATH)
                if orders.get(order_id, {}).get("status") != "processing":
                    log.exception("Order %s failed after leaving processing", order_id)
                    return
                orders[order_id]["status"] = "pending"
                save_json(ORDERS_PATH, orders)
            send_message(token, chat_id, f"❌ خطا در ساخت اشتراک سفارش <code>#{order_id}</code> (به مبلغ {fmt_rial(int(order.get('total_toman') or 0))}): {html.escape(str(e))} سفارش به وضعیت «در انتظار» برگشت.")


def expiry_reminder_loop(token: str, env: dict[str, str]) -> None:
    """Background worker that reminds users 3 days before expiry or <10% traffic left."""
    time.sleep(60)
    while True:
        try:
            cfg = get_settings(env)
            disc = cfg.get("renew_discount_pct", 10.0)
            rem_days = int(cfg.get("reminder_days", 3))
            rem_pct = int(cfg.get("reminder_pct", 10))
            orders = load_json(ORDERS_PATH)
            reminders = load_json(REMINDERS_PATH)
            now = int(time.time())
            latest_by_uname: dict[str, dict] = {}
            for o in sorted(orders.values(), key=lambda x: x.get("created_at", 0)):
                un = o.get("panel_username")
                if o.get("status") == "approved" and un:
                    latest_by_uname[un] = o

            changed = False
            for uname, o in latest_by_uname.items():
                last_rem = int(reminders.get(uname, 0))
                if now - last_rem < 72 * 3600:
                    continue
                try:
                    u = panel_request(env, f"/api/user/{urllib.parse.quote(uname)}")
                except Exception:
                    continue
                if u.get("status") != "active":
                    continue
                reasons = []
                exp_raw = u.get("expire")
                if isinstance(exp_raw, (int, float)) and exp_raw > now:
                    days_left = (exp_raw - now) / 86400.0
                    if days_left <= rem_days:
                        reasons.append(f"⏳ کمتر از <b>{max(1, int(round(days_left)))} روز</b> تا پایان اعتبار")
                elif isinstance(exp_raw, str) and exp_raw:
                    try:
                        exp_ts = int(datetime.fromisoformat(exp_raw.replace("Z", "+00:00")).timestamp())
                        if exp_ts > now and (exp_ts - now) <= rem_days * 86400:
                            days_left = (exp_ts - now) / 86400.0
                            reasons.append(f"⏳ کمتر از <b>{max(1, int(round(days_left)))} روز</b> تا پایان اعتبار")
                    except Exception:
                        pass
                limit = int(u.get("data_limit") or 0)
                used = int(u.get("used_traffic") or 0)
                if limit > 0 and used < limit:
                    rem_ratio = (limit - used) / limit
                    if rem_ratio <= (rem_pct / 100.0):
                        rem_gb = round((limit - used) / (1024**3), 2)
                        reasons.append(f"📉 فقط <b>{rem_gb} GB</b> حجم باقی مانده")
                if reasons:
                    discount_text = f" با <b>{disc}٪ تخفیف ویژه</b>" if disc > 0 and not get_reseller(int(o["user_id"])) else ""
                    kb = {"inline_keyboard": [[{"text": "🔄 تمدید اشتراک", "callback_data": f"ren_pick:{uname}"}]]}
                    try:
                        send_message(
                            token,
                            o["user_id"],
                            f"⚠️ <b>یادآوری تمدید اشتراک <code>{html.escape(uname)}</code></b>\n\n"
                            + "\n".join(reasons)
                            + f"\n\nهمین حالا{discount_text} تمدید کنید تا قطعی نداشته باشید:",
                            reply_markup=kb,
                        )
                        reminders[uname] = now
                        changed = True
                    except Exception as e:
                        log.warning("Reminder send failed for %s: %s", uname, e)
            if changed:
                save_json(REMINDERS_PATH, reminders)
        except Exception as e:
            log.warning("Reminder loop error: %s", e)
        time.sleep(6 * 3600)


def _panel_expire_ts(exp_raw) -> int | None:
    """Panel expire value (unix seconds or ISO string) -> unix seconds."""
    if isinstance(exp_raw, (int, float)) and exp_raw > 0:
        return int(exp_raw)
    if isinstance(exp_raw, str) and exp_raw.strip():
        try:
            return int(datetime.fromisoformat(exp_raw.replace("Z", "+00:00")).timestamp())
        except ValueError:
            return None
    return None


def maybe_auto_renew_subs(token: str, env: dict[str, str]) -> None:
    """Auto-renew subs whose owner turned the toggle on: when a sub is
    within the last 24h before expiry, renew it from the owner's wallet
    with the same GB/months as its latest approved order (the renew
    discount applies exactly as for a manual wallet renewal; gift subs
    renew at full price). Never touches trials or already-expired subs.
    One attempt per sub per 24h (last_attempt_at guard) so a low balance
    notifies once instead of spamming, and the idempotent operation_id
    prevents a double charge if two runs overlap. Runs from
    backup_and_report_loop (every 10 min)."""
    if is_demo_mode(env):
        return
    try:
        entries = load_json(AUTO_RENEW_PATH)
    except Exception:
        return
    if not entries:
        return
    now = int(time.time())
    for uname, rec in list(entries.items()):
        if not isinstance(rec, dict) or not rec.get("enabled"):
            continue
        uid = int(rec.get("user_id") or 0)
        if not uid:
            continue
        if now - int(rec.get("last_attempt_at") or 0) < AUTO_RENEW_WINDOW_SECONDS:
            continue
        latest = latest_approved_order_for_sub(uname, uid)
        if latest is None or latest.get("type") == "trial":
            continue
        gb = int(latest.get("gb") or 0)
        months = latest.get("months") or 1
        if gb <= 0:
            continue
        try:
            u = panel_request(env, f"/api/user/{urllib.parse.quote(uname)}")
        except Exception:
            continue
        if str(u.get("status") or "").lower() != "active":
            continue
        exp_ts = _panel_expire_ts(u.get("expire"))
        if not exp_ts or exp_ts <= now or exp_ts - now > AUTO_RENEW_WINDOW_SECONDS:
            continue
        # In the window: record the attempt now, so a concurrent run or
        # the next loop pass cannot retry or double-charge this sub.
        entries[uname] = {**rec, "last_attempt_at": now}
        save_json(AUTO_RENEW_PATH, entries)
        try:
            p = calc_price(gb, months, env=env, is_renew=True, user_id=uid, renew_username=uname)
        except Exception as e:
            log.warning("Auto-renew price failed for %s: %s", uname, e)
            continue
        total = int(p["total_toman"])
        if get_wallet_balance(uid) < total:
            try:
                send_message(
                    token, uid,
                    f"⚠️ <b>تمدید خودکار اشتراک <code>{html.escape(uname)}</code> انجام نشد</b>\n\n"
                    f"💰 مبلغ لازم: <b>{fmt_rial(total)}</b>\n"
                    f"💳 موجودی کیف پول شما کافی نیست. لطفاً کیف پول را شارژ کنید تا در تمدید بعدی انجام شود.",
                    env=env, user_id=uid,
                )
            except Exception:
                pass
            continue
        order_id = secrets.token_hex(4).upper()
        users = load_json(USERS_PATH)
        tg_username = str((users.get(str(uid)) or {}).get("username") or "-")
        ok_bal, new_bal = adjust_wallet_balance(
            uid, -total, note=f"تمدید خودکار {uname} ({gb}GB/{months}M)",
            order_shares={order_id: total}, operation_id=f"auto_renew:{uname}:{int(exp_ts)}")
        if not ok_bal:
            continue
        order = {
            "id": order_id, "type": "renew", "start_fresh": True,
            "subscription_alias": "", "target_username": uname,
            "renew_link_proof": "", "user_id": uid, "tg_username": tg_username,
            "gb": gb, "months": months, "pay_method": "wallet",
            "coupon_code": "", "coupon_ref": order_id, "coupon_pct": 0.0,
            "tx_key": f"wallet:{order_id}", "total_toman": total,
            "usdt_amount": p["usdt_amount"], "usdt_rate": p["usdt_rate"],
            "status": "processing", "created_at": now,
            "panel_username": uname, "sub_url": "", "auto_renew": True,
        }
        with orders_lock:
            orders = load_json(ORDERS_PATH)
            orders[order_id] = order
            save_json(ORDERS_PATH, orders)
        try:
            fulfill_approved_order(token, env, order_id, order)
        except FreshRenewalNeedsReview as e:
            log.exception("Auto-renew %s needs panel reconciliation", order_id)
            try:
                send_message(
                    token, uid,
                    f"⚠️ تمدید خودکار اشتراک <code>{html.escape(uname)}</code> نیازمند بررسی دستی پنل است؛ مبلغ از کیف پول کسر شده و دوباره تلاش نمی‌شود.\n{html.escape(str(e))}",
                    env=env, user_id=uid,
                )
            except Exception:
                pass
            continue
        except Exception:
            log.exception("Auto-renew order %s failed", order_id)
            with orders_lock:
                orders = load_json(ORDERS_PATH)
                if orders.get(order_id, {}).get("status") == "processing":
                    orders[order_id]["status"] = "refunded"
                    save_json(ORDERS_PATH, orders)
            adjust_wallet_balance(
                uid, total, note=f"برگشت خطای تمدید خودکار #{order_id}",
                refund_shares={order_id: total}, operation_id=f"order-refund:{order_id}")
            try:
                send_message(
                    token, uid,
                    f"❌ تمدید خودکار اشتراک <code>{html.escape(uname)}</code> با خطا مواجه شد؛ مبلغ به کیف پول برگشت خورد.",
                    env=env, user_id=uid,
                )
            except Exception:
                pass
            continue
        try:
            send_message(
                token, uid,
                f"🔄 <b>تمدید خودکار انجام شد</b>\n\n"
                f"🆔 اشتراک: <code>{html.escape(uname)}</code>\n"
                f"📦 حجم: <b>{gb} گیگابایت</b> | ⏳ مدت: <b>{fmt_order_duration(months)}</b>\n"
                f"💰 مبلغ کسرشده از کیف پول: <b>{fmt_rial(total)}</b> (موجودی: <b>{fmt_rial(new_bal)}</b>)",
                env=env, user_id=uid,
            )
        except Exception:
            pass


def _flag_card_manual_review(uid: str) -> None:
    """Require manual review of later card receipts after a rejection."""
    with users_file_lock(USERS_PATH):
        users = load_json(USERS_PATH)
        rec = users.setdefault(str(uid), {
            "first_seen": int(time.time()), "last_seen": int(time.time())})
        rec["card_manual_review"] = True
        save_json(USERS_PATH, users)


def _finish_legacy_rejected_topup(env: dict[str, str], order_id: str, orders: dict, order: dict) -> None:
    """Finish a rejection the OLD path already started: its full-debit marker
    ('رد شارژ فوری #id') is in the ledger, so the ledger route must never run
    on top of it. Only the panel work remains, done one username at a time
    with each confirmed disable recorded on the order, so a retry continues
    from the recorded list instead of re-running all of it."""
    disabled = set(order.get("rejection_disabled") or [])
    for username in list(order.get("rejection_subscriptions") or []):
        if username in disabled:
            continue
        path = f"/api/user/{urllib.parse.quote(username, safe='')}"
        if panel_request(env, path).get("status") != "disabled":
            panel_request(env, path, method="PUT", body={"status": "disabled"})
            if panel_request(env, path).get("status") != "disabled":
                raise RuntimeError("Panel did not confirm subscription disablement")
        disabled.add(username)
        order["rejection_disabled"] = sorted(disabled)
        save_json(ORDERS_PATH, orders)


def _finalize_rejected_topup(order_id: str, orders: dict) -> tuple[bool, str]:
    """Mark a fully reversed fake top-up as rejected/fake and flag the user
    for manual review of later card receipts. Caller holds orders_lock."""
    order = orders.get(order_id, {})
    order.update(status="rejected", audit_status="fake")
    save_json(ORDERS_PATH, orders)
    _flag_card_manual_review(str(order.get("user_id") or ""))
    return True, (f"رسید رد شد؛ شارژ #{order_id} لغو شد؛ مبلغ خرج‌نشدهٔ آن از کیف پول کسر شد. "
                  "کاربر مسدود نشد، ولی رسیدهای بعدی کارت‌به‌کارت او نیاز به تأیید دستی دارند.")


def reverse_rejected_topup(env: dict[str, str], order_id: str, orders: dict, token: str = "") -> tuple[bool, str]:
    """Ledger-based reversal of a fake wallet top-up.

    Replaces the old debit_rejected_topup + disable_rejected_topup_subscriptions
    path (full-amount debit + disabling every subscription created after the
    top-up, with no per-subscription record or resume): the unspent fake
    share is deducted from the balance first, wallet-paid orders are checked
    newest-to-oldest from the withdrawal ledger, a newly created dependent
    subscription is disabled with only the healthy share refunded, and an
    old/shared renewal is only reduced. Unmatchable withdrawals stay for
    manual review with nothing debited or disabled.

    Caller must hold orders_lock and pass the loaded orders dict.
    Returns (done, message): done is True only when the order is fully
    settled as rejected/fake; otherwise the order stays audit_status
    'rejecting_topup' for the retry loop (resume) or manual review.
    """
    order = orders.get(order_id)
    if not order or order.get("type") != "topup":
        return False, "سفارش شارژ با این کد پیدا نشد"
    if order.get("status") == "rejected" and order.get("audit_status") == "fake":
        return True, "این شارژ قبلاً رد شده است"
    if order.get("status") == "reverted":
        # Already reversed (e.g. the retry loop resumed the panel work after
        # a cut response). Converge to the same final state as a synchronous
        # fake rejection: rejected/fake, not reverted.
        return _finalize_rejected_topup(order_id, orders)
    if order.get("status") not in ("approved", "reverting"):
        return False, f"این شارژ در وضعیتی نیست که بتوان ردش کرد (وضعیت فعلی: {order.get('status')})"
    uid = str(order["user_id"])
    with users_file_lock(USERS_PATH):
        ledger_entries = load_json(LEDGER_PATH).get(uid, [])
    if any(entry.get("note") == f"رد شارژ فوری #{order_id}" for entry in ledger_entries):
        # Legacy: the old path already debited the full amount. Never run the
        # ledger route on top of it — just finish the panel work, recorded.
        try:
            _finish_legacy_rejected_topup(env, order_id, orders, order)
        except Exception:
            log.exception("Could not finish legacy rejected top-up %s", order_id)
            return False, "رد رسید ثبت شد؛ ربات مراحل باقی‌ماندهٔ برگشت شارژ را خودکار دوباره بررسی می‌کند"
        return _finalize_rejected_topup(order_id, orders)
    if order.get("audit_status") != "rejecting_topup":
        order["audit_status"] = "rejecting_topup"
        save_json(ORDERS_PATH, orders)
    if not order.get("spent_topup_reversal"):
        try:
            queue_spent_topup_reversal(env, order_id, orders)
        except ValueError as exc:
            if str(exc).startswith("بررسی دستی:"):
                order["spent_topup_review_reason"] = str(exc)
                save_json(ORDERS_PATH, orders)
                return False, str(exc)
            log.exception("Could not queue rejected top-up reversal %s", order_id)
            return False, "رد رسید ثبت شد؛ ربات مراحل باقی‌ماندهٔ برگشت شارژ را خودکار دوباره بررسی می‌کند"
        except Exception:
            log.exception("Could not queue rejected top-up reversal %s", order_id)
            return False, "رد رسید ثبت شد؛ ربات مراحل باقی‌ماندهٔ برگشت شارژ را خودکار دوباره بررسی می‌کند"
    try:
        resume_spent_topup_reversal(env, order_id, orders)
    except Exception:
        log.exception("Rejected top-up reversal %s scheduled for retry", order_id)
        return False, "رد رسید ثبت شد؛ ربات مراحل باقی‌ماندهٔ برگشت شارژ را خودکار دوباره بررسی می‌کند"
    return _finalize_rejected_topup(order_id, orders)


def recover_crediting_topups(token: str, env: dict[str, str]) -> None:
    """Complete top-up orders stranded in "crediting" (S3).

    fulfill_approved_order sets a top-up to "crediting", credits the user's
    wallet, credits the sales wallet, then marks the order approved. If the
    bot dies between the wallet credit and the final save, the order stays
    "crediting" forever: no re-credit, no approval, no admin revenue. This
    sweep finishes such orders. Both credits are idempotent on re-run:
    - the user wallet credit is keyed by operation_id "topup-credit:<oid>"
      (adjust_wallet_balance refuses a duplicate), and
    - the sales credit is skipped when the sales ledger already holds an
      entry for this order (its note carries #<oid>).
    A non-topup order stuck in "crediting" is left alone and logged: only
    top-ups ever enter that state, so anything else needs a human.
    """
    with orders_lock:
        orders = load_json(ORDERS_PATH)
        stuck = [oid for oid, o in orders.items() if o.get("status") == "crediting"]
    for oid in stuck:
        try:
            with orders_lock:
                orders = load_json(ORDERS_PATH)
                order = orders.get(oid)
                if not order or order.get("status") != "crediting":
                    continue
                if order.get("type") != "topup":
                    log.warning("Non-topup order %s stuck in crediting; needs manual review", oid)
                    continue
                amt = int(order.get("total_toman") or 0)
                uid = int(order.get("user_id") or 0)
            if amt <= 0 or uid <= 0:
                log.warning("Crediting top-up %s has no usable amount/user; needs manual review", oid)
                continue
            # Idempotent: a no-op when the wallet was already credited.
            _, new_bal = adjust_wallet_balance(
                uid, amt, note=f"شارژ کیف پول #{oid}", operation_id=f"topup-credit:{oid}")
            rev_owner = get_revenue_owner_uid(env)
            if rev_owner and str(uid) != str(rev_owner):
                # Skip when the sales ledger already holds this order's credit.
                sales_entries = load_json(LEDGER_PATH).get(f"sales_{rev_owner}", [])
                if not any(f"#{oid}" in str(e.get("note") or "") for e in sales_entries):
                    get_sales_wallet_balance(rev_owner, initialize=True)
                    add_sales_wallet_balance(
                        rev_owner, amt,
                        note=f"شارژ کاربر/زیردست {uid} (#{oid})",
                        exclude_order_id=oid)
            with orders_lock:
                orders = load_json(ORDERS_PATH)
                order = orders.get(oid)
                if not order or order.get("status") != "crediting":
                    continue
                order["status"] = "approved"
                order["credited_at"] = int(time.time())
                order["credited_revenue_owner"] = (
                    rev_owner if rev_owner and str(uid) != str(rev_owner) else 0
                )
                order["revenue_done"] = True
                save_json(ORDERS_PATH, orders)
            try:
                send_message(token, uid, wallet_topup_message(amt, new_bal), env=env, user_id=uid)
            except Exception:
                pass
            log.warning("Recovered stranded crediting top-up %s (%s T)", oid, amt)
        except Exception:
            log.exception("Could not recover crediting top-up %s", oid)


def retry_rejected_topups(token: str, env: dict[str, str]) -> None:
    # S3: stranded top-up credits are recovered here (runs every 60s).
    recover_crediting_topups(token, env)
    with orders_lock:
        reverting_ids = [
            oid for oid, entry in load_json(ORDERS_PATH).items()
            if entry.get("status") == "reverting" and entry.get("spent_topup_reversal")
        ]
    for oid in reverting_ids:
        try:
            with orders_lock:
                orders = load_json(ORDERS_PATH)
                entry = orders.get(oid)
                if entry and entry.get("status") == "reverting" and entry.get("spent_topup_reversal"):
                    resume_spent_topup_reversal(env, oid, orders)
        except Exception:
            log.exception("Could not resume spent wallet reversal %s", oid)
    pending_ids = [
        oid for oid, order in load_json(ORDERS_PATH).items()
        if order.get("audit_status") == "rejecting_topup"
    ]
    for oid in pending_ids:
        try:
            with orders_lock:
                orders = load_json(ORDERS_PATH)
                order = orders.get(oid, {})
                if order.get("audit_status") != "rejecting_topup":
                    continue
                uid = int(order["user_id"])
                done, message = reverse_rejected_topup(env, oid, orders, token)
                if not done:
                    # Manual review (reason recorded on the order) or scheduled
                    # for the next retry cycle — nothing else to do now.
                    if order.get("spent_topup_review_reason"):
                        log.warning("Rejected top-up %s needs manual review: %s",
                                    oid, order["spent_topup_review_reason"])
                    continue
        except Exception:
            log.exception("Automatic retry failed for top-up rejection %s", oid)
            continue
        try:
            send_message(token, uid, f"رسید شارژ #{oid} به مبلغ {fmt_rial(int(order.get('total_toman') or 0))} تأیید نشد. اعتبار آن از کیف پول شما کسر شد و رسیدهای بعدی کارت‌به‌کارت نیاز به تأیید دستی دارند.")
        except Exception:
            log.exception("Could not notify customer of rejected top-up %s", oid)


def rejected_topup_retry_loop(token: str, env: dict[str, str]) -> None:
    while True:
        try:
            retry_rejected_topups(token, env)
        except Exception:
            log.exception("Could not scan rejected top-ups")
        time.sleep(60)


def backup_and_report_loop(token: str, env: dict[str, str]) -> None:
    """Sends a daily backup zip and nightly sales report (23:55 Tehran time) to admins."""
    time.sleep(90)
    while True:
        try:
            # Auto-renew from wallet (every pass, ~10 min): subs whose
            # owner turned the toggle on and which expire within 24h.
            # Guarded inside maybe_auto_renew_subs; a failure here must
            # never skip the backup/report work below.
            try:
                maybe_auto_renew_subs(token, env)
            except Exception:
                log.exception("Auto-renew check failed")
            now_utc = datetime.now(timezone.utc)
            tehran_now = now_utc + timedelta(hours=3, minutes=30)
            today_str = tehran_now.strftime("%Y-%m-%d")
            meta = load_json(META_PATH)
            last_rep = meta.get("last_report_date", "")
            last_bkp = int(meta.get("last_backup_ts") or 0)
            now_ts = int(time.time())

            if tehran_now.hour == 23 and tehran_now.minute >= 50 and last_rep != today_str:
                tehran_midnight = tehran_now.replace(hour=0, minute=0, second=0, microsecond=0)
                start_ts = int((tehran_midnight - timedelta(hours=3, minutes=30)).timestamp())
                for adm_id in get_admin_ids(env):
                    try:
                        rep = build_sales_report(start_ts, now_ts + 1, f"گزارش فروش شبانه ({_fmt_jalali_date(tehran_now)})", adm_id)
                        send_message(token, adm_id, rep)
                    except Exception:
                        pass
                meta["last_report_date"] = today_str
                save_json(META_PATH, meta)

            # Daily gift draw (automatic): once per Tehran day at the
            # configured hour. The draw itself records last_gift_date.
            cfg_g = get_settings(env)
            if cfg_g.get("gift_enabled", False):
                gift_hour = max(0, min(23, int(cfg_g.get("gift_hour", 12) or 12)))
                if tehran_now.hour == gift_hour and meta.get("last_gift_date", "") != today_str:
                    try:
                        ok_g, msg_g, _w = run_daily_gift_draw(token, env)
                        log.info("Daily gift draw: %s (%s)", ok_g, msg_g)
                    except Exception:
                        log.exception("Daily gift draw failed")

            cfg_b = get_settings(env)
            if not is_tenant_bot(env) and cfg_b.get("backup_enabled", True):
                bkp_sec = max(1, int(cfg_b.get("backup_interval_hours", 24))) * 3600
                if now_ts - last_bkp >= bkp_sec:
                    if send_backup_zip(token, env, use_backup_bot=True) > 0:
                        meta["last_backup_ts"] = now_ts
                        save_json(META_PATH, meta)

            # Alert admins about pending orders older than pending_alert_minutes
            alert_min = int(get_settings(env).get("pending_alert_minutes", 30))
            if alert_min > 0:
                to_alert = []
                with orders_lock:
                    orders = load_json(ORDERS_PATH)
                    changed_o = False
                    for oid, o in orders.items():
                        if o.get("status") == "pending" and not o.get("pending_alerted"):
                            age_min = (now_ts - int(o.get("created_at") or now_ts)) // 60
                            if age_min >= alert_min:
                                o["pending_alerted"] = True
                                changed_o = True
                                to_alert.append((oid, o, age_min))
                    if changed_o:
                        save_json(ORDERS_PATH, orders)
                for oid, o, age_min in to_alert:
                    kb = {
                        "inline_keyboard": [[
                            {"text": "✅ تایید و ساخت خودکار", "callback_data": f"adm_ok:{oid}"},
                            {"text": "❌ رد سفارش", "callback_data": f"adm_no:{oid}"},
                        ],
                        [
                            {"text": "🚫 لغو سفارش", "callback_data": f"adm_cancel:{oid}"},
                        ]]
                    }
                    for adm_id in get_admin_ids(env):
                        try:
                            send_message(
                                token,
                                adm_id,
                                f"⏰ <b>یادآوری سفارش معوق #{oid}</b>\n\n"
                                f"⏳ حدود <b>{age_min} دقیقه</b> است در انتظار بررسی مانده!\n"
                                f"👤 کاربر: <code>{o['user_id']}</code> | مبلغ: <b>{fmt_rial(int(o.get('total_toman', 0)))}</b>",
                                reply_markup=kb,
                            )
                        except Exception:
                            pass
            # Auto-cancel pending orders older than the 24h payment window:
            # the invoice already expires, but the order itself used to
            # stay pending forever and the queue never drained on its own.
            try:
                for oid in cancel_expired_pending_orders(env, token):
                    log.info("Auto-cancelled stale pending order %s", oid)
            except Exception:
                log.exception("Auto-cancel sweep failed")
            # Auto-delete expired trials past the 1h grace (paid
            # subscriptions are never touched by this sweep).
            try:
                for oid in cleanup_expired_trials(env, token):
                    log.info("Auto-deleted expired trial order %s", oid)
            except Exception:
                log.exception("Expired-trial cleanup failed")
        except Exception as e:
            log.warning("Backup/report loop error: %s", e)
        time.sleep(600)


class _UpdateWorkerPool:
    """Small worker pool for Telegram updates, with per-user ordering.

    The polling thread owns getUpdates and advances the offset; each
    update is routed to one worker by its sender id, so one user's
    updates always run in order on the same worker (user_states and
    the per-user conversation steps depend on that order). Updates
    without a sender (channel posts) run inline in the polling
    thread. A worker that throws logs the error and keeps going; a
    full queue falls back to inline processing instead of growing
    memory without bound.
    """

    def __init__(self, handler, workers: int = 4, max_queue: int = 200):
        self._handler = handler
        self._workers = workers
        self._queues = [queue.Queue(maxsize=max_queue) for _ in range(workers)]
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        for i, q in enumerate(self._queues):
            t = threading.Thread(target=self._run, args=(i, q), daemon=True,
                               name=f"upd-worker-{i}")
            t.start()
            self._threads.append(t)

    def _run(self, index: int, q: "queue.Queue") -> None:
        while True:
            item = q.get()
            if item is None:
                return
            upd, offset = item
            try:
                self._handler(upd, offset)
            except Exception:
                log.exception("Update worker %d failed on update %s", index, upd.get("update_id"))
            finally:
                q.task_done()

    def submit(self, upd: dict, offset: int) -> bool:
        """Queue the update on its sender's worker. Returns False when
        the update must be processed inline instead (no sender, or
        its worker queue is full)."""
        sender = None
        if "message" in upd:
            sender = (upd["message"].get("from") or {}).get("id")
        elif "callback_query" in upd:
            sender = (upd["callback_query"].get("from") or {}).get("id")
        if not sender:
            return False
        worker = int(sender) % len(self._queues)
        try:
            self._queues[worker].put_nowait((upd, offset))
        except queue.Full:
            log.warning("Update worker queue full for user %s; processing inline", sender)
            return False
        return True

    def stop(self, timeout: float = 30.0) -> None:
        """Drain the queues (bounded wait), then stop the workers."""
        deadline = time.monotonic() + max(0.0, timeout)
        for q in self._queues:
            while q.unfinished_tasks and time.monotonic() < deadline:
                time.sleep(0.05)
        left = sum(q.unfinished_tasks for q in self._queues)
        if left:
            # Same as a crash today: the offset was already advanced,
            # so these updates are acknowledged but unprocessed.
            log.warning("Update queues did not drain in %.0fs; %d update(s) left unprocessed", timeout, left)
        for q in self._queues:
            try:
                q.put_nowait(None)
            except queue.Full:
                pass
        for t in self._threads:
            t.join(timeout=5)


def handle_update(token: str, env: dict[str, str], upd: dict, offset: int) -> None:
    """Process one Telegram update (message or callback query).

    Extracted unchanged from main()'s polling loop so the update
    worker pool can run it: `offset` is the already-advanced offset
    of this update (the polling thread advances it before dispatch,
    exactly as the sequential loop did). `return` below is where the
    loop used to `continue` to the next update.
    """
    if "message" in upd:
        m = upd["message"]
        ref_by = None
        txt_m = (m.get("text") or "").strip()
        if txt_m.startswith("/start ref_"):
            ref_part = txt_m.split("ref_", 1)[1].strip()
            if ref_part.isdigit():
                ref_by = int(ref_part)
        track_user(m.get("from", {}), referred_by=ref_by, env=env)
        user_id = (m.get("from") or {}).get("id")
        if not user_id:
            # Channel/anonymous post: nothing addressable to do.
            return
        st = user_states.get(user_id)
        if "text" in m:
            handle_text(token, env, m)
        elif "document" in m and st and st.get("step") == "await_restore_zip" and user_id in get_admin_ids(env) and not is_tenant_bot(env):
            doc = m["document"]
            fname = doc.get("file_name") or ""
            if not fname.lower().endswith(".zip"):
                send_message(token, m["chat"]["id"], "❌ لطفاً فایل زیپ (<code>.zip</code>) بکاپ را ارسال کنید:", env=env, user_id=user_id)
                return
            user_states.pop(user_id, None)
            send_message(token, m["chat"]["id"], "⏳ در حال دانلود و بازیابی بکاپ تمام پنل‌ها...", env=env, user_id=user_id)
            with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp_z:
                tmp_z_path = Path(tmp_z.name)
            try:
                f_info = tg_api(token, "getFile", {"file_id": doc["file_id"]}, timeout=15).get("result", {})
                f_path = f_info["file_path"]
                dl_url = f"https://api.telegram.org/file/bot{token}/{f_path}"
                tmp_z_path.write_bytes(urllib.request.urlopen(dl_url, timeout=30).read())
                r_files, r_svcs = restore_from_backup_zip(tmp_z_path, DATA_DIR, Path(__file__).resolve())
                meta = load_json(META_PATH)
                meta["pending_restore_notify"] = {"chat_id": m["chat"]["id"], "user_id": user_id, "files": r_files, "services": r_svcs}
                save_json(META_PATH, meta)
                try:
                    tg_api(token, "getUpdates", {"offset": offset, "timeout": 0}, timeout=5)
                except Exception:
                    pass
                os.execv(sys.executable, [sys.executable, str(Path(__file__).resolve())])
            except Exception as e:
                send_message(token, m["chat"]["id"], f"❌ خطا در بازیابی بکاپ: {html.escape(str(e))}", env=env, user_id=user_id)
            finally:
                tmp_z_path.unlink(missing_ok=True)
        elif ("photo" in m or "document" in m) and st and st.get("step") == "await_receipt":
            if st.get("pay_method") == "usdt":
                send_message(
                    token,
                    m["chat"]["id"],
                    "⚠️ برای پرداخت تتر، ارسال عکس غیرفعال است.\nلطفاً <b>فقط هش تراکنش (0x...) یا لینک تراکنش</b> را ارسال کنید:",
                    env=env,
                    user_id=user_id,
                )
            else:
                user_states.pop(user_id, None)
                handle_receipt_submission(token, env, m, st)
        elif "photo" in m and m["photo"] and st and st.get("step") == "await_support":
            user_states.pop(user_id, None)
            uname_tg = m["from"].get("username") or "-"
            cap = html.escape(m.get("caption") or "")
            kb = {"inline_keyboard": [[{"text": "↩️ پاسخ به کاربر", "callback_data": f"adm_reply:{user_id}"}]]}
            for adm_id in get_admin_ids(env):
                try:
                    tg_api(
                        token,
                        "sendPhoto",
                        {
                            "chat_id": adm_id,
                            "photo": m["photo"][-1]["file_id"],
                            "caption": f"📩 <b>پیام پشتیبانی جدید</b>\n👤 کاربر: <code>{user_id}</code> (@{html.escape(uname_tg)})\n\n{cap}",
                            "parse_mode": "HTML",
                            "reply_markup": kb,
                        },
                    )
                except Exception:
                    pass
            send_message(token, m["chat"]["id"], "✅ پیام شما برای پشتیبانی ارسال شد. به‌زودی پاسخ داده می‌شود.", env=env, user_id=user_id)
    elif "callback_query" in upd:
        track_user(upd["callback_query"].get("from", {}), env=env)
        handle_callback(token, env, upd["callback_query"])
    elif "my_chat_member" in upd:
        # Block / unblock: the user left or re-joined the bot. These
        # updates already arrive via the default getUpdates set (no
        # allowed_updates is passed); they were just ignored until now.
        handle_my_chat_member(token, env, upd["my_chat_member"])
    elif "inline_query" in upd:
        # MiniApp "send subscription" share (switchInlineQuery). Inline
        # mode must be enabled for the bot in BotFather for these to arrive.
        handle_inline_query(token, env, upd["inline_query"])


def main() -> None:
    env = load_env()
    try:
        token = require_bot_token(env)
    except RuntimeError as exc:
        log.error("%s", exc)
        sys.exit(2)
    if not env.get("MINIAPP_URL"):
        log.warning("MINIAPP_URL is not set; the Mini App button will be hidden until it is configured")
    import shutil
    if shutil.which("qrencode") is None:
        log.warning("qrencode is not installed; QR codes for subscriptions will fail until it is installed (apt install qrencode)")
    try:
        me = tg_api(token, "getMe", timeout=10).get("result", {})
        bot_info_cache["username"] = me.get("username", "")
    except Exception as e:
        log.warning("getMe failed: %s", e)

    try:
        tg_api(
            token,
            "setMyCommands",
            {
                "commands": [
                    {"command": "start", "description": "شروع و منوی اصلی"},
                    {"command": "app", "description": "باز کردن مینی‌اپ (پنل کاربری)"},
                    {"command": "menu", "description": "منوی سریع و تغییر حالت منو"},
                    {"command": "buy", "description": "خرید اشتراک جدید"},
                    {"command": "renew", "description": "تمدید اشتراک با تخفیف"},
                    {"command": "trial", "description": "دریافت تست رایگان"},
                    {"command": "wallet", "description": "کیف پول و شارژ حساب"},
                    {"command": "support", "description": "ارتباط با پشتیبانی"},
                    {"command": "guide", "description": "راهنمای اتصال"},
                ]
            },
            timeout=10,
        )
    except Exception as e:
        log.warning("setMyCommands failed: %s", e)

    miniapp_url = (env.get("MINIAPP_URL") or "").strip()
    if miniapp_url and not is_tenant_bot(env):
        try:
            tg_api(
                token,
                "setChatMenuButton",
                {"menu_button": {"type": "web_app", "text": "🚀 MiniApp", "web_app": {"url": miniapp_url}}},
                timeout=10,
            )
        except Exception as e:
            log.warning("setChatMenuButton failed: %s", e)

    threading.Thread(target=expiry_reminder_loop, args=(token, env), daemon=True).start()
    threading.Thread(target=backup_and_report_loop, args=(token, env), daemon=True).start()
    threading.Thread(target=rejected_topup_retry_loop, args=(token, env), daemon=True).start()

    meta = load_json(META_PATH)
    upd_notify = meta.pop("pending_update_notify", None)
    rst_notify = meta.pop("pending_restore_notify", None)
    if upd_notify or rst_notify:
        save_json(META_PATH, meta)
    if upd_notify:
        try:
            send_message(
                token,
                upd_notify["chat_id"],
                "✅ <b>آپدیت کامل شد!</b> ربات با آخرین نسخهٔ گیت‌هاب راه‌اندازی و آماده است.",
                env=env,
                user_id=upd_notify["user_id"],
            )
        except Exception as e:
            log.warning("Failed to send post-update notice: %s", e)
    if rst_notify:
        try:
            send_message(
                token,
                rst_notify["chat_id"],
                f"✅ <b>بازیابی کامل بکاپ انجام شد!</b>\n\n"
                f"• فایل‌های بازیابی‌شده: <b>{rst_notify.get('files', 0)}</b>\n"
                f"• ربات‌های نمایندهٔ راه‌اندازی‌شده: <b>{rst_notify.get('services', 0)}</b>",
                env=env,
                user_id=rst_notify["user_id"],
            )
        except Exception as e:
            log.warning("Failed to send post-restore notice: %s", e)

    offset = 0
    log.info("Sales bot starting...")
    # Worker pool for updates (Phase 2 scaling): 4 workers, per-user
    # ordering preserved by the pool. BOT_UPDATE_WORKERS=0 or 1 runs the
    # old sequential loop instead.
    workers_n = _safe_int(env.get("BOT_UPDATE_WORKERS"), 4)
    pool = None
    if workers_n > 1:
        pool = _UpdateWorkerPool(
            lambda upd, off: handle_update(token, env, upd, off), workers=workers_n)
        pool.start()
        log.info("Update worker pool started with %d workers", workers_n)
    stop_event = threading.Event()

    def _request_stop(signum, frame):
        stop_event.set()

    try:
        signal.signal(signal.SIGTERM, _request_stop)
        signal.signal(signal.SIGINT, _request_stop)
    except (ValueError, OSError) as exc:
        # Not the main thread (e.g. imported in tests): run without it.
        log.warning("Could not install signal handlers: %s", exc)
    try:
        while not stop_event.is_set():
            try:
                resp = tg_api(token, "getUpdates", {"offset": offset, "timeout": 30}, timeout=35)
                for upd in resp.get("result", []):
                    offset = upd["update_id"] + 1
                    if pool is not None and pool.submit(upd, offset):
                        continue
                    handle_update(token, env, upd, offset)
            except Exception as e:
                log.warning("Polling error: %s", e)
                time.sleep(3)
    finally:
        if pool is not None:
            pool.stop()


if __name__ == "__main__":
    main()
