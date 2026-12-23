#!/usr/bin/env python3
import copy
import hashlib
import hmac
import html
import json
import logging
import math
import os
import re
import secrets
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import sales_common


class BotUnavailableError(RuntimeError):
    """Raised when the Mini App needs bot.py but it cannot be imported."""


class _LazyBot:
    """Lazily imports bot.py on first attribute access.

    The Mini App must start (and serve static pages / health checks) even if
    bot.py is broken or missing: importing bot.py at module level used to
    take the Mini App down with it. Every bot.* use in this file is inside a
    request handler, so it goes through this proxy; a failed import surfaces
    as BotUnavailableError and the handler answers 503 instead of 500.
    """

    _module = None
    _error = None

    def _load(self):
        if self._module is None:
            if self._error is None:
                try:
                    import bot as _bot_module
                except Exception as exc:  # noqa: BLE001 - surfaced as 503
                    self._error = exc
                else:
                    self._module = _bot_module
            if self._module is None:
                raise BotUnavailableError(f"bot module unavailable: {self._error}")
        return self._module

    def __getattr__(self, name):
        return getattr(self._load(), name)


bot = _LazyBot()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("miniapp")

# Idempotency for /vpnapp/api/buy_wallet (S2): a client retry (double tap,
# network retry, second tab) must not deduct the wallet twice. The client
# sends one idempotency_key per purchase attempt; the server claims it
# before any deduction, stores the successful result for 24h and replays
# it on a repeat. A claim left "processing" for >5 min is stale and may
# be retried. Records live in idempotency.json next to the other data
# files; losing the file only loses the 24h replay window.
IDEMPOTENCY_TTL = 24 * 3600
_IDEM_KEY_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")


def _idem_path():
    return bot.DATA_DIR / "idempotency.json"


def _idem_load():
    try:
        records = bot.load_json(_idem_path())
    except Exception:
        return {}
    if not isinstance(records, dict):
        return {}
    now = int(time.time())
    return {k: v for k, v in records.items()
            if isinstance(v, dict) and int(v.get("created_at") or 0) + IDEMPOTENCY_TTL > now}


def _idem_lookup(uid, key):
    rec = _idem_load().get(f"{uid}:{key}")
    if not rec:
        return None
    if rec.get("status") == "processing" and int(rec.get("created_at") or 0) + 300 < int(time.time()):
        return None  # stale claim: the attempt never finished, retry is safe
    return rec


def _idem_claim(uid, key):
    with bot.orders_lock:
        records = _idem_load()
        existing = records.get(f"{uid}:{key}")
        if existing and existing.get("status") == "done":
            return False
        if (existing and existing.get("status") == "processing"
                and int(existing.get("created_at") or 0) + 300 >= int(time.time())):
            return False
        records[f"{uid}:{key}"] = {"status": "processing", "created_at": int(time.time())}
        bot.save_json(_idem_path(), records)
    return True


def _idem_complete(uid, key, result):
    with bot.orders_lock:
        records = _idem_load()
        records[f"{uid}:{key}"] = {"status": "done", "created_at": int(time.time()), "result": result}
        bot.save_json(_idem_path(), records)


def _idem_release(uid, key):
    with bot.orders_lock:
        records = _idem_load()
        records.pop(f"{uid}:{key}", None)
        bot.save_json(_idem_path(), records)



def _notify_order_customer(token: str, uid: int, order_id: str, message: str) -> None:
    try:
        if bot.send_message(token, uid, message) is None:
            log.warning("Telegram order notification undelivered: %s", order_id)
    except Exception:
        log.exception("Telegram order notification failed: %s", order_id)


WEBAPP_HTML = Path(__file__).resolve().parent / "webapp" / "index.html"
SITE_HTML = Path(__file__).resolve().parent / "webapp" / "site.html"
TICKETS_PATH = sales_common.data_path("tickets.json")
DEMO_ENV_PATH = Path(os.environ.get("DEMO_ENV_PATH", "/opt/sales-bot-demo/.env"))
LISTEN_HOST = os.environ.get("MINIAPP_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("MINIAPP_PORT", "8765"))
DEMO_GREETED_UIDS: set[int] = set()
INIT_DATA_MAX_AGE_SECONDS = 24 * 60 * 60
_RATE_LIMITS: dict[str, list[float]] = {}
_RATE_LIMITS_LOCK = threading.Lock()
_RATE_LIMITS_MAX_KEYS = 4096


def _check_rate_limit(key: str, limit: int = 10, window_seconds: int = 60) -> bool:
    """Thread-safe, bounded per-key rate limit for unauthenticated endpoints."""
    now = time.time()
    with _RATE_LIMITS_LOCK:
        if len(_RATE_LIMITS) > _RATE_LIMITS_MAX_KEYS:
            stale = [k for k, ts_list in _RATE_LIMITS.items() if not ts_list or (now - ts_list[-1]) >= window_seconds]
            for k in stale:
                _RATE_LIMITS.pop(k, None)
            while len(_RATE_LIMITS) > _RATE_LIMITS_MAX_KEYS:
                _RATE_LIMITS.pop(next(iter(_RATE_LIMITS)), None)
        hits = [t for t in _RATE_LIMITS.get(key, []) if now - t < window_seconds]
        if len(hits) >= limit:
            _RATE_LIMITS[key] = hits
            return False
        hits.append(now)
        _RATE_LIMITS[key] = hits
        return True


def _body_int(body: dict, key: str, default: int = 0) -> int:
    """Parse an integer JSON body field; invalid/non-finite values raise ValueError (400)."""
    raw = body.get(key, default)
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        raise ValueError(f"مقدار نامعتبر برای {key}")
    try:
        return int(raw)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"مقدار نامعتبر برای {key}") from None


def _qs_int(qs: dict, key: str, default: int, minimum: int, maximum: int) -> int:
    """Parse one integer query param; a non-numeric value is a 400, not a 500."""
    raw = (qs.get(key) or [str(default)])[0]
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(f"مقدار نامعتبر برای {key}")
    return max(minimum, min(maximum, value))


def _parse_months(body: dict) -> float:
    """Duration in months as a float. Whole months (1, 2, 3...) behave
    exactly as before; a custom-days duration arrives as days/30, so
    fractional months (e.g. 45 days = 1.5) are kept, not truncated.
    Clamped to 1 .. 24 months (custom days start at 30). Invalid input
    falls back to 1."""
    try:
        value = float(body.get("months") or 1)
    except (TypeError, ValueError):
        value = 1.0
    if not math.isfinite(value):
        value = 1.0
    return max(1.0, min(24.0, value))


def _months_out(value):
    """Months for an API response: a whole number stays an int (3, not 3.0);
    a fractional (custom-days) month is rounded to 2 decimals."""
    try:
        m = float(value or 0)
    except (TypeError, ValueError):
        return 0
    return int(m) if m == int(m) else round(m, 2)


TENANT_BLOCKED_ADMIN_ACTIONS = frozenset({
    "backup_now", "restore_backup", "update_bot", "reset_sales", "restore_sales",
})


def load_demo_token(env: dict[str, str]) -> str:
    tok = (env.get("DEMO_BOT_TOKEN") or "").strip()
    if tok:
        return tok
    if DEMO_ENV_PATH.exists():
        return str(bot.load_env_file(DEMO_ENV_PATH).get("BOT_TOKEN") or "").strip()
    return ""


def verify_tg_init_data(init_data: str, bot_token: str) -> dict | None:
    if not init_data or not bot_token:
        return None
    parsed = urllib.parse.parse_qs(init_data, keep_blank_values=True)
    hash_list = parsed.pop("hash", None)
    if not hash_list or len(hash_list) != 1 or any(len(v) != 1 for v in parsed.values()):
        return None
    recv_hash = hash_list[0]
    pairs = sorted((k, v[0]) for k, v in parsed.items())
    data_check = "\n".join(f"{k}={v}" for k, v in pairs)
    secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    calc_hash = hmac.new(secret, data_check.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc_hash, recv_hash):
        return None
    user_raw = parsed.get("user", ["{}"])[0]
    try:
        age = time.time() - int(parsed.get("auth_date", ["0"])[0])
        if not -60 <= age <= INIT_DATA_MAX_AGE_SECONDS:
            return None
        user = json.loads(user_raw)
        return user if isinstance(user, dict) else None
    except Exception:
        return None


def _build_resellers_summary(env: dict[str, str], active_only: bool = True) -> list[dict]:
    """Return active or inactive resellers with accurate account counts, GB, sales totals, and sub-bot stats."""
    with bot.resellers_file_lock():
        res_map = bot.load_json(bot.RESELLERS_PATH)
    users_map = bot.load_json(bot.USERS_PATH)
    orders_map = bot.load_json(bot.ORDERS_PATH)
    out = []
    controls = bot.reseller_user_controls()
    admin_ids = {str(i) for i in bot.get_admin_ids(env)}
    for k, v in res_map.items():
        removed = bool(v.get("management_removed"))
        if removed:
            # Permanently-removed resellers belong to the inactive list
            # (the deleted tab's restore path); they never belong to the
            # active list, and admins (the bot owner) stay out of reseller
            # management entirely.
            if active_only or k in admin_ids:
                continue
        elif bool(v.get("active")) != active_only:
            continue
        uid_int = int(k) if str(k).isdigit() else 0
        u_rec = users_map.get(str(k), {})
        out.append({
            **bot.reseller_account_stats(k, orders_map),
            "user_id": k,
            "management_removed": removed,
            "username": u_rec.get("username") or "",
            "balance": bot.get_wallet_balance(uid_int) if uid_int else 0,
            "custom_price_per_gb": v.get("price_per_gb"),
            "effective_price_per_gb": bot.get_reseller_price_per_gb(uid_int, env) if uid_int else 0,
            "sub_bot_username": v.get("sub_bot_username") or "",
            "users_suspended": bool(controls.get(k)),
            "suspended_count": len(controls.get(k) or {}),
        })
    return out


def _admin_coupons() -> dict:
    coupons = bot.load_json(bot.COUPONS_PATH)
    return {
        code: {**coupon, "percent": coupon.get("pct") if coupon.get("pct") is not None else coupon.get("percent", 0)}
        for code, coupon in coupons.items()
    }


def _receipt_quote(quote: dict | None) -> dict | None:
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


def _recent_gift_winners(env: dict, limit: int = 10) -> list[dict]:
    """Recent daily-draw winners, for the home-tab winners card.

    Derived from the approved "gift" orders (no separate storage):
    newest first, each with a display name, the prize (GB/days) and
    a Jalali date. A winner without a Telegram username shows their
    first name, falling back to a masked id.
    """
    orders = bot.load_json(bot.ORDERS_PATH)
    users = bot.load_json(bot.USERS_PATH)
    gifts = [o for o in orders.values()
             if o.get("type") == "gift" and o.get("status") == "approved"]
    gifts.sort(key=lambda o: int(o.get("created_at") or 0), reverse=True)
    out = []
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
        out.append({
            "user_id": uid, "name": name,
            "gb": int(o.get("gb") or 0),
            "days": int(o.get("gift_days") or 0),
            "won_at": int(o.get("created_at") or 0),
            "time_text": fmt_ts(int(o.get("created_at") or 0)),
        })
    return out


def _open_quotes(uid: int | None = None) -> list[dict]:
    """Unpaid payment quotes still inside the 24h window, newest first.

    Same filter as the user's receipt list, optionally for every user
    (the admin view). A quote only becomes an order after its receipt is
    submitted, so without this list the admin never sees these open
    payment requests at all.
    """
    cutoff = time.time() - bot.PAYMENT_QUOTE_TTL
    with bot.orders_lock:
        invoices = bot.load_json(bot.INVOICES_PATH)
    out = []
    for quote_id, quote in reversed(list(invoices.items())):
        quote = _receipt_quote(quote)
        kind, method = quote.get("kind"), quote.get("method")
        if (kind not in ("buy", "topup", "traffic") or method not in ("card", "usdt")
                or quote.get("paid") or quote.get("cancelled")
                or bot._safe_int(quote.get("ts"), 0) <= cutoff):
            continue
        if uid is not None and quote.get("user_id") != uid:
            continue
        out.append({
            "quote_id": quote_id, "user_id": quote.get("user_id"), "kind": kind, "method": method,
            **{key: quote.get(key) for key in ("total_toman", "card_toman", "usdt_amount",
                                               "gb", "months", "target_username", "coupon", "ts")},
        })
    return out


# --- Admin list pagination (Phase 2 scaling) ---
# The admin bootstrap used to send EVERY pending order, ticket, quote,
# approved order and sales-ledger row in one JSON. At 10k users that is
# megabytes per refresh (bootstrap re-runs every 15 s on the admin tab).
# Each list now has a paginated GET endpoint (limit/offset, safe
# defaults = the old first-page caps) and the bootstrap sends only the
# first page plus a *_total so the MiniApp can offer "load more".
# The list builders below are shared by bootstrap and the endpoints,
# so both views always agree on order and shape.
def _admin_pending_orders() -> list[dict]:
    all_orders = bot.load_json(bot.ORDERS_PATH)
    pend = [o for o in all_orders.values() if o.get("status") == "pending"]
    pend.sort(key=lambda x: int(x.get("created_at") or 0), reverse=True)
    return pend


def _admin_open_tickets() -> list[dict]:
    all_tks = list(load_tickets().values())
    all_tks.sort(key=lambda x: (1 if x.get("status") == "closed" else 0, -int(x.get("updated_at") or 0)))
    for t in all_tks:
        for m in t.get("messages", []):
            m["time_text"] = fmt_ts(int(m.get("ts", 0)))
    return all_tks


def _admin_approved_orders() -> list[dict]:
    """Approved non-trial orders, newest first, in the shape the MiniApp
    renders (same projection the bootstrap used to send whole)."""
    all_orders = bot.load_json(bot.ORDERS_PATH)
    appr = [o for o in all_orders.values() if o.get("status") == "approved"]
    return [
        {
            "id": o.get("id"),
            "user_id": o.get("user_id"),
            "tg_username": o.get("tg_username") or o.get("username") or "",
            "type": o.get("type") or "buy",
            "pay_method": o.get("pay_method") or "",
            "total_toman": int(o.get("total_toman") or 0),
            "gb": int(o.get("gb") or 0),
            "months": _months_out(o.get("months")),
            "panel_username": o.get("panel_username") or o.get("target_username") or "",
            "time_text": fmt_ts(int(o.get("created_at") or 0)),
        }
        for o in sorted(appr, key=lambda x: int(x.get("created_at") or 0), reverse=True)
        if o.get("type") != "trial"
    ]


def _admin_sales_ledger(uid: int) -> list[dict]:
    """The admin's sales-wallet ledger, newest first, with display times."""
    return [
        {**e, "time_text": fmt_ts(int(e.get("ts") or 0))}
        for e in reversed(bot.load_json(bot.LEDGER_PATH).get(f"sales_{uid}", []))
    ]


def _admin_sales_ledger_summary(uid: int) -> dict:
    """Full-set totals for the sales ledger (in/out/count). The MiniApp
    summary row must stay correct when only the first page is loaded,
    so the totals are computed server-side over the whole ledger."""
    total_in = total_out = 0
    entries = bot.load_json(bot.LEDGER_PATH).get(f"sales_{uid}", [])
    for e in entries:
        d = int(e.get("delta") or 0)
        if d >= 0:
            total_in += d
        else:
            total_out += -d
    return {"in": total_in, "out": total_out, "count": len(entries)}


def _page_slice(items: list, limit: int, offset: int) -> dict:
    """One page of a list, in the envelope the admin endpoints return."""
    return {
        "items": items[offset:offset + limit],
        "total": len(items),
        "limit": limit,
        "offset": offset,
        "has_more": offset + limit < len(items),
    }


def _safe_usdt_rate() -> int | None:
    """USDT rate in Toman, or None when no provider answers. Callers must
    not invent a price: a missing rate is a 503, not a fake 100000 Toman."""
    try:
        return bot.get_usdt_toman_rate()
    except Exception:
        return None


def _has_usdt_transaction(orders: dict, tx_hash: str) -> bool:
    return any(
        str(order.get("tx_hash") or "").lower() == tx_hash
        or str(order.get("tx_key") or "").lower() == tx_hash
        for order in orders.values()
    )


def _setup_trial_nginx(new_trial_dom: str, old_trial_dom: str, env: dict) -> str:
    """Configure Nginx + certbot for the trial subdomain (moved out of the
    save_settings handler so a failure here cannot turn a successful save
    into a 500). Returns the message suffix; raises on failure."""
    import re
    if new_trial_dom == old_trial_dom:
        return ""
    dom = re.sub(r"^https?://", "", new_trial_dom.lower()).split("/")[0].split(":")[0]
    if not dom:
        Path("/etc/nginx/sites-enabled/trial-sub").unlink(missing_ok=True)
        subprocess.run(["systemctl", "reload", "nginx"], capture_output=True, timeout=10)
        return ""
    if not re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", dom):
        return ""
    p_url = str(bot.get_panel_config(env).get("panel_url") or "").strip().rstrip("/")
    p_host = re.sub(r"^https?://", "", p_url).split("/")[0].split(":")[0]
    if not p_url or not p_host:
        return ""
    ng_txt = (
        "server {\n"
        "    listen 80;\n"
        "    listen [::]:80;\n"
        f"    server_name {dom};\n"
        "    location /sub/ {\n"
        f"        proxy_pass {p_url}/sub/;\n"
        "        proxy_ssl_server_name on;\n"
        f"        proxy_set_header Host {p_host};\n"
        "        proxy_set_header X-Real-IP $remote_addr;\n"
        "        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
        "        proxy_set_header X-Forwarded-Proto $scheme;\n"
        "    }\n"
        "}\n"
    )
    Path("/etc/nginx/sites-available/trial-sub").write_text(ng_txt, encoding="utf-8")
    Path("/etc/nginx/sites-enabled/trial-sub").unlink(missing_ok=True)
    Path("/etc/nginx/sites-enabled/trial-sub").symlink_to("/etc/nginx/sites-available/trial-sub")
    if subprocess.run(["nginx", "-t"], capture_output=True, timeout=10).returncode == 0:
        subprocess.run(["systemctl", "reload", "nginx"], capture_output=True, timeout=10)
        c_res = subprocess.run(
            ["certbot", "--nginx", "-d", dom, "--non-interactive", "--agree-tos", "--register-unsafely-without-email", "--redirect"],
            capture_output=True, text=True, timeout=60,
        )
        return " + گواهی SSL و Nginx دامنه تست خودکار تنظیم شد" if c_res.returncode == 0 else " + Nginx تنظیم شد (برای SSL، DNS را به IP سرور وصل کنید)"
    Path("/etc/nginx/sites-enabled/trial-sub").unlink(missing_ok=True)
    return ""


def _receipt_image_bytes(photo_b64: str) -> bytes | None:
    """Decode and check a data-URI receipt photo. Rejects non-images,
    malformed base64 and anything over 5 MB (was: any bytes accepted)."""
    if not photo_b64:
        return None
    import base64
    try:
        img_bytes = base64.b64decode(photo_b64.split(",", 1)[-1], validate=True)
    except Exception:
        return None
    if not img_bytes or len(img_bytes) > 5 * 1024 * 1024:
        return None
    if not (img_bytes.startswith(b"\xff\xd8\xff") or img_bytes.startswith(b"\x89PNG")
            or img_bytes.startswith(b"GIF8")
            or (img_bytes.startswith(b"RIFF") and img_bytes[8:12] == b"WEBP")):
        return None
    return img_bytes


def _decode_b64_tmp_photo(photo_b64: str) -> Path | None:
    img_bytes = _receipt_image_bytes(photo_b64)
    if img_bytes is None:
        return None
    try:
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
            tf.write(img_bytes)
            return Path(tf.name)
    except Exception:
        return None


try:
    TEHRAN_TZ = ZoneInfo("Asia/Tehran")
except Exception:
    TEHRAN_TZ = timezone(sales_common.TEHRAN_OFFSET)


def fmt_ts(ts: int) -> str:
    """Display only: Jalali "YYYY-MM-DD HH:MM" in Tehran time.

    Same shape as before (Latin digits, date + space + time), so every
    place that splits, searches or groups on the string keeps working.
    """
    if not ts:
        return "-"
    return sales_common.fmt_jalali_dt(datetime.fromtimestamp(int(ts), tz=TEHRAN_TZ))


def load_tickets() -> dict:
    return bot.load_json(TICKETS_PATH)


def save_tickets(data: dict) -> None:
    bot.save_json(TICKETS_PATH, data)


def get_user_tickets(user_id: int) -> list[dict]:
    all_t = load_tickets()
    mine = [t for t in all_t.values() if int(t.get("user_id", 0)) == user_id]
    mine.sort(key=lambda x: int(x.get("updated_at", 0)), reverse=True)
    for t in mine:
        t["updated_text"] = fmt_ts(int(t.get("updated_at", 0)))
        for m in t.get("messages", []):
            m["time_text"] = fmt_ts(int(m.get("ts", 0)))
    return mine


def notify_admins_ticket(env: dict[str, str], ticket: dict, message_text: str, is_new: bool = True) -> None:
    token = env["BOT_TOKEN"]
    tid = ticket["id"]
    uid = ticket["user_id"]
    uname = ticket.get("username") or "-"
    hdr = "🎫 <b>تیکت پشتیبانی جدید</b>" if is_new else "💬 <b>پاسخ جدید کاربر در تیکت</b>"
    txt = (
        f"{hdr} <code>#{tid}</code>\n\n"
        f"📌 موضوع: <b>{html.escape(ticket['subject'])}</b>\n"
        f"🗂 دسته: {html.escape(ticket.get('category', 'عمومی'))}\n"
        f"👤 کاربر: <code>{uid}</code> (@{html.escape(uname)})\n\n"
        f"📝 پیام:\n{html.escape(message_text)}"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": f"↩️ پاسخ به #{tid}", "callback_data": f"adm_tk_reply:{tid}"},
                {"text": "🔒 بستن تیکت", "callback_data": f"adm_tk_close:{tid}"},
            ]
        ]
    }
    for adm_id in bot.get_admin_ids(env):
        try:
            bot.send_message(token, adm_id, txt, reply_markup=kb)
        except Exception:
            pass


def fetch_user_subs(env: dict[str, str], user_id: int) -> list[dict]:
    """Panel subscriptions of one user, cached per user for a few minutes.

    Before the cache, every bootstrap made one panel API call per
    subscription (and re-read settings/panel config inside the loop).
    The result is now cached: 5 minutes while every sub is active, 1
    minute when any sub is expired — a renewal approved while an
    "expired" entry is still fresh would otherwise hide the new link
    until the TTL runs out. Approvals made through THIS MiniApp process
    (admin/order_action) invalidate the entry immediately; the Telegram
    bot runs in a separate process and cannot invalidate it, so the
    short expired-TTL is the backstop there. Changing panel settings
    likewise takes up to one TTL to show. The dead-sub behaviour is
    unchanged: a panel 404 marks the sub expired and hides its link.
    """
    now = time.time()
    with _SUBS_CACHE_LOCK:
        hit = _SUBS_CACHE.get(user_id)
        if hit is not None and hit[0] > now:
            return copy.deepcopy(hit[1])
    subs = _fetch_user_subs_uncached(env, user_id)
    ttl = _SUBS_CACHE_TTL_EXPIRED if any(s.get("status") == "expired" for s in subs) else _SUBS_CACHE_TTL
    with _SUBS_CACHE_LOCK:
        _SUBS_CACHE[user_id] = (now + ttl, copy.deepcopy(subs))
    return subs


def invalidate_user_subs(user_id: int) -> None:
    """Drop one user's cached panel subs (call after an order for them
    is approved/rejected/cancelled through this process)."""
    with _SUBS_CACHE_LOCK:
        _SUBS_CACHE.pop(user_id, None)


def invalidate_all_subs() -> None:
    """Drop all cached panel subs (call after bulk user status changes or restore)."""
    with _SUBS_CACHE_LOCK:
        _SUBS_CACHE.clear()


# --- Panel-subscription cache (see fetch_user_subs) ---
_SUBS_CACHE_TTL = 300            # seconds, while every sub is active
_SUBS_CACHE_TTL_EXPIRED = 60     # seconds, when any sub is expired
_SUBS_CACHE: dict[int, tuple[float, list[dict]]] = {}
_SUBS_CACHE_LOCK = threading.Lock()


def _fetch_user_subs_uncached(env: dict[str, str], user_id: int) -> list[dict]:
    orders = bot.load_json(bot.ORDERS_PATH)
    aliases = bot.subscription_display_names(user_id, orders)
    settings = bot.get_settings(env)
    panel_cfg = bot.get_panel_config(env)
    trial_dom = str(settings.get("trial_sub_domain") or "").strip().rstrip("/")
    panel_dom = str(panel_cfg.get("panel_url") or "").strip().rstrip("/")
    trial_hours = int(settings.get("trial_hours") or 0)
    mine = [o for o in orders.values() if o.get("user_id") == user_id and o.get("status") == "approved" and o.get("panel_username")]
    seen = set()
    res = []
    for o in sorted(mine, key=lambda x: x.get("created_at", 0), reverse=True):
        un = o["panel_username"]
        if un in seen:
            continue
        seen.add(un)
        import re
        sub_u = str(o.get("sub_url") or "").strip()
        if sub_u.startswith("/"):
            base_u = trial_dom if (o.get("type") == "trial" and trial_dom) else panel_dom
            if base_u:
                sub_u = base_u + sub_u
        elif o.get("type") == "trial" and trial_dom and sub_u:
            sub_u = re.sub(r"^https?://[^/]+", trial_dom, sub_u)
        item = {
            "username": un,
            "alias": aliases.get(un, ""),
            "is_trial": o.get("type") == "trial" or (not o.get("type") and str(un).startswith("trial")),
            "sub_url": sub_u,
            "renewed_by_link": bool(o.get("renewed_by_link")),
            "auto_renew": bool(bot.get_auto_renew(un).get("enabled")),
            "months": o.get("months"),
            "limit_gb": int(o.get("gb", 0)),
            "used_gb": 0.0,
            "rem_gb": float(o.get("gb", 0)),
            "rem_days": None,
            "status": "active",
            "expire_text": "-",
        }
        try:
            pu = bot.panel_request(env, f"/api/user/{urllib.parse.quote(un)}")
            used_b = int(pu.get("used_traffic") or 0)
            lim_b = int(pu.get("data_limit") or 0)
            item["used_gb"] = round(used_b / (1024 ** 3), 2)
            if lim_b > 0:
                item["limit_gb"] = round(lim_b / (1024 ** 3), 2)
            item["rem_gb"] = round(max(0.0, float(item["limit_gb"]) - float(item["used_gb"])), 2)
            item["status"] = pu.get("status") or "active"
            exp = pu.get("expire")
            if exp:
                if isinstance(exp, (int, float)):
                    item["expire_text"] = fmt_ts(int(exp))
                    item["rem_days"] = max(0, (int(exp) - int(time.time()) + 86399) // 86400)
                else:
                    item["expire_text"] = str(exp)[:10]
        except urllib.error.HTTPError as e:
            if e.code == 404:
                # The panel no longer has this user: the subscription
                # expired and the panel removed it (e.g. a 1-hour trial).
                # The old fallback left the defaults (status "active",
                # no expiry), so a dead subscription looked alive.
                # A trial's expiry is exact (created_at + trial_hours);
                # for other orders the panel was the only source, so
                # the expiry stays unknown ("-").
                item["status"] = "expired"
                item["sub_url"] = ""
                item["rem_days"] = 0
                if o.get("type") == "trial":
                    hours = trial_hours
                    created = int(o.get("created_at") or 0)
                    if hours > 0 and created:
                        item["expire_text"] = fmt_ts(created + hours * 3600)
            # Any other panel error (down, timeout, 5xx): keep the
            # bot-side fallback (active, no expiry) as before, so a
            # temporary panel outage does not kill live subscriptions.
        except Exception:
            pass
        res.append(item)
        if len(res) >= 12:
            break
    return res


# --- MiniApp POST rate limiting (Phase 0 scaling) ---
# Token bucket per Telegram user id, POST endpoints only (bootstrap is a
# GET and is exempt). 30 requests per minute with a burst of 30: a human
# tapping through the MiniApp never comes close — each tap is a round
# trip through Telegram — while a scripted flood is cut off with 429.
# Buckets live in memory (one MiniApp process, so one bucket per user
# is enough); a restart clears them. reset_rate_limits() is the test
# hook. Normal use is a handful of POSTs per minute per user; the test
# suites make ~15 POSTs per run from one uid, well inside the bucket.
RATE_LIMIT_PER_MIN = 30
_RATE_BUCKET_CAPACITY = float(RATE_LIMIT_PER_MIN)
_RATE_REFILL_PER_SEC = RATE_LIMIT_PER_MIN / 60.0
_POST_RATE_BUCKETS: dict[int, tuple[float, float]] = {}  # uid -> (tokens, last_ts)
_POST_RATE_BUCKETS_LOCK = threading.Lock()


def _rate_limit_check(uid: int) -> bool:
    """True if the request may proceed, False if the user is over the limit."""
    now = time.monotonic()
    with _POST_RATE_BUCKETS_LOCK:
        tokens, last = _POST_RATE_BUCKETS.get(uid, (_RATE_BUCKET_CAPACITY, now))
        tokens = min(_RATE_BUCKET_CAPACITY, tokens + (now - last) * _RATE_REFILL_PER_SEC)
        if tokens < 1.0:
            _POST_RATE_BUCKETS[uid] = (tokens, now)
            return False
        _POST_RATE_BUCKETS[uid] = (tokens - 1.0, now)
        return True


def reset_rate_limits() -> None:
    """Test hook: clear all per-user rate-limit buckets."""
    with _POST_RATE_BUCKETS_LOCK:
        _POST_RATE_BUCKETS.clear()


class MiniAppHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        path = urllib.parse.urlsplit(self.path).path
        log.info("%s - %s %s", self.address_string(), self.command, path)

    def _send_json(self, code: int, obj: dict) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            # Client (nginx / Telegram) closed the connection mid-response.
            # Nothing left to send and nothing to log: a disconnect is not
            # a server error (live incident 2026-11-30: one noisy Traceback
            # in do_GET / _send_json for exactly this case).
            return

    def _client_ip(self) -> str:
        peer = str(self.client_address[0] if self.client_address else "")
        if peer in ("127.0.0.1", "::1", "localhost"):
            real_ip = (self.headers.get("X-Real-IP") or "").strip()
            if real_ip:
                return real_ip
            fwd = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            if fwd:
                return fwd
        return peer

    def _read_json(self) -> dict:
        raw_len = self.headers.get("Content-Length", "0") or "0"
        try:
            ln = int(raw_len)
        except ValueError as exc:
            raise ValueError("Content-Length نامعتبر است") from exc
        if ln < 0 or ln > 8 * 1024 * 1024:
            raise ValueError("حجم درخواست بیش از حد مجاز است")
        if ln == 0:
            return {}
        try:
            parsed = json.loads(self.rfile.read(ln).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("بدنه JSON نامعتبر است") from exc
        if not isinstance(parsed, dict):
            raise ValueError("بدنه JSON باید یک آبجکت باشد")
        return parsed

    def _auth_user(self, env: dict[str, str]) -> tuple[dict, bool] | tuple[None, bool]:
        init_data = self.headers.get("X-Tg-Init-Data", "")
        u = verify_tg_init_data(init_data, bot.require_bot_token(env))
        if u and u.get("id"):
            return u, bot.is_demo_mode(env)
        demo_tok = "" if bot.is_tenant_bot(env) else load_demo_token(env)
        if demo_tok:
            u2 = verify_tg_init_data(init_data, demo_tok)
            if u2 and u2.get("id"):
                return u2, True
        self._send_json(401, {"error": "احراز هویت تلگرام نامعتبر است. لطفاً از داخل ربات باز کنید."})
        return None, False

    def do_GET(self):
        try:
            self._handle_get()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except ValueError as e:
            log.warning("GET validation error %s: %s", self.path, e)
            try:
                self._send_json(400, {"error": str(e) or "درخواست نامعتبر است"})
            except Exception:
                pass
        except BotUnavailableError:
            log.warning("GET while bot.py is unavailable: %s", self.path)
            try:
                self._send_json(503, {"error": "ربات در دسترس نیست"})
            except Exception:
                pass
        except Exception:
            log.exception("Unhandled GET error")
            try:
                self._send_json(500, {"error": "خطای داخلی سرور"})
            except Exception:
                pass

    def _handle_get(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path in ("/vpnapp/site", "/vpnapp/site/", "/vpnapp/site/index.html", "/"):
            if not SITE_HTML.exists():
                self.send_error(404)
                return
            data = SITE_HTML.read_bytes()
            if b"{{BOT_USERNAME}}" in data:
                # Landing page links point at this bot; fall back to the
                # project's demo bot (see README) when BOT_USERNAME is unset
                # or bot.py is unavailable.
                try:
                    bot_u = str(bot.load_env().get("BOT_USERNAME") or "pasarguardsalesbot").strip()
                except BotUnavailableError:
                    bot_u = "pasarguardsalesbot"
                data = data.replace(b"{{BOT_USERNAME}}", bot_u.encode("utf-8"))
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/vpnapp/api/public_calc":
            if not _check_rate_limit(f"calc:{self._client_ip()}", limit=30, window_seconds=60):
                return self._send_json(429, {"error": "درخواست بیش از حد؛ لطفاً یک دقیقه دیگر تلاش کنید"})
            qs = urllib.parse.parse_qs(parsed.query)
            gb = _qs_int(qs, "gb", 50, 1, 5000)
            months = _qs_int(qs, "months", 1, 1, 24)
            env = bot.load_env()
            p = bot.calc_price(gb, months, env=env, is_renew=False, coupon_pct=0.0)
            cfg = bot.get_settings(env)
            rate = _safe_usdt_rate()
            if rate is None:
                return self._send_json(503, {"error": "نرخ لحظه‌ای تتر در دسترس نیست؛ لطفاً دقایقی دیگر تلاش کنید"})
            return self._send_json(200, {
                "total_toman": int(p["total_toman"]),
                "usdt_amount": max(0.01, float(p["usdt_amount"])),
                "usdt_rate": rate,
                "notice_banner": str(cfg.get("notice_banner") or ""),
                "trial_enabled": bool(cfg.get("trial_enabled", True)),
                "trial_gb": bot._safe_int(cfg.get("trial_gb"), 1),
                "trial_hours": bot._safe_int(cfg.get("trial_hours"), 24),
            })

        if path in ("/vpnapp", "/vpnapp/", "/vpnapp/index.html"):
            if not WEBAPP_HTML.exists():
                self.send_error(404)
                return
            data = WEBAPP_HTML.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            # Never cache the MiniApp page itself: without this, Telegram
            # keeps serving the previous index.html after a deploy and a
            # just-shipped fix looks "still not fixed".
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return

        if path in ("/vpnapp/streisand.svg", "/vpnapp/v2box.png", "/vpnapp/v2rayng.png"):
            asset_p = WEBAPP_HTML.parent / path.rsplit("/", 1)[-1]
            if not asset_p.exists():
                self.send_error(404)
                return
            data = asset_p.read_bytes()
            ctype = "image/svg+xml" if asset_p.suffix == ".svg" else "image/png"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/vpnapp/go":
            qs = urllib.parse.parse_qs(parsed.query)
            app = (qs.get("app") or [""])[0].strip().lower()
            raw_url = (qs.get("url") or [""])[0].strip()
            env = bot.load_env()
            if raw_url.startswith("/"):
                raw_url = str(bot.get_panel_config(env).get("panel_url") or "").strip().rstrip("/") + raw_url
            if not raw_url.startswith(("http://", "https://")):
                self.send_error(400)
                return
            # Open-redirect guard: only the panel, the Mini App and the trial
            # domain may be opened through here — never an arbitrary URL.
            allowed_hosts: set[str] = set()
            for base in (
                str(bot.get_panel_config(env).get("panel_url") or ""),
                str(env.get("MINIAPP_URL") or ""),
                str(bot.get_settings(env).get("trial_sub_domain") or ""),
            ):
                base = base.strip()
                if base and "://" not in base:
                    base = "https://" + base
                host = urllib.parse.urlparse(base).hostname
                if host:
                    allowed_hosts.add(host.lower())
            host = urllib.parse.urlparse(raw_url).hostname
            if not host or host.lower() not in allowed_hosts:
                self.send_error(400)
                return
            enc = urllib.parse.quote(raw_url, safe="")
            schemes = {
                "hiddify": f"hiddify://import/{raw_url}",
                "v2rayng": f"v2rayng://install-config?url={enc}",
                "streisand": f"streisand://import/{raw_url}",
                "v2box": f"v2box://install-sub?url={enc}&name=VPN_VIP",
            }
            target = schemes.get(app)
            if not target:
                self.send_error(400)
                return
            esc_t = html.escape(target, quote=True)
            esc_u = html.escape(raw_url, quote=True)
            page = (
                "<!doctype html><html lang='fa' dir='rtl'><head><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                f"<meta http-equiv='refresh' content='0;url={esc_t}'>"
                "<title>در حال انتقال به برنامه...</title>"
                "<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#070b18;color:#eef2ff;font-family:system-ui,sans-serif;text-align:center;padding:20px}"
                ".card{background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.12);border-radius:18px;padding:22px;max-width:360px;width:100%}"
                ".btn{display:block;margin-top:12px;padding:12px 16px;border-radius:12px;background:linear-gradient(135deg,#7c5cff,#00d4ff);color:#fff;text-decoration:none;font-weight:700}"
                ".btn2{background:rgba(255,255,255,.1);cursor:pointer;border:none;width:100%;font-family:inherit;font-size:14px}</style></head>"
                "<body><div class='card'><h3>🚀 در حال باز کردن برنامه...</h3>"
                "<p style='font-size:13px;color:#8b93b5'>اگر برنامه خودکار باز نشد روی دکمه زیر بزنید:</p>"
                f"<a class='btn' href='{esc_t}'>📲 باز کردن در {html.escape(app)}</a>"
                f"<button class='btn btn2' id='copySub' data-sub='{esc_u}'>📋 کپی لینک اشتراک</button>"
                "</div><script>const button=document.getElementById('copySub');"
                "button.addEventListener('click',async()=>{if(!navigator.clipboard)return;"
                "await navigator.clipboard.writeText(button.dataset.sub);button.textContent='✅ کپی شد';});"
                "</script></body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(page)
            return

        if path == "/vpnapp/api/avatar":
            qs = urllib.parse.parse_qs(parsed.query)
            uid_s = (qs.get("uid") or [""])[0].strip()
            if not uid_s.isdigit():
                self.send_error(404)
                return
            env = bot.load_env()
            # No more anonymous avatar harvesting: only your own photo, or an
            # admin's. (Previously any uid could be fetched without auth.)
            u, is_demo = self._auth_user(env)
            if not u:
                return
            if int(uid_s) != int(u["id"]) and (is_demo or int(u["id"]) not in bot.get_admin_ids(env)):
                self.send_error(403)
                return
            tok = load_demo_token(env) if is_demo else bot.require_bot_token(env)
            try:
                photos = bot.tg_api(tok, "getUserProfilePhotos", {"user_id": int(uid_s), "limit": 1}, timeout=8).get("result", {}).get("photos", [])
                if not photos or not photos[0]:
                    self.send_error(404)
                    return
                fid = photos[0][-1]["file_id"]
                fpath = bot.tg_api(tok, "getFile", {"file_id": fid}, timeout=8).get("result", {}).get("file_path")
                if not fpath:
                    self.send_error(404)
                    return
                img_bytes = urllib.request.urlopen(f"https://api.telegram.org/file/bot{tok}/{fpath}", timeout=10).read()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(img_bytes)))
                self.send_header("Cache-Control", "public, max-age=3600")
                self.end_headers()
                self.wfile.write(img_bytes)
            except Exception:
                self.send_error(404)
            return

        if path == "/vpnapp/api/qr":
            # Public QR image: shown in the MiniApp modal and fetched by
            # Telegram as the photo of an inline-shared subscription, so
            # the per-IP budget must cover bursts of shares too.
            if not _check_rate_limit(f"qr:{self._client_ip()}", limit=30, window_seconds=60):
                self._send_json(429, {"error": "درخواست بیش از حد؛ لطفاً یک دقیقه دیگر تلاش کنید"})
                return
            qs = urllib.parse.parse_qs(parsed.query)
            text = (qs.get("text") or [""])[0][:1000]
            if not text:
                self.send_error(400)
                return
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                tmp_p = Path(tmp.name)
            try:
                subprocess.run(["qrencode", "-o", str(tmp_p), "-s", "10", "-m", "2", "--", text], check=True, timeout=8)
                png = tmp_p.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png)))
                self.end_headers()
                self.wfile.write(png)
            finally:
                tmp_p.unlink(missing_ok=True)
            return

        env = bot.load_env()
        u, is_demo = self._auth_user(env)
        if not u:
            return
        uid = int(u["id"])

        if path == "/vpnapp/api/bootstrap":
            cfg = bot.get_settings(env)
            if is_demo:
                import random
                if uid not in DEMO_GREETED_UIDS:
                    DEMO_GREETED_UIDS.add(uid)
                    try:
                        demo_env = dict(env)
                        demo_env["DEMO_MODE"] = "1"
                        demo_env["BOT_TOKEN"] = load_demo_token(env)
                        bot.send_message(demo_env["BOT_TOKEN"], uid, bot.home_menu_text(uid), reply_markup=bot.build_home_inline_keyboard(uid, demo_env))
                    except Exception:
                        pass
                return self._send_json(200, {
                    "user": {
                        "id": uid,
                        "first_name": u.get("first_name", "") + " (حالت تست)",
                        "last_name": u.get("last_name", ""),
                        "username": u.get("username", ""),
                        "balance": random.choice([850000, 1250000, 2400000]),
                        # Demo only: never a real admin. The webapp shows a
                        # labelled demo preview from is_demo_admin_preview;
                        # every admin API still refuses demo requests.
                        "is_admin": False,
                        "is_demo_admin_preview": True,
                        "is_demo": True,
                        "trial_enabled": True,
                        "trial_next_at": 0,
                    },
                    "settings": {"gb_options": list(bot.DEFAULT_GB_OPTIONS), "min_gb": min(bot.DEFAULT_GB_OPTIONS), "notice_banner": "🔥 نسخه نمایشی VPN VIP | تخفیف ویژه خریدهای بالای ۵۰ گیگ فعال است!"},
                    "payment": {
                        "card_number": "6037-99**-****-1234",
                        "card_owner": "حساب نمایشی تست",
                        "usdt_bep20": "0xDEMO00000000000000000000000000000000DEMO",
                        "usdt_rate": _safe_usdt_rate(),
                    },
                    "subs": [
                        {
                            "username": f"demo_{uid % 10000}",
                            "sub_url": "https://demo-sub.example.com/sub/demo12345",
                            "months": 1,
                            "limit_gb": 50,
                            "used_gb": round(random.uniform(6.5, 38.0), 2),
                            "status": "active",
                            "expire_text": "2027-01-15",
                            "auto_renew": False,
                        }
                    ],
                    "tickets": [],
                    "gift_winners": [],
                    "reseller": {
                        "is_reseller": False,
                        "price_per_gb": 5000,
                        "min_gb": 500,
                        "min_toman": 2500000,
                        "max_acc_gb": 200,
                        "accounts_created": 0,
                        "total_gb_sold": 0,
                    },
                    "admin_data": {
                        "owner_id": str(uid),
                        "users_count": random.randint(420, 1850),
                        "pending_count": random.randint(1, 6),
                        "pending_quotes_count": random.randint(1, 9),
                        "approved_count": random.randint(310, 1290),
                        "total_toman": random.randint(45, 290) * 1000000,
                        "settings": {
                            "base_price_per_gb": 15000,
                            "pct_under_threshold": 2.0,
                            "pct_over_threshold": 1.0,
                            "bulk_threshold_gb": 100,
                            "renew_discount_pct": 10,
                            "global_discount_pct": 5,
                            "referral_reward_pct": 20,
                            "gb_options_user": "20,30,50,100,200,400,1000",
                            "gb_options_reseller": "20,30,50,100,200,400,1000",
                            "gb_options_reseller_dedicated": "20,30,50,100,200,400,1000",
                            "trial_enabled": True,
                            "trial_gb": 1,
                            "trial_hours": 24,
                            "trial_cooldown_days": 7,
                            "gift_enabled": False,
                            "gift_count": 1,
                            "gift_gb": 10,
                            "gift_days": 30,
                            "gift_hour": 12,
                            "gift_cooldown_days": 30,
                            "force_join_enabled": False,
                            "force_join_channel": "@demo_channel",
                            "reminder_days": 3,
                            "reminder_pct": 10,
                            "card_number": "6037-99**-****-1234",
                            "card_owner": "حساب نمایشی تست",
                            "usdt_bep20": "0xDEMO00000000000000000000000000000000DEMO",
                            "card_instant_mode": "all",
                            "trusted_min_orders": 2,
                            "max_pending_orders": 2,
                            "pending_alert_minutes": 30,
                            "reseller_price_per_gb": 5000,
                            "reseller_min_gb": 500,
                            "reseller_max_gb_per_acc": 200,
                            "menu_mode": "inline",
                            "maintenance_mode": False,
                            "maintenance_msg": "🛠 ربات در حال بروزرسانی است.",
                            "notice_banner": "🔥 نسخه نمایشی VPN VIP | تخفیف ویژه خریدهای بالای ۵۰ گیگ فعال است!",
                            "backup_enabled": False,
                            "backup_interval_hours": 24,
                            "backup_chat_id": "",
                        },
                        "pending_orders": [
                            {"id": "DEMO1A", "user_id": 91001122, "gb": 50, "months": 1, "total_toman": 750000, "pay_method": "card_miniapp"},
                            {"id": "DEMO2B", "user_id": 82003344, "gb": 100, "months": 3, "total_toman": 1530000, "pay_method": "usdt"},
                        ],
                        "pending_quotes": [
                            {"quote_id": "DEMOQ001", "user_id": 91001122, "kind": "topup", "method": "card", "card_toman": 250500, "total_toman": 250500, "gb": 0, "months": 0, "target_username": "", "coupon": "", "ts": 1796057106},
                        ],
                        "open_tickets": [
                            {"id": "TDEMO1", "user_id": 91001122, "subject": "تغییر سرور به آلمان", "category": "پشتیبانی فنی", "status": "waiting_admin", "messages": [{"sender": "user", "text": "سلام لطفاً کانفیگ آلمان بفرستید", "time_text": "12:10"}]},
                        ],
                        "coupons": {"WELCOME20": {"percent": 20, "active": True}, "VIP10": {"percent": 10, "active": True}},
                    },
                    "referral_link": f"https://t.me/pasarguardsalesbot?start=ref_{uid}",
                })
            # BOT_USERNAME comes from .env (install.sh prompts for it); never
            # fall back to another project's username.
            bot_u = str(env.get("BOT_USERNAME") or "").strip()
            if str(uid) not in bot.load_json(bot.USERS_PATH):
                bot.track_user(u, env=env)
            with bot.users_file_lock(bot.USERS_PATH):
                users = bot.load_json(bot.USERS_PATH)
                urec = users.get(str(uid), {})
                need_greet = not urec.get("miniapp_greeted")
                if need_greet:
                    urec = users.setdefault(str(uid), {"first_seen": int(time.time()), "last_seen": int(time.time()), "username": u.get("username", "")})
                    urec["miniapp_greeted"] = True
                    bot.save_json(bot.USERS_PATH, users)
            if need_greet:
                try:
                    bot.send_message(env["BOT_TOKEN"], uid, bot.home_menu_text(uid), reply_markup=bot.build_home_inline_keyboard(uid, env))
                except Exception:
                    pass
            is_adm = uid in bot.get_admin_ids(env)
            urec_self = bot.load_json(bot.USERS_PATH).get(str(uid), {})
            if not is_adm and urec_self.get("silent_block"):
                return self._send_json(503, {"error": "در حال حاضر سرویس در دسترس نیست"})
            blk, blk_rem = (False, 0) if is_adm else bot.is_user_blocked(uid)
            # Trial state for the home trial button: when the next trial
            # becomes available (0 = available now). Same cooldown rule as
            # the /vpnapp/api/trial endpoint (last_trial_at + cooldown).
            _trial_cd = bot._safe_int(cfg.get("trial_cooldown_days"), 7)
            _trial_last = int(urec_self.get("last_trial_at") or 0)
            _trial_next = _trial_last + _trial_cd * 86400 if _trial_last else 0
            if _trial_next and _trial_next <= int(time.time()):
                _trial_next = 0
            adm_data = None
            if is_adm:
                all_orders = bot.load_json(bot.ORDERS_PATH)
                pend_list = _admin_pending_orders()
                all_quotes = _open_quotes()
                quote_list = all_quotes[:50]
                all_tks = _admin_open_tickets()
                reset_at = bot._safe_int(cfg.get("sales_reset_at"), 0)
                appr_reset_at = bot._safe_int(cfg.get("approved_reset_at"), 0)
                totals, sales_tree = bot.admin_sales_report(bot.DATA_DIR, cfg)
                user_total_tmn = totals["user_total_toman"]
                res_total_tmn = totals["reseller_total_toman"]
                user_appr_cnt = totals["user_approved_count"]
                res_appr_cnt = totals["reseller_approved_count"]
                approved_orders = _admin_approved_orders()
                recent_activity = sorted(
                    (order for order in all_orders.values()
                     if order.get("admin_id") and order.get("pay_method") in ("admin_manual", "admin_miniapp")),
                    key=lambda order: int(order.get("created_at") or 0), reverse=True,
                )
                adm_data = {
                    "owner_id": str(bot.get_revenue_owner_uid(env)),
                    "users_count": len(bot.load_json(bot.USERS_PATH)),
                    "pending_count": len(pend_list),
                    "pending_quotes_count": len(all_quotes),
                    "unanswered_ticket_count": sum(
                        1 for t in all_tks
                        if t.get("status") not in ("closed", "answered")
                        and (not t.get("messages") or t["messages"][-1].get("sender") != "admin")
                    ),
                    "approved_orders": approved_orders[:50],
                    "approved_orders_total": len(approved_orders),
                    "finance_review_orders": bot.finance_review_orders(all_orders),
                    "approved_count": user_appr_cnt + res_appr_cnt,
                    "user_approved_count": user_appr_cnt,
                    "reseller_approved_count": res_appr_cnt,
                    "total_toman": user_total_tmn + res_total_tmn,
                    "user_total_toman": user_total_tmn,
                    "reseller_total_toman": res_total_tmn,
                    "sales_tree": sales_tree,
                    "admin_activity": [
                        {
                            "id": admin_id,
                            "username": u.get("username", "") if str(admin_id) == str(uid) else "",
                            "entries": [
                                {"order_id": str(order.get("id") or ""), "user_id": order.get("user_id"),
                                 "amount": int(order.get("total_toman") or 0), "status": order.get("status"),
                                 "time": fmt_ts(int(order.get("created_at") or 0))}
                                for order in recent_activity
                                if str(order.get("admin_id")) == str(admin_id)
                            ][:20],
                        }
                        for admin_id in (bot.get_admin_ids(env) if not bot.is_tenant_bot(env) else [uid])
                    ],
                    "sales_is_reset": reset_at > 0,
                    "approved_is_reset": appr_reset_at > 0,
                    "settings": {
                        "base_price_per_gb": bot._safe_int(cfg.get("base_price_per_gb"), 15000),
                        "pct_under_threshold": bot._safe_float(cfg.get("pct_under_threshold"), 2.0),
                        "pct_over_threshold": bot._safe_float(cfg.get("pct_over_threshold"), 1.0),
                        "bulk_threshold_gb": bot._safe_int(cfg.get("bulk_threshold_gb"), 100),
                        "renew_discount_pct": bot._safe_float(cfg.get("renew_discount_pct"), 10),
                        "global_discount_pct": bot._safe_float(cfg.get("global_discount_pct"), 0),
                        "referral_reward_pct": bot._safe_float(cfg.get("referral_reward_pct"), 20),
                        "gb_options_user": ",".join(str(x) for x in bot._clean_gb_options(cfg.get("gb_options_user"))),
                        "gb_options_reseller": ",".join(str(x) for x in bot._clean_gb_options(cfg.get("gb_options_reseller"))),
                        "gb_options_reseller_dedicated": ",".join(str(x) for x in bot._clean_gb_options(cfg.get("gb_options_reseller_dedicated"))),
                        "trial_enabled": bool(cfg.get("trial_enabled", True)),
                        "trial_gb": bot._safe_int(cfg.get("trial_gb"), 1),
                        "trial_hours": bot._safe_int(cfg.get("trial_hours"), 24),
                        "trial_cooldown_days": bot._safe_int(cfg.get("trial_cooldown_days"), 7),
                        "gift_enabled": bool(cfg.get("gift_enabled", False)),
                        "gift_count": bot._safe_int(cfg.get("gift_count"), 1),
                        "gift_gb": bot._safe_int(cfg.get("gift_gb"), 10),
                        "gift_days": bot._safe_int(cfg.get("gift_days"), 30),
                        "gift_hour": bot._safe_int(cfg.get("gift_hour"), 12),
                        "gift_cooldown_days": bot._safe_int(cfg.get("gift_cooldown_days"), 30),
                        "force_join_enabled": bool(cfg.get("force_join_enabled", False)),
                        "force_join_channel": str(cfg.get("force_join_channel", "")),
                        "reminder_days": bot._safe_int(cfg.get("reminder_days"), 3),
                        "reminder_pct": bot._safe_int(cfg.get("reminder_pct"), 10),
                        "card_number": str(cfg.get("card_number", "")),
                        "card_owner": str(cfg.get("card_owner", "")),
                        "usdt_bep20": str(cfg.get("usdt_bep20", "")),
                        "card_instant_mode": str(cfg.get("card_instant_mode", "all")),
                        "trusted_min_orders": bot._safe_int(cfg.get("trusted_min_orders"), 1),
                        "max_pending_orders": bot._safe_int(cfg.get("max_pending_orders"), 2),
                        "topup_max_toman": bot._safe_int(cfg.get("topup_max_toman"), 10_000_000),
                        "pending_alert_minutes": bot._safe_int(cfg.get("pending_alert_minutes"), 30),
                        "reseller_price_per_gb": bot._safe_int(cfg.get("reseller_price_per_gb"), 5000),
                        "reseller_min_gb": bot._safe_int(cfg.get("reseller_min_gb"), 500),
                        "reseller_max_gb_per_acc": bot._safe_int(cfg.get("reseller_max_gb_per_acc"), 200),
                        "reseller_max_months": bot._safe_int(cfg.get("reseller_max_months"), 3),
                        "menu_mode": str(cfg.get("menu_mode", "inline")),
                        "maintenance_mode": bool(cfg.get("maintenance_mode", False)),
                        "maintenance_msg": str(cfg.get("maintenance_msg", "")),
                        "notice_banner": str(cfg.get("notice_banner", "")),
                        "backup_enabled": bool(cfg.get("backup_enabled", True)),
                        "backup_interval_hours": bot._safe_int(cfg.get("backup_interval_hours"), 24),
                        "backup_chat_id": str(cfg.get("backup_chat_id", "")),
                        # S4: panel_pass and backup_bot_token are secrets and
                        # are NEVER sent to the browser. The admin form shows
                        # them empty; the save endpoint keeps the stored value
                        # when they are submitted empty (see below).
                        "backup_bot_token": "",
                        "panel_url": str(cfg.get("panel_url", "")),
                        "panel_user": str(cfg.get("panel_user", "")),
                        "panel_pass": "",
                        "group_id": bot._safe_int(cfg.get("group_id"), 1),
                        "trial_sub_domain": str(cfg.get("trial_sub_domain", "")),
                    },
                    "pending_orders": pend_list[:15],
                    "pending_orders_total": len(pend_list),
                    "pending_quotes": quote_list,
                    "pending_quotes_total": len(all_quotes),
                    "open_tickets": all_tks[:25],
                    "open_tickets_total": len(all_tks),
                    "coupons": _admin_coupons(),
                    "resellers": _build_resellers_summary(env, active_only=True),
                    "inactive_resellers": _build_resellers_summary(env, active_only=False),
                }
                if bot.is_tenant_bot(env):
                    adm_data["is_tenant"] = True
                    for key in bot.TENANT_LOCKED_SETTINGS:
                        adm_data["settings"].pop(key, None)
            # First page of the sales ledger only (see _admin_sales_ledger);
            # the full-set summary keeps the summary row correct.
            sales_ledger_full = _admin_sales_ledger(uid) if is_adm else []
            sales_ledger_summary = _admin_sales_ledger_summary(uid) if is_adm else {"in": 0, "out": 0, "count": 0}
            self._send_json(200, {
                "user": {
                    "id": uid,
                    "first_name": u.get("first_name", ""),
                    "last_name": u.get("last_name", ""),
                    "username": u.get("username", ""),
                    "balance": bot.get_wallet_balance(uid),
                    "sales_balance": bot.get_sales_wallet_balance(uid) if is_adm else 0,
                    "is_admin": is_adm,
                    "is_demo": False,
                    "blocked": blk,
                    "blocked_rem_hours": max(1, (blk_rem + 3599) // 3600) if (blk and blk_rem > 0) else 0,
                    "trial_enabled": bool(cfg.get("trial_enabled", True)),
                    "trial_next_at": _trial_next,
                },
                "settings": {"gb_options": bot.get_gb_options_for_user(env, uid), "min_gb": bot.get_min_gb_for_user(env, uid), "notice_banner": str(cfg.get("notice_banner") or "")},
                "payment": {
                    "card_number": str(cfg.get("card_number") or ""),
                    "card_owner": str(cfg.get("card_owner") or ""),
                    "usdt_bep20": str(cfg.get("usdt_bep20") or ""),
                    "usdt_rate": _safe_usdt_rate(),
                },
                "subs": fetch_user_subs(env, uid),
                "tickets": get_user_tickets(uid),
                # The winners list is admin-only (each admin sees only this
                # bot's own winners); regular users get an empty list.
                "gift_winners": _recent_gift_winners(env) if is_adm else [],
                "ledger": [
                    {**e, "time_text": fmt_ts(int(e.get("ts") or 0))}
                    for e in reversed(bot.load_json(bot.LEDGER_PATH).get(str(uid), [])[-20:])
                ],
                "default_purchase_alias": bot.get_default_purchase_alias(uid),
                "sales_ledger": sales_ledger_full[:50],
                "sales_ledger_total": len(sales_ledger_full),
                "sales_ledger_summary": sales_ledger_summary,
                "orders_history": [
                    {
                        "id": o.get("id"),
                        "type": o.get("type") or "buy",
                        "pay_method": o.get("pay_method") or "",
                        "status": o.get("status") or "",
                        "total_toman": int(o.get("total_toman") or 0),
                        "gb": int(o.get("gb") or 0),
                        "months": _months_out(o.get("months")),
                        "panel_username": o.get("panel_username") or o.get("target_username") or "",
                        "time_text": fmt_ts(int(o.get("created_at") or 0)),
                    }
                    for o in sorted(
                        (
                            v for v in bot.load_json(bot.ORDERS_PATH).values()
                            if str(v.get("user_id")) == str(uid) and v.get("type") != "trial"
                        ),
                        key=lambda x: int(x.get("created_at") or 0),
                        reverse=True,
                    )[:50]
                ],
                "reseller": {
                    "is_reseller": bool(bot.get_reseller(uid)),
                    "price_per_gb": int(bot.get_reseller_price_per_gb(uid, env) if bot.get_reseller(uid) else cfg.get("reseller_price_per_gb", 5000)),
                    "min_gb": bot._safe_int(cfg.get("reseller_min_gb"), 500),
                    "min_toman": bot._safe_int(cfg.get("reseller_min_gb"), 500) * bot._safe_int(cfg.get("reseller_price_per_gb"), 5000),
                    "max_months": bot.get_reseller_max_months(env, uid),
                    "max_acc_gb": bot._safe_int(cfg.get("reseller_max_gb_per_acc"), 200),
                    "accounts_created": int((bot.get_reseller(uid) or {}).get("accounts_created", 0)),
                    "total_gb_sold": int((bot.get_reseller(uid) or {}).get("total_gb_sold", 0)),
                },
                "admin_data": adm_data,
                "referral_link": f"https://t.me/{bot_u}?start=ref_{uid}" if bot_u else "",
            })
            return

        if path.startswith("/vpnapp/api/admin/"):
            # Paginated admin lists (Phase 2 scaling). Same auth as the
            # POST admin endpoints: real admin only, demo gets the 400
            # every other admin API returns.
            kind = path.rsplit("/", 1)[-1]
            if kind not in ("pending_orders", "open_quotes", "open_tickets",
                            "approved_orders", "sales_ledger"):
                return self._send_json(404, {"error": "Not found"})
            if is_demo:
                return self._send_json(400, {"error": "🧪 این ربات در حالت تست و نمایشی است و تغییر تنظیمات ادمین غیرفعال است."})
            if uid not in bot.get_admin_ids(env):
                return self._send_json(403, {"error": "دسترسی ادمین ندارید"})
            qs = urllib.parse.parse_qs(parsed.query)
            if kind == "pending_orders":
                limit = _qs_int(qs, "limit", 15, 1, 200)
                offset = _qs_int(qs, "offset", 0, 0, 1000000)
                return self._send_json(200, _page_slice(_admin_pending_orders(), limit, offset))
            if kind == "open_quotes":
                limit = _qs_int(qs, "limit", 50, 1, 200)
                offset = _qs_int(qs, "offset", 0, 0, 1000000)
                return self._send_json(200, _page_slice(_open_quotes(), limit, offset))
            if kind == "open_tickets":
                limit = _qs_int(qs, "limit", 25, 1, 200)
                offset = _qs_int(qs, "offset", 0, 0, 1000000)
                return self._send_json(200, _page_slice(_admin_open_tickets(), limit, offset))
            if kind == "approved_orders":
                limit = _qs_int(qs, "limit", 50, 1, 200)
                offset = _qs_int(qs, "offset", 0, 0, 1000000)
                items = _admin_approved_orders()
                kind_f = (qs.get("kind") or [""])[0].strip()
                if kind_f == "topup":
                    items = [o for o in items if o.get("type") == "topup"]
                elif kind_f == "purchase":
                    items = [o for o in items if o.get("type") != "topup"]
                q = (qs.get("q") or [""])[0].strip().lower()
                if q:
                    # Same fields the MiniApp search box matches on.
                    items = [o for o in items
                             if q in str(o.get("id") or "").lower()
                             or q in str(o.get("user_id") or "").lower()
                             or q in str(o.get("tg_username") or "").lower()
                             or q in str(o.get("panel_username") or "").lower()]
                return self._send_json(200, _page_slice(items, limit, offset))
            limit = _qs_int(qs, "limit", 50, 1, 200)
            offset = _qs_int(qs, "offset", 0, 0, 1000000)
            page = _page_slice(_admin_sales_ledger(uid), limit, offset)
            page["summary"] = _admin_sales_ledger_summary(uid)
            return self._send_json(200, page)

        if path == "/vpnapp/api/tickets":
            self._send_json(200, {"tickets": [] if is_demo else get_user_tickets(uid)})
            return

        self._send_json(404, {"error": "Not found"})

    def do_POST(self):
        try:
            self._handle_post()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except ValueError as e:
            log.warning("POST validation error: %s", e)
            try:
                self._send_json(400, {"error": str(e) or "درخواست نامعتبر است"})
            except Exception:
                pass
        except BotUnavailableError:
            log.warning("POST while bot.py is unavailable: %s", self.path)
            try:
                self._send_json(503, {"error": "ربات در دسترس نیست"})
            except Exception:
                pass
        except Exception:
            log.exception("Unhandled POST error")
            try:
                self._send_json(500, {"error": "خطای داخلی سرور"})
            except Exception:
                pass

    def _handle_post(self):
        env = bot.load_env()
        u, is_demo = self._auth_user(env)
        if not u:
            return
        uid = int(u["id"])
        if not _rate_limit_check(uid):
            return self._send_json(429, {"error": "درخواست‌های شما بیش از حد مجاز است. لطفاً چند لحظه دیگر دوباره تلاش کنید."})
        token = load_demo_token(env) if is_demo else env["BOT_TOKEN"]
        path = urllib.parse.urlparse(self.path).path
        body = self._read_json()

        if not is_demo and uid not in bot.get_admin_ids(env):
            urec_self = bot.load_json(bot.USERS_PATH).get(str(uid), {})
            if urec_self.get("silent_block"):
                return self._send_json(503, {"error": "در حال حاضر سرویس در دسترس نیست"})
            blk_p, _ = bot.is_user_blocked(uid)
            if blk_p and path not in ("/vpnapp/api/tickets", "/vpnapp/api/tickets/reply"):
                return self._send_json(403, {"error": "⛔ حساب شما مسدود شده است. برای رفع محدودیت به پشتیبانی تیکت ارسال کنید."})

        if not is_demo and path in ("/vpnapp/api/buy_wallet", "/vpnapp/api/buy_traffic_wallet", "/vpnapp/api/trial", "/vpnapp/api/create_order"):
            if uid not in bot.get_admin_ids(env) and bot.get_settings(env).get("maintenance_mode"):
                return self._send_json(503, {"error": "فروش موقتاً غیرفعال است"})
            if not bot.check_force_join(token, env, uid, uid, notify=False):
                return self._send_json(403, {"error": "عضویت در کانال برای خرید یا تست لازم است"})

        if path == "/vpnapp/api/send_menu":
            target_env = dict(env)
            if is_demo:
                target_env["DEMO_MODE"] = "1"
                target_env["BOT_TOKEN"] = token
            bot.send_message(token, uid, bot.home_menu_text(uid), reply_markup=bot.build_home_inline_keyboard(uid, target_env))
            return self._send_json(200, {"ok": True})

        if path.startswith("/vpnapp/api/admin/"):
            if is_demo:
                return self._send_json(400, {"error": "🧪 این ربات در حالت تست و نمایشی است و تغییر تنظیمات ادمین غیرفعال است."})
            if uid not in bot.get_admin_ids(env):
                return self._send_json(403, {"error": "دسترسی ادمین ندارید"})
            tenant = bot.is_tenant_bot(env)
            if tenant and path.rsplit("/", 1)[-1] in TENANT_BLOCKED_ADMIN_ACTIONS:
                return self._send_json(403, {"error": "این عملیات فقط در ربات مادر مجاز است"})
            if path == "/vpnapp/api/admin/reseller_activity":
                reseller_id = str(body.get("user_id") or "")
                if not reseller_id.isascii() or not reseller_id.isdecimal() or len(reseller_id) > 20:
                    return self._send_json(400, {"error": "آیدی نماینده معتبر نیست"})
                with bot.resellers_file_lock():
                    reseller = bot.load_json(bot.RESELLERS_PATH).get(reseller_id)
                if not isinstance(reseller, dict):
                    return self._send_json(404, {"error": "نماینده در این ربات پیدا نشد"})
                page = max(1, min(1000000, bot._safe_int(body.get("page"), 1)))
                entries = []
                own_orders = {}

                def add_orders(order_file, scope, own_only):
                    for oid, order in bot.load_json(order_file).items():
                        if own_only and str(order.get("user_id")) != reseller_id:
                            continue
                        entry = {"kind": "order", "scope": scope, "id": oid,
                                        "type": order.get("type"), "status": order.get("status"),
                                        "pay_method": order.get("pay_method"),
                                        "username": order.get("panel_username") or order.get("target_username"), "amount": order.get("total_toman", 0),
                                        "ts": bot._safe_int(order.get("created_at"), 0)}
                        entries.append(entry)
                        if own_only:
                            own_orders[oid] = entry
                add_orders(bot.ORDERS_PATH, "", True)
                child = bot.TENANTS_DIR / reseller_id
                if reseller.get("sub_bot_username") and not child.is_symlink() and child.is_dir():
                    child_orders = child / "orders.json"
                    if not child_orders.is_symlink():
                        add_orders(child_orders, "ربات اختصاصی", False)
                # Merge each ledger row into the order card it belongs to, so one
                # wallet payment (or one top-up) shows as ONE card, not two.
                # A row that cannot be matched to exactly one order stays its
                # own wallet card — a guessed match would be worse than a
                # duplicate. Rows are consumed only when the match is exact:
                #   (a) order_shares: the row names the order(s) it paid for;
                #   (b) old debits without order_shares: note "پرداخت فاکتور …"
                #       and the same second + same amount as exactly one
                #       wallet-paid order of this reseller;
                #   (c) top-up credits: operation_id / note names the top-up
                #       order, or a manual admin credit ("تنظیم دستی ادمین …")
                #       pairs with the one admin top-up order of the same
                #       amount created after it (within a day).
                ledger_rows = bot.load_json(bot.LEDGER_PATH).get(reseller_id, [])
                consumed = set()

                def _attach_balance(entry, row):
                    entry["wallet_balance"] = row.get("balance")
                    entry["ts"] = bot._safe_int(row.get("ts"), 0) or entry["ts"]

                for row_index, row in enumerate(ledger_rows):
                    shares = row.get("order_shares")
                    if not isinstance(shares, dict) or not shares:
                        continue
                    delta = bot._safe_int(row.get("delta"), 0)
                    if delta >= 0 or sum(bot._safe_int(v, 0) for v in shares.values()) != -delta:
                        continue
                    linked = [(own_orders.get(oid), share) for oid, share in shares.items()]
                    if all(entry and "wallet_balance" not in entry and type(share) is int
                           and share > 0 and share == entry["amount"] for entry, share in linked):
                        for entry, _ in linked:
                            _attach_balance(entry, row)
                        consumed.add(row_index)
                for row_index, row in enumerate(ledger_rows):
                    if row_index in consumed:
                        continue
                    if isinstance(row.get("order_shares"), dict) and row.get("order_shares"):
                        continue
                    note = str(row.get("note") or "")
                    if not note.startswith("پرداخت فاکتور"):
                        continue
                    if bot._is_non_order_debit_note(note):
                        continue
                    delta = bot._safe_int(row.get("delta"), 0)
                    if delta >= 0:
                        continue
                    row_ts = bot._safe_int(row.get("ts"), 0)
                    candidates = [e for e in own_orders.values()
                                  if "wallet_balance" not in e
                                  and e.get("pay_method") in ("wallet", "wallet_miniapp",
                                                             "reseller_wallet", "reseller_miniapp")
                                  and e["amount"] == -delta
                                  and abs(bot._safe_int(e.get("ts"), 0) - row_ts) <= 1]
                    if len(candidates) == 1:
                        _attach_balance(candidates[0], row)
                        consumed.add(row_index)
                for row_index, row in enumerate(ledger_rows):
                    if row_index in consumed:
                        continue
                    delta = bot._safe_int(row.get("delta"), 0)
                    if delta <= 0:
                        continue
                    note = str(row.get("note") or "")
                    op_id = str(row.get("operation_id") or "")
                    row_ts = bot._safe_int(row.get("ts"), 0)
                    candidates = []
                    for entry in own_orders.values():
                        if entry.get("type") != "topup" or "wallet_balance" in entry:
                            continue
                        if entry["amount"] != delta:
                            continue
                        if (op_id == f"topup-credit:{entry['id']}"
                                or note == f"شارژ کیف پول #{entry['id']}"
                                or f"(#{entry['id']})" in note):
                            candidates.append(entry)
                    if not candidates and note.startswith("تنظیم دستی ادمین"):
                        manual = [e for e in own_orders.values()
                                  if e.get("type") == "topup" and "wallet_balance" not in e
                                  and e.get("pay_method") in ("admin_manual", "admin_miniapp")
                                  and e["amount"] == delta
                                  and 0 <= bot._safe_int(e.get("ts"), 0) - row_ts <= 86400]
                        if len(manual) == 1:
                            candidates = manual
                    if len(candidates) == 1:
                        _attach_balance(candidates[0], row)
                        consumed.add(row_index)
                for row_index, row in enumerate(ledger_rows):
                    if row_index in consumed:
                        continue
                    shares = row.get("order_shares")
                    grouped_orders = []
                    if isinstance(shares, dict) and len(shares) > 1:
                        if all(type(share) is int and share > 0 for share in shares.values()) and sum(shares.values()) == -bot._safe_int(row.get("delta"), 0):
                            grouped_orders = list(shares)
                    entries.append({"kind": "wallet", "note": row.get("note"), "amount": row.get("delta", 0),
                                    "order_ids": grouped_orders,
                                    "balance": row.get("balance"), "ts": bot._safe_int(row.get("ts"), 0)})
                entries.sort(key=lambda entry: entry["ts"], reverse=True)
                page_count = max(1, (len(entries) + 19) // 20)
                page = min(page, page_count)
                visible = entries[(page - 1) * 20:page * 20]
                for entry in visible:
                    entry["time"] = fmt_ts(entry.pop("ts"))
                return self._send_json(200, {"entries": visible, "page": page, "pages": page_count})
            if path == "/vpnapp/api/admin/save_settings":
                if tenant:
                    body = {key: value for key, value in body.items() if key not in bot.TENANT_LOCKED_SETTINGS}
                cur_cfg = bot.load_json(bot.SETTINGS_PATH)
                old_trial_dom = str(cur_cfg.get("trial_sub_domain") or "").strip()
                # Validated ranges: a bad value is a 400, never a 500, and
                # never a silently stored absurd price/percent.
                int_ranges = {
                    "base_price_per_gb": (100, 10_000_000), "bulk_threshold_gb": (1, 10000),
                    "trial_gb": (0, 10000), "trial_hours": (1, 24 * 30),
                    "trial_cooldown_days": (0, 365), "reminder_days": (0, 30),
                    "reminder_pct": (0, 100), "max_pending_orders": (1, 50),
                    "topup_max_toman": (100000, 100_000_000),
                    "pending_alert_minutes": (0, 1440), "reseller_price_per_gb": (100, 10_000_000),
                    "reseller_min_gb": (1, 100000), "reseller_max_gb_per_acc": (1, 10000),
                    "reseller_max_months": (0, 12), "backup_interval_hours": (1, 720),
                    "trusted_min_orders": (0, 1000), "group_id": (0, 2 ** 31 - 1),
                    "gift_count": (1, 50), "gift_gb": (1, 1000), "gift_days": (1, 365),
                    "gift_hour": (0, 23), "gift_cooldown_days": (0, 365),
                }
                float_ranges = {
                    "pct_under_threshold": (0, 100), "pct_over_threshold": (0, 100),
                    "renew_discount_pct": (0, 90), "global_discount_pct": (0, 90),
                    "referral_reward_pct": (0, 100),
                }
                bool_fields = ("trial_enabled", "force_join_enabled", "maintenance_mode", "backup_enabled", "gift_enabled")
                str_fields = ("force_join_channel", "card_number", "card_owner", "usdt_bep20", "card_instant_mode", "menu_mode", "maintenance_msg", "backup_chat_id", "backup_bot_token", "panel_url", "panel_user", "panel_pass", "notice_banner", "trial_sub_domain")
                # Unknown keys used to be silently dropped while the client
                # got a 200 "saved successfully" — a typo'd setting name
                # looked saved but never took effect. Fail fast with 400
                # before anything is written.
                known_keys = set(int_ranges) | set(float_ranges) | set(bool_fields) | set(str_fields) | {"gb_options_user", "gb_options_reseller", "gb_options_reseller_dedicated"}
                unknown_keys = sorted(set(body) - known_keys)
                if unknown_keys:
                    log.warning("save_settings rejected unknown keys: %s", ", ".join(unknown_keys))
                    return self._send_json(400, {"error": f"کلیدهای ناشناخته در تنظیمات: {', '.join(unknown_keys)}"})
                patch: dict = {}
                for k, (lo, hi) in int_ranges.items():
                    if k in body and body[k] != "":
                        try:
                            value = int(float(str(body[k]).strip()))
                        except (TypeError, ValueError):
                            raise ValueError(f"مقدار نامعتبر برای {k}")
                        if not lo <= value <= hi:
                            raise ValueError(f"مقدار {k} باید بین {lo} و {hi} باشد")
                        patch[k] = value
                for k, (lo, hi) in float_ranges.items():
                    if k in body and body[k] != "":
                        try:
                            value = float(str(body[k]).strip())
                        except (TypeError, ValueError):
                            raise ValueError(f"مقدار نامعتبر برای {k}")
                        if not lo <= value <= hi:
                            raise ValueError(f"مقدار {k} باید بین {lo} و {hi} باشد")
                        patch[k] = value
                for k in bool_fields:
                    if k in body:
                        patch[k] = bool(body[k])
                for k in str_fields:
                    if k in body:
                        # S4: the bootstrap never sends panel_pass /
                        # backup_bot_token, so the form submits them empty
                        # unless the admin typed a new value. An empty value
                        # means "keep the stored secret", never "clear it".
                        if k in ("panel_pass", "backup_bot_token") and not str(body[k]).strip():
                            continue
                        patch[k] = str(body[k]).strip()
                for _k in ("gb_options_user", "gb_options_reseller", "gb_options_reseller_dedicated"):
                    if _k in body:
                        opts = [int(x.strip()) for x in str(body[_k]).split(",") if x.strip().isdigit() and 1 <= int(x.strip()) <= 10000]
                        if opts:
                            patch[_k] = sorted(set(opts))
                cur_cfg = bot.apply_settings_patch(patch)
                new_trial_dom = str(cur_cfg.get("trial_sub_domain") or "").strip()
                extra_msg = ""
                # Settings are already saved at this point; the Nginx/certbot
                # setup runs as the unprivileged service user and may fail
                # (needs root) — that must be a warning, never a 500.
                try:
                    extra_msg = _setup_trial_nginx(new_trial_dom, old_trial_dom, env)
                except Exception as e:
                    log.warning("trial nginx setup failed: %s", e)
                    extra_msg = " + هشدار: تنظیم خودکار Nginx دامنه تست ناموفق بود (به دسترسی root نیاز دارد)"
                return self._send_json(200, {"message": f"✅ تمام تنظیمات با موفقیت ذخیره شد{extra_msg}"})
            if path == "/vpnapp/api/admin/wallet_adjust":
                t_uid = _body_int(body, "user_id")
                delta = _body_int(body, "delta")
                if t_uid <= 0 or delta == 0:
                    return self._send_json(400, {"error": "آیدی یا مبلغ نامعتبر است"})
                ok, new_b = bot.adjust_admin_wallet(env, t_uid, delta, admin_uid=uid, source="admin_miniapp", note="تنظیم دستی ادمین از مینی‌اپ")
                if not ok:
                    return self._send_json(400, {"error": "خطا در تغییر موجودی"})
                if delta > 0:
                    try:
                        bot.send_message(
                            token,
                            t_uid,
                            bot.wallet_topup_message(delta, new_b),
                            env=env,
                            user_id=t_uid,
                        )
                    except Exception:
                        pass
                if delta > 0:
                    msg = f"✅ {bot.fmt_rial(delta)} به کیف پول کاربر {t_uid} اضافه شد؛ موجودی بعد: {bot.fmt_rial(new_b)}"
                else:
                    msg = f"✅ {bot.fmt_rial(abs(delta))} از کیف پول کاربر {t_uid} کسر شد؛ موجودی بعد: {bot.fmt_rial(new_b)}"
                return self._send_json(200, {"message": msg})
            if path == "/vpnapp/api/admin/broadcast":
                msg_txt = str(body.get("text") or "").strip()[:3500]
                if not msg_txt:
                    return self._send_json(400, {"error": "متن پیام همگانی خالی است"})
                users = bot.load_json(bot.USERS_PATH)
                sent_ok = 0
                for k in list(users.keys()):
                    if k.isdigit():
                        try:
                            bot.send_message(token, int(k), f"📢 <b>اطلاعیه مدیریت:</b>\n\n{html.escape(msg_txt)}")
                            sent_ok += 1
                        except Exception:
                            pass
                return self._send_json(200, {"message": f"📢 پیام همگانی به {sent_ok} کاربر ارسال شد"})
            if path == "/vpnapp/api/admin/order_action":
                oid = str(body.get("order_id") or "").strip()
                act = str(body.get("action") or "").strip()
                if act not in ("ok", "no", "cancel") or not oid:
                    return self._send_json(400, {"error": "درخواست نامعتبر"})
                if act == "cancel":
                    cancel_uid = bot.load_json(bot.ORDERS_PATH).get(oid, {}).get("user_id")
                    ok_c, msg_c = bot.cancel_pending_order(env, oid, token, by_admin=True)
                    if not ok_c:
                        return self._send_json(404, {"error": msg_c})
                    if cancel_uid:
                        invalidate_user_subs(int(cancel_uid))
                    return self._send_json(200, {"message": msg_c})
                with bot.orders_lock:
                    orders = bot.load_json(bot.ORDERS_PATH)
                    o = orders.get(oid)
                    if not o or o.get("status") != "pending":
                        return self._send_json(404, {"error": "سفارش معلق یافت نشد"})
                    if act == "ok" and o.get("pay_method") in ("usdt", "usdt_miniapp"):
                        return self._send_json(409, {"error": "پرداخت تتر باید روی شبکه تأیید شود"})
                    if act == "no":
                        o["status"] = "rejected"
                        bot.save_json(bot.ORDERS_PATH, orders)
                    else:
                        o["status"] = "processing"
                        bot.save_json(bot.ORDERS_PATH, orders)
                        o = dict(o)
                if act == "no":
                    invalidate_user_subs(int(o["user_id"]))
                    _notify_order_customer(token, int(o["user_id"]), oid,
                                           f"❌ سفارش <code>#{html.escape(oid)}</code> توسط مدیریت رد شد.")
                    return self._send_json(200, {"message": f"❌ سفارش #{oid} رد شد"})
                try:
                    res_lbl = bot.fulfill_approved_order(token, env, oid, o)
                except Exception as e:
                    with bot.orders_lock:
                        orders = bot.load_json(bot.ORDERS_PATH)
                        current = orders.get(oid)
                        # A top-up may already have changed the wallet when fulfillment fails.
                        if current and current.get("status") == "processing" and o.get("type") != "topup":
                            current["status"] = "pending"
                            bot.save_json(bot.ORDERS_PATH, orders)
                    return self._send_json(500, {"error": f"خطا در تایید سفارش: {e}"})
                invalidate_user_subs(int(o["user_id"]))
                return self._send_json(200, {"message": f"✅ سفارش #{oid} تایید شد ({res_lbl})"})
            if path == "/vpnapp/api/admin/quote_cancel":
                qid = str(body.get("quote_id") or "").strip()
                if not qid:
                    return self._send_json(400, {"error": "شناسه فاکتور نامعتبر است"})
                open_q = [q for q in _open_quotes() if q["quote_id"] == qid]
                if not open_q:
                    return self._send_json(404, {"error": "فاکتور باز یافت نشد"})
                bot.update_invoice(qid, {"cancelled": True})
                owner = int(open_q[0].get("user_id") or 0)
                if owner:
                    _notify_order_customer(token, owner, qid,
                                           f"🚫 فاکتور پرداخت <code>#{html.escape(qid[-8:])}</code> توسط مدیریت لغو شد.\nدر صورت سوال به پشتیبانی پیام بدهید.")
                return self._send_json(200, {"message": f"🚫 فاکتور #{qid[-8:]} لغو شد"})
            if path == "/vpnapp/api/admin/run_gift_draw":
                # Manual gift draw (admin button): runs now, regardless of
                # gift_enabled, and never touches the automatic day guard.
                ok_g, msg_g, winners = bot.run_daily_gift_draw(token, env, manual=True)
                if not ok_g:
                    return self._send_json(400, {"error": msg_g})
                for w_uid in winners:
                    invalidate_user_subs(int(w_uid))
                return self._send_json(200, {"ok": True, "message": msg_g, "winners": winners})
            if path == "/vpnapp/api/admin/revert_order":
                oid = str(body.get("order_id") or "").strip()
                if not oid:
                    return self._send_json(400, {"error": "کد سفارش نامعتبر است"})
                rev_uid = bot.load_json(bot.ORDERS_PATH).get(oid, {}).get("user_id")
                ok_rev, msg_rev = bot.revert_approved_order(env, oid, token=token)
                if not ok_rev:
                    return self._send_json(400, {"error": msg_rev})
                if rev_uid:
                    invalidate_user_subs(int(rev_uid))
                return self._send_json(200, {"ok": True, "message": msg_rev})
            if path == "/vpnapp/api/admin/ticket_reply":
                tid = str(body.get("ticket_id") or "").strip()
                text = str(body.get("text") or "").strip()[:2000]
                with bot.tickets_file_lock():
                    tickets = load_tickets()
                    tk = tickets.get(tid)
                    if not tk or not text:
                        return self._send_json(404, {"error": "تیکت یا متن نامعتبر است"})
                    now = int(time.time())
                    tk.setdefault("messages", []).append({"sender": "admin", "text": text, "ts": now})
                    tk["status"] = "answered"
                    tk["updated_at"] = now
                    save_tickets(tickets)
                try:
                    tk_kb = {"inline_keyboard": [[{"text": f"↩️ پاسخ به تیکت #{tid}", "callback_data": f"usr_tk_reply:{tid}"}]]}
                    bot.send_message(token, int(tk["user_id"]), f"🎫 <b>پاسخ پشتیبانی به تیکت <code>#{tid}</code></b>\n📌 {html.escape(tk['subject'])}\n\n💬 {html.escape(text)}", reply_markup=tk_kb)
                except Exception:
                    pass
                return self._send_json(200, {"message": "✅ پاسخ ارسال شد"})
            if path == "/vpnapp/api/admin/coupon_add":
                code = str(body.get("code") or "").strip().upper()
                try:
                    pct = float(body.get("percent") or 0)
                except (TypeError, ValueError, OverflowError):
                    pct = 0
                try:
                    raw_owner = str(body.get("owner_uid") or "").strip()
                    if raw_owner:
                        if not raw_owner.isdecimal():
                            raise ValueError("آیدی عددی کاربر نامعتبر است")
                        item = bot.create_personal_coupon(int(raw_owner), pct, code)
                    else:
                        if not re.fullmatch(r"[A-Z0-9_-]{2,24}", code) or not 0 < pct <= 90:
                            raise ValueError("کد تخفیف (۲ تا ۲۴ حرف انگلیسی/عدد) یا درصد (۱ تا ۹۰) نامعتبر است")
                        raw_limit = str(body.get("max_uses", 1)).strip()
                        if not raw_limit.isdecimal() or not 1 <= int(raw_limit) <= 9999:
                            raise ValueError("تعداد کاربران باید بین ۱ تا ۹۹۹۹ باشد")
                        item = bot.create_coupon(code, pct, max_uses=int(raw_limit))
                except (ValueError, OverflowError) as exc:
                    return self._send_json(400, {"error": str(exc)})
                return self._send_json(200, {"code": item["code"], "message": f"🎟 کد تخفیف {item['code']} ثبت شد"})
            if path == "/vpnapp/api/admin/coupon_del":
                code = str(body.get("code") or "").strip().upper()
                with bot.coupons_file_lock():
                    cps = bot.load_json(bot.COUPONS_PATH)
                    if code in cps:
                        del cps[code]
                        bot.save_json(bot.COUPONS_PATH, cps)
                return self._send_json(200, {"message": f"🗑 کد تخفیف {code} حذف شد"})
            if path == "/vpnapp/api/admin/reset_sales":
                kind = str(body.get("kind") or "sales")
                with bot.settings_file_lock(exclusive=True):
                    cur_cfg = bot.load_json(bot.SETTINGS_PATH)
                    key = "approved_reset_at" if kind == "approved" else "sales_reset_at"
                    prev_key = f"prev_{key}"
                    cur_cfg[prev_key] = int(cur_cfg.get(key) or 0)
                    cur_cfg[key] = int(time.time())
                    bot.save_json(bot.SETTINGS_PATH, cur_cfg)
                lbl = "تعداد تاییدشده" if kind == "approved" else "فروش کل"
                return self._send_json(200, {"message": f"✅ آمار {lbl} به ۰ ریست شد"})
            if path == "/vpnapp/api/admin/restore_sales":
                kind = str(body.get("kind") or "sales")
                with bot.settings_file_lock(exclusive=True):
                    cur_cfg = bot.load_json(bot.SETTINGS_PATH)
                    key = "approved_reset_at" if kind == "approved" else "sales_reset_at"
                    prev_key = f"prev_{key}"
                    cur_cfg[key] = int(cur_cfg.get(prev_key) or 0)
                    cur_cfg[prev_key] = 0
                    bot.save_json(bot.SETTINGS_PATH, cur_cfg)
                lbl = "تعداد تاییدشده" if kind == "approved" else "فروش کل"
                return self._send_json(200, {"message": f"↩️ آمار قبلی {lbl} بازگردانی شد"})
            if path == "/vpnapp/api/admin/user_lookup":
                q = str(body.get("query") or "").strip()
                if not q:
                    return self._send_json(400, {"error": "آیدی عددی، @یوزرنیم تلگرام یا نام کاربری اکانت را وارد کنید"})
                orders = bot.load_json(bot.ORDERS_PATH)
                users = bot.load_json(bot.USERS_PATH)
                t_uid = int(q) if q.isdigit() else 0
                if not t_uid:
                    q_un = q.lstrip("@").lower()
                    for k, urec in users.items():
                        if str(urec.get("username") or "").lstrip("@").lower() == q_un and str(k).isdigit():
                            t_uid = int(k)
                            break
                    if not t_uid:
                        for o in orders.values():
                            if str(o.get("username") or "").lstrip("@").lower() == q_un and o.get("user_id"):
                                t_uid = int(o["user_id"])
                                break
                if t_uid:
                    u_orders = [o for o in orders.values() if int(o.get("user_id") or 0) == t_uid]
                    subs = fetch_user_subs(env, t_uid)
                    urec = users.get(str(t_uid), {})
                    blk, rem = bot.is_user_blocked(t_uid)
                    return self._send_json(200, {
                        "user_id": t_uid,
                        "username": urec.get("username", ""),
                        "balance": bot.get_wallet_balance(t_uid),
                        "is_reseller": bool(bot.get_reseller(t_uid)),
                        "orders_count": len(u_orders),
                        "subs": subs,
                        "blocked": blk,
                        "silent_block": bool(urec.get("silent_block", False)),
                        "blocked_rem_hours": max(1, (rem + 3599) // 3600) if (blk and rem > 0) else 0,
                    })
                try:
                    pu = bot.panel_request(env, f"/api/user/{urllib.parse.quote(q.lstrip('@'))}")
                except Exception:
                    pu = None
                if not pu or not pu.get("username"):
                    return self._send_json(404, {"error": "کاربر یا اکانت یافت نشد"})
                used_gb = round((pu.get("used_traffic") or 0) / (1024 ** 3), 2)
                lim_gb = round((pu.get("data_limit") or 0) / (1024 ** 3), 2) if pu.get("data_limit") else 0
                return self._send_json(200, {
                    "panel_user": {
                        "username": pu.get("username"),
                        "status": pu.get("status"),
                        "used_gb": used_gb,
                        "limit_gb": lim_gb,
                        "sub_url": pu.get("subscription_url") or "",
                    }
                })
            if path == "/vpnapp/api/admin/user_block_toggle":
                t_uid = _body_int(body, "user_id")
                mode = str(body.get("mode") or "normal")
                if t_uid <= 0:
                    return self._send_json(400, {"error": "آیدی کاربر نامعتبر است"})
                if mode == "silent":
                    with bot.users_file_lock(bot.USERS_PATH):
                        users = bot.load_json(bot.USERS_PATH)
                        u_rec = users.setdefault(str(t_uid), {"user_id": t_uid})
                        new_sb = not bool(u_rec.get("silent_block", False))
                        u_rec["silent_block"] = new_sb
                        bot.save_json(bot.USERS_PATH, users)
                    return self._send_json(200, {"silent_block": new_sb, "message": "👻 مسدودیت بی‌صدا (شبح) فعال شد — هیچ پیامی به کاربر نرفت" if new_sb else "🔓 مسدودیت بی‌صدا برداشته شد"})
                blk, _ = bot.is_user_blocked(t_uid)
                new_blk = not blk
                with bot.users_file_lock(bot.USERS_PATH):
                    users = bot.load_json(bot.USERS_PATH)
                    u_rec = users.setdefault(str(t_uid), {"user_id": t_uid})
                    u_rec["blocked"] = new_blk
                    u_rec["blocked_until"] = 0
                    bot.save_json(bot.USERS_PATH, users)
                try:
                    if new_blk:
                        bot.send_message(token, t_uid, "⛔ دسترسی شما به ربات توسط مدیریت مسدود شد.")
                    else:
                        bot.send_message(token, t_uid, "🔓 <b>مسدودیت حساب شما توسط مدیریت رفع شد.</b>\nاکنون می‌توانید مجدداً از ربات و مینی‌اپ استفاده کنید.")
                except Exception:
                    pass
                return self._send_json(200, {"blocked": new_blk, "message": "⛔ کاربر مسدود شد" if new_blk else "🔓 رفع مسدودیت کاربر انجام شد"})
            if path == "/vpnapp/api/admin/reseller_save":
                t_uid = _body_int(body, "user_id")
                ppg_raw = body.get("custom_price_per_gb")
                ppg = int(ppg_raw) if str(ppg_raw or "").strip().isdigit() and int(ppg_raw) > 0 else None
                if t_uid <= 0:
                    return self._send_json(400, {"error": "آیدی عددی نماینده نامعتبر است"})
                bot.set_reseller(t_uid, active=True, price_per_gb=ppg)
                try:
                    eff_ppg = bot.get_reseller_price_per_gb(t_uid, env)
                    bot.send_message(
                        token,
                        t_uid,
                        f"🎉 <b>پنل نمایندگی برای شما فعال شد!</b>\n💵 تعرفهٔ هر گیگ شما: <b>{bot.fmt_rial(eff_ppg)}</b>\nاز دکمهٔ <b>💼 پنل نمایندگی</b> در منو استفاده کنید.",
                        env=env,
                        user_id=t_uid,
                    )
                except Exception:
                    pass
                return self._send_json(200, {"message": f"✅ نماینده {t_uid} ثبت/بروزرسانی شد"})
            if path == "/vpnapp/api/admin/reseller_del":
                t_uid = _body_int(body, "user_id")
                if t_uid <= 0:
                    return self._send_json(400, {"error": "آیدی نامعتبر است"})
                bot.deactivate_reseller(t_uid)
                return self._send_json(200, {"message": f"🗑 نماینده {t_uid} غیرفعال و حذف شد"})
            if path == "/vpnapp/api/admin/reseller_remove":
                if tenant:
                    return self._send_json(403, {"error": "این عملیات فقط در ربات مادر مجاز است"})
                reseller_id = str(body.get("user_id") or "")
                if not reseller_id.isascii() or not reseller_id.isdecimal():
                    return self._send_json(400, {"error": "آیدی نامعتبر است"})
                with bot.resellers_file_lock():
                    records = bot.load_json(bot.RESELLERS_PATH)
                    record = records.get(reseller_id)
                    if not record or record.get("active"):
                        return self._send_json(409, {"error": "فقط نمایندهٔ غیرفعال می‌تواند حذف شود"})
                    record["management_removed"] = True
                    bot.save_json(bot.RESELLERS_PATH, records)
                return self._send_json(200, {"message": "نماینده از مدیریت حذف شد. سوابق مالی محفوظ است."})
            if path == "/vpnapp/api/admin/reseller_users_status":
                try:
                    message = bot.set_reseller_users_status(env, _body_int(body, "user_id"), str(body.get("status") or ""))
                except ValueError as exc:
                    return self._send_json(400, {"error": str(exc)})
                invalidate_all_subs()
                return self._send_json(200, {"message": message})
            if path == "/vpnapp/api/admin/backup_now":
                cnt = bot.send_backup_zip(token, env, targets={uid}, use_backup_bot=False)
                return self._send_json(200, {"message": f"🗄 فایل بکاپ فوری به چت تلگرام شما ارسال شد ({cnt} ارسال)"})
            if path == "/vpnapp/api/admin/restore_backup":
                import base64
                zip_b64 = str(body.get("zip_b64") or "").strip()
                if not zip_b64:
                    return self._send_json(400, {"error": "فایل ZIP بکاپ انتخاب نشده است"})
                try:
                    raw = base64.b64decode(zip_b64.split(",", 1)[-1], validate=True)
                except Exception:
                    return self._send_json(400, {"error": "فایل ZIP بکاپ نامعتبر است"})
                with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tf:
                    tf.write(raw)
                    zp = Path(tf.name)
                try:
                    restored, started = bot.restore_from_backup_zip(zp, bot.DATA_DIR, Path(bot.__file__))
                finally:
                    zp.unlink(missing_ok=True)
                invalidate_all_subs()
                return self._send_json(200, {"message": f"♻️ بازیابی انجام شد: {restored} فایل بازگردانی و {started} سرویس راه‌اندازی شد"})
            if path == "/vpnapp/api/admin/update_bot":
                # Unsigned auto-update is disabled unless the admin pins the
                # exact commit to install (UPDATE_PINNED_COMMIT=40-hex sha).
                pinned = str(env.get("UPDATE_PINNED_COMMIT") or "").strip()
                if not re.fullmatch(r"[0-9a-f]{40}", pinned):
                    return self._send_json(403, {"error": "آپدیت خودکار غیرفعال است؛ ابتدا UPDATE_PINNED_COMMIT را در .env تنظیم کنید"})
                try:
                    changed = bot.update_installed_bot(env)
                except Exception as exc:
                    return self._send_json(500, {"error": str(exc) or "خطا در آپدیت از گیت‌هاب"})
                msg = "🔄 آپدیت از گیت‌هاب انجام شد و سرویس‌ها در حال ری‌استارت هستند" if changed else "✅ آخرین نسخه نصب است."
                return self._send_json(200, {"message": msg})
            return self._send_json(404, {"error": "Not found"})

        if is_demo and path in ("/vpnapp/api/payment_quote", "/vpnapp/api/buy_wallet", "/vpnapp/api/buy_traffic_wallet", "/vpnapp/api/submit_receipt", "/vpnapp/api/trial", "/vpnapp/api/transfer", "/vpnapp/api/topup_submit",
                               "/vpnapp/api/create_order", "/vpnapp/api/sub_revoke",
                               "/vpnapp/api/subscription_alias", "/vpnapp/api/default_purchase_alias",
                               "/vpnapp/api/tickets", "/vpnapp/api/tickets/reply",
                               "/vpnapp/api/tickets/close", "/vpnapp/api/tickets/reopen"):
            return self._send_json(200, {"ok": True, "message": "🧪 این عملیات در حالت تست و نمایشی شبیه‌سازی شد (تغییری در سرور واقعی ثبت نشد)."})

        if is_demo and path == "/vpnapp/api/auto_renew":
            # Demo only: echo the requested state back. The frontend reads
            # res.enabled to flip the toggle; a bare {"ok": True} made it
            # always render "غیرفعال", so the tick never visibly flipped.
            return self._send_json(200, {"ok": True, "enabled": bool(body.get("enabled")),
                                         "message": "🧪 این عملیات در حالت تست و نمایشی شبیه‌سازی شد (تغییری در سرور واقعی ثبت نشد)."})

        if is_demo and path in ("/vpnapp/api/reseller_apply", "/vpnapp/api/reseller_sub_delete"):
            return self._send_json(200, {"ok": True, "message": "🧪 این عملیات در حالت تست و نمایشی شبیه‌سازی شد (تغییری در سرور واقعی ثبت نشد)."})

        if path == "/vpnapp/api/reseller_apply":
            cfg = bot.get_settings(env)
            bal = bot.get_wallet_balance(uid)
            min_gb = bot._safe_int(cfg.get("reseller_min_gb"), 500)
            min_tmn = min_gb * bot._safe_int(cfg.get("reseller_price_per_gb"), 5000)
            if bal < min_tmn:
                return self._send_json(400, {"error": f"ابتدا باید حداقل {bot.fmt_rial(min_tmn)} ({min_gb} گیگ) کیف پول خود را شارژ کنید"})
            uname_tg = u.get("username") or "-"
            kb = {
                "inline_keyboard": [[
                    {"text": "✅ تایید و فعال‌سازی نماینده", "callback_data": f"adm_res_ok:{uid}"},
                    {"text": "❌ رد درخواست", "callback_data": f"adm_res_no:{uid}"},
                ]]
            }
            for adm_id in bot.get_admin_ids(env):
                try:
                    bot.send_message(token, adm_id, f"💼 <b>درخواست پنل نمایندگی (از مینی‌اپ)</b>\n\n👤 کاربر: <code>{uid}</code> (@{html.escape(uname_tg)})\n👛 موجودی: <b>{bot.fmt_rial(bal)}</b>", reply_markup=kb)
                except Exception:
                    pass
            return self._send_json(200, {"message": "✅ درخواست نمایندگی شما برای مدیریت ارسال شد"})

        if path == "/vpnapp/api/renew_resolve":
            # Wizard renew-by-link: show the sub's CURRENT info (remaining
            # volume, expiry) right after the link is entered, before the
            # user picks GB/months. The renewal preview itself needs
            # GB/months, so it stays with /vpnapp/api/calc.
            link = str(body.get("link") or "").strip()
            if not link:
                return self._send_json(400, {"error": "لینک سابسکریپشن را وارد کنید."})
            req_env = {**env, "DEMO_MODE": "1"} if is_demo else env
            try:
                panel_user, _sig = bot.validate_renewal_link(req_env, link)
            except Exception as e:
                return self._send_json(400, {"error": str(e) or "لینک سابسکریپشن معتبر نیست."})
            limit = int(panel_user.get("data_limit") or 0)
            used = int(panel_user.get("used_traffic") or 0)
            remaining_gb = round(max(0, limit - used) / 1024**3, 2) if limit else 0
            raw_exp = panel_user.get("expire")
            try:
                expire = int(raw_exp) if isinstance(raw_exp, (int, float)) else int(datetime.fromisoformat(str(raw_exp).replace("Z", "+00:00")).timestamp())
            except (ValueError, TypeError):
                expire = 0
            return self._send_json(200, {
                "username": str(panel_user.get("username") or ""),
                "status": str(panel_user.get("status") or ""),
                "limit_gb": round(limit / 1024**3, 2) if limit else 0,
                "used_gb": round(used / 1024**3, 2),
                "remaining_gb": remaining_gb,
                "has_remaining": bool(limit and remaining_gb > 0),
                "expire_text": fmt_ts(expire) if expire else "",
            })

        if path == "/vpnapp/api/calc":
            gb = max(1, min(5000, _body_int(body, "gb", 30) or 30))
            months = _parse_months(body)
            is_renew = bool(body.get("is_renew"))
            qty = 1 if is_renew else max(1, min(20, _body_int(body, "qty", 1) or 1))
            coupon = str(body.get("coupon") or "").strip().upper()
            if is_demo:
                demo_env = {**env, "DEMO_MODE": "1"}
                demo_coupons = {"WELCOME20": 20.0, "VIP10": 10.0}
                cpct = 0.0
                if coupon:
                    if coupon not in demo_coupons:
                        return self._send_json(400, {"error": "❌ کد تخفیف نامعتبر است."})
                    cpct = demo_coupons[coupon]
                p = bot.calc_price(gb, months, env=demo_env, is_renew=is_renew, coupon_pct=cpct, user_id=None)
                if p["usdt_amount"] is None:
                    return self._send_json(503, {"error": "نرخ لحظه‌ای تتر در دسترس نیست؛ لطفاً دقایقی دیگر تلاش کنید"})
                if qty > 1:
                    p["raw_total_toman"] = int(p["raw_total_toman"]) * qty
                    p["total_toman"] = int(p["total_toman"]) * qty
                    p["usdt_amount"] = round(int(p["total_toman"]) / int(p["usdt_rate"]), 2)
                p["qty"] = qty
                p["wallet_balance"] = 1250000
                if is_renew:
                    demo_pu = bot.resolve_user_for_renew(demo_env, str(body.get("target_username") or body.get("renew_link") or f"demo_{uid % 10000}"))
                    p["renewal_preview"] = bot.renewal_preview(demo_pu, gb, months, breakdown=True)
                return self._send_json(200, p)
            max_m = bot.get_reseller_max_months(env, uid)
            if (bot.get_reseller(uid) or bot.is_tenant_bot(env)) and months > max_m:
                return self._send_json(400, {"error": f"حداکثر مدت مجاز برای نماینده {max_m} ماه است"})
            ok_lim, msg_lim = bot.check_reseller_gb_limit(env, uid, gb)
            if not ok_lim:
                return self._send_json(400, {"error": msg_lim})
            cpct = 0.0
            if coupon:
                ok_c, err_c, cpct = bot.validate_coupon(coupon, uid)
                if not ok_c:
                    return self._send_json(400, {"error": err_c})
            # Resolve the renew target once: the price (renew discount)
            # and the renewal preview both use it. An unresolvable target
            # still gets a price, just without the renew discount.
            panel_user = None
            if is_renew:
                link = str(body.get("renew_link") or "").strip()
                target = str(body.get("target_username") or "").strip()
                try:
                    if link:
                        panel_user, _ = bot.validate_renewal_link(env, link)
                    elif target and bot.can_renew_subscription(env, uid, target):
                        panel_user = bot.panel_request(env, f"/api/user/{urllib.parse.quote(target, safe='')}")
                except Exception:
                    panel_user = None
            renew_un = str((panel_user or {}).get("username") or "")
            p = bot.calc_price(gb, months, env=env, is_renew=is_renew, coupon_pct=cpct, user_id=uid,
                               renew_username=renew_un)
            if p["usdt_amount"] is None:
                return self._send_json(503, {"error": "نرخ لحظه‌ای تتر در دسترس نیست؛ لطفاً دقایقی دیگر تلاش کنید"})
            if qty > 1:
                p["raw_total_toman"] = int(p["raw_total_toman"]) * qty
                p["total_toman"] = int(p["total_toman"]) * qty
                # Exact amount from the recorded rate, never randomised.
                p["usdt_amount"] = round(int(p["total_toman"]) / int(p["usdt_rate"]), 2)
            p["qty"] = qty
            p["wallet_balance"] = bot.get_wallet_balance(uid)
            if is_renew:
                try:
                    if panel_user is None:
                        raise ValueError
                    p["renewal_preview"] = bot.renewal_preview(
                        panel_user, gb, months, breakdown=True)
                except Exception:
                    p["renewal_preview"] = "اطلاعات فعلی اشتراک در دسترس نیست."
            return self._send_json(200, p)

        if path == "/vpnapp/api/traffic_calc":
            # Price a traffic top-up: extra GB added to an existing sub.
            # No duration (no surcharge, no renew discount): priced as a
            # 1-month volume purchase. The expiry never changes.
            gb = max(1, min(5000, _body_int(body, "gb", 30) or 30))
            link = str(body.get("renew_link") or "").strip()
            target = str(body.get("target_username") or "").strip()
            coupon = str(body.get("coupon") or "").strip().upper()
            if is_demo:
                demo_env = {**env, "DEMO_MODE": "1"}
                demo_coupons = {"WELCOME20": 20.0, "VIP10": 10.0}
                cpct = 0.0
                if coupon:
                    if coupon not in demo_coupons:
                        return self._send_json(400, {"error": "❌ کد تخفیف نامعتبر است."})
                    cpct = demo_coupons[coupon]
                demo_pu = bot.resolve_user_for_renew(demo_env, link or target or f"demo_{uid % 10000}")
                p = bot.calc_price(gb, 1, env=demo_env, is_renew=False, coupon_pct=cpct, user_id=None)
                if p["usdt_amount"] is None:
                    return self._send_json(503, {"error": "نرخ لحظه‌ای تتر در دسترس نیست؛ لطفاً دقایقی دیگر تلاش کنید"})
                p["wallet_balance"] = 1250000
                p["target_username"] = str(demo_pu.get("username") or target or f"demo_{uid % 10000}")
                p["traffic_preview"] = bot.traffic_preview(demo_pu, gb)
                return self._send_json(200, p)
            ok_lim, msg_lim = bot.check_reseller_gb_limit(env, uid, gb)
            if not ok_lim:
                return self._send_json(400, {"error": msg_lim})
            panel_user = None
            try:
                if link:
                    panel_user, _ = bot.validate_renewal_link(env, link)
                    target = panel_user["username"]
                elif target and bot.can_renew_subscription(env, uid, target):
                    panel_user = bot.panel_request(env, f"/api/user/{urllib.parse.quote(target, safe='')}")
                else:
                    return self._send_json(403, {"error": "اشتراک متعلق به این حساب نیست"})
            except Exception as e:
                if isinstance(e, ValueError) and "لینک" in str(e):
                    return self._send_json(400, {"error": str(e)})
                return self._send_json(403, {"error": "اشتراک متعلق به این حساب نیست"})
            try:
                bot.validate_panel_user_for_traffic(panel_user)
            except ValueError as e:
                return self._send_json(400, {"error": str(e)})
            cpct = 0.0
            if coupon:
                ok_c, err_c, cpct = bot.validate_coupon(coupon, uid)
                if not ok_c:
                    return self._send_json(400, {"error": err_c})
            p = bot.calc_price(gb, 1, env=env, is_renew=False, coupon_pct=cpct, user_id=uid)
            if p["usdt_amount"] is None:
                return self._send_json(503, {"error": "نرخ لحظه‌ای تتر در دسترس نیست؛ لطفاً دقایقی دیگر تلاش کنید"})
            p["wallet_balance"] = bot.get_wallet_balance(uid)
            p["target_username"] = target
            try:
                p["traffic_preview"] = bot.traffic_preview(panel_user, gb)
            except Exception:
                p["traffic_preview"] = "اطلاعات فعلی اشتراک در دسترس نیست."
            return self._send_json(200, p)

        if path == "/vpnapp/api/buy_wallet":
            gb = max(1, min(5000, _body_int(body, "gb", 30) or 30))
            months = _parse_months(body)
            max_m = bot.get_reseller_max_months(env, uid)
            if (bot.get_reseller(uid) or bot.is_tenant_bot(env)) and months > max_m:
                return self._send_json(400, {"error": f"حداکثر مدت مجاز برای نماینده {max_m} ماه است"})
            ok_lim, msg_lim = bot.check_reseller_gb_limit(env, uid, gb)
            if not ok_lim:
                return self._send_json(400, {"error": msg_lim})
            target_un = str(body.get("target_username") or "").strip()
            renew_link = str(body.get("renew_link") or "").strip()
            renew_proof = ""
            if renew_link:
                try:
                    panel_user, renew_proof = bot.validate_renewal_link(env, renew_link)
                    target_un = panel_user["username"]
                except Exception:
                    return self._send_json(400, {"error": "لینک فعال اشتراک این پنل را وارد کنید"})
            elif target_un and not bot.can_renew_subscription(env, uid, target_un):
                return self._send_json(403, {"error": "اشتراک متعلق به این حساب نیست"})
            # Every renewal starts from scratch now (no "add to remaining"
            # mode any more), so a renewal target always means start_fresh.
            start_fresh = bool(target_un)
            try:
                purchase_alias = "" if target_un else bot.normalize_purchase_alias(str(body.get("subscription_alias") or ""))
            except ValueError as error:
                return self._send_json(400, {"error": str(error)})
            qty = 1 if target_un else max(1, min(20, _body_int(body, "qty", 1) or 1))
            coupon = str(body.get("coupon") or "").strip().upper()
            cpct = 0.0
            if coupon:
                ok_c, err_c, cpct = bot.validate_coupon(coupon, uid)
                if not ok_c:
                    return self._send_json(400, {"error": err_c})
            p = bot.calc_price(gb, months, env=env, is_renew=bool(target_un), coupon_pct=cpct, user_id=uid,
                               renew_username=target_un)
            unit_cost = int(p["total_toman"])
            total_cost = unit_cost * qty
            # Idempotency (S2): claim the key before any deduction. A repeat
            # with the same key replays the stored result instead of
            # charging the wallet again. No key = old behaviour (no guard).
            idem_key = str(body.get("idempotency_key") or "").strip()
            if idem_key and not _IDEM_KEY_RE.fullmatch(idem_key):
                return self._send_json(400, {"error": "کلید یکتای خرید نامعتبر است"})
            if idem_key:
                existing = _idem_lookup(uid, idem_key)
                if existing and existing.get("status") == "done":
                    result = dict(existing.get("result") or {})
                    if result.get("error"):
                        return self._send_json(int(result.get("http") or 503), {"error": result["error"]})
                    result["duplicate"] = True
                    return self._send_json(200, result)
                if existing and existing.get("status") == "processing":
                    return self._send_json(409, {"error": "این خرید در حال پردازش است؛ چند لحظه صبر کنید و دوباره تلاش نکنید."})
                if not _idem_claim(uid, idem_key):
                    return self._send_json(409, {"error": "این خرید در حال پردازش است؛ چند لحظه صبر کنید و دوباره تلاش نکنید."})
            coupon_ref = secrets.token_hex(12)
            if not bot.reserve_coupon(coupon, uid, coupon_ref, cpct):
                if idem_key:
                    _idem_release(uid, idem_key)
                return self._send_json(409, {"error": "کد تخفیف دیگر قابل استفاده نیست"})
            order_ids = [secrets.token_hex(4).upper() for _ in range(qty)]
            ok_ded, new_bal = bot.adjust_wallet_balance(uid, -total_cost, f"خرید/تمدید {qty}×({gb}GB/{months}M) از مینی‌اپ",
                                                       order_shares=dict.fromkeys(order_ids, unit_cost))
            if not ok_ded:
                bot.finish_coupon(coupon, uid, coupon_ref, used=False)
                if idem_key:
                    _idem_release(uid, idem_key)
                return self._send_json(400, {"error": "موجودی کیف پول کافی نیست"})
            upstream_rates = []
            ok_up, err_up = bot.charge_upstream_chain(bot.DATA_DIR, gb * qty, note=f"خرید مینی‌اپ {uid} ({qty}×{gb}GB)", rates=upstream_rates)
            if not ok_up:
                bot.finish_coupon(coupon, uid, coupon_ref, used=False)
                bot.adjust_wallet_balance(
                    uid, total_cost, "برگشت وجه خطای موجودی بالادست",
                    refund_shares=dict.fromkeys(order_ids, unit_cost),
                    operation_id=f"order-refund:{order_ids[0]}:up",
                )
                if idem_key:
                    _idem_release(uid, idem_key)
                return self._send_json(400, {"error": err_up})
            created_items = []
            renewal_started = False
            oid = order_ids[0]
            try:
                names = bot.branded_panel_names(purchase_alias, numbered=qty > 1)
                for oid in order_ids:
                    alias = ""
                    if target_un:
                        with bot.orders_lock:
                            orders = bot.load_json(bot.ORDERS_PATH)
                            orders[oid] = {
                                "id": oid, "user_id": uid, "type": "renew", "status": "processing",
                                "start_fresh": start_fresh,
                                "subscription_alias": alias,
                                "target_username": target_un, "total_toman": unit_cost,
                                "pay_method": "wallet_miniapp", "gb": gb, "months": months,
                                "upstream_rates": upstream_rates, "created_at": int(time.time()),
                                "coupon_ref": coupon_ref, "coupon_code": coupon,
                                "renew_link_proof": renew_proof, "renewed_by_link": bool(renew_link),
                                "review_reason": "نتیجهٔ تمدید پنل باید با پرداخت کیف پول تطبیق داده شود",
                            }
                            bot.save_json(bot.ORDERS_PATH, orders)
                        renewal_started = True
                        pu = bot.renew_panel_user(env, target_un, gb, months, actor=str(u.get("username") or ""))
                        sub_url = bot.normalize_sub_url(env, pu.get("subscription_url") or "")
                        uname = target_un
                    else:
                        pu = bot.create_panel_user(env, oid, uid, gb, months, "wallet_miniapp", name_candidates=names)
                        uname = pu["username"]
                        alias = uname if purchase_alias else ""
                        sub_url = bot.normalize_sub_url(env, pu.get("subscription_url") or "")
                    with bot.orders_lock:
                        orders = bot.load_json(bot.ORDERS_PATH)
                        orders[oid] = {
                            "id": oid, "user_id": uid, "username": u.get("username", ""),
                            "type": "renew" if target_un else "buy", "gb": gb, "months": months,
                            "start_fresh": start_fresh,
                            "subscription_alias": alias,
                            "total_toman": unit_cost, "usdt_amount": p["usdt_amount"],
                            "pay_method": "wallet_miniapp", "status": "approved", "upstream_rates": upstream_rates,
                            "panel_username": uname, "sub_url": sub_url, "created_at": int(time.time()),
                            "coupon_ref": coupon_ref, "coupon_code": coupon,
                            "renew_link_proof": renew_proof, "renewed_by_link": bool(renew_link),
                        }
                        bot.save_json(bot.ORDERS_PATH, orders)
                    created_items.append((oid, uname, sub_url, alias))
            except bot.RenewalCooldownError as e:
                bot.refund_upstream_chain(bot.DATA_DIR, gb, note=f"برگشت تمدید تکراری #{oid}", rates=upstream_rates)
                bot.adjust_wallet_balance(
                    uid, unit_cost, f"برگشت تمدید تکراری #{oid}",
                    refund_shares={oid: unit_cost}, operation_id=f"order-refund:{oid}",
                )
                bot.finish_coupon(coupon, uid, coupon_ref, used=False)
                with bot.orders_lock:
                    orders = bot.load_json(bot.ORDERS_PATH)
                    if oid in orders:
                        orders[oid].update(status="refunded", review_reason="")
                        bot.save_json(bot.ORDERS_PATH, orders)
                if idem_key:
                    _idem_release(uid, idem_key)
                return self._send_json(409, {"error": f"{e} مبلغ به کیف پول برگشت."})
            except bot.FreshRenewalNeedsReview as e:
                log.exception("Wallet renewal %s needs panel reconciliation", oid)
                with bot.orders_lock:
                    orders = bot.load_json(bot.ORDERS_PATH)
                    if oid in orders:
                        orders[oid].update(status="renewal_review", review_reason=str(e))
                        bot.save_json(bot.ORDERS_PATH, orders)
                if idem_key:
                    _idem_complete(uid, idem_key, {"error": f"نتیجهٔ تمدید سفارش #{oid} در حال بررسی است. دوباره پرداخت نکنید.", "http": 503})
                return self._send_json(503, {"error": f"نتیجهٔ تمدید سفارش #{oid} در حال بررسی است. دوباره پرداخت نکنید."})
            except Exception as e:
                succeeded_oids = {item_oid for item_oid, _, _, _ in created_items}
                failed_oids = [item_oid for item_oid in order_ids if item_oid not in succeeded_oids]
                rem_cnt = len(failed_oids)
                if rem_cnt > 0:
                    bot.refund_upstream_chain(bot.DATA_DIR, gb * rem_cnt, note="برگشت خطای پنل", rates=upstream_rates)
                    _, new_bal = bot.adjust_wallet_balance(
                        uid, unit_cost * rem_cnt, "برگشت وجه خطای ساخت از مینی‌اپ",
                        refund_shares=dict.fromkeys(failed_oids, unit_cost),
                        operation_id=f"order-refund:{failed_oids[0]}",
                    )
                    with bot.orders_lock:
                        orders = bot.load_json(bot.ORDERS_PATH)
                        changed_ord = False
                        for fid in failed_oids:
                            if fid in orders:
                                orders[fid].update(status="refunded", review_reason="")
                                changed_ord = True
                        if changed_ord:
                            bot.save_json(bot.ORDERS_PATH, orders)
                if not created_items:
                    bot.finish_coupon(coupon, uid, coupon_ref, used=False)
                    if idem_key:
                        _idem_release(uid, idem_key)
                    return self._send_json(500, {"error": f"خطا در پنل: {e}"})
            ok_cnt = len(created_items)
            bot.finish_coupon(coupon, uid, coupon_ref, used=ok_cnt > 0)
            if bot.get_reseller(uid) and ok_cnt > 0:
                bot.record_reseller_sale(uid, gb * ok_cnt, count=0 if target_un else ok_cnt)
            if ok_cnt > 0:
                bot.grant_referral_reward(token, env, uid)
                invalidate_user_subs(uid)
            for oid, uname, sub_url, alias in created_items:
                bot.send_purchase_subscription(
                    token, uid, env, uid, oid, uname, sub_url, gb, months,
                    p, is_renewal=bool(target_un), alias=alias,
                )
            ok_msg = (
                f"{ok_cnt} سرویس با موفقیت ساخته شد"
                if ok_cnt == qty
                else f"{ok_cnt} از {qty} سرویس ساخته شد و مبلغ باقی‌مانده به کیف پول برگشت"
            )
            if idem_key:
                _idem_complete(uid, idem_key, {"message": ok_msg, "balance": new_bal,
                                               "items": [{"order_id": o, "username": u, "sub_url": s} for o, u, s, _a in created_items]})
            return self._send_json(200, {"message": ok_msg, "balance": new_bal})

        if path == "/vpnapp/api/buy_traffic_wallet":
            # Buy extra traffic for an existing sub, paid from the wallet.
            # The GB is added to the panel limit; the expiry never changes.
            gb = max(1, min(5000, _body_int(body, "gb", 30) or 30))
            ok_lim, msg_lim = bot.check_reseller_gb_limit(env, uid, gb)
            if not ok_lim:
                return self._send_json(400, {"error": msg_lim})
            link = str(body.get("renew_link") or "").strip()
            target_un = str(body.get("target_username") or "").strip()
            panel_user = None
            if link:
                try:
                    panel_user, _ = bot.validate_renewal_link(env, link)
                    target_un = panel_user["username"]
                except Exception:
                    return self._send_json(400, {"error": "لینک فعال اشتراک این پنل را وارد کنید"})
            elif target_un and not bot.can_renew_subscription(env, uid, target_un):
                return self._send_json(403, {"error": "اشتراک متعلق به این حساب نیست"})
            if not target_un:
                return self._send_json(400, {"error": "اشتراکی برای افزودن ترافیک انتخاب نشده است"})
            if not bot.is_demo_mode(env):
                if panel_user is None:
                    try:
                        panel_user = bot.panel_request(env, f"/api/user/{urllib.parse.quote(target_un, safe='')}")
                    except Exception as e:
                        return self._send_json(400, {"error": f"خطا در بررسی وضعیت اشتراک: {e}"})
                try:
                    bot.validate_panel_user_for_traffic(panel_user)
                except ValueError as e:
                    return self._send_json(400, {"error": str(e)})
            coupon = str(body.get("coupon") or "").strip().upper()
            cpct = 0.0
            if coupon:
                ok_c, err_c, cpct = bot.validate_coupon(coupon, uid)
                if not ok_c:
                    return self._send_json(400, {"error": err_c})
            p = bot.calc_price(gb, 1, env=env, is_renew=False, coupon_pct=cpct, user_id=uid)
            total_cost = int(p["total_toman"])
            idem_key = str(body.get("idempotency_key") or "").strip()
            if idem_key and not _IDEM_KEY_RE.fullmatch(idem_key):
                return self._send_json(400, {"error": "کلید یکتای خرید نامعتبر است"})
            if idem_key:
                existing = _idem_lookup(uid, idem_key)
                if existing and existing.get("status") == "done":
                    result = dict(existing.get("result") or {})
                    if result.get("error"):
                        return self._send_json(int(result.get("http") or 503), {"error": result["error"]})
                    result["duplicate"] = True
                    return self._send_json(200, result)
                if existing and existing.get("status") == "processing":
                    return self._send_json(409, {"error": "این خرید در حال پردازش است؛ چند لحظه صبر کنید و دوباره تلاش نکنید."})
                if not _idem_claim(uid, idem_key):
                    return self._send_json(409, {"error": "این خرید در حال پردازش است؛ چند لحظه صبر کنید و دوباره تلاش نکنید."})
            coupon_ref = secrets.token_hex(12)
            if not bot.reserve_coupon(coupon, uid, coupon_ref, cpct):
                if idem_key:
                    _idem_release(uid, idem_key)
                return self._send_json(409, {"error": "کد تخفیف دیگر قابل استفاده نیست"})
            oid = secrets.token_hex(4).upper()
            ok_ded, new_bal = bot.adjust_wallet_balance(uid, -total_cost, f"خرید ترافیک {gb}GB برای {target_un} از مینی‌اپ",
                                                       order_shares={oid: total_cost})
            if not ok_ded:
                bot.finish_coupon(coupon, uid, coupon_ref, used=False)
                if idem_key:
                    _idem_release(uid, idem_key)
                return self._send_json(400, {"error": "موجودی کیف پول کافی نیست"})
            upstream_rates = []
            ok_up, err_up = bot.charge_upstream_chain(bot.DATA_DIR, gb, note=f"خرید ترافیک مینی‌اپ {uid} ({gb}GB)", rates=upstream_rates)
            if not ok_up:
                bot.finish_coupon(coupon, uid, coupon_ref, used=False)
                bot.adjust_wallet_balance(
                    uid, total_cost, "برگشت وجه خطای موجودی بالادست",
                    refund_shares={oid: total_cost}, operation_id=f"order-refund:{oid}:up",
                )
                if idem_key:
                    _idem_release(uid, idem_key)
                return self._send_json(400, {"error": err_up})
            try:
                pu = bot.add_traffic_to_panel_user(env, target_un, gb, actor=str(u.get("username") or ""))
                sub_url = bot.normalize_sub_url(env, pu.get("subscription_url") or "")
                new_gb = round((pu.get("data_limit") or 0) / (1024**3), 2)
            except Exception as e:
                bot.refund_upstream_chain(bot.DATA_DIR, gb, note="برگشت خطای پنل", rates=upstream_rates)
                bot.adjust_wallet_balance(
                    uid, total_cost, "برگشت وجه خطای پنل",
                    refund_shares={oid: total_cost}, operation_id=f"order-refund:{oid}",
                )
                bot.finish_coupon(coupon, uid, coupon_ref, used=False)
                if idem_key:
                    _idem_release(uid, idem_key)
                return self._send_json(500, {"error": f"خطا در پنل: {e}"})
            with bot.orders_lock:
                orders = bot.load_json(bot.ORDERS_PATH)
                orders[oid] = {
                    "id": oid, "user_id": uid, "username": u.get("username", ""),
                    "type": "traffic", "gb": gb, "months": 0,
                    "target_username": target_un,
                    "total_toman": total_cost, "usdt_amount": p["usdt_amount"],
                    "pay_method": "wallet_miniapp", "status": "approved",
                    "upstream_rates": upstream_rates, "sub_url": sub_url,
                    "created_at": int(time.time()),
                    "coupon_ref": coupon_ref, "coupon_code": coupon,
                }
                bot.save_json(bot.ORDERS_PATH, orders)
            bot.finish_coupon(coupon, uid, coupon_ref, used=True)
            if bot.get_reseller(uid):
                bot.record_reseller_sale(uid, gb, count=0)
            bot.grant_referral_reward(token, env, uid)
            invalidate_user_subs(uid)
            try:
                bot.send_message(token, uid,
                    f"✅ <b>ترافیک به اشتراک شما اضافه شد!</b>\n\n"
                    f"🆔 نام کاربری: <code>{bot.html.escape(target_un)}</code>\n"
                    f"📦 حجم اضافه‌شده: <b>+{gb} گیگابایت</b>\n"
                    f"📦 حجم کل جدید: <b>{new_gb} گیگابایت</b>\n"
                    f"📅 انقضا بدون تغییر\n\n"
                    f"🔗 <b>لینک سابسکریپشن:</b>\n<code>{bot.html.escape(sub_url)}</code>",
                    env=env, user_id=uid)
            except Exception:
                pass
            if idem_key:
                _idem_complete(uid, idem_key, {"message": f"{gb} گیگابایت ترافیک با موفقیت اضافه شد", "balance": new_bal,
                                               "items": [{"order_id": oid, "username": target_un, "sub_url": sub_url}]})
            return self._send_json(200, {"message": f"{gb} گیگابایت ترافیک با موفقیت اضافه شد", "balance": new_bal})

        if path == "/vpnapp/api/payment_quote":
            method = str(body.get("method") or "")
            kind = str(body.get("kind") or "")
            if method not in ("card", "usdt") or kind not in ("buy", "topup", "traffic"):
                return self._send_json(400, {"error": "روش پرداخت یا نوع سفارش نامعتبر است"})
            if kind == "traffic":
                # A traffic top-up: extra GB for an existing sub, no duration.
                if uid not in bot.get_admin_ids(env) and bot.get_settings(env).get("maintenance_mode"):
                    return self._send_json(503, {"error": "فروش موقتاً غیرفعال است"})
                if not bot.check_force_join(token, env, uid, uid, notify=False):
                    return self._send_json(403, {"error": "عضویت در کانال برای خرید لازم است"})
                gb = max(1, min(5000, _body_int(body, "gb", 30) or 30))
                target = str(body.get("target_username") or "").strip()
                link = str(body.get("renew_link") or "").strip()
                proof = ""
                panel_user = None
                if link:
                    try:
                        panel_user, proof = bot.validate_renewal_link(env, link)
                        target = panel_user["username"]
                    except Exception:
                        return self._send_json(400, {"error": "لینک معتبر اشتراک را وارد کنید"})
                elif target and not bot.can_renew_subscription(env, uid, target):
                    return self._send_json(403, {"error": "اشتراک متعلق به این حساب نیست"})
                if not target:
                    return self._send_json(400, {"error": "اشتراکی برای افزودن ترافیک انتخاب نشده است"})
                if not bot.is_demo_mode(env):
                    if panel_user is None:
                        try:
                            panel_user = bot.panel_request(env, f"/api/user/{urllib.parse.quote(target, safe='')}")
                        except Exception as e:
                            return self._send_json(400, {"error": f"خطا در بررسی وضعیت اشتراک: {e}"})
                    try:
                        bot.validate_panel_user_for_traffic(panel_user)
                    except ValueError as e:
                        return self._send_json(400, {"error": str(e)})
                ok_lim, msg_lim = bot.check_reseller_gb_limit(env, uid, gb)
                if not ok_lim:
                    return self._send_json(400, {"error": msg_lim})
                coupon = str(body.get("coupon") or "").strip().upper()
                pct = 0.0
                if coupon:
                    ok, msg, pct = bot.validate_coupon(coupon, uid)
                    if not ok:
                        return self._send_json(400, {"error": msg})
                price = bot.calc_price(gb, 1, env=env, is_renew=False, coupon_pct=pct, user_id=uid)
                amount = int(price["total_toman"])
                rate = price["usdt_rate"]
                if method == "usdt" and rate is None:
                    return self._send_json(503, {"error": "نرخ لحظه‌ای تتر در دسترس نیست؛ لطفاً دقایقی دیگر تلاش کنید"})
                extra = {"gb": gb, "months": 0, "target_username": target, "coupon": coupon,
                         "coupon_pct": pct, "renew_link_proof": proof}
            elif kind == "buy":
                if uid not in bot.get_admin_ids(env) and bot.get_settings(env).get("maintenance_mode"):
                    return self._send_json(503, {"error": "فروش موقتاً غیرفعال است"})
                if not bot.check_force_join(token, env, uid, uid, notify=False):
                    return self._send_json(403, {"error": "عضویت در کانال برای خرید لازم است"})
                gb = max(1, min(5000, _body_int(body, "gb", 30) or 30))
                months = _parse_months(body)
                target = str(body.get("target_username") or "").strip()
                link = str(body.get("renew_link") or "").strip()
                proof = ""
                if link:
                    try:
                        panel_user, proof = bot.validate_renewal_link(env, link)
                        target = panel_user["username"]
                    except Exception:
                        return self._send_json(400, {"error": "لینک معتبر اشتراک را وارد کنید"})
                elif target and not bot.can_renew_subscription(env, uid, target):
                    return self._send_json(403, {"error": "اشتراک متعلق به این حساب نیست"})
                ok_lim, msg_lim = bot.check_reseller_gb_limit(env, uid, gb)
                if not ok_lim:
                    return self._send_json(400, {"error": msg_lim})
                if (bot.get_reseller(uid) or bot.is_tenant_bot(env)) and months > bot.get_reseller_max_months(env, uid):
                    return self._send_json(400, {"error": "مدت اشتراک بیش از سقف نماینده است"})
                coupon = str(body.get("coupon") or "").strip().upper()
                pct = 0.0
                if coupon:
                    ok, msg, pct = bot.validate_coupon(coupon, uid)
                    if not ok:
                        return self._send_json(400, {"error": msg})
                price = bot.calc_price(gb, months, env=env, is_renew=bool(target), coupon_pct=pct, user_id=uid,
                                       renew_username=target)
                amount = int(price["total_toman"])
                rate = price["usdt_rate"]
                # USDT buy with no live rate must not silently issue a 0-USDT
                # quote (the top-up branch already returns 503 in this case).
                if method == "usdt" and rate is None:
                    return self._send_json(503, {"error": "نرخ لحظه‌ای تتر در دسترس نیست؛ لطفاً دقایقی دیگر تلاش کنید"})
                extra = {"gb": gb, "months": months, "target_username": target, "coupon": coupon,
                         "coupon_pct": pct, "renew_link_proof": proof,
                         "start_fresh": bool(target)}
                try:
                    extra["subscription_alias"] = "" if target else bot.normalize_purchase_alias(str(body.get("subscription_alias") or ""))
                except ValueError as error:
                    return self._send_json(400, {"error": str(error)})
            else:
                amount = _body_int(body, "amount")
                if amount < 10000:
                    return self._send_json(400, {"error": "حداقل شارژ ۱۰۰٬۰۰۰ ریال است"})
                # S8: a top-up ceiling (admin-settable, default 10,000,000 T)
                # so a fat-fingered or abusive amount is refused up front.
                max_topup = bot._safe_int(bot.get_settings(env).get("topup_max_toman"), 10_000_000)
                if amount > max_topup:
                    return self._send_json(400, {"error": f"حداکثر شارژ {bot.fmt_rial(max_topup)} است"})
                rate = _safe_usdt_rate() if method == "usdt" else 0
                if method == "usdt" and rate is None:
                    return self._send_json(503, {"error": "نرخ لحظه‌ای تتر در دسترس نیست؛ لطفاً دقایقی دیگر تلاش کنید"})
                extra = {}
            quote_id, invoice = bot.save_payment_quote({
                **extra, "kind": kind, "user_id": uid, "method": method,
                # The payable USDT amount is made unique once, here (4 random
                # digits in the 3rd-6th decimal place), and stored on the
                # quote — submit_receipt verifies against this stored amount,
                # so the user always pays exactly what the pay box showed.
                "total_toman": amount, "usdt_amount": bot.unique_usdt_amount(max(0.01, round(amount / rate, 2))) if rate else 0,
                "usdt_rate": rate,
            }, card_base=amount if method == "card" else None)
            return self._send_json(200, {"quote_id": quote_id, "card_toman": invoice.get("card_toman"),
                                         "usdt_amount": invoice["usdt_amount"], "usdt_rate": rate})

        if path == "/vpnapp/api/default_purchase_alias":
            alias = body.get("alias")
            if not isinstance(alias, str):
                return self._send_json(400, {"error": "نام پیش‌فرض نامعتبر است"})
            try:
                return self._send_json(200, {"alias": bot.set_default_purchase_alias(uid, alias)})
            except ValueError as error:
                return self._send_json(400, {"error": str(error)})

        if path == "/vpnapp/api/subscription_alias":
            username, alias = body.get("username"), body.get("alias")
            if not isinstance(username, str) or not username or not isinstance(alias, str):
                return self._send_json(400, {"error": "نام اشتراک نامعتبر است"})
            try:
                alias = bot.set_subscription_alias(uid, username, alias)
            except ValueError as error:
                return self._send_json(400, {"error": str(error)})
            return self._send_json(200, {"alias": alias})

        if path == "/vpnapp/api/receipt_requests":
            return self._send_json(200, {"requests": [] if is_demo else _open_quotes(uid)})

        if path == "/vpnapp/api/create_order":
            gb = max(1, min(5000, _body_int(body, "gb", 30) or 30))
            months = _parse_months(body)
            max_m = bot.get_reseller_max_months(env, uid)
            if (bot.get_reseller(uid) or bot.is_tenant_bot(env)) and months > max_m:
                return self._send_json(400, {"error": f"حداکثر مدت مجاز برای نماینده {max_m} ماه است"})
            ok_lim, msg_lim = bot.check_reseller_gb_limit(env, uid, gb)
            if not ok_lim:
                return self._send_json(400, {"error": msg_lim})
            target_un = str(body.get("target_username") or "").strip()
            if target_un and not bot.can_renew_subscription(env, uid, target_un):
                return self._send_json(403, {"error": "اشتراک متعلق به این حساب نیست"})
            coupon = str(body.get("coupon") or "").strip().upper()
            cpct = 0.0
            if coupon:
                ok_c, err_c, cpct = bot.validate_coupon(coupon, uid)
                if not ok_c:
                    return self._send_json(400, {"error": err_c})
            inv_id = bot.save_invoice({
                "user_id": uid,
                "gb": gb,
                "months": months,
                "target_username": target_un,
                "coupon_code": coupon,
                "coupon_pct": cpct,
            })
            bot.show_invoice(
                token,
                uid,
                gb,
                months,
                env=env,
                target_username=target_un,
                coupon_code=coupon,
                coupon_pct=cpct,
                inv_id=inv_id,
            )
            return self._send_json(200, {"ok": True})

        if path == "/vpnapp/api/submit_receipt":
            import base64
            gb = max(1, min(5000, _body_int(body, "gb", 30) or 30))
            quote_id = str(body.get("quote_id") or "")
            quote = _receipt_quote(bot.get_invoice(quote_id))
            is_traffic_req = (quote and quote.get("kind") == "traffic") or (str(body.get("kind") or "") == "traffic")
            if is_traffic_req:
                months = 0
            else:
                months = _parse_months(body)
                max_m = bot.get_reseller_max_months(env, uid)
                if (bot.get_reseller(uid) or bot.is_tenant_bot(env)) and months > max_m:
                    return self._send_json(400, {"error": f"حداکثر مدت مجاز برای نماینده {max_m} ماه است"})
            target_un = str(body.get("target_username") or "").strip()
            coupon = str(body.get("coupon") or "").strip().upper()
            method = str(body.get("method") or "card")
            if method not in ("card", "usdt"):
                return self._send_json(400, {"error": "روش پرداخت نامعتبر است"})
            note = str(body.get("note") or "").strip()[:1000]
            photo_b64 = str(body.get("photo_b64") or "").strip() if method == "card" else ""
            if method == "usdt" and not note:
                return self._send_json(400, {"error": "لطفاً هش (0x...) یا لینک تراکنش را وارد کنید"})
            if method == "card" and _receipt_image_bytes(photo_b64) is None:
                return self._send_json(400, {"error": "لطفاً عکس معتبر فیش بانکی تا ۵ مگابایت بفرستید"})
            ok_lim, msg_lim = bot.check_reseller_gb_limit(env, uid, gb)
            if not ok_lim:
                return self._send_json(400, {"error": msg_lim})
            cpct = 0.0
            if coupon:
                ok_c, err_c, cpct = bot.validate_coupon(coupon, uid)
                if not ok_c:
                    return self._send_json(400, {"error": err_c})
            proof = ""
            if quote and quote.get("user_id") == uid:
                proof = str(quote.get("renew_link_proof") or "")
                if proof and not target_un:
                    target_un = str(quote.get("target_username") or "")
            q_months = 0 if (quote and quote.get("kind") == "traffic") else quote.get("months") if quote else None
            if (not quote or quote.get("paid") or quote.get("cancelled") or quote.get("kind") not in ("buy", "traffic")
                    or quote.get("user_id") != uid or quote.get("method") != method
                    or time.time() - quote["ts"] >= bot.PAYMENT_QUOTE_TTL
                    or (quote.get("gb"), q_months, quote.get("target_username"), quote.get("coupon"), quote.get("coupon_pct"))
                    != (gb, months, target_un, coupon, cpct)):
                return self._send_json(409, {"error": "فاکتور معتبر نیست؛ مبلغ جدید بگیرید یا به پشتیبانی پیام بدهید"})
            is_traffic = quote.get("kind") == "traffic"
            if is_traffic:
                months = 0
                if not target_un:
                    return self._send_json(400, {"error": "اشتراکی برای افزودن ترافیک انتخاب نشده است"})
            if target_un and not bot.can_renew_subscription(env, uid, target_un, proof):
                link = str(body.get("renew_link") or "").strip()
                try:
                    panel_user, refreshed_proof = bot.validate_renewal_link(env, link)
                    if panel_user.get("username") != target_un:
                        raise ValueError("Subscription does not match invoice")
                except Exception:
                    return self._send_json(403, {"error": "لینک معتبر همین اشتراک لازم است. اگر واریز کرده‌اید، دوباره پرداخت نکنید."})
                proof = refreshed_proof
            start_fresh = bool(target_un)
            purchase_alias = "" if target_un else str(quote.get("subscription_alias") or "")
            p = {"total_toman": quote["card_toman"] if method == "card" else quote["total_toman"],
                 "usdt_amount": quote["usdt_amount"]}
            oid = secrets.token_hex(4).upper()
            with bot.orders_lock:
                orders = bot.load_json(bot.ORDERS_PATH)
                max_pend = int(bot.get_settings(env).get("max_pending_orders", 2))
                pend_cnt = sum(1 for o in orders.values() if int(o.get("user_id") or 0) == uid and o.get("status") == "pending")
                if pend_cnt >= max_pend and uid not in bot.get_admin_ids(env):
                    return self._send_json(400, {"error": f"شما {pend_cnt} سفارش در انتظار تایید دارید (سقف مجاز: {max_pend}). لطفاً منتظر بررسی ادمین بمانید."})
                if method == "usdt":
                    m_tx = re.search(r"0x[a-fA-F0-9]{64}", note)
                    if not m_tx:
                        return self._send_json(400, {"error": "لطفاً هش معتبر تراکنش BEP20 (شروع با 0x...) را وارد کنید"})
                    tx_hash = m_tx.group(0).lower()
                    if _has_usdt_transaction(orders, tx_hash):
                        return self._send_json(400, {"error": "این تراکنش قبلاً ثبت و استفاده شده است"})
            if method == "usdt":
                cfg = bot.get_settings(env)
                ok_tx, reason_tx, observed = bot.verify_bsc_usdt_tx(
                    tx_hash, str(cfg.get("usdt_bep20") or ""), p["usdt_amount"], strict=True,
                )
                if observed > 0 and not ok_tx:
                    # Money arrived but the amount does not match: flag the
                    # invoice for admin review instead of cancelling it.
                    bot.update_invoice(quote_id, {"review_reason": reason_tx, "review_tx": tx_hash})
                    return self._send_json(400, {"error": reason_tx})
                if ok_tx:
                    rev_owner = bot.get_revenue_owner_uid(env)
                    if rev_owner and str(uid) != str(rev_owner):
                        bot.get_sales_wallet_balance(rev_owner, initialize=True)
                    with bot.orders_lock:
                        orders = bot.load_json(bot.ORDERS_PATH)
                        if _has_usdt_transaction(orders, tx_hash):
                            return self._send_json(400, {"error": "این تراکنش قبلاً ثبت و استفاده شده است"})
                        if not bot.claim_invoice(quote_id):
                            return self._send_json(409, {"error": "این فاکتور قبلاً ثبت شده است"})
                        orders[oid] = {
                            "id": oid, "user_id": uid, "username": u.get("username", ""),
                            "coupon_code": coupon,
                            "coupon_pct": cpct,
                            "type": "traffic" if is_traffic else ("renew" if target_un else "buy"), "target_username": target_un,
                            "start_fresh": start_fresh,
                            "subscription_alias": purchase_alias,
                            "renew_link_proof": proof, "renewed_by_link": bool(proof),
                            "gb": gb, "months": months, "total_toman": int(p["total_toman"]),
                            "usdt_amount": p["usdt_amount"], "pay_method": "usdt_miniapp",
                            "status": "processing", "tx_hash": tx_hash, "tx_key": tx_hash,
                            "created_at": int(time.time()),
                        }
                        bot.save_json(bot.ORDERS_PATH, orders)
                    if not bot.reserve_coupon(coupon, uid, oid, cpct):
                        with bot.orders_lock:
                            orders = bot.load_json(bot.ORDERS_PATH)
                            orders[oid]["review_reason"] = "تتر تأیید شد؛ ظرفیت کد تخفیف در دسترس نیست"
                            bot.save_json(bot.ORDERS_PATH, orders)
                        return self._send_json(409, {"error": f"پرداخت سفارش #{oid} ثبت شد و نیاز به بررسی مدیریت دارد"})
                    upstream_rates = []
                    ok_up, err_up = bot.charge_upstream_chain(bot.DATA_DIR, gb, note=f"فروش تتر مینی‌اپ {uid} ({gb}GB)", rates=upstream_rates)
                    if not ok_up:
                        bot.finish_coupon(coupon, uid, oid, used=False)
                        with bot.orders_lock:
                            orders = bot.load_json(bot.ORDERS_PATH)
                            orders[oid]["review_reason"] = "تتر تأیید شد؛ موجودی بالادست کافی نیست"
                            bot.save_json(bot.ORDERS_PATH, orders)
                        return self._send_json(409, {"error": f"پرداخت سفارش #{oid} ثبت شد و نیاز به بررسی مدیریت دارد"})
                    try:
                        if is_traffic:
                            pu = bot.add_traffic_to_panel_user(env, target_un, gb, actor=str(u.get("username") or ""))
                            uname, sub_url = target_un, bot.normalize_sub_url(env, pu.get("subscription_url") or "")
                        elif target_un:
                            pu = bot.renew_panel_user(env, target_un, gb, months, actor=str(u.get("username") or ""))
                            uname, sub_url = target_un, bot.normalize_sub_url(env, pu.get("subscription_url") or "")
                        else:
                            pu = bot.create_panel_user(env, oid, uid, gb, months, "usdt_miniapp", name_candidates=bot.branded_panel_names(purchase_alias))
                            uname, sub_url = pu["username"], bot.normalize_sub_url(env, pu.get("subscription_url") or "")
                    except bot.RenewalCooldownError as e:
                        bot.refund_upstream_chain(bot.DATA_DIR, gb, note=f"برگشت تمدید تکراری تتر #{oid}", rates=upstream_rates)
                        bot.finish_coupon(coupon, uid, oid, used=False)
                        bot.credit_delayed_usdt_renewal(token, env, oid)
                        return self._send_json(200, {"ok": True, "auto_approved": True, "order_id": oid,
                                                     "message": f"{e} معادل ریالی پرداخت به کیف پول اضافه شد."})
                    except bot.FreshRenewalNeedsReview as e:
                        with bot.orders_lock:
                            orders = bot.load_json(bot.ORDERS_PATH)
                            orders[oid].update(status="renewal_review", review_reason=str(e), upstream_rates=upstream_rates)
                            bot.save_json(bot.ORDERS_PATH, orders)
                        return self._send_json(503, {"error": f"سفارش #{oid}: {e}"})
                    except Exception as e:
                        bot.refund_upstream_chain(bot.DATA_DIR, gb, note=f"برگشت خطای تتر مینی‌اپ ({oid})", rates=upstream_rates)
                        bot.finish_coupon(coupon, uid, oid, used=False)
                        with bot.orders_lock:
                            orders = bot.load_json(bot.ORDERS_PATH)
                            if oid in orders:
                                orders[oid]["review_reason"] = f"تتر تأیید شد؛ خطای پنل: {e}"
                                bot.save_json(bot.ORDERS_PATH, orders)
                        return self._send_json(500, {"error": f"تراکنش تایید شد اما خطای پنل رخ داد: {e}"})
                    rev_credited = bool(rev_owner and str(uid) != str(rev_owner))
                    with bot.orders_lock:
                        orders = bot.load_json(bot.ORDERS_PATH)
                        orders[oid].update(status="approved", sub_url=sub_url, upstream_rates=upstream_rates)
                        if rev_credited:
                            orders[oid]["credited_revenue_owner"] = str(rev_owner)
                        # A traffic order is not a new subscription, so it
                        # must not carry a panel_username (the services list
                        # would show the same sub twice).
                        if not is_traffic:
                            orders[oid]["panel_username"] = uname
                        if purchase_alias:
                            orders[oid]["subscription_alias"] = uname
                        bot.save_json(bot.ORDERS_PATH, orders)
                    if rev_credited:
                        bot.add_sales_wallet_balance(rev_owner, int(p["total_toman"]), note=f"فروش تتر مینی‌اپ #{oid} ({uname})", exclude_order_id=oid)
                    bot.finish_coupon(coupon, uid, oid, used=True)
                    if bot.get_reseller(uid):
                        bot.record_reseller_sale(uid, gb, count=0 if (target_un or is_traffic) else 1)
                    bot.grant_referral_reward(token, env, uid)
                    invalidate_user_subs(uid)
                    try:
                        bot.send_qr_with_sub(token, uid, sub_url, f"✅ <b>پرداخت تتر تایید و سرویس فعال شد!</b>\n🆔 نام کاربری: <code>{html.escape(uname)}</code>\n🔗 لینک ساب:\n<code>{html.escape(sub_url)}</code>", env, uid)
                    except Exception:
                        pass
                    bot.send_subscription_price(token, uid, oid, uname, int(p["total_toman"]))
                    return self._send_json(200, {"ok": True, "auto_approved": True, "order_id": oid, "message": f"✅ تراکنش تایید و سرویس {uname} فوری فعال شد!"})
                if "شبکه" not in reason_tx and "خطا" not in reason_tx:
                    return self._send_json(400, {"error": f"❌ {reason_tx}"})
                return self._send_json(503, {"error": "تراکنش هنوز در شبکه تایید نشده است. لطفاً دوباره تلاش کنید."})
            if not bot.claim_invoice(quote_id):
                return self._send_json(409, {"error": "این فاکتور قبلاً ثبت شده است"})
            months_disp = _months_out(months)
            plan_lbl = f"{gb} گیگ ترافیک اضافه" if is_traffic else f"{gb} گیگ / {months_disp} ماه"
            if is_traffic:
                type_lbl = f"➕ افزودن حجم (<code>{html.escape(target_un)}</code>)"
            elif target_un:
                type_lbl = f"🔄 تمدید (<code>{html.escape(target_un)}</code>)"
            else:
                type_lbl = "🛒 خرید جدید (مینی‌اپ)"
            already_saved_pending = False
            with bot.orders_lock:
                orders = bot.load_json(bot.ORDERS_PATH)
                instant_card = method == "card" and bot.is_card_instant_eligible(env, uid, oid, orders=orders)
                if instant_card:
                    orders[oid] = {
                        "id": oid,
                        "user_id": uid,
                        "username": u.get("username", ""),
                        "coupon_code": coupon,
                        "coupon_pct": cpct,
                        "type": "traffic" if is_traffic else ("renew" if target_un else "buy"),
                        "start_fresh": start_fresh,
                        "subscription_alias": purchase_alias,
                        "target_username": target_un,
                        "renew_link_proof": proof,
                        "gb": gb,
                        "months": months,
                        "total_toman": int(p["total_toman"]),
                        "usdt_amount": p["usdt_amount"],
                        "pay_method": "card",
                        "status": "processing",
                        "audit_status": "pending_review",
                        "note": note,
                        "created_at": int(time.time()),
                    }
                    bot.save_json(bot.ORDERS_PATH, orders)
            if instant_card:
                try:
                    uname = bot.fulfill_approved_order(token, env, oid, orders[oid])
                except Exception as e:
                    cur_status = ""
                    cur_reason = str(e)
                    with bot.orders_lock:
                        o_cur = bot.load_json(bot.ORDERS_PATH)
                        cur = o_cur.get(oid)
                        if cur is not None:
                            cur_status = str(cur.get("status") or "")
                            if cur_status in ("processing", "pending"):
                                cur["status"] = "pending"
                                cur["pay_method"] = f"{method}_miniapp"
                                cur.pop("audit_status", None)
                                bot.save_json(bot.ORDERS_PATH, o_cur)
                                cur_status = "pending"
                    if cur_status == "pending":
                        instant_card = False
                        already_saved_pending = True
                    elif cur_status == "renewal_review":
                        rev_cap = (
                            f"⚠️ <b>فعال‌سازی فوری کارت‌به‌کارت #{oid} نیازمند بررسی تمدید</b>\n\n"
                            f"📌 نوع: {type_lbl}\n"
                            f"👤 کاربر: <code>{uid}</code> (@{html.escape(u.get('username') or '-')})\n"
                            f"📦 پلن: <b>{plan_lbl}</b>\n"
                            f"💵 مبلغ: <b>{bot.fmt_rial(p['total_toman'])}</b>\n"
                            f"❗ علت: {html.escape(cur_reason)}"
                        )
                        rev_kb = {"inline_keyboard": [[
                            {"text": "✅ واریز تایید شد", "callback_data": f"adm_audit_ok:{oid}"},
                            {"text": "🚫 فیش جعلی (قطع اکانت)", "callback_data": f"adm_audit_fake:{oid}"},
                        ]]}
                        tmp_p = _decode_b64_tmp_photo(photo_b64)
                        try:
                            for adm_id in bot.get_admin_ids(env):
                                try:
                                    if tmp_p is not None:
                                        bot.tg_send_photo(token, adm_id, tmp_p, caption=rev_cap, reply_markup=rev_kb)
                                    else:
                                        bot.send_message(token, adm_id, rev_cap, reply_markup=rev_kb)
                                except Exception:
                                    pass
                        finally:
                            if tmp_p is not None:
                                tmp_p.unlink(missing_ok=True)
                        return self._send_json(503, {"error": f"سفارش #{oid}: {e}"})
                    else:
                        return self._send_json(500, {"error": f"خطا در فعال‌سازی آنی: {e}"})
            if instant_card:
                invalidate_user_subs(uid)
                audit_cap = (
                    f"⚡ <b>فعال‌سازی فوری کارت‌به‌کارت #{oid} (نیازمند بررسی واریز)</b>\n\n"
                    f"📌 نوع: {type_lbl}\n"
                    f"👤 کاربر: <code>{uid}</code> (@{html.escape(u.get('username') or '-')})\n"
                    f"🆔 اکانت: <code>{html.escape(uname)}</code>\n"
                    f"📦 پلن: <b>{plan_lbl}</b>\n"
                    f"💵 مبلغ یکتای واریزی: <b>{bot.fmt_rial(p['total_toman'])}</b>"
                )
                if note:
                    audit_cap += f"\n\n📝 کد/توضیح:\n<code>{html.escape(note)}</code>"
                audit_kb = {
                    "inline_keyboard": [[
                        {"text": "✅ واریز تایید شد", "callback_data": f"adm_audit_ok:{oid}"},
                        {"text": "🚫 فیش جعلی (قطع اکانت)", "callback_data": f"adm_audit_fake:{oid}"},
                    ]]
                }
                tmp_p = _decode_b64_tmp_photo(photo_b64)
                try:
                    for adm_id in bot.get_admin_ids(env):
                        try:
                            if tmp_p is not None:
                                bot.tg_send_photo(token, adm_id, tmp_p, caption=audit_cap, reply_markup=audit_kb)
                            else:
                                bot.send_message(token, adm_id, audit_cap, reply_markup=audit_kb)
                        except Exception:
                            pass
                finally:
                    if tmp_p is not None:
                        tmp_p.unlink(missing_ok=True)
                _notify_order_customer(token, uid, oid,
                                       f"⚡ سرویس سفارش <code>#{html.escape(oid)}</code> فعال شد. رسید کارت‌به‌کارت در انتظار بررسی نهایی است.")
                return self._send_json(200, {"ok": True, "auto_approved": True, "order_id": oid, "message": f"⚡ رسید ثبت و سرویس {uname} فوری فعال شد!"})

            if not already_saved_pending:
                with bot.orders_lock:
                    orders = bot.load_json(bot.ORDERS_PATH)
                    orders[oid] = {
                        "id": oid,
                        "user_id": uid,
                        "username": u.get("username", ""),
                        "coupon_code": coupon,
                        "coupon_pct": cpct,
                        "type": "traffic" if is_traffic else ("renew" if target_un else "buy"),
                        "start_fresh": start_fresh,
                        "subscription_alias": purchase_alias,
                        "target_username": target_un,
                        "renew_link_proof": proof,
                        "gb": gb,
                        "months": months,
                        "total_toman": int(p["total_toman"]),
                        "usdt_amount": p["usdt_amount"],
                        "pay_method": f"{method}_miniapp",
                        "status": "pending",
                        "note": note,
                        "created_at": int(time.time()),
                    }
                    bot.save_json(bot.ORDERS_PATH, orders)
            m_lbl = "🪙 تتر (BEP20)" if method == "usdt" else "💳 کارت‌به‌کارت"
            cap = (
                f"🆕 <b>سفارش جدید</b>\nکد سفارش <code>\u2066#{oid}\u2069</code>\n\n"
                f"📌 نوع: {type_lbl}\n"
                f"👤 کاربر: <code>{uid}</code> (@{html.escape(u.get('username') or '-')})\n"
                f"📦 پلن: <b>{plan_lbl}</b>\n"
                f"💰 روش: {m_lbl}\n"
                f"💵 مبلغ: <b>{bot.fmt_rial(p['total_toman'])}</b> (<code>{p['usdt_amount']} USDT</code>)"
            )
            if note:
                cap += f"\n\n📝 پیام/کد پیگیری:\n<code>{html.escape(note[:120])}</code>"
            kb = {
                "inline_keyboard": [[
                    {"text": "✅ تایید و ساخت خودکار", "callback_data": f"adm_ok:{oid}", "style": "success"},
                    {"text": "❌ رد سفارش", "callback_data": f"adm_no:{oid}", "style": "danger"},
                ]]
            }
            tmp_p = _decode_b64_tmp_photo(photo_b64)
            try:
                for adm_id in bot.get_admin_ids(env):
                    try:
                        if tmp_p is not None:
                            bot.tg_send_photo(token, adm_id, tmp_p, caption=cap, reply_markup=kb)
                        else:
                            bot.send_message(token, adm_id, cap, reply_markup=kb)
                    except Exception:
                        pass
            finally:
                if tmp_p is not None:
                    tmp_p.unlink(missing_ok=True)
            _notify_order_customer(token, uid, oid,
                                   f"🧾 سفارش <code>#{html.escape(oid)}</code> ثبت شد و در انتظار تأیید مدیریت است.")
            return self._send_json(200, {"ok": True, "order_id": oid, "message": f"سفارش #{oid} ثبت و برای تایید ارسال شد"})

        if path == "/vpnapp/api/trial":
            cfg = bot.get_settings(env)
            if not cfg.get("trial_enabled", True):
                return self._send_json(400, {"error": "تست رایگان در حال حاضر غیرفعال است"})
            cooldown_days = bot._safe_int(cfg.get("trial_cooldown_days"), 7)
            now = int(time.time())
            prev_trial_at = 0
            prev_trial_used = False
            with bot.users_file_lock(bot.USERS_PATH):
                users = bot.load_json(bot.USERS_PATH)
                urec = users.setdefault(str(uid), {"first_seen": now, "last_seen": now, "username": u.get("username", "")})
                last_t = int(urec.get("last_trial_at") or 0)
                if last_t and (now - last_t) < cooldown_days * 86400:
                    rem_d = max(1, (cooldown_days * 86400 - (now - last_t) + 86399) // 86400)
                    return self._send_json(400, {"error": f"شما قبلاً تست رایگان گرفته‌اید ({rem_d} روز دیگر مجدد مجاز هستید)"})
                prev_trial_at = last_t
                prev_trial_used = bool(urec.get("trial_used"))
                urec["last_trial_at"] = now
                urec["trial_used"] = True
                bot.save_json(bot.USERS_PATH, users)
            def _rollback_trial_user():
                with bot.users_file_lock(bot.USERS_PATH):
                    users_r = bot.load_json(bot.USERS_PATH)
                    rec_r = users_r.get(str(uid))
                    if isinstance(rec_r, dict):
                        if prev_trial_at > 0:
                            rec_r["last_trial_at"] = prev_trial_at
                        else:
                            rec_r.pop("last_trial_at", None)
                        if prev_trial_used:
                            rec_r["trial_used"] = True
                        else:
                            rec_r.pop("trial_used", None)
                        bot.save_json(bot.USERS_PATH, users_r)
            t_gb = max(1, bot._safe_int(cfg.get("trial_gb"), 1))
            t_hrs = max(1, bot._safe_int(cfg.get("trial_hours"), 24))
            oid = f"TR{secrets.token_hex(3).upper()}"
            upstream_rates = []
            ok_up, err_up = bot.charge_upstream_chain(bot.DATA_DIR, t_gb, note=f"تست رایگان مینی‌اپ {uid} ({t_gb}GB)", rates=upstream_rates)
            if not ok_up:
                _rollback_trial_user()
                return self._send_json(400, {"error": err_up or "موجودی بالادست کافی نیست"})
            try:
                pu = bot.create_panel_user(env, oid, uid, t_gb, 1, "trial_miniapp", hours=t_hrs, custom_prefix=f"trial_{uid}")
                uname, sub_url = pu["username"], pu.get("subscription_url") or ""
            except Exception as e:
                bot.refund_upstream_chain(bot.DATA_DIR, t_gb, note=f"برگشت خطای تست رایگان مینی‌اپ ({oid})", rates=upstream_rates)
                _rollback_trial_user()
                return self._send_json(500, {"error": f"خطا در ساخت تست رایگان: {e}"})
            with bot.orders_lock:
                orders = bot.load_json(bot.ORDERS_PATH)
                orders[oid] = {
                    "id": oid, "user_id": uid, "username": u.get("username", ""),
                    "type": "trial", "gb": t_gb, "months": 0, "total_toman": 0, "usdt_amount": 0,
                    "pay_method": "trial_miniapp", "status": "approved",
                    "panel_username": uname, "sub_url": sub_url,
                    "upstream_rates": upstream_rates, "created_at": now,
                }
                bot.save_json(bot.ORDERS_PATH, orders)
            invalidate_user_subs(uid)
            return self._send_json(200, {"message": f"تست رایگان {uname} ({t_gb}GB / {t_hrs}h) آماده شد"})

        if path == "/vpnapp/api/reseller_sub_delete":
            uname = str(body.get("username") or "").strip()
            if not uname:
                return self._send_json(400, {"error": "نام کاربری سرویس نامعتبر است"})
            ok_del, msg_del, refund_amt, new_bal = bot.delete_and_refund_reseller_sub(env, uid, uname)
            if not ok_del:
                return self._send_json(400, {"error": msg_del})
            invalidate_user_subs(uid)
            return self._send_json(200, {"ok": True, "refund": refund_amt, "balance": new_bal, "message": msg_del})

        if path == "/vpnapp/api/auto_renew":
            uname = str(body.get("username") or "").strip()
            if not uname:
                return self._send_json(400, {"error": "نام کاربری سرویس نامعتبر است"})
            enabled = bool(body.get("enabled"))
            orders = bot.load_json(bot.ORDERS_PATH)
            # Only the sub's owner may toggle it (403); trials are
            # rejected by set_auto_renew itself (400).
            latest = bot.latest_approved_order_for_sub(uname, uid)
            if latest is None:
                return self._send_json(403, {"error": "دسترسی به این سرویس ندارید"})
            ok, err = bot.set_auto_renew(uname, uid, enabled)
            if not ok:
                return self._send_json(400, {"error": err})
            invalidate_user_subs(uid)
            return self._send_json(200, {"ok": True, "enabled": bool(enabled)})

        if path == "/vpnapp/api/sub_revoke":
            uname = str(body.get("username") or "").strip()
            if not uname:
                return self._send_json(400, {"error": "نام کاربری سرویس نامعتبر است"})
            orders = bot.load_json(bot.ORDERS_PATH)
            matched = [o for o in orders.values() if o.get("panel_username") == uname]
            owns = bot.can_renew_subscription(env, uid, uname)
            if not owns and uid not in bot.get_admin_ids(env):
                return self._send_json(403, {"error": "دسترسی به این سرویس ندارید"})
            try:
                pu = bot.panel_request(env, f"/api/user/{urllib.parse.quote(uname, safe='')}/revoke_sub", method="POST")
            except Exception as e:
                return self._send_json(500, {"error": f"خطا در تغییر لینک ساب: {e}"})
            sub_u = str(pu.get("subscription_url") or "").strip()
            panel_dom = str(bot.get_panel_config(env).get("panel_url") or "").strip().rstrip("/")
            trial_dom = str(bot.get_settings(env).get("trial_sub_domain") or "").strip().rstrip("/")
            is_trial = any(o.get("type") == "trial" or (not o.get("type") and uname.startswith("trial")) for o in matched)
            if sub_u.startswith("/"):
                base_u = trial_dom if (is_trial and trial_dom) else panel_dom
                if base_u:
                    sub_u = base_u + sub_u
            elif is_trial and trial_dom and sub_u:
                sub_u = re.sub(r"^https?://[^/]+", trial_dom, sub_u)
            with bot.orders_lock:
                orders = bot.load_json(bot.ORDERS_PATH)
                for o in orders.values():
                    if o.get("panel_username") == uname or o.get("target_username") == uname:
                        if o.get("panel_username") == uname:
                            o["sub_url"] = sub_u
                        o.pop("renew_link_proof", None)
                        o.pop("renewed_by_link", None)
                bot.save_json(bot.ORDERS_PATH, orders)
            invalidate_user_subs(uid)
            return self._send_json(200, {"message": "✅ لینک اشتراک جدید ساخته و جایگزین شد", "sub_url": sub_u})

        if path == "/vpnapp/api/transfer":
            target_id = _body_int(body, "target_id", 0)
            amt = _body_int(body, "amount", 0)
            if target_id <= 0 or target_id == uid or amt < 10000:
                return self._send_json(400, {"error": "آیدی یا مبلغ نامعتبر است (حداقل ۱۰۰,۰۰۰ ریال)"})
            try:
                ok, new_bal, _ = bot.transfer_wallet_balance(uid, target_id, amt)
            except ValueError as e:
                # Recipient is not a bot member (see transfer_wallet_balance).
                return self._send_json(400, {"error": str(e)})
            if not ok:
                return self._send_json(400, {"error": "موجودی کافی نیست"})
            try:
                bot.send_message(token, target_id, f"💸 مبلغ <b>{bot.fmt_rial(amt)}</b> از کاربر <code>{uid}</code> به کیف پول شما واریز شد.")
            except Exception:
                pass
            return self._send_json(200, {"message": f"{bot.fmt_rial(amt)} منتقل شد", "balance": new_bal})

        if path == "/vpnapp/api/topup_submit":
            import base64
            amt = max(10000, _body_int(body, "amount", 0))
            # S8: same ceiling as payment_quote (defense in depth: the quote
            # must match amt, so a quote above the cap could otherwise be
            # submitted).
            max_topup = bot._safe_int(bot.get_settings(env).get("topup_max_toman"), 10_000_000)
            if amt > max_topup:
                return self._send_json(400, {"error": f"حداکثر شارژ {bot.fmt_rial(max_topup)} است"})
            method = str(body.get("method") or "card")
            if method not in ("card", "usdt"):
                return self._send_json(400, {"error": "روش پرداخت نامعتبر است"})
            note = str(body.get("note") or "").strip()[:1000]
            photo_b64 = str(body.get("photo_b64") or "").strip() if method == "card" else ""
            if method == "usdt" and not note:
                return self._send_json(400, {"error": "لطفاً هش (0x...) یا لینک تراکنش را وارد کنید"})
            if method == "card" and _receipt_image_bytes(photo_b64) is None:
                return self._send_json(400, {"error": "لطفاً عکس معتبر فیش بانکی تا ۵ مگابایت بفرستید"})
            cfg = bot.get_settings(env)
            quote_id = str(body.get("quote_id") or "")
            quote = _receipt_quote(bot.get_invoice(quote_id))
            if (not quote or quote.get("paid") or quote.get("cancelled") or quote.get("kind") != "topup"
                    or quote.get("user_id") != uid or quote.get("method") != method or quote.get("total_toman") != amt
                    or time.time() - quote["ts"] >= bot.PAYMENT_QUOTE_TTL):
                return self._send_json(409, {"error": "فاکتور معتبر نیست؛ مبلغ جدید بگیرید یا به پشتیبانی پیام بدهید"})
            usdt_amt = quote["usdt_amount"]
            pay_tmn = quote["card_toman"] if method == "card" else amt
            oid = secrets.token_hex(4).upper()
            with bot.orders_lock:
                orders = bot.load_json(bot.ORDERS_PATH)
                max_pend = int(bot.get_settings(env).get("max_pending_orders", 2))
                pend_cnt = sum(1 for o in orders.values() if int(o.get("user_id") or 0) == uid and o.get("status") == "pending")
                if pend_cnt >= max_pend and uid not in bot.get_admin_ids(env):
                    return self._send_json(400, {"error": f"شما {pend_cnt} سفارش در انتظار تایید دارید (سقف مجاز: {max_pend}). لطفاً منتظر بررسی ادمین بمانید."})
                if method == "usdt":
                    m_tx = re.search(r"0x[a-fA-F0-9]{64}", note)
                    if not m_tx:
                        return self._send_json(400, {"error": "لطفاً هش معتبر تراکنش BEP20 (شروع با 0x...) را وارد کنید"})
                    tx_hash = m_tx.group(0).lower()
                    if _has_usdt_transaction(orders, tx_hash):
                        return self._send_json(400, {"error": "این تراکنش قبلاً ثبت و استفاده شده است"})
            if method == "usdt":
                ok_tx, reason_tx, observed = bot.verify_bsc_usdt_tx(
                    tx_hash, str(cfg.get("usdt_bep20") or ""), usdt_amt, strict=True,
                )
                if observed > 0 and not ok_tx:
                    # Money arrived but the amount does not match: flag the
                    # invoice for admin review instead of cancelling it.
                    bot.update_invoice(quote_id, {"review_reason": reason_tx, "review_tx": tx_hash})
                    return self._send_json(400, {"error": reason_tx})
                if ok_tx:
                    with bot.orders_lock:
                        orders = bot.load_json(bot.ORDERS_PATH)
                        if _has_usdt_transaction(orders, tx_hash):
                            return self._send_json(400, {"error": "این تراکنش قبلاً ثبت و استفاده شده است"})
                        if not bot.claim_invoice(quote_id):
                            return self._send_json(409, {"error": "این فاکتور قبلاً ثبت شده است"})
                        orders[oid] = {
                            "id": oid, "user_id": uid, "username": u.get("username", ""),
                            "type": "topup", "gb": 0, "months": 0, "total_toman": amt,
                            "usdt_amount": usdt_amt, "pay_method": "usdt_miniapp",
                            "status": "processing", "tx_hash": tx_hash, "tx_key": tx_hash, "created_at": int(time.time()),
                        }
                        topup_order = dict(orders[oid])
                        bot.save_json(bot.ORDERS_PATH, orders)
                    try:
                        bot.fulfill_approved_order(token, env, oid, topup_order)
                    except Exception as e:
                        return self._send_json(500, {"error": f"خطا در شارژ کیف پول: {e}"})
                    new_b = bot.get_wallet_balance(uid)
                    return self._send_json(200, {"ok": True, "auto_approved": True, "order_id": oid, "message": bot.wallet_topup_message(amt, new_b)})
                if "شبکه" not in reason_tx and "خطا" not in reason_tx:
                    return self._send_json(400, {"error": f"❌ {reason_tx}"})
                return self._send_json(503, {"error": "تراکنش هنوز در شبکه تایید نشده است. لطفاً دوباره تلاش کنید."})
            if not bot.claim_invoice(quote_id):
                return self._send_json(409, {"error": "این فاکتور قبلاً ثبت شده است"})
            with bot.orders_lock:
                orders = bot.load_json(bot.ORDERS_PATH)
                instant_topup = (method == "card" and bot.is_card_instant_eligible(env, uid, oid, orders=orders)
                                 and not bot.has_used_instant_topup(orders, uid))
                orders[oid] = {
                    "id": oid, "user_id": uid, "username": u.get("username", ""),
                    "type": "topup", "gb": 0, "months": 0, "total_toman": pay_tmn,
                    "usdt_amount": usdt_amt, "pay_method": f"{method}_miniapp",
                    "status": "processing" if instant_topup else "pending",
                    "audit_status": "pending_review" if instant_topup else "",
                    "note": note, "created_at": int(time.time()),
                }
                topup_order = dict(orders[oid])
                bot.save_json(bot.ORDERS_PATH, orders)
            if instant_topup:
                try:
                    bot.fulfill_approved_order(token, env, oid, topup_order)
                except Exception as e:
                    cur_status = ""
                    with bot.orders_lock:
                        o_cur = bot.load_json(bot.ORDERS_PATH)
                        cur = o_cur.get(oid)
                        if cur is not None:
                            cur_status = str(cur.get("status") or "")
                            if cur_status in ("processing", "pending"):
                                cur["status"] = "pending"
                                cur.pop("audit_status", None)
                                bot.save_json(bot.ORDERS_PATH, o_cur)
                                cur_status = "pending"
                    if cur_status == "pending":
                        instant_topup = False
                    elif cur_status != "crediting":
                        return self._send_json(500, {"error": f"خطا در شارژ آنی: {e}"})
            cap = f"👛 <b>درخواست شارژ کیف پول #{oid}</b>\n👤 کاربر: <code>{uid}</code>\n💵 مبلغ: <b>{bot.fmt_rial(pay_tmn)}</b>" + (f"\n📝 کد/توضیح: <code>{html.escape(note[:120])}</code>" if note else "")
            kb = {"inline_keyboard": [[{"text": "✅ تایید و شارژ", "callback_data": f"adm_ok:{oid}"}, {"text": "❌ رد", "callback_data": f"adm_no:{oid}"}]]}
            if instant_topup:
                cap = "⚡ شارژ فوری ثبت شد. رسید را بررسی کنید.\n" + cap
                kb = {"inline_keyboard": [[{"text": "✅ تأیید رسید", "callback_data": f"adm_audit_ok:{oid}"}, {"text": "❌ رد رسید", "callback_data": f"adm_audit_fake:{oid}"}]]}
            tmp_p = _decode_b64_tmp_photo(photo_b64)
            try:
                for adm_id in bot.get_admin_ids(env):
                    try:
                        if tmp_p is not None:
                            bot.tg_send_photo(token, adm_id, tmp_p, caption=cap, reply_markup=kb)
                        else:
                            bot.send_message(token, adm_id, cap, reply_markup=kb)
                    except Exception:
                        pass
            finally:
                if tmp_p is not None:
                    tmp_p.unlink(missing_ok=True)
            message = f"✅ کیف پول فوری شارژ شد. رسید #{oid} در انتظار بررسی است." if instant_topup else f"✅ درخواست شارژ #{oid} ثبت و برای تایید ارسال شد"
            if not instant_topup:
                _notify_order_customer(token, uid, oid,
                                       f"👛 درخواست شارژ <code>#{html.escape(oid)}</code> ثبت شد و در انتظار تأیید مدیریت است.")
            return self._send_json(200, {"ok": True, "auto_approved": instant_topup, "order_id": oid, "message": message})

        if path == "/vpnapp/api/tickets":
            subject = str(body.get("subject") or "").strip()[:120]
            category = str(body.get("category") or "پشتیبانی فنی").strip()[:60]
            message = str(body.get("message") or "").strip()[:2000]
            if not subject or not message:
                return self._send_json(400, {"error": "موضوع و پیام الزامی است"})
            now = int(time.time())
            with bot.tickets_file_lock():
                tickets = load_tickets()
                existing = sorted(
                    (x for x in tickets.values() if int(x.get("user_id") or 0) == uid),
                    key=lambda x: int(x.get("updated_at") or 0),
                    reverse=True,
                )
                if existing:
                    tk = existing[0]
                    tid = tk["id"]
                    msg_txt = f"📌 {subject}\n{message}" if subject and subject != tk.get("subject") else message
                    tk["username"] = u.get("username", "") or tk.get("username", "")
                    tk["status"] = "waiting_admin"
                    tk["updated_at"] = now
                    tk.setdefault("messages", []).append({"sender": "user", "text": msg_txt, "ts": now})
                    save_tickets(tickets)
                    notify_admins_ticket(env, tk, msg_txt, is_new=False)
                    return self._send_json(200, {"ticket": tk})
                tid = f"T{secrets.token_hex(3).upper()}"
                tk = {
                    "id": tid, "user_id": uid, "username": u.get("username", ""),
                    "subject": subject, "category": category, "status": "waiting_admin",
                    "created_at": now, "updated_at": now,
                    "messages": [{"sender": "user", "text": message, "ts": now}],
                }
                tickets[tid] = tk
                save_tickets(tickets)
                notify_admins_ticket(env, tk, message, is_new=True)
                return self._send_json(200, {"ticket": tk})

        if path == "/vpnapp/api/tickets/reply":
            tid = str(body.get("ticket_id") or "").strip()
            text = str(body.get("text") or "").strip()[:2000]
            if not tid or not text:
                return self._send_json(400, {"error": "متن پاسخ خالی است"})
            with bot.tickets_file_lock():
                tickets = load_tickets()
                tk = tickets.get(tid)
                if not tk or int(tk.get("user_id", 0)) != uid:
                    return self._send_json(404, {"error": "تیکت یافت نشد"})
                now = int(time.time())
                tk.setdefault("messages", []).append({"sender": "user", "text": text, "ts": now})
                tk["status"] = "waiting_admin"
                tk["updated_at"] = now
                save_tickets(tickets)
                notify_admins_ticket(env, tk, text, is_new=False)
                return self._send_json(200, {"ok": True})

        if path == "/vpnapp/api/tickets/close":
            tid = str(body.get("ticket_id") or "").strip()
            with bot.tickets_file_lock():
                tickets = load_tickets()
                tk = tickets.get(tid)
                is_adm = uid in bot.get_admin_ids(env)
                urec_self = bot.load_json(bot.USERS_PATH).get(str(uid), {})
                if not is_adm and urec_self.get("silent_block"):
                    return self._send_json(503, {"error": "در حال حاضر سرویس در دسترس نیست"})
                blk, blk_rem = (False, 0) if is_adm else bot.is_user_blocked(uid)
                if not tk or (int(tk.get("user_id", 0)) != uid and not is_adm):
                    return self._send_json(404, {"error": "تیکت یافت نشد"})
                tk["status"] = "closed"
                tk["updated_at"] = int(time.time())
                save_tickets(tickets)
            if is_adm and int(tk.get("user_id", 0)) != uid:
                try:
                    bot.send_message(
                        env["BOT_TOKEN"],
                        int(tk["user_id"]),
                        f"🔒 <b>تیکت پشتیبانی <code>#{tid}</code> بسته شد.</b>\n"
                        "از همراهی شما سپاسگزاریم؛ در صورت بروز هرگونه مشکل یا پرسش دیگر، می‌توانید تیکت جدیدی ثبت فرمایید.",
                    )
                except Exception:
                    pass
            return self._send_json(200, {"ok": True})

        if path == "/vpnapp/api/tickets/reopen":
            tid = str(body.get("ticket_id") or "").strip()
            with bot.tickets_file_lock():
                tickets = load_tickets()
                tk = tickets.get(tid)
                is_adm = uid in bot.get_admin_ids(env)
                urec_self = bot.load_json(bot.USERS_PATH).get(str(uid), {})
                if not is_adm and urec_self.get("silent_block"):
                    return self._send_json(503, {"error": "در حال حاضر سرویس در دسترس نیست"})
                blk, blk_rem = (False, 0) if is_adm else bot.is_user_blocked(uid)
                if not tk or (int(tk.get("user_id", 0)) != uid and not is_adm):
                    return self._send_json(404, {"error": "تیکت یافت نشد"})
                last_sender = (tk.get("messages") or [{}])[-1].get("sender")
                tk["status"] = "answered" if last_sender == "admin" else "waiting_admin"
                tk["updated_at"] = int(time.time())
                save_tickets(tickets)
            return self._send_json(200, {"ok": True})

        self._send_json(404, {"error": "Not found"})


def main():
    try:
        bot.require_bot_token(bot.load_env())
    except BotUnavailableError as e:
        # The Mini App can still serve the landing page and answer 503 for
        # bot-dependent endpoints while bot.py is broken; do not take the
        # whole Mini App down with it.
        log.error("Mini App starting without bot.py (%s); bot-dependent endpoints will answer 503", e)
    except RuntimeError as e:
        log.error("%s", e)
        raise SystemExit(2)
    srv = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), MiniAppHandler)
    log.info("MiniApp server listening on %s:%s", LISTEN_HOST, LISTEN_PORT)
    srv.serve_forever()


if __name__ == "__main__":
    main()
