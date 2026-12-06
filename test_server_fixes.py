"""Server fixes S2 (buy_wallet idempotency), S6 (topup_recovery sequence),
S7 (demo mode must not mutate subs/tickets). Run: python3 test_server_fixes.py
"""
import hashlib
import hmac
import json
import os
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
TMP = Path(tempfile.mkdtemp(prefix="server-fixes-"))
os.environ["BOT_DATA_DIR"] = str(TMP)
os.environ["BOT_TOKEN"] = "real-token-123"
os.environ["DEMO_BOT_TOKEN"] = "demo-token-456"
os.environ["ADMIN_IDS"] = "111"

import bot  # noqa: E402
import miniapp_server as ms  # noqa: E402
import store  # noqa: E402
from topup_recovery import plan_topup_recovery  # noqa: E402

bot.DATA_DIR = TMP
for name in ("users.json", "orders.json", "ledger.json", "tickets.json",
             "settings.json", "resellers.json", "invoices.json"):
    (TMP / name).write_text("{}", encoding="utf-8")
ms.TICKETS_PATH = TMP / "tickets.json"

def import_fixtures(*names):
    """Import rewritten fixture files explicitly: the store only
    auto-imports a file once, so a mid-test fixture rewrite must be
    imported explicitly or the bot keeps reading the old store data."""
    if not (TMP / "store.db").exists():
        return
    for name in names:
        if name in store.KNOWN_FILES:
            store.get_store(TMP).import_file(TMP / name)


FAILED = []


def check(name, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


# --- S6 ---
print("-- S6 topup_recovery sequence")
try:
    plan_topup_recovery(300000, 0, [
        {"id": "O1", "paid": 550000, "gb": 100, "months": 1, "sequence": 1},
        {"id": "O2", "paid": 100000, "gb": 10, "months": 1, "sequence": "2"},
    ])
    check("mixed int/str sequence sorts without TypeError", True)
except TypeError:
    check("mixed int/str sequence sorts without TypeError", False)
try:
    plan_topup_recovery(300000, 0, [
        {"id": "O1", "paid": 550000, "gb": 100, "months": 1, "sequence": "abc"},
    ])
    check("non-numeric sequence raises ValueError", False)
except ValueError:
    check("non-numeric sequence raises ValueError", True)
except TypeError:
    check("non-numeric sequence raises ValueError (not TypeError)", False)
plan = plan_topup_recovery(300000, 0, [
    {"id": "ORD1", "sequence": 1, "paid": 550000, "gb": 50, "months": 1, "renewal": False}])
check("T1 math preserved: 550k/300k -> 250k refund",
      plan["changes"] and plan["changes"][0].get("wallet_refund") == 250000, str(plan))

# --- S2 helpers ---
print("-- S2 buy_wallet idempotency helpers")
UID = 999
check("first claim succeeds", ms._idem_claim(UID, "key-abc-123") is True)
check("second claim is refused while processing", ms._idem_claim(UID, "key-abc-123") is False)
rec = ms._idem_lookup(UID, "key-abc-123")
check("lookup sees processing claim", rec is not None and rec.get("status") == "processing")
check("bad key format rejected by regex", ms._IDEM_KEY_RE.fullmatch("bad key!") is None)
ms._idem_complete(UID, "key-abc-123", {"message": "1 سرویس با موفقیت ساخته شد", "balance": 5000})
rec = ms._idem_lookup(UID, "key-abc-123")
check("completed record replays", rec is not None and rec.get("status") == "done"
      and rec["result"]["balance"] == 5000)
check("claim after completion is refused", ms._idem_claim(UID, "key-abc-123") is False)
ms._idem_release(UID, "key-abc-123")
check("release allows a fresh attempt", ms._idem_claim(UID, "key-abc-123") is True)
ms._idem_release(UID, "key-abc-123")
src = (HERE / "miniapp_server.py").read_text(encoding="utf-8")
check("buy_wallet claims before wallet deduction",
      src.index("_idem_claim(uid, idem_key)") < src.index("adjust_wallet_balance(uid, -total_cost"))
webapp = HERE / "webapp" / "index.html"
if not webapp.exists():
    webapp = HERE / "index.html"
check("webapp sends idempotency_key",
      "idempotency_key: idemKey" in webapp.read_text(encoding="utf-8"))

# --- S7 live HTTP with demo token ---
print("-- S7 demo token cannot revoke subs or create tickets")


def make_init_data(token, uid):
    user = json.dumps({"id": uid, "username": "demo_user"}, separators=(",", ":"))
    pairs = sorted([("auth_date", str(int(time.time()))), ("user", user)])
    data_check = "\n".join(f"{k}={v}" for k, v in pairs)
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    h = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    qs = dict(pairs)
    qs["hash"] = h
    return urllib.parse.urlencode(qs)


server = ThreadingHTTPServer(("127.0.0.1", 0), ms.MiniAppHandler)
port = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()
init_data = make_init_data("demo-token-456", 999)


def post(path, body):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "X-Tg-Init-Data": init_data},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


st, r = post("/vpnapp/api/sub_revoke", {"username": "u_test"})
check("demo sub_revoke is simulated, not executed",
      st == 200 and "نمایشی" in str(r.get("message") or ""), f"{st} {r}")
st, r = post("/vpnapp/api/tickets", {"subject": "test", "category": "x", "message": "hi"})
check("demo ticket creation is simulated, not executed",
      st == 200 and "نمایشی" in str(r.get("message") or ""), f"{st} {r}")
tickets = bot.load_json(TMP / "tickets.json")
check("no real ticket was created", tickets == {}, str(tickets))
st, r = post("/vpnapp/api/auto_renew", {"username": "demo_999", "enabled": True})
check("demo auto_renew echoes enabled=true so the toggle flips",
      st == 200 and r.get("enabled") is True, f"{st} {r}")
st, r = post("/vpnapp/api/auto_renew", {"username": "demo_999", "enabled": False})
check("demo auto_renew echoes enabled=false so the toggle flips back",
      st == 200 and r.get("enabled") is False, f"{st} {r}")
check("demo auto_renew wrote nothing real",
      bot.load_json(TMP / "auto_renew.json") == {}, str(bot.load_json(TMP / "auto_renew.json")))
server.shutdown()

# --- dead subscription must not look active ---
# Live incident 2026-12-01: a 1-hour trial whose panel user had been
# removed (expired) still showed "فعال" with no expiry in the MiniApp,
# because fetch_user_subs swallowed the panel 404 and kept the
# "active" defaults. A 404 must mark the sub expired; any other panel
# error must keep the old fallback (panel outage != dead sub).
print("-- dead panel user in fetch_user_subs")
import urllib.error
created = 1795956870  # 2026-11-29 12:54:30 UTC
(TMP / "settings.json").write_text(json.dumps({"trial_hours": 1}), encoding="utf-8")
import_fixtures("settings.json")
(TMP / "orders.json").write_text(json.dumps({
    "TRIAL1": {"id": "TRIAL1", "user_id": 111, "type": "trial", "gb": 1,
               "months": 0, "status": "approved", "panel_username": "trial_111_x",
               "sub_url": "https://demo.example/sub/dead", "created_at": created},
    "BUY1": {"id": "BUY1", "user_id": 111, "type": "buy", "gb": 30,
             "months": 1, "status": "approved", "panel_username": "u_buy1",
             "sub_url": "https://panel.example/sub/alive", "created_at": created},
}), encoding="utf-8")
import_fixtures("orders.json")
orig_panel_request = bot.panel_request


def _fake_panel_404(env, path, method="GET", body=None):
    if "trial_111_x" in path:
        raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)
    raise urllib.error.URLError("panel down")


bot.panel_request = _fake_panel_404
try:
    subs = ms.fetch_user_subs({}, 111)
finally:
    bot.panel_request = orig_panel_request
by_un = {s["username"]: s for s in subs}
trial = by_un.get("trial_111_x", {})
check("panel-404 trial is expired, not active", trial.get("status") == "expired", str(trial))
check("panel-404 trial has no usable link", trial.get("sub_url") == "", str(trial))
check("panel-404 trial shows its real expiry",
      trial.get("expire_text") == ms.fmt_ts(created + 3600), str(trial))
check("panel-404 trial shows 0 days left", trial.get("rem_days") == 0, str(trial))
buy = by_un.get("u_buy1", {})
check("transient panel error keeps the sub active", buy.get("status") == "active", str(buy))
check("transient panel error keeps the link", buy.get("sub_url") == "https://panel.example/sub/alive", str(buy))


def _fake_panel_expired(env, path, method="GET", body=None):
    return {"status": "expired", "expire": created + 7200,
            "used_traffic": 0, "data_limit": 1024 ** 3}


bot.panel_request = _fake_panel_expired
try:
    # The panel-sub cache (fetch_user_subs) would serve the 404 result
    # from the call above; this section swaps the panel stub, so drop
    # the cached entry first. The cache itself is tested separately.
    ms.invalidate_user_subs(111)
    subs = ms.fetch_user_subs({}, 111)
finally:
    bot.panel_request = orig_panel_request
trial = {s["username"]: s for s in subs}.get("trial_111_x", {})
check("panel-reported expired sub stays expired", trial.get("status") == "expired", str(trial))
check("panel-reported expiry is shown",
      trial.get("expire_text") == ms.fmt_ts(created + 7200), str(trial))

# --- transfers only to bot members, exact amounts, no races ---
# Live question 2026-12-01: the MiniApp transfer sent money to any
# numeric ID, creating a shell account for a stranger (no notification,
# no way back). transfer_wallet_balance must refuse a recipient who
# never started the bot; the deduction must be exactly the sent amount
# and the sales wallet must never be touched by a transfer.
print("-- transfer to non-members is refused, amounts are exact")
(TMP / "users.json").write_text(json.dumps({
    "111": {"first_seen": 1, "last_seen": 2, "username": "sender",
            "trial_used": False, "balance_toman": 100000},
    "222": {"first_seen": 1, "last_seen": 2, "username": "recv",
            "trial_used": True, "balance_toman": 5000,
            "sales_balance_toman": 777000},
    # ghost: only the shell fields a transfer used to create
    "333": {"first_seen": 1, "last_seen": 1, "username": ""},
}), encoding="utf-8")
import_fixtures("users.json")
(TMP / "ledger.json").write_text("{}", encoding="utf-8")
import_fixtures("ledger.json")


def _users():
    return bot.load_json(TMP / "users.json")


def _ledger():
    return bot.load_json(TMP / "ledger.json")


try:
    bot.transfer_wallet_balance(111, 444, 10000)
    check("transfer to a never-seen ID is refused", False)
except ValueError as e:
    check("transfer to a never-seen ID is refused", "عضو نیست" in str(e), str(e))
check("refused transfer creates no ghost account", "444" not in _users())
check("refused transfer leaves the sender untouched",
      _users()["111"]["balance_toman"] == 100000)
check("refused transfer writes no ledger entries", _ledger() == {})
try:
    bot.transfer_wallet_balance(111, 333, 10000)
    check("transfer to a shell (ghost) account is refused", False)
except ValueError:
    check("transfer to a shell (ghost) account is refused", True)
check("ghost account gains no balance",
      "balance_toman" not in _users()["333"])
ok, sender_bal, recv_bal = bot.transfer_wallet_balance(111, 222, 30000)
check("transfer to a member succeeds", ok is True and sender_bal == 70000 and recv_bal == 35000,
      f"{ok} {sender_bal} {recv_bal}")
check("sender is debited exactly the sent amount",
      _users()["111"]["balance_toman"] == 70000)
check("recipient is credited exactly the sent amount",
      _users()["222"]["balance_toman"] == 35000)
led = _ledger()
check("sender ledger has one -30000 entry with the running balance",
      led.get("111") == [{"ts": led["111"][0]["ts"], "delta": -30000,
                          "balance": 70000, "note": "انتقال به 222"}] if led.get("111") else False,
      str(led.get("111")))
check("recipient ledger has one +30000 entry with the running balance",
      led.get("222") == [{"ts": led["222"][0]["ts"], "delta": 30000,
                          "balance": 35000, "note": "دریافت انتقال از 111"}] if led.get("222") else False,
      str(led.get("222")))
check("transfer never touches the sales wallet",
      _users()["222"]["sales_balance_toman"] == 777000
      and "sales_222" not in led and "sales_111" not in led)
ok, _, _ = bot.transfer_wallet_balance(111, 222, 999999)
check("over-balance transfer still fails without moving money",
      ok is False and _users()["111"]["balance_toman"] == 70000)
# 10 concurrent transfers of 10,000 from a 100,000 balance: no lost update.
(TMP / "users.json").write_text(json.dumps({
    "111": {"first_seen": 1, "last_seen": 2, "username": "sender",
            "trial_used": False, "balance_toman": 100000},
    "222": {"first_seen": 1, "last_seen": 2, "username": "recv",
            "trial_used": True, "balance_toman": 0},
}), encoding="utf-8")
import_fixtures("users.json")
(TMP / "ledger.json").write_text("{}", encoding="utf-8")
import_fixtures("ledger.json")
results = []
threads = [threading.Thread(target=lambda: results.append(
    bot.transfer_wallet_balance(111, 222, 10000)[0])) for _ in range(10)]
for th in threads:
    th.start()
for th in threads:
    th.join()
check("10 concurrent transfers all succeed", all(results) and len(results) == 10, str(results))
check("concurrent transfers deduct exactly 10 x 10,000",
      _users()["111"]["balance_toman"] == 0
      and _users()["222"]["balance_toman"] == 100000)
led = _ledger()
check("concurrent transfers leave 10 entries on each side",
      len(led.get("111", [])) == 10 and len(led.get("222", [])) == 10,
      f"{len(led.get('111', []))} {len(led.get('222', []))}")

# --- admin cancel of pending orders (manual + 24h auto) ---
# Admin MiniApp gained a cancel action for open orders: a pending order
# has not been fulfilled (no sub, no wallet credit, no revenue), so
# cancelling it only leaves the queue — but the owner must be told
# whether an admin or the system cancelled it, and pointed at support.
print("-- cancel_pending_order + auto-cancel sweep")
now = int(time.time())
(TMP / "orders.json").write_text(json.dumps({
    "P1": {"id": "P1", "user_id": 111, "type": "buy", "gb": 30, "months": 1,
           "total_toman": 150000, "pay_method": "card", "status": "pending",
           "created_at": now - 3600},
    "P2": {"id": "P2", "user_id": 222, "type": "topup", "gb": 0, "months": 0,
           "total_toman": 50000, "pay_method": "card", "status": "pending",
           "created_at": now - 25 * 3600},
    "P3": {"id": "P3", "user_id": 222, "type": "buy", "gb": 10, "months": 1,
           "total_toman": 50000, "pay_method": "card", "status": "approved",
           "created_at": now - 25 * 3600},
    "P4": {"id": "P4", "user_id": 222, "type": "buy", "gb": 10, "months": 1,
           "total_toman": 50000, "pay_method": "card", "status": "pending",
           "created_at": now - 60},
}), encoding="utf-8")
import_fixtures("orders.json")
sent = []
orig_send = bot.send_message
bot.send_message = lambda token, chat_id, text, **kw: sent.append((chat_id, text))
try:
    ok, msg = bot.cancel_pending_order({}, "P1", "tok", by_admin=True)
    check("manual cancel succeeds", ok is True, str(msg))
    o1 = bot.load_json(TMP / "orders.json")["P1"]
    check("manual cancel marks the order cancelled",
          o1.get("status") == "cancelled" and o1.get("cancelled_by") == "admin", str(o1))
    check("manual cancel notifies the owner (admin + support)",
          len(sent) == 1 and sent[0][0] == 111
          and "مدیریت" in sent[0][1] and "پشتیبانی" in sent[0][1], str(sent))
    ok, _ = bot.cancel_pending_order({}, "P1", "tok", by_admin=True)
    check("cancelling twice fails the second time", ok is False)
    check("second cancel sends no new notification", len(sent) == 1)
    ok, _ = bot.cancel_pending_order({}, "P3", "tok", by_admin=True)
    check("cancelling an approved order fails", ok is False)
    ok, _ = bot.cancel_pending_order({}, "NOPE", "tok", by_admin=True)
    check("cancelling a missing order fails", ok is False)
    cancelled = bot.cancel_expired_pending_orders({}, "tok", now=now)
    check("auto-cancel sweep voids only the 25h-old pending order",
          cancelled == ["P2"], str(cancelled))
    o2 = bot.load_json(TMP / "orders.json")["P2"]
    check("auto-cancel marks cancelled_by=auto",
          o2.get("status") == "cancelled" and o2.get("cancelled_by") == "auto", str(o2))
    check("auto-cancel notifies the owner (automatic + support)",
          len(sent) == 2 and sent[1][0] == 222
          and "خودکار" in sent[1][1] and "پشتیبانی" in sent[1][1], str(sent))
    check("fresh pending order survives the sweep",
          bot.load_json(TMP / "orders.json")["P4"]["status"] == "pending")
finally:
    bot.send_message = orig_send

# --- auto-delete of expired trials (1h grace; paid subs never touched) ---
# A trial that expired more than an hour ago and was not renewed is
# removed from the panel and its order is marked, so it disappears from
# the user's service list. Paid subscriptions are never deleted: they
# stay in the app (compact card + renew button) forever.
print("-- cleanup_expired_trials")
(TMP / "settings.json").write_text(json.dumps({"trial_hours": 1}), encoding="utf-8")
import_fixtures("settings.json")
(TMP / "orders.json").write_text(json.dumps({
    "T1": {"id": "T1", "user_id": 111, "type": "trial", "gb": 1, "months": 0,
           "status": "approved", "panel_username": "trial_111_a",
           "sub_url": "https://demo.example/sub/a", "created_at": now - 3 * 3600},
    "T2": {"id": "T2", "user_id": 111, "type": "trial", "gb": 1, "months": 0,
           "status": "approved", "panel_username": "trial_111_b",
           "sub_url": "https://demo.example/sub/b", "created_at": now - 90 * 60},
    "T3": {"id": "T3", "user_id": 222, "type": "trial", "gb": 1, "months": 0,
           "status": "approved", "panel_username": "trial_222_c",
           "sub_url": "https://demo.example/sub/c", "created_at": now - 3 * 3600},
    "T4": {"id": "T4", "user_id": 222, "type": "trial", "gb": 1, "months": 0,
           "status": "approved", "panel_username": "trial_222_d",
           "sub_url": "https://demo.example/sub/d", "created_at": now - 30 * 60},
    "B1": {"id": "B1", "user_id": 222, "type": "buy", "gb": 30, "months": 1,
           "status": "approved", "panel_username": "u_buy1",
           "sub_url": "https://panel.example/sub/e", "created_at": now - 3 * 86400},
    "T5": {"id": "T5", "user_id": 222, "type": "trial", "gb": 1, "months": 0,
           "status": "approved", "panel_username": "trial_222_e",
           "sub_url": "https://demo.example/sub/f", "created_at": now - 3 * 3600},
}), encoding="utf-8")
import_fixtures("orders.json")
_panel_expire = {
    "trial_111_a": now - 2 * 3600,   # expired 2h ago: past the grace
    "trial_111_b": now - 30 * 60,    # expired 30 min ago: inside the grace
    "trial_222_d": now + 3600,       # still live
    "u_buy1": now - 2 * 86400,       # paid, long expired: never a candidate
}
_deleted = []


def _fake_panel_trials(env, path, method="GET", body=None):
    un = urllib.parse.unquote(path.rsplit("/", 1)[-1])
    if method == "DELETE":
        _deleted.append(un)
        return {}
    if un == "trial_222_c":
        raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)
    if un == "trial_222_e":
        raise urllib.error.HTTPError(path, 500, "Server Error", {}, None)
    exp = _panel_expire.get(un)
    return {"username": un, "status": "expired" if exp is not None and exp <= now else "active",
            "expire": exp, "used_traffic": 0, "data_limit": 0}


sent = []
orig_send = bot.send_message
orig_panel_request = bot.panel_request
bot.send_message = lambda token, chat_id, text, **kw: sent.append((chat_id, text))
bot.panel_request = _fake_panel_trials
try:
    cleaned = bot.cleanup_expired_trials({}, "tok", now=now)
    check("cleanup deletes only the trial past the grace (panel 404 case too)",
          cleaned == ["T1", "T3"], str(cleaned))
    check("cleanup DELETEs the panel user it removes",
          _deleted == ["trial_111_a"], str(_deleted))
    after = bot.load_json(TMP / "orders.json")
    check("cleaned trial order is marked, username kept for audit",
          after["T1"].get("trial_auto_deleted") is True
          and after["T1"].get("deleted_panel_username") == "trial_111_a"
          and after["T1"].get("trial_auto_deleted_at") == now, str(after["T1"]))
    check("cleaned trial loses its panel_username (leaves the subs list)",
          after["T1"].get("panel_username") == "" and after["T3"].get("panel_username") == "",
          str(after["T1"]))
    check("cleaned trial order record is kept (history, not deleted)",
          after["T1"].get("status") == "approved" and after["T3"].get("status") == "approved")
    check("trial inside the grace hour survives",
          after["T2"].get("panel_username") == "trial_111_b"
          and not after["T2"].get("trial_auto_deleted"))
    check("live trial survives",
          after["T4"].get("panel_username") == "trial_222_d"
          and not after["T4"].get("trial_auto_deleted"))
    check("paid expired subscription is never deleted",
          after["B1"].get("panel_username") == "u_buy1"
          and not after["B1"].get("trial_auto_deleted"))
    check("panel 500 skips the trial this round (never delete blindly)",
          after["T5"].get("panel_username") == "trial_222_e"
          and not after["T5"].get("trial_auto_deleted"))
    check("cleanup notifies both owners (trial + deleted)",
          len(sent) == 2 and sent[0][0] == 111 and sent[1][0] == 222
          and all("تست رایگان" in t and "حذف شد" in t for _, t in sent), str(sent))
    check("cleanup is idempotent (second run finds nothing)",
          bot.cleanup_expired_trials({}, "tok", now=now) == [])
    check("cleaned trials no longer appear in the user's subs",
          [s["username"] for s in ms._fetch_user_subs_uncached({}, 111)] == ["trial_111_b"],
          str(ms._fetch_user_subs_uncached({}, 111)))
finally:
    bot.send_message = orig_send
    bot.panel_request = orig_panel_request
# endpoint: admin/order_action with action=cancel (real admin token).
# The S7 section shut its server down, so start a fresh one here.
server2 = ThreadingHTTPServer(("127.0.0.1", 0), ms.MiniAppHandler)
port2 = server2.server_address[1]
threading.Thread(target=server2.serve_forever, daemon=True).start()
(TMP / "orders.json").write_text(json.dumps({
    "P9": {"id": "P9", "user_id": 222, "type": "buy", "gb": 30, "months": 1,
           "total_toman": 150000, "pay_method": "card", "status": "pending",
           "created_at": now - 60},
    "P8": {"id": "P8", "user_id": 222, "type": "buy", "gb": 30, "months": 1,
           "total_toman": 150000, "pay_method": "card", "status": "approved",
           "created_at": now - 60},
}), encoding="utf-8")
import_fixtures("orders.json")


def post_as(path, body, token, uid):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port2}{path}",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "X-Tg-Init-Data": make_init_data(token, uid)},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


sent = []
bot.send_message = lambda token, chat_id, text, **kw: sent.append((chat_id, text))
try:
    st, r = post_as("/vpnapp/api/admin/order_action",
                    {"order_id": "P9", "action": "cancel"}, "real-token-123", 111)
    check("admin endpoint cancels a pending order",
          st == 200 and "لغو شد" in str(r.get("message") or ""), f"{st} {r}")
    check("endpoint cancel updates the order",
          bot.load_json(TMP / "orders.json")["P9"]["status"] == "cancelled")
    check("endpoint cancel notifies the owner",
          len(sent) == 1 and sent[0][0] == 222, str(sent))
    st, r = post_as("/vpnapp/api/admin/order_action",
                    {"order_id": "P9", "action": "cancel"}, "real-token-123", 111)
    check("endpoint cancel twice is 404", st == 404, f"{st} {r}")
    st, r = post_as("/vpnapp/api/admin/order_action",
                    {"order_id": "P8", "action": "cancel"}, "real-token-123", 111)
    check("endpoint cancel of an approved order is 404", st == 404, f"{st} {r}")
    st, r = post_as("/vpnapp/api/admin/order_action",
                    {"order_id": "P9", "action": "cancel"}, "real-token-123", 999)
    check("non-admin cannot cancel", st == 403, f"{st} {r}")
finally:
    bot.send_message = orig_send
webapp = HERE / "webapp" / "index.html"
if not webapp.exists():
    webapp = HERE / "index.html"
check("admin pending list has a cancel button",
      'data-adm-act="cancel"' in webapp.read_text(encoding="utf-8"))
check("cancelled status has a Persian label in the MiniApp",
      "cancelled: ['لغوشده', 'b-closed']" in webapp.read_text(encoding="utf-8"))

# --- open payment quotes visible to the admin (and cancellable) ---
# A quote only becomes an order after its receipt is submitted, so the
# admin's pending-orders list never showed the open payment requests
# the user sees on their receipt screen. The admin now gets the same
# list (pending_quotes) with a cancel action per quote.
print("-- open payment quotes (_open_quotes + admin/quote_cancel)")
now = int(time.time())
(TMP / "invoices.json").write_text(json.dumps({
    "Q1": {"user_id": 111, "kind": "topup", "method": "card", "card_toman": 250500,
           "total_toman": 250500, "ts": now - 3600},
    "Q2": {"user_id": 222, "kind": "buy", "method": "usdt", "usdt_amount": 1.67,
           "gb": 30, "months": 1, "ts": now - 60},
    "Q3": {"user_id": 111, "kind": "topup", "method": "card", "card_toman": 100000,
           "paid": True, "ts": now - 60},
    "Q4": {"user_id": 111, "kind": "buy", "method": "card", "card_toman": 100000,
           "cancelled": True, "ts": now - 60},
    "Q5": {"user_id": 111, "kind": "buy", "method": "card", "card_toman": 100000,
           "ts": now - 25 * 3600},
    "Q6": {"user_id": 111, "kind": None, "method": "card",
           "receipt_state": {"is_topup": True, "topup_toman": 50000, "usdt_amount": None,
                             "gb": 0, "months": 0, "target_username": "", "coupon_code": "",
                             "coupon_pct": 0.0, "start_fresh": False, "subscription_alias": "",
                             "renew_link_proof": ""},
           "ts": now - 120},
    "Q7": {"user_id": 333, "kind": "buy", "method": "card", "card_toman": 150000,
           "gb": 30, "months": 1, "ts": now - 30},
    "Q8": {"user_id": 111, "kind": "reseller", "method": "card", "card_toman": 100000,
           "ts": now - 60},
}), encoding="utf-8")
import_fixtures("invoices.json")
check("open quotes list the unpaid in-window ones, newest first",
      [q["quote_id"] for q in ms._open_quotes()] == ["Q7", "Q6", "Q2", "Q1"],
      str([q["quote_id"] for q in ms._open_quotes()]))
check("legacy receipt_state quote is normalised to a topup",
      [q for q in ms._open_quotes() if q["quote_id"] == "Q6"][0].get("kind") == "topup")
check("open quotes filter by user",
      [q["quote_id"] for q in ms._open_quotes(111)] == ["Q6", "Q1"])
check("open quotes are empty for a user with none",
      ms._open_quotes(999) == [])
sent = []
bot.send_message = lambda token, chat_id, text, **kw: sent.append((chat_id, text))
try:
    st, r = post_as("/vpnapp/api/admin/quote_cancel",
                    {"quote_id": "Q1"}, "real-token-123", 111)
    check("admin endpoint cancels an open quote",
          st == 200 and "لغو شد" in str(r.get("message") or ""), f"{st} {r}")
    check("cancelled quote is marked in invoices.json",
          bot.load_json(TMP / "invoices.json")["Q1"].get("cancelled") is True)
    check("quote cancel notifies the owner (admin + support)",
          len(sent) == 1 and sent[0][0] == 111
          and "مدیریت" in sent[0][1] and "پشتیبانی" in sent[0][1], str(sent))
    check("cancelled quote leaves the open list",
          "Q1" not in [q["quote_id"] for q in ms._open_quotes()])
    st, r = post_as("/vpnapp/api/receipt_requests", {}, "real-token-123", 111)
    check("cancelled quote leaves the user's receipt list",
          st == 200 and "Q1" not in [q["quote_id"] for q in r.get("requests", [])]
          and "Q6" in [q["quote_id"] for q in r.get("requests", [])], f"{st} {r}")
    st, r = post_as("/vpnapp/api/admin/quote_cancel",
                    {"quote_id": "Q1"}, "real-token-123", 111)
    check("endpoint quote-cancel twice is 404", st == 404, f"{st} {r}")
    st, r = post_as("/vpnapp/api/admin/quote_cancel",
                    {"quote_id": "Q3"}, "real-token-123", 111)
    check("endpoint quote-cancel of a paid quote is 404", st == 404, f"{st} {r}")
    st, r = post_as("/vpnapp/api/admin/quote_cancel",
                    {"quote_id": "Q5"}, "real-token-123", 111)
    check("endpoint quote-cancel of an expired quote is 404", st == 404, f"{st} {r}")
    st, r = post_as("/vpnapp/api/admin/quote_cancel",
                    {"quote_id": "Q2"}, "real-token-123", 999)
    check("non-admin cannot cancel a quote", st == 403, f"{st} {r}")
    check("failed cancel leaves the quote open",
          "Q2" in [q["quote_id"] for q in ms._open_quotes()])
finally:
    bot.send_message = orig_send

# --- renew discount only for subs created in this bot by the same user ---
# The 10% renew discount used to apply to every renewal, including an
# old sub pasted by link and a sub someone else created and handed over
# (Ali builds it, Hossein renews it). calc_price now grants it only
# when the renewing user owns the subscription in this bot's orders,
# AND only from the sub's SECOND renewal on: a sub's first renewal is
# always full price, even when the user created it in this bot.
print("-- renew discount eligibility")
(TMP / "settings.json").write_text(json.dumps({"renew_discount_pct": 10}), encoding="utf-8")
import_fixtures("settings.json")
(TMP / "orders.json").write_text(json.dumps({
    "OWN": {"id": "OWN", "user_id": 111, "type": "buy", "gb": 30, "months": 1,
            "status": "approved", "panel_username": "u_own",
            "sub_url": "https://panel.example/sub/own", "created_at": now - 30 * 86400},
    "OWN2": {"id": "OWN2", "user_id": 111, "type": "buy", "gb": 30, "months": 1,
             "status": "approved", "panel_username": "u_own2",
             "sub_url": "https://panel.example/sub/own2", "created_at": now - 60 * 86400},
    "OWN2R": {"id": "OWN2R", "user_id": 111, "type": "renew", "gb": 30, "months": 1,
              "status": "approved", "panel_username": "u_own2", "target_username": "u_own2",
              "sub_url": "https://panel.example/sub/own2", "created_at": now - 30 * 86400},
    "ALI": {"id": "ALI", "user_id": 222, "type": "buy", "gb": 30, "months": 1,
            "status": "approved", "panel_username": "u_ali",
            "sub_url": "https://panel.example/sub/ali", "created_at": now - 30 * 86400},
}), encoding="utf-8")
import_fixtures("orders.json")
base = bot.calc_price(30, 1, env={}, is_renew=False, user_id=111)
own_first = bot.calc_price(30, 1, env={}, is_renew=True, user_id=111, renew_username="u_own")
check("a sub's FIRST renewal gets no discount, even when the user created it",
      own_first["discount_pct"] == 0, str(own_first))
own_second = bot.calc_price(30, 1, env={}, is_renew=True, user_id=111, renew_username="u_own2")
check("the SECOND renewal of your own in-bot sub gets the 10% discount",
      own_second["discount_pct"] == 10, str(own_second))
check("second renew is cheaper than a new buy",
      own_second["total_toman"] < base["total_toman"], f'{own_second["total_toman"]} vs {base["total_toman"]}')
check("count_sub_renewals counts only approved renews of that sub by that user",
      bot.count_sub_renewals(bot.load_json(bot.ORDERS_PATH), 111, "u_own") == 0
      and bot.count_sub_renewals(bot.load_json(bot.ORDERS_PATH), 111, "u_own2") == 1
      and bot.count_sub_renewals(bot.load_json(bot.ORDERS_PATH), 222, "u_own2") == 0)
check("someone else's sub renews at full price",
      bot.calc_price(30, 1, env={}, is_renew=True, user_id=111, renew_username="u_ali")["discount_pct"] == 0)
check("external sub (no order) renews at full price",
      bot.calc_price(30, 1, env={}, is_renew=True, user_id=111, renew_username="u_ext")["discount_pct"] == 0)
check("renew without a named sub gets no discount",
      bot.calc_price(30, 1, env={}, is_renew=True, user_id=111)["discount_pct"] == 0)
check("a new buy never gets the renew discount",
      bot.calc_price(30, 1, env={}, is_renew=False, user_id=111, renew_username="u_own2")["discount_pct"] == 0)


def _fake_panel_renew(env, path, method="GET", body=None):
    un = urllib.parse.unquote(path.rsplit("/", 1)[-1])
    return {"username": un, "status": "active", "expire": now + 30 * 86400,
            "used_traffic": 0, "data_limit": 30 * 1024 ** 3,
            "subscription_url": f"https://panel.example/sub/{un}"}


orig_panel_request = bot.panel_request
bot.panel_request = _fake_panel_renew
try:
    st, r = post_as("/vpnapp/api/calc",
                    {"gb": 30, "months": 1, "is_renew": True, "target_username": "u_own"},
                    "real-token-123", 111)
    check("calc endpoint gives no discount on a sub's first renewal",
          st == 200 and r.get("discount_pct") == 0, f"{st} {r}")
    st, r = post_as("/vpnapp/api/calc",
                    {"gb": 30, "months": 1, "is_renew": True, "target_username": "u_own2"},
                    "real-token-123", 111)
    check("calc endpoint gives the discount from the second renewal on",
          st == 200 and r.get("discount_pct") == 10, f"{st} {r}")
    st, r = post_as("/vpnapp/api/calc",
                    {"gb": 30, "months": 1, "is_renew": True, "target_username": "u_ali"},
                    "real-token-123", 111)
    check("calc endpoint gives no discount for someone else's sub",
          st == 200 and r.get("discount_pct") == 0, f"{st} {r}")
finally:
    bot.panel_request = orig_panel_request

# --- renewals always start from scratch (no "add to remaining" mode) ---
# The "add to remaining" option is gone: every renewal resets the panel
# user and gives it exactly the purchased volume and a fresh expiry from
# now. The previous volume/time never carry over, so leftover volume from
# an expired sub can no longer be rescued by a minimum renewal.
print("-- renewals always start from scratch")
_fake_user = {"username": "u1", "status": "active",
              "data_limit": 100 * 1024**3, "used_traffic": 10 * 1024**3,
              "expire": now + 20 * 86400,
              "subscription_url": "https://panel.example/sub/u1"}
check("renewal_preview always shows the fresh period and the no-carry-over note",
      "ماندهٔ حجم و اعتبار دورهٔ قبلی به دورهٔ جدید منتقل نمی‌شود" in
      bot.renewal_preview(_fake_user, 30, 1)
      and "30 گیگابایت" in bot.renewal_preview(_fake_user, 30, 1)
      and "باقی‌مانده =" not in bot.renewal_preview(_fake_user, 30, 1),
      bot.renewal_preview(_fake_user, 30, 1))
_calls = []
def _fake_panel_apply(env, path, method="GET", body=None):
    _calls.append((path, method, body))
    if method == "GET":
        return dict(_fake_user)
    return {"username": "u1", "status": "active", "data_limit": 30 * 1024**3,
            "expire": now + 30 * 86400, "subscription_url": "https://panel.example/sub/u1"}
_orig_pr = bot.panel_request
bot.panel_request = _fake_panel_apply
try:
    before = int(time.time())
    res = bot._apply_panel_renewal({}, "u1", 30, 1)
    after = int(time.time())
    reset_calls = [c for c in _calls if c[0].endswith("/reset") and c[1] == "POST"]
    put_calls = [c for c in _calls if c[1] == "PUT"]
    check("_apply_panel_renewal resets the panel user first",
          len(reset_calls) == 1, str(_calls))
    check("_apply_panel_renewal gives exactly the purchased volume (no leftover added)",
          len(put_calls) == 1 and put_calls[0][2].get("data_limit") == 30 * 1024**3,
          str(put_calls))
    check("_apply_panel_renewal sets a fresh expiry from now (not old expiry + months)",
          len(put_calls) == 1 and before + 30 * 86400 <= put_calls[0][2].get("expire", 0) <= after + 30 * 86400,
          str(put_calls))
    check("_apply_panel_renewal reactivates the sub",
          len(put_calls) == 1 and put_calls[0][2].get("status") == "active", str(put_calls))
finally:
    bot.panel_request = _orig_pr
# The calc endpoint's renewal preview is the fresh one too.
bot.panel_request = _fake_panel_renew
try:
    st, r = post_as("/vpnapp/api/calc",
                    {"gb": 30, "months": 1, "is_renew": True, "target_username": "u_own"},
                    "real-token-123", 111)
    check("calc renewal preview states the renewal starts from scratch",
          st == 200 and "ماندهٔ حجم و اعتبار دورهٔ قبلی به دورهٔ جدید منتقل نمی‌شود" in str(r.get("renewal_preview", "")), f"{st} {r}")
finally:
    bot.panel_request = orig_panel_request

# --- renew_resolve endpoint (wizard renew-by-link: sub info after the link) ---
_orig_validate = bot.validate_renewal_link
def _fake_validate(env, link):
    if "bad" in link:
        raise ValueError("لینک کامل اشتراک لازم است")
    return ({"username": "u9", "status": "active",
             "data_limit": 100 * 1024**3, "used_traffic": 30 * 1024**3,
             "expire": now + 15 * 86400}, "v2:fakesig")
bot.validate_renewal_link = _fake_validate
try:
    st, r = post_as("/vpnapp/api/renew_resolve", {"link": "https://panel.example/sub/abc123"},
                    "real-token-123", 111)
    check("renew_resolve returns the sub info (username, remaining GB, expiry)",
          st == 200 and r.get("username") == "u9" and r.get("remaining_gb") == 70.0
          and r.get("has_remaining") is True and r.get("expire_text"), f"{st} {r}")
    st, r = post_as("/vpnapp/api/renew_resolve", {"link": "https://panel.example/sub/bad"},
                    "real-token-123", 111)
    check("renew_resolve refuses a bad link with 400",
          st == 400 and r.get("error"), f"{st} {r}")
finally:
    bot.validate_renewal_link = _orig_validate
# --- Leave / re-join notifications (my_chat_member) ---
print("-- leave / re-join notifications")
_env = {"BOT_TOKEN": "real-token-123", "ADMIN_IDS": "111"}
_sent = []
_orig_send = bot.send_message
bot.send_message = lambda token, chat_id, text, **kw: _sent.append((chat_id, text))
def _mcm(uid, old, new, username="leaver"):
    return {"chat": {"id": uid, "type": "private"},
            "from": {"id": uid, "username": username},
            "old_chat_member": {"status": old, "user": {"id": uid}},
            "new_chat_member": {"status": new, "user": {"id": uid}}}
def _user_rec(uid):
    return bot.load_json(TMP / "users.json").get(str(uid)) or {}
try:
    # Seed a user (no env -> no new-user notice).
    bot.track_user({"id": 222, "username": "leaver"})
    check("seeded user has no left flag", not _user_rec(222).get("left_bot"))
    # Leave: kicked -> flag set + admin notified.
    bot.handle_my_chat_member("real-token-123", _env, _mcm(222, "member", "kicked"))
    check("leave marks the user left and notifies the admin",
          _user_rec(222).get("left_bot") is True
          and len(_sent) == 1 and _sent[0][0] == 111 and "ترک کرد" in _sent[0][1]
          and "222" in _sent[0][1], str(_sent))
    # Duplicate kicked -> no second notification.
    bot.handle_my_chat_member("real-token-123", _env, _mcm(222, "member", "kicked"))
    check("a repeated leave does not notify again", len(_sent) == 1, str(_sent))
    # Re-join via my_chat_member: member after kicked -> flag cleared + notified.
    bot.handle_my_chat_member("real-token-123", _env, _mcm(222, "kicked", "member"))
    check("re-join clears the flag and notifies the admin",
          _user_rec(222).get("left_bot") is False
          and len(_sent) == 2 and "برگشت" in _sent[1][1], str(_sent))
    # First join via my_chat_member (left -> member) is NOT announced here
    # (track_user's new-user notice already covers it).
    bot.track_user({"id": 333, "username": "fresh"})
    _sent.clear()
    bot.handle_my_chat_member("real-token-123", _env, _mcm(333, "left", "member", "fresh"))
    check("first join via my_chat_member is not announced (track_user covers it)",
          len(_sent) == 0, str(_sent))
    # Re-join spotted by track_user when the user messages again (the
    # my_chat_member unblock update is missed): mark left, then message.
    bot.handle_my_chat_member("real-token-123", _env, _mcm(222, "member", "kicked"))
    _sent.clear()
    bot.track_user({"id": 222, "username": "leaver"}, env=_env)
    check("track_user announces the re-join when the left user messages again",
          _user_rec(222).get("left_bot") is False
          and len(_sent) == 1 and "برگشت" in _sent[0][1], str(_sent))
    # ... and a second message from the same user does not re-announce.
    _sent.clear()
    bot.track_user({"id": 222, "username": "leaver"}, env=_env)
    check("a second message after the re-join does not announce again",
          len(_sent) == 0, str(_sent))
    # Non-private chat and a no-change update are ignored.
    _sent.clear()
    bot.handle_my_chat_member("real-token-123", _env,
        {"chat": {"id": -100, "type": "group"}, "from": {"id": 222},
         "old_chat_member": {"status": "member"}, "new_chat_member": {"status": "kicked"}})
    bot.handle_my_chat_member("real-token-123", _env, _mcm(222, "member", "member"))
    check("group chats and no-change updates are ignored", len(_sent) == 0, str(_sent))
    # handle_update routes my_chat_member updates to the handler.
    _sent.clear()
    bot.handle_update("real-token-123", _env,
                      {"update_id": 999, "my_chat_member": _mcm(222, "member", "kicked")}, 1000)
    check("handle_update dispatches my_chat_member (leave notified)",
          _user_rec(222).get("left_bot") is True
          and len(_sent) == 1 and "ترک کرد" in _sent[0][1], str(_sent))
finally:
    bot.send_message = _orig_send
ms_src = (HERE / "miniapp_server.py").read_text(encoding="utf-8")
check("admin bootstrap serves pending_quotes",
      '"pending_quotes": quote_list' in ms_src)
check("admin page has an open-quotes card",
      "admQuotesList" in webapp.read_text(encoding="utf-8")
      and "admCancelQuote" in webapp.read_text(encoding="utf-8"))

# --- admin stat row: three boxes incl. open quotes count ---
print("-- admin stat row shows open quotes count")
html_src = webapp.read_text(encoding="utf-8")
check("admin stat row has a third box for open quotes",
      'id="admOpenQuotes"' in html_src and "💳 فاکتورهای باز" in html_src)
check("admin stat row is split into three",
      "#page-admin .admin-queue { grid-template-columns: repeat(3, minmax(0, 1fr))" in html_src)
check("open-quotes stat is filled from the bootstrap count",
      "adm.pending_quotes_count" in html_src)
check("bootstrap serves pending_quotes_count",
      '"pending_quotes_count": len(all_quotes)' in ms_src)
stale_panel = bot.panel_request
bot.panel_request = lambda *a, **k: {"status": "ok", "users": []}
try:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port2}/vpnapp/api/bootstrap",
        headers={"X-Tg-Init-Data": make_init_data("real-token-123", 111)}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            bst, body = resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        bst, body = e.code, json.loads(e.read())
finally:
    bot.panel_request = stale_panel
check("bootstrap returns admin_data for the admin",
      bst == 200 and isinstance(body.get("admin_data"), dict), f"{bst}")
adm = body.get("admin_data") or {}
check("bootstrap pending_quotes_count matches the open quotes",
      adm.get("pending_quotes_count") == len(ms._open_quotes()) == 3,
      str(adm.get("pending_quotes_count")))
check("bootstrap pending_quotes list matches the count",
      len(adm.get("pending_quotes") or []) == adm.get("pending_quotes_count"))

# --- admin stat row: stacked boxes, labels never wrap ---
print("-- admin stat row labels stay on one line")
check("admin stat boxes stack label above number",
      "flex-direction: column" in html_src)
check("admin stat labels never wrap mid-phrase",
      ".admin-queue .lbl" in html_src and "white-space: nowrap" in html_src)
check("first stat label shortened to fit one line",
      '<div class="lbl">⏳ سفارش‌های باز</div>' in html_src)

# --- S1: safe GitHub self-update (update_installed_bot) ---
print("-- S1 safe GitHub self-update")
import importlib.util
import shutil
import unittest.mock as mock

S1_SHA = "a" * 40
S1_APP = Path(tempfile.mkdtemp(prefix="s1-app-"))
S1_DATA = Path(tempfile.mkdtemp(prefix="s1-data-"))
for _name in ("bot.py", "sales_common.py", "topup_recovery.py", "store.py"):
    shutil.copy(HERE / _name, S1_APP / _name)
# Sentinel data files an update must never touch.
(S1_APP / "users.json").write_text('{"sentinel": true}', encoding="utf-8")
(S1_APP / "settings.json").write_text('{"sentinel": true}', encoding="utf-8")
(S1_APP / ".env").write_text("BOT_TOKEN=x\n", encoding="utf-8")
(S1_APP / "webapp").mkdir()
for _name in ("index.html", "site.html"):
    (S1_APP / "webapp" / _name).write_text("old", encoding="utf-8")
for _name in ("v2rayng.png", "v2box.png", "streisand.svg"):
    (S1_APP / "webapp" / _name).write_bytes(b"old-bytes")

# Fresh import of the sandboxed bot copy, so its app root is S1_APP.
for _m in ("bot", "sales_common", "topup_recovery", "store"):
    sys.modules.pop(_m, None)
os.environ["BOT_DATA_DIR"] = str(S1_DATA)
sys.path.insert(0, str(S1_APP))
_s1_spec = importlib.util.spec_from_file_location("bot_s1", S1_APP / "bot.py")
bot_s1 = importlib.util.module_from_spec(_s1_spec)
_s1_spec.loader.exec_module(bot_s1)
sys.path.remove(str(S1_APP))

S1_FILES = ("bot.py", "miniapp_server.py", "sales_common.py", "topup_recovery.py",
            "store.py",
            "webapp/index.html", "webapp/site.html", "webapp/v2rayng.png",
            "webapp/v2box.png", "webapp/streisand.svg")
S1_NEW = {rel: (b"x = 1\n" if rel.endswith(".py") else f"new-{rel}".encode())
          for rel in S1_FILES}
S1_API_CALLS = []


class _S1Resp:
    def __init__(self, data):
        self._data = data

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _s1_urlopen(req, timeout=None):
    url = req.full_url if hasattr(req, "full_url") else str(req)
    if url.endswith("/commits/main"):
        S1_API_CALLS.append(url)
        return _S1Resp(json.dumps({"sha": S1_SHA}).encode())
    for rel in S1_FILES:
        if url.endswith("/" + rel):
            return _S1Resp(S1_NEW[rel])
    raise AssertionError("unexpected fetch: " + url)


S1_RUNS = []


def _s1_run(cmd, **kw):
    S1_RUNS.append(cmd)

    class _P:
        returncode = 0

    return _P()


try:
    bot_s1.update_installed_bot({})
    _s1_refused = False
except ValueError:
    _s1_refused = True
check("update with neither channel nor pinned refuses", _s1_refused)
with mock.patch("urllib.request.urlopen", side_effect=_s1_urlopen), \
        mock.patch("subprocess.run", side_effect=_s1_run):
    _s1_changed = bot_s1.update_installed_bot({"UPDATE_CHANNEL": "main"})
check("update installs the new revision", _s1_changed is True)
check("marker records the new revision",
      (S1_APP / ".installed-commit").read_text().strip() == S1_SHA)
check("all ten files replaced with the fetched content",
      all((S1_APP / rel).read_bytes() == S1_NEW[rel] for rel in S1_FILES))
check("data files untouched by the update",
      (S1_APP / "users.json").read_text() == '{"sentinel": true}'
      and (S1_APP / "settings.json").read_text() == '{"sentinel": true}'
      and (S1_APP / ".env").read_text() == "BOT_TOKEN=x\n")
check("restart-installed requested once",
      len(S1_RUNS) == 1 and S1_RUNS[0][-1] == "restart-installed", str(S1_RUNS))
with mock.patch("urllib.request.urlopen", side_effect=_s1_urlopen), \
        mock.patch("subprocess.run", side_effect=_s1_run):
    _s1_changed2 = bot_s1.update_installed_bot({"UPDATE_CHANNEL": "main"})
check("second update is a no-op (marker matches)",
      _s1_changed2 is False and len(S1_RUNS) == 1)
# Pinned revision wins over the channel (no API call for the revision).
S1_PINNED = "b" * 40
S1_API_CALLS.clear()
(S1_APP / ".installed-commit").unlink()
with mock.patch("urllib.request.urlopen", side_effect=_s1_urlopen), \
        mock.patch("subprocess.run", side_effect=_s1_run):
    bot_s1.update_installed_bot({"UPDATE_PINNED_COMMIT": S1_PINNED})
check("pinned revision is installed without asking the API",
      (S1_APP / ".installed-commit").read_text().strip() == S1_PINNED
      and not S1_API_CALLS)


def _s1_failing_urlopen(req, timeout=None):
    url = req.full_url if hasattr(req, "full_url") else str(req)
    if url.endswith("webapp/index.html"):
        raise RuntimeError("boom")
    return _s1_urlopen(req, timeout)


(S1_APP / ".installed-commit").unlink()
(S1_APP / "bot.py").write_bytes(b"old-bot")
try:
    with mock.patch("urllib.request.urlopen", side_effect=_s1_failing_urlopen), \
            mock.patch("subprocess.run", side_effect=_s1_run):
        bot_s1.update_installed_bot({"UPDATE_CHANNEL": "main"})
    _s1_raised = False
except RuntimeError:
    _s1_raised = True
check("failed fetch aborts the update before touching anything",
      _s1_raised and (S1_APP / "bot.py").read_bytes() == b"old-bot"
      and not (S1_APP / ".installed-commit").exists())
os.environ["BOT_DATA_DIR"] = str(TMP)

# --- S3: stranded top-up credits are recovered (no double-credit) ---
print("-- S3 crediting recovery")
_s3_env = {"BOT_TOKEN": "real-token-123", "ADMIN_IDS": "111"}
(TMP / "users.json").write_text(json.dumps({
    "222": {"balance_toman": 1000, "trial_used": True, "username": "buyer"},
    "111": {"balance_toman": 0, "trial_used": True, "username": "admin"},
}), encoding="utf-8")
(TMP / "orders.json").write_text(json.dumps({
    # W1: crash before any credit. W2: crash after the user wallet credit.
    # W3: crash after both credits. B1: non-topup stuck in crediting.
    "W1AAAAAA": {"id": "W1AAAAAA", "type": "topup", "user_id": 222, "total_toman": 50000,
                 "status": "crediting", "created_at": 1796000000},
    "W2AAAAAA": {"id": "W2AAAAAA", "type": "topup", "user_id": 222, "total_toman": 50000,
                 "status": "crediting", "created_at": 1796000000},
    "W3AAAAAA": {"id": "W3AAAAAA", "type": "topup", "user_id": 222, "total_toman": 50000,
                 "status": "crediting", "created_at": 1796000000},
    "B1AAAAAA": {"id": "B1AAAAAA", "type": "buy", "user_id": 222, "total_toman": 100000,
                 "status": "crediting", "created_at": 1796000000},
}), encoding="utf-8")
(TMP / "ledger.json").write_text("{}", encoding="utf-8")
import_fixtures("users.json", "orders.json", "ledger.json")
# W2: user wallet already credited (operation_id recorded).
bot.adjust_wallet_balance(222, 50000, note="شارژ کیف پول #W2AAAAAA", operation_id="topup-credit:W2AAAAAA")
# W3: both wallets already credited.
bot.adjust_wallet_balance(222, 50000, note="شارژ کیف پول #W3AAAAAA", operation_id="topup-credit:W3AAAAAA")
bot.get_sales_wallet_balance(111, initialize=True)
bot.add_sales_wallet_balance(111, 50000, note="شارژ کاربر/زیردست 222 (#W3AAAAAA)", exclude_order_id="W3AAAAAA")
_s3_sent = []
_s3_orig_send = bot.send_message
bot.send_message = lambda token, chat_id, text, **kw: _s3_sent.append((chat_id, text))
try:
    bot.recover_crediting_topups("real-token-123", _s3_env)
finally:
    bot.send_message = _s3_orig_send
_s3_orders = bot.load_json(TMP / "orders.json")
_s3_users = bot.load_json(TMP / "users.json")
_s3_ledger = bot.load_json(TMP / "ledger.json")
check("S3 window 1 (nothing credited) is approved",
      _s3_orders["W1AAAAAA"]["status"] == "approved")
check("S3 window 2 (wallet credited) is approved",
      _s3_orders["W2AAAAAA"]["status"] == "approved")
check("S3 window 3 (both credited) is approved",
      _s3_orders["W3AAAAAA"]["status"] == "approved")
check("S3 user wallet credited exactly once per order (3 x 50k)",
      int(_s3_users["222"].get("balance_toman") or 0) == 1000 + 3 * 50000,
      str(_s3_users["222"].get("balance_toman")))
check("S3 sales wallet credited exactly once per order (3 x 50k)",
      int(_s3_users["111"].get("sales_balance_toman") or 0) == 3 * 50000,
      str(_s3_users["111"].get("sales_balance_toman")))
check("S3 recovered orders carry revenue_done",
      all(_s3_orders[o].get("revenue_done") is True for o in ("W1AAAAAA", "W2AAAAAA", "W3AAAAAA")))
check("S3 each order has exactly one user-ledger credit op",
      all(sum(1 for e in _s3_ledger.get("222", []) if e.get("operation_id") == f"topup-credit:{o}") == 1
          for o in ("W1AAAAAA", "W2AAAAAA", "W3AAAAAA")))
check("S3 each order has exactly one sales-ledger entry",
      all(sum(1 for e in _s3_ledger.get("sales_111", []) if f"#{o}" in str(e.get("note") or "")) == 1
          for o in ("W1AAAAAA", "W2AAAAAA", "W3AAAAAA")))
check("S3 non-topup order in crediting is left alone",
      _s3_orders["B1AAAAAA"]["status"] == "crediting")
check("S3 recovery notifies each recovered owner",
      len([c for c, _ in _s3_sent if c == 222]) == 3, str(_s3_sent))
# Second run is a no-op.
bot.recover_crediting_topups("real-token-123", _s3_env)
check("S3 second recovery run changes nothing",
      int(bot.load_json(TMP / "users.json")["222"].get("balance_toman") or 0) == 1000 + 3 * 50000
      and int(bot.load_json(TMP / "users.json")["111"].get("sales_balance_toman") or 0) == 3 * 50000)

# --- S4: panel secrets never reach the browser, and an empty save keeps them ---
print("-- S4 bootstrap hides panel secrets")
(TMP / "settings.json").write_text(json.dumps({
    "trial_hours": 1, "panel_url": "https://panel.example:8443",
    "panel_user": "paneladmin", "panel_pass": "SECRET-PANEL-PASS",
    "backup_bot_token": "123456:SECRET-BACKUP-TOKEN",
}), encoding="utf-8")
import_fixtures("settings.json")
_stale_panel = bot.panel_request
bot.panel_request = lambda *a, **k: {"status": "ok", "users": []}
try:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port2}/vpnapp/api/bootstrap",
        headers={"X-Tg-Init-Data": make_init_data("real-token-123", 111)}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            _s4_st, _s4_body = resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        _s4_st, _s4_body = e.code, json.loads(e.read())
finally:
    bot.panel_request = _stale_panel
_s4_settings = ((_s4_body.get("admin_data") or {}).get("settings") or {})
check("S4 bootstrap returns admin settings", _s4_st == 200 and bool(_s4_settings), f"{_s4_st}")
check("S4 bootstrap panel_pass is empty (never the real secret)",
      _s4_settings.get("panel_pass") == "", str(_s4_settings.get("panel_pass")))
check("S4 bootstrap backup_bot_token is empty (never the real secret)",
      _s4_settings.get("backup_bot_token") == "", str(_s4_settings.get("backup_bot_token")))
check("S4 bootstrap still serves the non-secret panel_user",
      _s4_settings.get("panel_user") == "paneladmin", str(_s4_settings.get("panel_user")))
# Saving the form with the secrets left empty must NOT wipe them.
st, r = post_as("/vpnapp/api/admin/save_settings",
                {"trial_hours": 2, "panel_pass": "", "backup_bot_token": ""},
                "real-token-123", 111)
_s4_after = bot.load_json(TMP / "settings.json")
check("S4 empty secret fields are kept on save",
      _s4_after.get("panel_pass") == "SECRET-PANEL-PASS"
      and _s4_after.get("backup_bot_token") == "123456:SECRET-BACKUP-TOKEN", f"{st} {r} {_s4_after}")
check("S4 other settings still save alongside empty secrets",
      _s4_after.get("trial_hours") == 2, str(_s4_after.get("trial_hours")))
# Typing a new secret DOES update it.
st, r = post_as("/vpnapp/api/admin/save_settings",
                {"panel_pass": "NEW-PANEL-PASS"}, "real-token-123", 111)
check("S4 a typed panel_pass is saved",
      bot.load_json(TMP / "settings.json").get("panel_pass") == "NEW-PANEL-PASS", f"{st} {r}")
st, r = post_as("/vpnapp/api/admin/save_settings",
                {"backup_bot_token": "999:NEW-TOKEN"}, "real-token-123", 111)
check("S4 a typed backup_bot_token is saved",
      bot.load_json(TMP / "settings.json").get("backup_bot_token") == "999:NEW-TOKEN", f"{st} {r}")
# Restore the fixture secrets for the S5/S8 checks below.
(TMP / "settings.json").write_text(json.dumps({
    "trial_hours": 1, "panel_url": "https://panel.example:8443",
    "panel_user": "paneladmin", "panel_pass": "SECRET-PANEL-PASS",
    "backup_bot_token": "123456:SECRET-BACKUP-TOKEN",
}), encoding="utf-8")
import_fixtures("settings.json")

# --- S8: MiniApp top-up has an upper cap (default 10,000,000 T) ---
print("-- S8 top-up ceiling")
st, r = post_as("/vpnapp/api/payment_quote",
                {"kind": "topup", "method": "card", "amount": 20000000},
                "real-token-123", 222)
check("S8 top-up quote above the cap is refused",
      st == 400 and "حداکثر" in str(r.get("error") or ""), f"{st} {r}")
st, r = post_as("/vpnapp/api/payment_quote",
                {"kind": "topup", "method": "card", "amount": 5000000},
                "real-token-123", 222)
check("S8 top-up quote at/below the cap is accepted", st == 200, f"{st} {r}")
st, r = post_as("/vpnapp/api/topup_submit",
                {"amount": 20000000, "method": "card", "quote_id": "NOPE"},
                "real-token-123", 222)
check("S8 top-up submit above the cap is refused before the quote check",
      st == 400 and "حداکثر" in str(r.get("error") or ""), f"{st} {r}")
# The cap is admin-settable: lower it and the ceiling moves with it.
st, r = post_as("/vpnapp/api/admin/save_settings",
                {"topup_max_toman": 1000000}, "real-token-123", 111)
check("S8 admin can lower the cap", st == 200, f"{st} {r}")
st, r = post_as("/vpnapp/api/payment_quote",
                {"kind": "topup", "method": "card", "amount": 2000000},
                "real-token-123", 222)
check("S8 lowered cap refuses 2,000,000", st == 400, f"{st} {r}")
st, r = post_as("/vpnapp/api/payment_quote",
                {"kind": "topup", "method": "card", "amount": 500000},
                "real-token-123", 222)
check("S8 lowered cap still accepts 500,000", st == 200, f"{st} {r}")
# A cap outside the allowed range is rejected, not stored.
st, r = post_as("/vpnapp/api/admin/save_settings",
                {"topup_max_toman": 500}, "real-token-123", 111)
check("S8 absurd cap value is rejected",
      st == 400 and bot.load_json(TMP / "settings.json").get("topup_max_toman") == 1000000,
      f"{st} {r}")

# --- Custom days (fractional months) for the Start wizard ---
print("-- Custom days: fractional months are kept, not truncated")
check("parse_months keeps whole months as floats",
      ms._parse_months({"months": 3}) == 3.0 and ms._parse_months({"months": 1}) == 1.0)
check("parse_months keeps a custom-days fraction (45d = 1.5)",
      ms._parse_months({"months": 45 / 30}) == 1.5)
check("parse_months clamps to 1 .. 24 months (custom days start at 30)",
      ms._parse_months({"months": 0.001}) == 1.0 and ms._parse_months({"months": 100}) == 24.0)
check("parse_months falls back to 1 on bad input",
      ms._parse_months({}) == 1.0 and ms._parse_months({"months": "abc"}) == 1.0)
check("months_out keeps whole months as ints and rounds fractions",
      ms._months_out(3) == 3 and ms._months_out(3.0) == 3 and ms._months_out(1.5) == 1.5
      and ms._months_out(7 / 30) == 0.23)
check("fmt_order_duration shows whole months and custom days",
      bot.fmt_order_duration(3) == "3 ماهه" and bot.fmt_order_duration(1.5) == "45 روزه"
      and bot.fmt_order_duration(7 / 30) == "7 روزه")
# The calc endpoint must keep a fractional month end to end (not int() it).
st, r = post_as("/vpnapp/api/calc",
                {"gb": 30, "months": 1.5}, "real-token-123", 222)
check("calc keeps a fractional month (45 days = 1.5)",
      st == 200 and r.get("months") == 1.5, f"{st} {r}")
st1, r1 = post_as("/vpnapp/api/calc",
                  {"gb": 30, "months": 1}, "real-token-123", 222)
st2, r2 = post_as("/vpnapp/api/calc",
                  {"gb": 30, "months": 2}, "real-token-123", 222)
check("calc price for 45 days sits between the 1m and 2m prices",
      st1 == 200 and st2 == 200 and r1.get("total_toman", 0) < r.get("total_toman", 0) < r2.get("total_toman", 0),
      f"1m={r1.get('total_toman')} 1.5m={r.get('total_toman')} 2m={r2.get('total_toman')}")
st, r = post_as("/vpnapp/api/calc",
                {"gb": 30, "months": 3}, "real-token-123", 222)
check("calc keeps whole months unchanged (backward compat)",
      st == 200 and r.get("months") == 3, f"{st} {r}")
# The reversal must subtract the exact (fractional) duration, not int() it.
import inspect as _inspect
check("reversal uses float months (no int truncation of a custom-days order)",
      "months = float(order.get(\"months\") or 0)" in _inspect.getsource(bot.revert_approved_order))

# --- Home trial button: disabled + faded with the next-claim time ---
print("-- trial button state comes from the bootstrap")
import time as _time
_now = int(_time.time())
(TMP / "settings.json").write_text(json.dumps({"trial_enabled": True, "trial_cooldown_days": 7}), encoding="utf-8")
import_fixtures("settings.json")
(TMP / "users.json").write_text(json.dumps({
    "222": {"first_seen": 1, "last_seen": 2, "username": "taker",
            "trial_used": True, "balance_toman": 0,
            "last_trial_at": _now - 3600},
}), encoding="utf-8")
import_fixtures("users.json")

def _bootstrap_as(uid):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port2}/vpnapp/api/bootstrap",
        headers={"X-Tg-Init-Data": make_init_data("real-token-123", uid)}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())

_stale_panel = bot.panel_request
bot.panel_request = lambda *a, **k: {"status": "ok", "users": []}
try:
    _bst, _body = _bootstrap_as(222)
    _u = _body.get("user") or {}
    check("bootstrap serves trial_enabled",
          _bst == 200 and _u.get("trial_enabled") is True, f"{_bst} {_u}")
    check("bootstrap trial_next_at is last_trial_at + 7 days (in cooldown)",
          _u.get("trial_next_at") == (_now - 3600) + 7 * 86400,
          f"{_u.get('trial_next_at')}")
    # Past the cooldown the button is available again (next_at 0).
    (TMP / "users.json").write_text(json.dumps({
        "222": {"first_seen": 1, "last_seen": 2, "username": "taker",
                "trial_used": True, "balance_toman": 0,
                "last_trial_at": _now - 8 * 86400},
    }), encoding="utf-8")
    import_fixtures("users.json")
    _bst, _body = _bootstrap_as(222)
    check("bootstrap trial_next_at is 0 once the cooldown has passed",
          _body.get("user", {}).get("trial_next_at") == 0, f"{_body.get('user')}")
    # Trials switched off entirely.
    (TMP / "settings.json").write_text(json.dumps({"trial_enabled": False, "trial_cooldown_days": 7}), encoding="utf-8")
    import_fixtures("settings.json")
    _bst, _body = _bootstrap_as(222)
    check("bootstrap serves trial_enabled False when trials are off",
          _body.get("user", {}).get("trial_enabled") is False, f"{_body.get('user')}")
finally:
    bot.panel_request = _stale_panel

# --- volume packages (GB) per group ---
# Each group has its own comma-separated package list: mother-bot users,
# regular resellers, dedicated resellers (one with their own white-label
# bot). The smallest entry of a group's list is its minimum purchasable
# GB. The global gb_options list is gone. The backend enforces the
# minimum in check_reseller_gb_limit (every MiniApp buy endpoint calls
# it) and the bootstrap sends the group's list + minimum to the MiniApp.
print("-- volume packages per group")
(TMP / "settings.json").write_text(json.dumps({
    "gb_options_user": [20, 30, 50], "gb_options_reseller": [10, 20, 50],
    "gb_options_reseller_dedicated": [5, 10, 20],
}), encoding="utf-8")
import_fixtures("settings.json")
# A regular user (not a reseller) gets the mother-bot packages.
check("get_gb_options_for_user: regular user gets gb_options_user",
      bot.get_gb_options_for_user({}, 999) == [20, 30, 50])
check("get_min_gb_for_user: regular user minimum is the smallest package",
      bot.get_min_gb_for_user({}, 999) == 20)
# Make 777 a regular reseller (no tenant dir -> not dedicated).
bot.set_reseller(777, active=True)
check("get_gb_options_for_user: regular reseller gets gb_options_reseller",
      bot.get_gb_options_for_user({}, 777) == [10, 20, 50])
check("get_min_gb_for_user: regular reseller minimum is the smallest package",
      bot.get_min_gb_for_user({}, 777) == 10)
check("is_dedicated_reseller is False without a tenant bot",
      bot.is_dedicated_reseller(777) is False)
# Give 777 their own white-label bot -> dedicated.
(TMP / "tenants" / "777").mkdir(parents=True, exist_ok=True)
(TMP / "tenants" / "777" / ".env").write_text(
    f"PARENT_DIR={TMP}\nTENANT_OWNER_ID=777\n", encoding="utf-8")
check("is_dedicated_reseller is True with a tenant bot",
      bot.is_dedicated_reseller(777) is True)
check("get_gb_options_for_user: dedicated reseller gets gb_options_reseller_dedicated",
      bot.get_gb_options_for_user({}, 777) == [5, 10, 20])
check("get_min_gb_for_user: dedicated reseller minimum is the smallest package",
      bot.get_min_gb_for_user({}, 777) == 5)
# The limit check rejects below the minimum and accepts at/above it.
ok, msg = bot.check_reseller_gb_limit({}, 999, 10)
check("check_reseller_gb_limit rejects a user buy below the smallest package",
      ok is False and "20" in msg, msg)
ok, _ = bot.check_reseller_gb_limit({}, 999, 20)
check("check_reseller_gb_limit accepts a user buy at the smallest package", ok is True)
ok, msg = bot.check_reseller_gb_limit({}, 777, 4)
check("check_reseller_gb_limit rejects a dedicated reseller below its minimum",
      ok is False and "5" in msg, msg)
# The calc endpoint enforces it too (a regular user asking for 10 GB).
st, r = post_as("/vpnapp/api/calc", {"gb": 10, "months": 1}, "real-token-123", 999)
check("calc endpoint refuses GB below the user minimum",
      st == 400 and "20" in str(r.get("error", "")), f"{st} {r}")
st, r = post_as("/vpnapp/api/calc", {"gb": 20, "months": 1}, "real-token-123", 999)
check("calc endpoint accepts GB at the user minimum", st == 200, f"{st} {r}")
# The bootstrap sends the group's packages and minimum to the MiniApp.
_bst, _body = _bootstrap_as(999)
check("bootstrap sends the user package list in settings",
      _bst == 200 and (_body.get("settings") or {}).get("gb_options") == [20, 30, 50], f"{_bst} {_body.get('settings')}")
check("bootstrap sends min_gb as the smallest package",
      (_body.get("settings") or {}).get("min_gb") == 20, f"{_body.get('settings')}")
# The admin save endpoint accepts the three new list keys (comma strings).
st, r = post_as("/vpnapp/api/admin/save_settings",
                {"gb_options_user": "25,30,60", "gb_options_reseller": "12,20",
                 "gb_options_reseller_dedicated": "6,10"},
                "real-token-123", 111)
check("admin save_settings accepts the three package-list keys",
      st == 200, f"{st} {r}")
check("saved package lists round-trip",
      bot.get_settings({}).get("gb_options_user") == [25, 30, 60]
      and bot.get_settings({}).get("gb_options_reseller") == [12, 20]
      and bot.get_settings({}).get("gb_options_reseller_dedicated") == [6, 10])
# --- buy traffic: extra GB for an existing sub, expiry unchanged ---
# A traffic purchase adds volume to the panel limit (no reset, no expiry
# change). It is priced as a 1-month volume purchase (no surcharge, no
# renew discount) and it is NOT a new subscription, so the order carries
# no panel_username and the services list shows the sub only once.
print("-- buy traffic for an existing sub")
_traf_user = {"username": "u_own", "status": "active",
              "data_limit": 100 * 1024**3, "used_traffic": 10 * 1024**3,
              "expire": now + 20 * 86400,
              "subscription_url": "https://panel.example/sub/u_own"}
_traf_calls = []
def _fake_panel_traffic(env, path, method="GET", body=None):
    _traf_calls.append((path, method, body))
    if method == "GET":
        return dict(_traf_user)
    updated = dict(_traf_user)
    updated.update(body or {})
    _traf_user.update(body or {})
    return updated
_orig_pr = bot.panel_request
bot.panel_request = _fake_panel_traffic
try:
    before = int(time.time())
    res = bot.add_traffic_to_panel_user({}, "u_own", 20)
    check("add_traffic_to_panel_user adds the GB to the current limit (no reset)",
          len([c for c in _traf_calls if c[0].endswith("/reset")]) == 0
          and len([c for c in _traf_calls if c[1] == "PUT"]) == 1
          and _traf_calls[-1][2].get("data_limit") == 120 * 1024**3,
          str(_traf_calls))
    check("add_traffic_to_panel_user does not touch the expiry or status",
          "expire" not in _traf_calls[-1][2] and "status" not in _traf_calls[-1][2],
          str(_traf_calls))
    check("add_traffic_to_panel_user returns the updated panel user",
          res.get("data_limit") == 120 * 1024**3 and res.get("username") == "u_own")
    _traf_user["data_limit"] = 100 * 1024**3  # restore for the preview check
    pv = bot.traffic_preview(_traf_user, 20)
    check("traffic_preview shows the current remaining + added = new total",
          "90.00" in pv and "110.00" in pv and "20 گیگابایت" in pv, pv)
    check("traffic_preview says the expiry does not change",
          "انقضا بدون تغییر" in pv, pv)
finally:
    bot.panel_request = _orig_pr
# The traffic_calc endpoint: price is the per-GB price (no surcharge),
# the preview is the traffic one, and the target must belong to the user.
(TMP / "orders.json").write_text(json.dumps({
    "B1": {"id": "B1", "user_id": 999, "type": "buy", "gb": 100, "months": 1,
           "total_toman": 1500000, "pay_method": "card", "status": "approved",
           "panel_username": "u_own", "created_at": now - 60},
}), encoding="utf-8")
import_fixtures("orders.json")
(TMP / "users.json").write_text(json.dumps({
    "999": {"trial_used": True, "balance_toman": 1000000},
}), encoding="utf-8")
import_fixtures("users.json")
bot.panel_request = _fake_panel_traffic
try:
    st, r = post_as("/vpnapp/api/traffic_calc",
                    {"gb": 30, "target_username": "u_own"},
                    "real-token-123", 999)
    check("traffic_calc prices 30 GB at the plain per-GB price (no surcharge)",
          st == 200 and r.get("total_toman") == 30 * 15000, f"{st} {r}")
    check("traffic_calc returns the traffic preview",
          st == 200 and "انقضا بدون تغییر" in str(r.get("traffic_preview", "")), f"{st} {r}")
    st, r = post_as("/vpnapp/api/traffic_calc",
                    {"gb": 10, "target_username": "u_own"},
                    "real-token-123", 999)
    check("traffic_calc refuses GB below the user minimum",
          st == 400 and "25" in str(r.get("error", "")), f"{st} {r}")
    st, r = post_as("/vpnapp/api/traffic_calc",
                    {"gb": 30, "target_username": "u_someone_else"},
                    "real-token-123", 999)
    check("traffic_calc refuses a sub that is not the user's",
          st == 403, f"{st} {r}")
    # Wallet purchase: the wallet is deducted, the panel limit grows, and
    # the order is a traffic order with no panel_username.
    _traf_user["data_limit"] = 100 * 1024**3
    _traf_calls.clear()
    st, r = post_as("/vpnapp/api/buy_traffic_wallet",
                    {"gb": 30, "target_username": "u_own",
                     "idempotency_key": "traf-test-1"},
                    "real-token-123", 999)
    check("buy_traffic_wallet succeeds", st == 200, f"{st} {r}")
    check("buy_traffic_wallet deducts the wallet by the traffic price",
          bot.load_json(TMP / "users.json")["999"]["balance_toman"] == 1000000 - 30 * 15000,
          str(bot.load_json(TMP / "users.json")["999"]))
    check("buy_traffic_wallet adds the GB to the panel limit",
          _traf_user["data_limit"] == 130 * 1024**3, str(_traf_user))
    _orders = bot.load_json(TMP / "orders.json")
    _traf_orders = [o for o in _orders.values() if o.get("type") == "traffic"]
    check("buy_traffic_wallet records a traffic order",
          len(_traf_orders) == 1 and _traf_orders[0].get("gb") == 30
          and _traf_orders[0].get("target_username") == "u_own", str(_traf_orders))
    check("a traffic order carries no panel_username (not a new sub)",
          "panel_username" not in _traf_orders[0], str(_traf_orders))
    # Replaying the same idempotency key does not charge again.
    st, r = post_as("/vpnapp/api/buy_traffic_wallet",
                    {"gb": 30, "target_username": "u_own",
                     "idempotency_key": "traf-test-1"},
                    "real-token-123", 999)
    check("buy_traffic_wallet idempotency key replays without a second charge",
          st == 200 and r.get("duplicate") is True
          and bot.load_json(TMP / "users.json")["999"]["balance_toman"] == 1000000 - 30 * 15000,
          f"{st} {r}")
    # Card/USDT quotes accept kind=traffic.
    st, r = post_as("/vpnapp/api/payment_quote",
                    {"kind": "traffic", "method": "card", "gb": 30, "target_username": "u_own"},
                    "real-token-123", 999)
    check("payment_quote accepts kind=traffic",
          st == 200 and r.get("quote_id"), f"{st} {r}")
    # Reverting a traffic order takes the volume back off the panel limit.
    _traf_oid = _traf_orders[0]["id"]
    _traf_user["data_limit"] = 130 * 1024**3
    _traf_user["used_traffic"] = 10 * 1024**3
    ok, msg = bot.revert_approved_order({}, _traf_oid, token="real-token-123")
    check("revert_approved_order takes the traffic volume back off the panel",
          ok is True and _traf_user["data_limit"] == 100 * 1024**3, f"{ok} {msg} {_traf_user}")
finally:
    bot.panel_request = orig_panel_request

# --- Chat bot: Buy Traffic in the Telegram chat (parity with the MiniApp) ---
print("-- chat traffic: menu button, traffic invoice, re-show keeps kind=traffic")
bot.set_user_menu_mode(999, "reply")
try:
    check("chat main menu has a Buy Traffic button",
          any(bot.BTN_TRAFFIC == b.get("text") for row in bot.main_keyboard(999, {}).get("keyboard", []) for b in row),
          str(bot.main_keyboard(999, {})))
finally:
    bot.set_user_menu_mode(999, "inline")
_ikb = bot.build_home_inline_keyboard(999, {})
check("chat inline home keyboard has a Buy Traffic button (home:traffic)",
      any(b.get("callback_data") == "home:traffic" for row in _ikb.get("inline_keyboard", []) for b in row),
      str(_ikb))
# The traffic invoice: kind=traffic, months=0, plain per-GB price (no renew
# discount even for an owned sub), and the traffic preview in the text.
_sent = []
_orig_send = bot.send_message
_orig_edit = bot.edit_message
bot.send_message = lambda token, chat_id, text, **kw: _sent.append(("send", text, kw))
bot.edit_message = lambda token, chat_id, msg_id, text, **kw: _sent.append(("edit", text, kw))
bot.panel_request = _fake_panel_traffic
try:
    _traf_user["data_limit"] = 100 * 1024**3
    _traf_user["used_traffic"] = 10 * 1024**3
    bot.show_invoice("<redacted>", 999, 30, 0, env={}, target_username="u_own", is_traffic=True)
    _invs = bot.load_json(TMP / "invoices.json")
    # The earlier payment_quote kind=traffic test also left a traffic invoice;
    # the one show_invoice created has no "method" key.
    _traf_inv = [(k, v) for k, v in _invs.items() if v.get("kind") == "traffic" and "method" not in v]
    check("chat traffic invoice is stored with kind=traffic and months=0",
          len(_traf_inv) == 1 and _traf_inv[0][1].get("months") == 0 and _traf_inv[0][1].get("gb") == 30
          and _traf_inv[0][1].get("target_username") == "u_own", str(_traf_inv))
    _txt = " ".join(t for _, t, _ in _sent)
    check("chat traffic invoice prices 30 GB at the plain per-GB price (450,000 Toman = 4,500,000 Rial)",
          "4,500,000" in _txt, _txt[:500])
    check("chat traffic invoice has no renew-discount line (traffic never gets it)",
          "تخفیف تمدید" not in _txt, _txt[:500])
    check("chat traffic invoice shows the traffic preview (expiry unchanged)",
          "انقضا بدون تغییر" in _txt, _txt[:500])
    check("chat traffic invoice has no alias step and no bulk-quantity row",
          "نام سرویس چه باشد" not in _txt and "عدد" not in _txt, _txt[:500])
    # Re-showing the stored invoice (coupon path) without is_traffic must
    # still render as traffic, not as a renewal.
    _sent.clear()
    _inv_id = _traf_inv[0][0]
    bot.show_invoice("<redacted>", 999, 30, 0, env={}, target_username="u_own", inv_id=_inv_id)
    _txt2 = " ".join(t for _, t, _ in _sent)
    check("re-showing a stored traffic invoice still renders as traffic",
          "خرید ترافیک" in _txt2 and "پیش‌فاکتور تمدید" not in _txt2, _txt2[:500])
finally:
    bot.send_message = _orig_send
    bot.edit_message = _orig_edit
    bot.panel_request = orig_panel_request

# --- Rial: every price the user sees is in Rial (1 Toman = 10 Rial) ---
print("-- Rial: prices display in Rial, storage stays in Toman")
check("fmt_rial multiplies by 10 and labels Rial",
      bot.fmt_rial(450000) == "4,500,000 ریال" and bot.fmt_rial(0) == "0 ریال"
      and bot.fmt_rial(15000) == "150,000 ریال", bot.fmt_rial(450000))
check("fmt_rial rounds a fractional Toman amount",
      bot.fmt_rial(100.6) == "1,010 ریال", bot.fmt_rial(100.6))
check("rial_to_toman divides by 10 (truncates toward zero)",
      bot.rial_to_toman(2000000) == 200000 and bot.rial_to_toman(100000) == 10000
      and bot.rial_to_toman(-500000) == -50000 and bot.rial_to_toman(100005) == 10000,
      f"{bot.rial_to_toman(2000000)} {bot.rial_to_toman(-500000)} {bot.rial_to_toman(100005)}")
check("rial_to_toman round-trips through fmt_rial",
      bot.fmt_rial(bot.rial_to_toman(4500000)) == "4,500,000 ریال", "")
check("no Toman label survives in bot.py display strings",
      "تومان" not in open("bot.py", encoding="utf-8").read()
      and "تومان" not in open("miniapp_server.py", encoding="utf-8").read(),
      "a display string still says تومان")
# The top-up minimum message is Rial (the user types Rial; the server
# still enforces 10,000 Toman internally).
check("top-up minimum error message is in Rial",
      "۱۰۰٬۰۰۰ ریال" in open("miniapp_server.py", encoding="utf-8").read(), "")

# --- Unique USDT amount: 4 random digits so one tx hash matches one invoice ---
print("-- Unique USDT amount: 4 random digits, exact verification")
from decimal import Decimal as _Dec
_u1 = bot.unique_usdt_amount(0.5)
_u2 = bot.unique_usdt_amount(0.5)
_u3 = bot.unique_usdt_amount(5.25)
check("unique_usdt_amount appends 4 random digits to the base amount",
      0.500000 < _u1 < 0.510000 and 0.500000 < _u2 < 0.510000 and 5.250000 < _u3 < 5.260000
      and _u1 != _u2, f"{_u1} {_u2} {_u3}")
check("unique USDT amount survives the exact-match arithmetic used by verification",
      all((lambda amt: (lambda m: m * _Dec(str(amt)).as_integer_ratio()[1] == _Dec(str(amt)).as_integer_ratio()[0] * 10**18)(int(_Dec(str(amt)) * 10**18)))(a) for a in (_u1, _u2, _u3)), "")
check("calc_price still returns the plain 2-decimal base (uniqueness is added at invoice creation)",
      (lambda _p: _p["usdt_amount"] is None or round(_p["usdt_amount"], 2) == _p["usdt_amount"])(bot.calc_price(30, 1, env={}, is_renew=False, coupon_pct=0.0, user_id=999)), "")
check("Telegram pay message shows the full 6-decimal USDT amount",
      "{usdt_amt:.6f}" in open("bot.py", encoding="utf-8").read()
      and "{usdt_amt:.2f}" not in open("bot.py", encoding="utf-8").read(), "")
check("MiniApp payment_quote makes the quote amount unique",
      "bot.unique_usdt_amount(max(0.01, round(amount / rate, 2)))" in open("miniapp_server.py", encoding="utf-8").read(), "")
check("Telegram pay handler reuses the invoice's stored unique amount",
      'stored_usdt = inv.get("usdt_amount")' in open("bot.py", encoding="utf-8").read(), "")

# --- daily gift draw (lottery): random regular users win a free config ---
# Pool: regular users only (resellers excluded), real members
# (trial_used), not blocked (left_bot), not a recent winner. Each
# winner gets a panel sub + an approved "gift" order + a QR message.
print("-- run_daily_gift_draw")
(TMP / "settings.json").write_text(json.dumps({
    "gift_enabled": True, "gift_count": 2, "gift_gb": 10, "gift_days": 30,
    "gift_hour": 12, "gift_cooldown_days": 30,
}), encoding="utf-8")
import_fixtures("settings.json")
(TMP / "users.json").write_text(json.dumps({
    "1001": {"username": "alice", "trial_used": True, "balance_toman": 0},
    "1002": {"username": "bob", "trial_used": True, "balance_toman": 0},
    "1003": {"username": "carol", "trial_used": True, "balance_toman": 0},
    "1004": {"username": "dave", "trial_used": True, "balance_toman": 0, "left_bot": True},
    "1005": {"username": "erin", "trial_used": True, "balance_toman": 0, "last_gift_at": now - 5 * 86400},
    "1006": {"username": "frank", "trial_used": False, "balance_toman": 0},
    "1007": {"username": "grace", "trial_used": True, "balance_toman": 0},
}), encoding="utf-8")
import_fixtures("users.json")
(TMP / "resellers.json").write_text(json.dumps({"1003": {"active": True}}), encoding="utf-8")
import_fixtures("resellers.json")
(TMP / "orders.json").write_text("{}", encoding="utf-8")
import_fixtures("orders.json")
_gift_created = []
_gift_sent = []
_gift_qr = []


def _fake_panel_gift(env, path, method="GET", body=None):
    if method == "POST" and path == "/api/user":
        un = (body or {}).get("username", "gift_x")
        _gift_created.append(un)
        return {"username": un, "status": "active",
                "subscription_url": f"/sub/{un}_token",
                "data_limit": (body or {}).get("data_limit", 0),
                "expire": (body or {}).get("expire", 0)}
    if method == "GET" and path.startswith("/api/user/"):
        un = urllib.parse.unquote(path.rsplit("/", 1)[-1])
        return {"username": un, "status": "active",
                "subscription_url": f"/sub/{un}_token",
                "data_limit": 10 * 1024 ** 3, "used_traffic": 0,
                "expire": now + 30 * 86400}
    return {}


_gift_orig_send = bot.send_message
_gift_orig_panel = bot.panel_request
_gift_orig_qr = bot.send_qr_with_sub
bot.send_message = lambda token, chat_id, text, **kw: _gift_sent.append((chat_id, text))
bot.panel_request = _fake_panel_gift
bot.send_qr_with_sub = lambda token, chat_id, sub_url, caption, env, user_id: _gift_qr.append((chat_id, sub_url, caption))
try:
    ok_g, msg_g, winners = bot.run_daily_gift_draw("tok", {"ADMIN_IDS": "111"}, manual=True)
    check("gift draw picks gift_count winners from the eligible pool",
          ok_g and len(winners) == 2 and set(winners) <= {1001, 1002, 1007},
          f"{ok_g} {msg_g} {winners}")
    check("gift draw creates a panel user per winner",
          sorted(_gift_created) == sorted(f"gift_{w}" for w in winners), str(_gift_created))
    gift_orders = [o for o in bot.load_json(TMP / "orders.json").values() if o.get("type") == "gift"]
    check("gift draw records an approved gift order per winner",
          len(gift_orders) == 2 and all(
              o.get("status") == "approved" and o.get("gb") == 10 and o.get("gift_days") == 30
              and o.get("panel_username") == f"gift_{o['user_id']}" and o.get("total_toman") == 0
              for o in gift_orders), str(gift_orders))
    check("gift winners get last_gift_at (cooldown starts)",
          all(int(bot.load_json(TMP / "users.json")[str(w)].get("last_gift_at") or 0) >= now - 60 for w in winners))
    check("gift winners get the QR + sub link message",
          len(_gift_qr) == 2 and {c[0] for c in _gift_qr} == set(winners)
          and all("قرعه‌کشی" in c[2] and "10 گیگابایت" in c[2] and "30 روز" in c[2] for c in _gift_qr),
          str(_gift_qr))
    check("gift draw notifies the admin with the winners",
          any(c[0] == 111 and "قرعه‌کشی" in c[1] and str(winners[0]) in c[1] for c in _gift_sent),
          str(_gift_sent))
    check("gift order shows in the winner's subs list",
          any(s["username"] == f"gift_{winners[0]}" for s in ms._fetch_user_subs_uncached({}, winners[0])),
          str(ms._fetch_user_subs_uncached({}, winners[0])))
    # Second draw: the first winners are in cooldown, only the one
    # remaining eligible user can win now.
    ok_g2, msg_g2, winners2 = bot.run_daily_gift_draw("tok", {"ADMIN_IDS": "111"}, manual=True)
    remaining = ({1001, 1002, 1007} - set(winners))
    check("second draw only picks users not in cooldown",
          ok_g2 and winners2 == sorted(remaining), f"{ok_g2} {msg_g2} {winners2}")
    # Third draw: nobody eligible left.
    ok_g3, msg_g3, winners3 = bot.run_daily_gift_draw("tok", {"ADMIN_IDS": "111"}, manual=True)
    check("draw with no eligible users reports it (no crash, no gift)",
          not ok_g3 and winners3 == [] and "واجد شرایط" in msg_g3, f"{ok_g3} {msg_g3}")
    # Manual draw never touches the automatic day guard.
    check("manual draw does not set last_gift_date",
          bot.load_json(TMP / "meta.json").get("last_gift_date") in (None, ""), "")
    # Automatic draw sets the day guard (once per Tehran day). Make one
    # user eligible again first (clear their cooldown). NOTE: do NOT
    # import_fixtures here — the store already holds the draw results
    # (last_gift_at); re-importing the stale file would clobber them.
    with bot.users_file_lock(bot.USERS_PATH):
        _u = bot.load_json(TMP / "users.json")
        _u["1001"]["last_gift_at"] = 0
        bot.save_json(TMP / "users.json", _u)
    _gift_sent.clear()
    ok_g4, msg_g4, w4 = bot.run_daily_gift_draw("tok", {"ADMIN_IDS": "111"})
    check("automatic draw gifts the eligible user and records last_gift_date",
          ok_g4 and w4 == [1001]
          and bot.load_json(TMP / "meta.json").get("last_gift_date") not in (None, ""),
          f"{ok_g4} {msg_g4} {w4}")
finally:
    bot.send_message = _gift_orig_send
    bot.panel_request = _gift_orig_panel
    bot.send_qr_with_sub = _gift_orig_qr

# --- admins never win the draw ---
# The admin runs the draw; he must never be in the pool himself
# (2026-12-02: the admin won his own manual draw because admins
# were not excluded from the pool).
print("-- admins excluded from the gift pool")
(TMP / "users.json").write_text(json.dumps({
    "111": {"username": "admin", "trial_used": True, "balance_toman": 0},
}), encoding="utf-8")
import_fixtures("users.json")
(TMP / "resellers.json").write_text("{}", encoding="utf-8")
import_fixtures("resellers.json")
(TMP / "orders.json").write_text("{}", encoding="utf-8")
import_fixtures("orders.json")
_gift_sent.clear(); _gift_created.clear(); _gift_qr.clear()
bot.send_message = lambda token, chat_id, text, **kw: _gift_sent.append((chat_id, text))
bot.panel_request = _fake_panel_gift
bot.send_qr_with_sub = lambda token, chat_id, sub_url, caption, env, user_id: _gift_qr.append((chat_id, sub_url, caption))
try:
    ok_a, msg_a, w_a = bot.run_daily_gift_draw("tok", {"ADMIN_IDS": "111"}, manual=True)
    check("an admin alone in the pool means no eligible users",
          not ok_a and w_a == [] and "واجد شرایط" in msg_a, f"{ok_a} {msg_a} {w_a}")
finally:
    bot.send_message = _gift_orig_send
    bot.panel_request = _gift_orig_panel
    bot.send_qr_with_sub = _gift_orig_qr

# --- gift winners list (home tab): who won, what, when ---
print("-- _recent_gift_winners")
(TMP / "orders.json").write_text(json.dumps({
    "G1": {"id": "G1", "user_id": 1001, "username": "alice", "type": "gift",
           "gb": 10, "gift_days": 30, "status": "approved",
           "panel_username": "gift_1001", "created_at": now - 86400},
    "G2": {"id": "G2", "user_id": 1002, "username": "bob", "type": "gift",
           "gb": 20, "gift_days": 7, "status": "approved",
           "panel_username": "gift_1002", "created_at": now - 3600},
    "G3": {"id": "G3", "user_id": 1007, "username": "", "type": "gift",
           "gb": 5, "gift_days": 14, "status": "approved",
           "panel_username": "gift_1007", "created_at": now - 7200},
    "B9": {"id": "B9", "user_id": 1001, "username": "alice", "type": "buy",
           "gb": 30, "months": 1, "status": "approved",
           "panel_username": "u_buy9", "created_at": now - 100},
}), encoding="utf-8")
import_fixtures("orders.json")
(TMP / "users.json").write_text(json.dumps({
    "1001": {"username": "alice", "first_name": "Alice", "trial_used": True},
    "1002": {"username": "bob", "first_name": "Bob", "trial_used": True},
    "1007": {"username": "", "first_name": "Grace", "trial_used": True},
}), encoding="utf-8")
import_fixtures("users.json")
_wins = ms._recent_gift_winners({})
check("winners list has only approved gift orders, newest first",
      [w["user_id"] for w in _wins] == [1002, 1007, 1001], str(_wins))
check("winners show the prize (GB/days) and a Jalali date",
      _wins[0]["gb"] == 20 and _wins[0]["days"] == 7
      and _wins[0]["time_text"] == ms.fmt_ts(now - 3600), str(_wins[0]))
check("winner with a username shows @username",
      _wins[0]["name"] == "@bob" and _wins[2]["name"] == "@alice", str(_wins))
check("winner without a username falls back to first name",
      _wins[1]["name"] == "Grace", str(_wins[1]))
check("winners list is capped at 10",
      len(ms._recent_gift_winners({}, limit=2)) == 2, "")

# --- gift subs NEVER get the renew discount ---
# owns_subscription only counts buy/reseller_buy/trial orders, so a
# gift sub renews at full price — even after it has already been
# renewed once (count_sub_renewals >= 1 must not rescue it).
print("-- gift sub gets no renew discount")
(TMP / "orders.json").write_text(json.dumps({
    "G1": {"id": "G1", "user_id": 1001, "username": "alice", "type": "gift",
           "gb": 10, "gift_days": 30, "status": "approved",
           "panel_username": "gift_1001", "created_at": now - 86400},
    "R1": {"id": "R1", "user_id": 1001, "username": "alice", "type": "renew",
           "gb": 10, "months": 1, "status": "approved",
           "target_username": "gift_1001", "panel_username": "gift_1001",
           "created_at": now - 3600},
}), encoding="utf-8")
import_fixtures("orders.json")
(TMP / "settings.json").write_text(json.dumps({
    "base_price_per_gb": 15000, "renew_discount_pct": 10.0,
    "global_discount_pct": 0.0,
}), encoding="utf-8")
import_fixtures("settings.json")
_gift_orders = bot.load_json(TMP / "orders.json")
check("a gift sub is not owned (owns_subscription excludes gift)",
      not bot.owns_subscription(_gift_orders, 1001, "gift_1001"), "")
check("a gift sub renewed once still counts its renewal (count is real)",
      bot.count_sub_renewals(_gift_orders, 1001, "gift_1001") == 1, "")
_p = bot.calc_price(10, 1, env={}, is_renew=True, coupon_pct=0.0,
                   user_id=1001, renew_username="gift_1001")
check("gift sub renewal gets NO renew discount (full price)",
      _p["discount_pct"] == 0 and _p["total_toman"] == 150000, str(_p))
# Control: the same user renewing a bought sub DOES get the discount.
(TMP / "orders.json").write_text(json.dumps({
    "B1": {"id": "B1", "user_id": 1001, "username": "alice", "type": "buy",
           "gb": 10, "months": 1, "status": "approved",
           "panel_username": "u_buy1", "created_at": now - 86400},
    "R2": {"id": "R2", "user_id": 1001, "username": "alice", "type": "renew",
           "gb": 10, "months": 1, "status": "approved",
           "target_username": "u_buy1", "panel_username": "u_buy1",
           "created_at": now - 3600},
}), encoding="utf-8")
import_fixtures("orders.json")
_p2 = bot.calc_price(10, 1, env={}, is_renew=True, coupon_pct=0.0,
                    user_id=1001, renew_username="u_buy1")
check("bought sub second renewal DOES get the discount (control)",
      _p2["discount_pct"] == 10 and _p2["total_toman"] == 135000, str(_p2))

# --- Chat parity: the 11 remaining MiniApp gaps, now in the chat bot ---
# Helpers for driving the chat handlers directly (no Telegram needed).
print("-- chat parity: G2 custom days / G3 tickets / G4 winners / G5 trial state / G6 order search / G7 banner / AG1-AG5 admin")
def _cb(uid, data, msg_id=7):
    return {"id": "cb-test", "from": {"id": uid, "username": "tester"}, "data": data,
            "message": {"chat": {"id": uid}, "message_id": msg_id}}
def _msg(uid, text):
    return {"chat": {"id": uid}, "from": {"id": uid, "username": "tester"}, "text": text}
_parity_sent = []
_parity_edits = []
_parity_orig_send = bot.send_message
_parity_orig_edit = bot.edit_message
_parity_orig_tg = bot.tg_api
bot.send_message = lambda token, chat_id, text, **kw: _parity_sent.append((chat_id, text, kw))
bot.edit_message = lambda token, chat_id, msg_id, text, **kw: _parity_edits.append((chat_id, msg_id, text, kw))
bot.tg_api = lambda token, method, payload=None, timeout=35: {"ok": True}
_ADMIN_ENV = {"ADMIN_IDS": "111"}

# G2: custom days — pure conversion + end-to-end through the chat step.
check("custom days: 45 -> 1.5 months", bot.custom_duration_months(45) == 1.5)
check("custom days: 720 -> 24 months", bot.custom_duration_months(720) == 24.0)
check("custom days: 30 stays 30 months (backward compat)", bot.custom_duration_months(30) == 30.0)
check("custom days: 2 stays 2 months", bot.custom_duration_months(2) == 2.0)
try:
    bot.custom_duration_months(0)
    _g2_bad = False
except ValueError:
    _g2_bad = True
check("custom days: 0 raises ValueError", _g2_bad)
(TMP / "users.json").write_text(json.dumps({
    "999": {"username": "tester", "trial_used": True, "balance_toman": 1000000},
    "111": {"username": "admin", "trial_used": True, "balance_toman": 0},
}), encoding="utf-8")
import_fixtures("users.json")
(TMP / "invoices.json").write_text("{}", encoding="utf-8")
import_fixtures("invoices.json")
_parity_sent.clear()
bot.user_states[999] = {"step": "await_custom_month", "gb": 30, "target_username": ""}
bot.handle_text("<redacted>", {}, _msg(999, "45"))
_g2_invs = [i for i in bot.load_json(TMP / "invoices.json").values() if i.get("gb") == 30]
check("chat custom days: typing 45 creates a 1.5-month invoice",
      len(_g2_invs) == 1 and _g2_invs[0].get("months") == 1.5, str(_g2_invs))
bot.user_states[999] = {"step": "await_custom_month", "gb": 30, "target_username": ""}
bot.handle_text("<redacted>", {}, _msg(999, "2"))
_g2_invs2 = [i for i in bot.load_json(TMP / "invoices.json").values() if i.get("gb") == 30 and i.get("months") == 2]
check("chat custom months: typing 2 still means 2 months", len(_g2_invs2) == 1, "")
bot.user_states[999] = {"step": "await_custom_month", "gb": 30, "target_username": ""}
_n_before = len(bot.load_json(TMP / "invoices.json"))
bot.handle_text("<redacted>", {}, _msg(999, "800"))
check("chat custom days: 800 is rejected with an error, no invoice",
      len(bot.load_json(TMP / "invoices.json")) == _n_before
      and any("۱ تا ۳۶" in t for _, t, _ in _parity_sent), str(_parity_sent[-1:]))

# G3: ticket list + thread + user close/reopen.
(TMP / "tickets.json").write_text(json.dumps({
    "TAAA": {"id": "TAAA", "user_id": 999, "username": "tester", "subject": "مشکل ورود",
             "status": "answered", "created_at": now - 7200, "updated_at": now - 3600,
             "messages": [{"sender": "user", "text": "سلام", "ts": now - 7200},
                          {"sender": "admin", "text": "درود", "ts": now - 3600}]},
    "TBBB": {"id": "TBBB", "user_id": 999, "username": "tester", "subject": "سوال پرداخت",
             "status": "closed", "created_at": now - 86400, "updated_at": now - 80000,
             "messages": [{"sender": "user", "text": "چطور پرداخت کنم؟", "ts": now - 86400}]},
    "TCCC": {"id": "TCCC", "user_id": 555, "username": "other", "subject": "مال دیگری",
             "status": "waiting_admin", "created_at": now - 100, "updated_at": now - 100,
             "messages": [{"sender": "user", "text": "x", "ts": now - 100}]},
}), encoding="utf-8")
import_fixtures("tickets.json")
_parity_edits.clear()
bot.handle_callback("<redacted>", {}, _cb(999, "my_tickets"))
check("ticket list shows the user's own tickets (not others')",
      len(_parity_edits) == 1 and "usr_tk_view:TAAA" in str(_parity_edits[0][3])
      and "usr_tk_view:TBBB" in str(_parity_edits[0][3])
      and "usr_tk_view:TCCC" not in str(_parity_edits[0][3]), str(_parity_edits[0][3] if _parity_edits else ""))
_parity_edits.clear()
bot.handle_callback("<redacted>", {}, _cb(999, "usr_tk_view:TAAA"))
check("ticket thread shows subject, status and both messages",
      len(_parity_edits) == 1 and "مشکل ورود" in _parity_edits[0][2]
      and "سلام" in _parity_edits[0][2] and "درود" in _parity_edits[0][2]
      and "usr_tk_close:TAAA" in str(_parity_edits[0][3]), str(_parity_edits[0][2][:300] if _parity_edits else ""))
bot.handle_callback("<redacted>", {}, _cb(999, "usr_tk_close:TAAA"))
check("user can close their own ticket",
      bot.load_json(TMP / "tickets.json")["TAAA"]["status"] == "closed", "")
bot.handle_callback("<redacted>", {}, _cb(999, "usr_tk_reopen:TBBB"))
check("user can reopen their own closed ticket",
      bot.load_json(TMP / "tickets.json")["TBBB"]["status"] == "waiting_admin", "")
bot.handle_callback("<redacted>", {}, _cb(999, "usr_tk_close:TCCC"))
check("user cannot close someone else's ticket",
      bot.load_json(TMP / "tickets.json")["TCCC"]["status"] == "waiting_admin", "")
_txt, _kb = bot.render_user_ticket_thread(bot.load_json(TMP / "tickets.json")["TAAA"])
check("closed ticket thread offers reopen (not close)",
      "usr_tk_reopen:TAAA" in str(_kb) and "usr_tk_close:TAAA" not in str(_kb), str(_kb))

# G4: gift winners list in chat.
(TMP / "orders.json").write_text(json.dumps({
    "G1": {"id": "G1", "user_id": 1001, "username": "alice", "type": "gift",
           "gb": 10, "gift_days": 30, "status": "approved",
           "panel_username": "gift_1001", "created_at": now - 86400},
    "G2": {"id": "G2", "user_id": 1002, "username": "bob", "type": "gift",
           "gb": 20, "gift_days": 7, "status": "approved",
           "panel_username": "gift_1002", "created_at": now - 3600},
    "B9": {"id": "B9", "user_id": 1001, "username": "alice", "type": "buy",
           "gb": 30, "months": 1, "status": "approved",
           "panel_username": "u_buy9", "created_at": now - 100},
}), encoding="utf-8")
import_fixtures("orders.json")
(TMP / "users.json").write_text(json.dumps({
    "1001": {"username": "alice", "first_name": "Alice", "trial_used": True},
    "1002": {"username": "bob", "first_name": "Bob", "trial_used": True},
    "999": {"username": "tester", "trial_used": True, "balance_toman": 1000000},
    "111": {"username": "admin", "trial_used": True, "balance_toman": 0},
}), encoding="utf-8")
import_fixtures("users.json")
_wtxt = bot.gift_winners_text({})
check("chat winners list shows gift winners newest first with prize",
      "@bob" in _wtxt and "@alice" in _wtxt and "20 گیگ" in _wtxt and "7 روز" in _wtxt
      and _wtxt.index("@bob") < _wtxt.index("@alice") and "u_buy9" not in _wtxt, _wtxt)
(TMP / "orders.json").write_text("{}", encoding="utf-8")
import_fixtures("orders.json")
check("chat winners list is empty before the first draw",
      "هنوز قرعه‌کشی انجام نشده" in bot.gift_winners_text({}), bot.gift_winners_text({}))
bot.set_user_menu_mode(999, "reply")
try:
    _mk = bot.main_keyboard(999, {})
    check("chat main menu has a winners button for the admin only (not regular users)",
          not any(bot.BTN_WINNERS == b.get("text") for row in _mk.get("keyboard", []) for b in row)
          and any(bot.BTN_WINNERS == b.get("text") for row in bot.main_keyboard(111, _ADMIN_ENV).get("keyboard", []) for b in row), str(_mk))
finally:
    bot.set_user_menu_mode(999, "inline")
_ikb = bot.build_home_inline_keyboard(999, {})
check("chat inline home keyboard has a winners button for the admin only (home:winners)",
      not any(b.get("callback_data") == "home:winners" for row in _ikb.get("inline_keyboard", []) for b in row)
      and any(b.get("callback_data") == "home:winners" for row in bot.build_home_inline_keyboard(111, _ADMIN_ENV).get("inline_keyboard", []) for b in row), str(_ikb))

# G5: trial button state in the chat menu.
(TMP / "settings.json").write_text(json.dumps({
    "trial_enabled": False, "trial_cooldown_days": 7,
}), encoding="utf-8")
import_fixtures("settings.json")
check("trial button shows disabled when trials are off",
      "غیرفعال است" in bot.trial_button_label(999, {}), bot.trial_button_label(999, {}))
(TMP / "settings.json").write_text(json.dumps({
    "trial_enabled": True, "trial_cooldown_days": 7,
}), encoding="utf-8")
import_fixtures("settings.json")
(TMP / "users.json").write_text(json.dumps({
    "999": {"username": "tester", "trial_used": True, "last_trial_at": now - 2 * 86400, "balance_toman": 1000000},
}), encoding="utf-8")
import_fixtures("users.json")
check("trial button shows remaining days in cooldown",
      "۵ روز دیگر" in bot.trial_button_label(999, {}) or "5 روز دیگر" in bot.trial_button_label(999, {}),
      bot.trial_button_label(999, {}))
(TMP / "users.json").write_text(json.dumps({
    "999": {"username": "tester", "trial_used": True, "last_trial_at": now - 8 * 86400, "balance_toman": 1000000},
}), encoding="utf-8")
import_fixtures("users.json")
check("trial button is plain when a trial is available",
      bot.trial_button_label(999, {}) == bot.BTN_TRIAL, bot.trial_button_label(999, {}))

# G6: order-history search.
_o1 = {"id": "A111", "user_id": 999, "type": "buy", "gb": 30, "months": 1, "total_toman": 450000,
       "panel_username": "u_vip", "status": "approved", "created_at": now - 100}
_o2 = {"id": "B222", "user_id": 999, "type": "topup", "gb": 0, "months": 0, "total_toman": 200000,
       "panel_username": "", "status": "approved", "created_at": now - 200}
check("order search matches by order code",
      bot.order_search_matches(_o1, "a111") and not bot.order_search_matches(_o2, "a111"), "")
check("order search matches by sub name",
      bot.order_search_matches(_o1, "u_vip") and not bot.order_search_matches(_o2, "u_vip"), "")
check("order search matches by amount in Toman and in Rial",
      bot.order_search_matches(_o1, "450000") and bot.order_search_matches(_o1, "4500000")
      and not bot.order_search_matches(_o1, "200000"), "")
(TMP / "orders.json").write_text(json.dumps({"A111": _o1, "B222": _o2}), encoding="utf-8")
import_fixtures("orders.json")
_parity_sent.clear()
bot.user_states[999] = {"step": "await_order_search"}
bot.handle_text("<redacted>", {}, _msg(999, "u_vip"))
check("chat order search replies with only the matching order",
      len(_parity_sent) == 1 and "#A111" in _parity_sent[0][1] and "#B222" not in _parity_sent[0][1],
      str(_parity_sent[0][1][:300] if _parity_sent else ""))

# G7: admin notice banner in the chat menu text.
(TMP / "settings.json").write_text(json.dumps({"notice_banner": "تخفیف ویژه این هفته!"}), encoding="utf-8")
import_fixtures("settings.json")
check("chat menu text shows the admin notice banner when set",
      "تخفیف ویژه این هفته!" in bot.home_menu_text(999, {}), bot.home_menu_text(999, {}))
(TMP / "settings.json").write_text(json.dumps({"notice_banner": "-"}), encoding="utf-8")
import_fixtures("settings.json")
check("chat menu text hides the banner when it is '-'",
      "اطلاعیه" not in bot.home_menu_text(999, {}), bot.home_menu_text(999, {}))

# AG1: open quotes list + cancel for the admin.
(TMP / "invoices.json").write_text(json.dumps({
    "Q1": {"user_id": 999, "kind": "buy", "method": "card", "gb": 30, "months": 1,
           "total_toman": 450000, "card_toman": 450000, "ts": now - 3600},
    "Q2": {"user_id": 999, "kind": "topup", "method": "usdt", "total_toman": 200000,
           "ts": now - 7200, "paid": True},
    "Q3": {"user_id": 555, "kind": "buy", "method": "card", "gb": 10, "months": 1,
           "total_toman": 150000, "card_toman": 150000, "ts": now - 90000},
}), encoding="utf-8")
import_fixtures("invoices.json")
_oq = bot._open_quotes()
check("chat open quotes lists only unpaid quotes inside 24h",
      [q["quote_id"] for q in _oq] == ["Q1"], str(_oq))
_parity_edits.clear(); _parity_sent.clear()
bot.handle_callback("<redacted>", _ADMIN_ENV, _cb(111, "adm_open_quotes"))
check("admin open-quotes list shows the quote with a cancel button",
      len(_parity_edits) == 1 and "Q1" in _parity_edits[0][2]
      and "adm_quote_cancel:Q1" in str(_parity_edits[0][3]), str(_parity_edits[0][2][:300] if _parity_edits else ""))
bot.handle_callback("<redacted>", _ADMIN_ENV, _cb(111, "adm_quote_cancel:Q1"))
check("admin cancelling an open quote marks it cancelled",
      bot.load_json(TMP / "invoices.json")["Q1"].get("cancelled") is True, "")
check("admin cancelling an open quote notifies its owner",
      any(cid == 999 and "لغو شد" in t for cid, t, _ in _parity_sent), str(_parity_sent))

# AG2: pending orders list for the admin.
(TMP / "orders.json").write_text(json.dumps({
    "P1": {"id": "P1", "user_id": 999, "type": "buy", "gb": 30, "months": 1,
           "total_toman": 450000, "pay_method": "card", "status": "pending", "created_at": now - 600},
    "P2": {"id": "P2", "user_id": 999, "type": "topup", "gb": 0, "months": 0,
           "total_toman": 200000, "pay_method": "card", "status": "pending", "created_at": now - 300},
    "A1": {"id": "A1", "user_id": 999, "type": "buy", "gb": 10, "months": 1,
           "total_toman": 150000, "pay_method": "card", "status": "approved", "created_at": now - 100},
}), encoding="utf-8")
import_fixtures("orders.json")
_parity_edits.clear()
bot.handle_callback("<redacted>", _ADMIN_ENV, _cb(111, "adm_pending_orders"))
check("admin pending-orders list shows pending only, with approve/reject/cancel",
      len(_parity_edits) == 1 and "P1" in _parity_edits[0][2] and "P2" in _parity_edits[0][2]
      and "A1" not in _parity_edits[0][2]
      and "adm_ok:P1" in str(_parity_edits[0][3]) and "adm_no:P1" in str(_parity_edits[0][3])
      and "adm_cancel:P1" in str(_parity_edits[0][3]), str(_parity_edits[0][2][:300] if _parity_edits else ""))

# AG3: on-demand revert of an approved order.
_parity_sent.clear()
bot.user_states[111] = {"step": "await_revert_order"}
bot.handle_text("<redacted>", _ADMIN_ENV, _msg(111, "NOPE123"))
check("revert search reports an unknown order code",
      any("پیدا نشد" in t for _, t, _ in _parity_sent), str(_parity_sent))
(TMP / "orders.json").write_text(json.dumps({
    "R1": {"id": "R1", "user_id": 999, "type": "buy", "gb": 30, "months": 1,
           "total_toman": 450000, "pay_method": "card", "status": "approved",
           "panel_username": "u_vip", "created_at": now - 3600},
    "R2": {"id": "R2", "user_id": 999, "type": "buy", "gb": 10, "months": 1,
           "total_toman": 150000, "pay_method": "card", "status": "pending", "created_at": now - 100},
}), encoding="utf-8")
import_fixtures("orders.json")
_parity_sent.clear()
bot.user_states[111] = {"step": "await_revert_order"}
bot.handle_text("<redacted>", _ADMIN_ENV, _msg(111, "R2"))
check("revert search refuses a non-approved order",
      any("فقط سفارش تاییدشده" in t for _, t, _ in _parity_sent), str(_parity_sent))
_parity_sent.clear()
bot.user_states[111] = {"step": "await_revert_order"}
bot.handle_text("<redacted>", _ADMIN_ENV, _msg(111, "R1"))
check("revert search shows the approved order with a confirm button",
      len(_parity_sent) == 1 and "R1" in _parity_sent[0][1]
      and "adm_revert_confirm:R1" in str(_parity_sent[0][2]), str(_parity_sent))
_orig_revert = bot.revert_approved_order
bot.revert_approved_order = lambda env, oid, token="", **kw: (True, "برگشت انجام شد")
_parity_edits.clear()
try:
    bot.handle_callback("<redacted>", _ADMIN_ENV, _cb(111, "adm_revert_confirm:R1"))
finally:
    bot.revert_approved_order = _orig_revert
check("revert confirm runs revert_approved_order and reports success",
      len(_parity_edits) == 1 and "برگشت خورد" in _parity_edits[0][2], str(_parity_edits[0][2][:200] if _parity_edits else ""))

# AG4: admin activity log (manual wallet top-ups per admin).
(TMP / "orders.json").write_text(json.dumps({
    "M1": {"id": "M1", "user_id": 999, "type": "topup", "total_toman": 500000,
           "pay_method": "admin_manual", "status": "approved", "admin_id": 111, "created_at": now - 3600},
    "M2": {"id": "M2", "user_id": 999, "type": "topup", "total_toman": 100000,
           "pay_method": "admin_miniapp", "status": "approved", "admin_id": 111, "created_at": now - 1800},
    "N1": {"id": "N1", "user_id": 999, "type": "topup", "total_toman": 700000,
           "pay_method": "card", "status": "approved", "created_at": now - 100},
}), encoding="utf-8")
import_fixtures("orders.json")
_parity_edits.clear()
bot.handle_callback("<redacted>", _ADMIN_ENV, _cb(111, "adm_activity"))
check("admin activity log lists manual top-ups per admin (not card top-ups)",
      len(_parity_edits) == 1 and "M1" in _parity_edits[0][2] and "M2" in _parity_edits[0][2]
      and "N1" not in _parity_edits[0][2] and "111" in _parity_edits[0][2],
      str(_parity_edits[0][2][:300] if _parity_edits else ""))

# AG5: sales-ledger filters / search / pagination.
(TMP / "ledger.json").write_text(json.dumps({
    "sales_111": [
        {"ts": now - 5000, "delta": 450000, "balance": 450000, "note": "فروش مستقیم #A1 (u_vip)"},
        {"ts": now - 4000, "delta": 500000, "balance": 950000, "note": "شارژ دستی ادمین 111 برای 999"},
        {"ts": now - 3000, "delta": -450000, "balance": 500000, "note": "بازگردانی شارژ #A1"},
        {"ts": now - 2000, "delta": -200000, "balance": 300000, "note": "کسر فیش جعلی #B2"},
        {"ts": now - 1000, "delta": 150000, "balance": 450000, "note": "فروش مستقیم #A2 (u2)"},
    ],
}), encoding="utf-8")
import_fixtures("ledger.json")
check("sales entry kind classifies sale/topup/refund/deduct/other like the MiniApp",
      bot.sales_entry_kind("فروش مستقیم #A1") == "sale"
      and bot.sales_entry_kind("شارژ دستی ادمین 111 برای 999") == "topup"
      and bot.sales_entry_kind("بازگردانی شارژ #A1") == "refund"
      and bot.sales_entry_kind("کسر فیش جعلی #B2") == "deduct"
      and bot.sales_entry_kind("تراکنش کیف پول") == "other", "")
_parity_sent.clear()
bot.user_states[111] = {"sales_filter": "sale", "sales_query": "", "sales_page": 0}
bot._render_sales_ledger("<redacted>", 111, _ADMIN_ENV, 111)
check("sales ledger filter 'sale' shows only direct sales",
      len(_parity_sent) == 1 and "#A1" in _parity_sent[0][1]
      and "#A2" in _parity_sent[0][1]
      and "شارژ دستی" not in _parity_sent[0][1] and "بازگردانی" not in _parity_sent[0][1]
      and "کسر فیش" not in _parity_sent[0][1], str(_parity_sent[0][1][:300] if _parity_sent else ""))
_parity_sent.clear()
bot.user_states[111] = {"sales_filter": "all", "sales_query": "جعلی", "sales_page": 0}
bot._render_sales_ledger("<redacted>", 111, _ADMIN_ENV, 111)
check("sales ledger search matches the note text",
      len(_parity_sent) == 1 and "#B2" in _parity_sent[0][1]
      and "#A1" not in _parity_sent[0][1], str(_parity_sent[0][1][:300] if _parity_sent else ""))
# Pagination: 12 sale entries, 10 per page. The ledger stores entries
# chronologically (oldest first), so the fixture is oldest-first too.
(TMP / "ledger.json").write_text(json.dumps({
    "sales_111": [
        {"ts": now - (11 - i) * 100, "delta": 10000 + i, "balance": 100000 + i,
         "note": f"فروش مستقیم #S{i:02d} (u{i})"}
        for i in range(12)
    ],
}), encoding="utf-8")
import_fixtures("ledger.json")
_parity_sent.clear()
bot.user_states[111] = {"sales_filter": "all", "sales_query": "", "sales_page": 0}
bot._render_sales_ledger("<redacted>", 111, _ADMIN_ENV, 111)
check("sales ledger page 0 shows the newest 10 of 12 entries",
      len(_parity_sent) == 1 and "#S11" in _parity_sent[0][1] and "#S02" in _parity_sent[0][1]
      and "#S01" not in _parity_sent[0][1] and "#S00" not in _parity_sent[0][1]
      and "صفحه 1 از 2" in _parity_sent[0][1],
      str(_parity_sent[0][1][:300] if _parity_sent else ""))
_parity_sent.clear()
bot.user_states[111] = {"sales_filter": "all", "sales_query": "", "sales_page": 1}
bot._render_sales_ledger("<redacted>", 111, _ADMIN_ENV, 111)
check("sales ledger page 1 shows the remaining 2 entries",
      len(_parity_sent) == 1 and "#S01" in _parity_sent[0][1] and "#S00" in _parity_sent[0][1]
      and "#S11" not in _parity_sent[0][1] and "صفحه 2 از 2" in _parity_sent[0][1],
      str(_parity_sent[0][1][:300] if _parity_sent else ""))

# --- Winners list is admin-only (chat + MiniApp) ---
# Reverses the earlier "show to all members" decision: only the admin of
# THIS bot (mother admin, or a tenant owner on their own bot) sees the
# winners — and only this bot's own winners, from this bot's gift orders.
print("-- winners list: admin-only, each admin sees only this bot's winners")
bot.set_user_menu_mode(999, "reply")
try:
    check("regular user gets no winners button in the reply menu",
          not any(bot.BTN_WINNERS == b.get("text") for row in bot.main_keyboard(999, {}).get("keyboard", []) for b in row),
          str(bot.main_keyboard(999, {})))
    check("admin gets the winners button in the reply menu",
          any(bot.BTN_WINNERS == b.get("text") for row in bot.main_keyboard(111, _ADMIN_ENV).get("keyboard", []) for b in row),
          str(bot.main_keyboard(111, _ADMIN_ENV)))
finally:
    bot.set_user_menu_mode(999, "inline")
check("regular user gets no winners button in the inline home keyboard",
      not any(b.get("callback_data") == "home:winners" for row in bot.build_home_inline_keyboard(999, {}).get("inline_keyboard", []) for b in row),
      str(bot.build_home_inline_keyboard(999, {})))
check("admin gets the winners button in the inline home keyboard",
      any(b.get("callback_data") == "home:winners" for row in bot.build_home_inline_keyboard(111, _ADMIN_ENV).get("inline_keyboard", []) for b in row),
      str(bot.build_home_inline_keyboard(111, _ADMIN_ENV)))
# The callback and the text handler both refuse a non-admin (no list).
(TMP / "orders.json").write_text(json.dumps({
    "G1": {"id": "G1", "user_id": 1001, "username": "alice", "type": "gift",
           "gb": 10, "gift_days": 30, "status": "approved",
           "panel_username": "gift_1001", "created_at": now - 86400},
    "G2": {"id": "G2", "user_id": 1002, "username": "bob", "type": "gift",
           "gb": 20, "gift_days": 7, "status": "approved",
           "panel_username": "gift_1002", "created_at": now - 3600},
}), encoding="utf-8")
import_fixtures("orders.json")
(TMP / "users.json").write_text(json.dumps({
    "1001": {"username": "alice", "first_name": "Alice", "trial_used": True},
    "1002": {"username": "bob", "first_name": "Bob", "trial_used": True},
    "999": {"username": "tester", "trial_used": True, "balance_toman": 1000000},
    "111": {"username": "admin", "trial_used": True, "balance_toman": 0},
}), encoding="utf-8")
import_fixtures("users.json")
_tg_calls = []
_parity_tg_backup = bot.tg_api
bot.tg_api = lambda token, method, payload=None, timeout=35: _tg_calls.append((method, payload or {})) or {"ok": True}
_parity_sent.clear()
bot.handle_callback("<redacted>", {}, _cb(999, "home:winners"))
check("winners callback refuses a non-admin with an alert (no list sent)",
      len(_parity_sent) == 0
      and any(m == "answerCallbackQuery" and p.get("show_alert") and "دسترسی ندارید" in str(p.get("text") or "")
              for m, p in _tg_calls),
      str(_tg_calls))
bot.tg_api = _parity_tg_backup
_parity_sent.clear()
bot.handle_text("<redacted>", {}, _msg(999, bot.BTN_WINNERS))
check("winners text handler refuses a non-admin (no list sent)",
      len(_parity_sent) == 1 and "دسترسی ندارید" in _parity_sent[0][1]
      and "@bob" not in _parity_sent[0][1], str(_parity_sent))
_parity_sent.clear()
bot.handle_text("<redacted>", _ADMIN_ENV, _msg(111, bot.BTN_WINNERS))
check("winners text handler shows the list to the admin",
      len(_parity_sent) == 1 and "@bob" in _parity_sent[0][1] and "@alice" in _parity_sent[0][1],
      str(_parity_sent))
# The MiniApp bootstrap omits gift_winners for a regular user and
# includes this bot's winners for the admin.
_stale_panel2 = bot.panel_request
bot.panel_request = lambda *a, **k: {"status": "ok", "users": []}
try:
    _bst, _body = _bootstrap_as(999)
    check("bootstrap omits gift_winners for a regular user",
          _bst == 200 and _body.get("gift_winners") == [], f"{_bst} {_body.get('gift_winners')}")
    _bst, _body = _bootstrap_as(111)
    _bw = _body.get("gift_winners") or []
    check("bootstrap includes this bot's winners for the admin",
          _bst == 200 and len(_bw) == 2 and _bw[0].get("name") == "@bob",
          f"{_bst} {_bw}")
finally:
    bot.panel_request = _stale_panel2
check("MiniApp winners card renders only for an admin (frontend gate)",
      "state.user.is_admin" in webapp.read_text(encoding="utf-8")
      and "giftWinners" in webapp.read_text(encoding="utf-8"))

# --- Coupons: single-use stays; external-sub renewals CAN use a coupon ---
# The user corrected the requirement: a coupon is NOT reusable by the same
# user (unless the coupon was defined that way — and there is no such
# per-user field; max_uses counts distinct users only). What must work is
# an EXTERNAL-sub renewal (a sub from outside this bot, renewed by link)
# using a coupon the user has never spent. Repro verified all paths
# (MiniApp calc/buy_wallet/payment_quote/submit_receipt + chat invoice)
# apply the coupon for a fresh user; the only blocker is the single-use
# rule itself, which stays.
print("-- coupons: single-use intact; external-sub renewal uses a fresh coupon")
(TMP / "coupons.json").write_text(json.dumps({
    "SAVE20": {"pct": 20.0, "active": True, "used_by": [1001]},
    "ONCE1": {"pct": 10.0, "active": True, "used_by": [1001], "max_uses": 1},
    "PERSONAL": {"pct": 15.0, "active": True, "used_by": [], "owner_uid": 1001},
    "FRESH20": {"pct": 20.0, "active": True, "used_by": [], "max_uses": 100},
}), encoding="utf-8")
import_fixtures("coupons.json")
ok_b, err_b, pct_b = bot.validate_coupon("SAVE20", 1001)
check("coupon: second use for a BUY is still rejected",
      not ok_b and "قبلاً" in err_b, f"{ok_b} {err_b}")
ok_r, err_r, _ = bot.validate_coupon("SAVE20", 1001)
check("coupon: second use for a RENEWAL is also still rejected (single-use)",
      not ok_r and "قبلاً" in err_r, f"{ok_r} {err_r}")
check("coupon: a fresh user can still use the code for a buy",
      bot.validate_coupon("SAVE20", 1002)[0], "")
ok_m, err_m, _ = bot.validate_coupon("ONCE1", 1002)
check("coupon: max_uses still blocks a NEW user when the code is at capacity",
      not ok_m and "ظرفیت" in err_m, f"{ok_m} {err_m}")
ok_p, err_p, _ = bot.validate_coupon("PERSONAL", 1002)
check("coupon: owner_uid still blocks someone else",
      not ok_p and "اختصاصی" in err_p, f"{ok_p} {err_p}")
check("coupon: owner_uid allows the owner's use",
      bot.validate_coupon("PERSONAL", 1001)[0], "")
check("coupon: reserve rejects a second use (buy or renewal)",
      not bot.reserve_coupon("SAVE20", 1001, "ref-buy-1", 20.0), "")
check("coupon: validate_coupon has NO is_renew parameter (reuse was reverted)",
      "is_renew" not in str(bot.validate_coupon.__code__.co_varnames), "")
check("coupon: reserve_coupon has NO is_renew parameter (reuse was reverted)",
      "is_renew" not in str(bot.reserve_coupon.__code__.co_varnames), "")
# The renewal price still stacks coupon + renew discount (control: a
# bought sub renewed once, 30 GB / 1m, base 15,000/GB = 450,000 T).
(TMP / "orders.json").write_text(json.dumps({
    "B1": {"id": "B1", "user_id": 1001, "username": "alice", "type": "buy",
           "gb": 30, "months": 1, "status": "approved",
           "panel_username": "u_buy1", "created_at": now - 86400},
    "R2": {"id": "R2", "user_id": 1001, "username": "alice", "type": "renew",
           "gb": 30, "months": 1, "status": "approved",
           "target_username": "u_buy1", "panel_username": "u_buy1",
           "created_at": now - 3600},
}), encoding="utf-8")
import_fixtures("orders.json")
(TMP / "settings.json").write_text(json.dumps({
    "base_price_per_gb": 15000, "renew_discount_pct": 10.0,
    "global_discount_pct": 0.0,
}), encoding="utf-8")
import_fixtures("settings.json")
_p3 = bot.calc_price(30, 1, env={}, is_renew=True, coupon_pct=20.0,
                    user_id=1001, renew_username="u_buy1")
check("coupon: renewal price stacks 20% coupon + 10% renew discount (450,000 -> 315,000 T)",
      _p3["total_toman"] == 315000 and _p3["discount_pct"] == 10 and _p3["coupon_pct"] == 20.0,
      str(_p3))
# External-sub renewal: the user owns NO order for the sub in this bot,
# so no renew discount — but a FRESH coupon applies (450,000 -> 360,000 T).
_p4 = bot.calc_price(30, 1, env={}, is_renew=True, coupon_pct=20.0,
                    user_id=1002, renew_username="ext_user")
check("coupon: external-sub renewal gets the coupon but no renew discount (450,000 -> 360,000 T)",
      _p4["total_toman"] == 360000 and _p4["discount_pct"] == 0 and _p4["coupon_pct"] == 20.0,
      str(_p4))
check("coupon: a fresh user CAN use a fresh code for an external-sub renewal",
      bot.validate_coupon("FRESH20", 1002)[0], "")
# MiniApp calc for the external renewal by link applies the coupon too.
_orig_pr = bot.panel_request
bot.panel_request = lambda e, path, method="GET", body=None: {
    "username": "ext_user", "status": "active", "data_limit": 50 * 1024**3,
    "used_traffic": 10 * 1024**3, "expire": now + 20 * 86400,
    "subscription_url": "https://panel.example/sub/ext_user"}
_st, _r = post_as("/vpnapp/api/calc",
                  {"gb": 30, "months": 1, "is_renew": True,
                   "renew_link": "https://panel.example/sub/ext_user",
                   "coupon": "FRESH20"}, "real-token-123", 1002)
check("coupon: MiniApp calc for external renewal by link applies the coupon (360,000 T)",
      _st == 200 and _r.get("total_toman") == 360000 and _r.get("coupon_pct") == 20.0,
      f"{_st} {_r}")
bot.panel_request = _orig_pr

bot.send_message = _parity_orig_send
bot.edit_message = _parity_orig_edit
bot.tg_api = _parity_orig_tg

print("-- auto-renew from wallet: per-sub toggle + 24h window")
_ar_now = int(time.time())
_ar_users = bot.load_json(bot.USERS_PATH)
_ar_users.update({
    "2001": {"username": "ar_owner", "trial_used": True, "balance_toman": 1000000},
    "2002": {"username": "ar_other", "trial_used": True, "balance_toman": 1000000},
    "2003": {"username": "ar_poor", "trial_used": True, "balance_toman": 1000},
    "2004": {"username": "ar_gift_owner", "trial_used": True, "balance_toman": 500000},
})
bot.save_json(bot.USERS_PATH, _ar_users)
_ar_orders = bot.load_json(bot.ORDERS_PATH)
_ar_orders.update({
    "AR1": {"id": "AR1", "user_id": 2001, "type": "buy", "gb": 30, "months": 1, "status": "approved", "panel_username": "ar_u1", "created_at": _ar_now - 20 * 86400},
    "AR2": {"id": "AR2", "user_id": 2001, "type": "trial", "gb": 1, "months": 0, "status": "approved", "panel_username": "ar_trial", "created_at": _ar_now - 3600},
    "AR3": {"id": "AR3", "user_id": 2004, "type": "gift", "gb": 10, "months": 1, "status": "approved", "panel_username": "ar_gift", "created_at": _ar_now - 20 * 86400},
    "AR4": {"id": "AR4", "user_id": 2003, "type": "buy", "gb": 30, "months": 1, "status": "approved", "panel_username": "ar_poor", "created_at": _ar_now - 20 * 86400},
    "AR5": {"id": "AR5", "user_id": 2001, "type": "buy", "gb": 30, "months": 1, "status": "approved", "panel_username": "ar_far", "created_at": _ar_now - 20 * 86400},
    "AR6": {"id": "AR6", "user_id": 2001, "type": "buy", "gb": 30, "months": 1, "status": "approved", "panel_username": "ar_expired", "created_at": _ar_now - 40 * 86400},
})
bot.save_json(bot.ORDERS_PATH, _ar_orders)
check("auto-renew: owner can enable the toggle",
      bot.set_auto_renew("ar_u1", 2001, True) == (True, "")
      and bot.get_auto_renew("ar_u1").get("enabled") is True
      and bot.get_auto_renew("ar_u1").get("user_id") == 2001, "")
check("auto-renew: a non-owner cannot toggle it",
      bot.set_auto_renew("ar_u1", 2002, True)[0] is False, "")
check("auto-renew: a trial can never be toggled on",
      bot.set_auto_renew("ar_trial", 2001, True)[0] is False
      and "تست رایگان" in bot.set_auto_renew("ar_trial", 2001, True)[1], "")
check("auto-renew: a gift sub can be toggled on",
      bot.set_auto_renew("ar_gift", 2004, True)[0] is True, "")
check("auto-renew: a gift sub is renewable (can_renew) but gets no renew discount",
      bot.can_renew_subscription({}, 2004, "ar_gift") is True
      and bot.calc_price(10, 1, env={}, is_renew=True, user_id=2004, renew_username="ar_gift")["discount_pct"] == 0, "")
check("auto-renew: owner can turn the toggle off again",
      bot.set_auto_renew("ar_u1", 2001, False)[0] is True
      and bot.get_auto_renew("ar_u1").get("enabled") is False, "")
_ar_kb_on = bot.build_sub_card_keyboard("ar_u1", False, True)
_ar_kb_off = bot.build_sub_card_keyboard("ar_u1", False, False)
_ar_kb_tr = bot.build_sub_card_keyboard("ar_trial", True, False)
check("auto-renew: chat sub card shows the toggle with its state",
      any(b.get("callback_data") == "sub_autorenew:ar_u1" and "✅ فعال" in b.get("text", "")
          for row in _ar_kb_on["inline_keyboard"] for b in row)
      and any(b.get("callback_data") == "sub_autorenew:ar_u1" and "❌ غیرفعال" in b.get("text", "")
              for row in _ar_kb_off["inline_keyboard"] for b in row), "")
check("auto-renew: a trial sub card has no toggle button",
      not any(b.get("callback_data", "").startswith("sub_autorenew:")
              for row in _ar_kb_tr["inline_keyboard"] for b in row), "")
# Chat callback flips the toggle and re-renders the card.
_parity_sent.clear(); _parity_edits.clear()
bot.send_message = lambda token, chat_id, text, **kw: _parity_sent.append((chat_id, text, kw))
bot.edit_message = lambda token, chat_id, msg_id, text, **kw: _parity_edits.append((chat_id, msg_id, text, kw))
bot.tg_api = lambda token, method, payload=None, timeout=35: {"ok": True}
bot.handle_callback("<redacted>", {}, _cb(2001, "sub_autorenew:ar_u1"))
check("auto-renew: chat callback turns the toggle ON and edits the card",
      bot.get_auto_renew("ar_u1").get("enabled") is True and len(_parity_edits) == 1
      and "✅ فعال" in _parity_edits[0][2], str(_parity_edits))
bot.handle_callback("<redacted>", {}, _cb(2001, "sub_autorenew:ar_u1"))
check("auto-renew: chat callback turns the toggle OFF again",
      bot.get_auto_renew("ar_u1").get("enabled") is False, "")
bot.handle_callback("<redacted>", {}, _cb(2002, "sub_autorenew:ar_u1"))
check("auto-renew: chat callback refuses a non-owner",
      bot.get_auto_renew("ar_u1").get("enabled") is False, "")
# MiniApp endpoint: owner ok, non-owner 403, trial 400.
_st, _r = post_as("/vpnapp/api/auto_renew", {"username": "ar_u1", "enabled": True}, "real-token-123", 2001)
check("auto-renew: MiniApp endpoint enables the toggle",
      _st == 200 and _r.get("enabled") is True, f"{_st} {_r}")
_st, _r = post_as("/vpnapp/api/auto_renew", {"username": "ar_u1", "enabled": True}, "real-token-123", 2002)
check("auto-renew: MiniApp endpoint refuses a non-owner (403)",
      _st == 403, f"{_st} {_r}")
_st, _r = post_as("/vpnapp/api/auto_renew", {"username": "ar_trial", "enabled": True}, "real-token-123", 2001)
check("auto-renew: MiniApp endpoint refuses a trial (400)",
      _st == 400, f"{_st} {_r}")
# Bootstrap carries the per-sub auto-renew state to the frontend.
_ar_panel_expire = {"ar_u1": _ar_now + 12 * 3600, "ar_trial": _ar_now + 3600,
                    "ar_gift": _ar_now + 12 * 3600, "ar_poor": _ar_now + 12 * 3600,
                    "ar_far": _ar_now + 30 * 86400, "ar_expired": _ar_now - 3600}
def _fake_panel_ar(env, path, method="GET", body=None):
    if path.endswith("/reset") and method == "POST":
        return {}
    if path.startswith("/api/user/"):
        un = urllib.parse.unquote(path.split("/api/user/")[1].split("/")[0])
        exp = _ar_panel_expire.get(un, _ar_now + 12 * 3600)
        if method == "PUT":
            return {"username": un, "status": "active", "data_limit": 30 * 1024**3,
                    "used_traffic": 0, "expire": _ar_now + 30 * 86400,
                    "subscription_url": "https://panel.example/sub/" + un}
        return {"username": un, "status": "active", "data_limit": 30 * 1024**3,
                "used_traffic": 10 * 1024**3, "expire": exp,
                "subscription_url": "https://panel.example/sub/" + un}
    raise RuntimeError("unexpected panel call " + path)
_ar_orig_panel = bot.panel_request
bot.panel_request = _fake_panel_ar
ms.invalidate_user_subs(2001)
_bst, _body = _bootstrap_as(2001)
_ar_boot = [s for s in _body.get("subs", []) if s.get("username") == "ar_u1"]
check("auto-renew: bootstrap sends the toggle state for each sub",
      _bst == 200 and len(_ar_boot) == 1 and _ar_boot[0].get("auto_renew") is True, f"{_bst} {_ar_boot}")
# Background renewal: in-window sub with enough balance renews once.
_ar_qr = []
_ar_orig_qr = bot.send_qr_with_sub
bot.send_qr_with_sub = lambda token, chat_id, sub_url, caption, env, user_id: _ar_qr.append((chat_id, caption))
_parity_sent.clear()
bot.maybe_auto_renew_subs("<redacted>", {"ADMIN_IDS": "111"})
_ar_renewed = [o for o in bot.load_json(bot.ORDERS_PATH).values()
               if o.get("type") == "renew" and o.get("panel_username") == "ar_u1" and o.get("auto_renew")]
check("auto-renew: in-window sub renews from the wallet (30GB/1m, first renewal = 450,000 T)",
      len(_ar_renewed) == 1 and _ar_renewed[0].get("total_toman") == 450000
      and _ar_renewed[0].get("status") == "approved"
      and bot.get_wallet_balance(2001) == 1000000 - 450000, str(_ar_renewed))
check("auto-renew: the user is notified of the automatic renewal",
      any("تمدید خودکار انجام شد" in t for _, t, _ in _parity_sent), str(_parity_sent[-1:]))
check("auto-renew: the attempt is recorded (last_attempt_at)",
      int(bot.get_auto_renew("ar_u1").get("last_attempt_at") or 0) >= _ar_now, "")
_n_orders_before = len(bot.load_json(bot.ORDERS_PATH))
_bal_before = bot.get_wallet_balance(2001)
bot.maybe_auto_renew_subs("<redacted>", {"ADMIN_IDS": "111"})
check("auto-renew: a second run does not renew or charge again (24h guard)",
      len(bot.load_json(bot.ORDERS_PATH)) == _n_orders_before
      and bot.get_wallet_balance(2001) == _bal_before, "")
# Insufficient balance: one notice, no order, no deduction, no repeat.
bot.set_auto_renew("ar_poor", 2003, True)
_parity_sent.clear()
bot.maybe_auto_renew_subs("<redacted>", {"ADMIN_IDS": "111"})
_ar_poor_orders = [o for o in bot.load_json(bot.ORDERS_PATH).values()
                   if o.get("panel_username") == "ar_poor" and o.get("type") == "renew"]
check("auto-renew: low balance blocks the renewal and notifies once",
      len(_ar_poor_orders) == 0 and bot.get_wallet_balance(2003) == 1000
      and sum(1 for _, t, _ in _parity_sent if "موجودی کیف پول شما کافی نیست" in t) == 1,
      str(_parity_sent))
_n_notices = len(_parity_sent)
bot.maybe_auto_renew_subs("<redacted>", {"ADMIN_IDS": "111"})
check("auto-renew: the low-balance notice is not repeated",
      len(_parity_sent) == _n_notices, "")
# Outside the 24h window and already expired: skipped silently.
bot.set_auto_renew("ar_far", 2001, True)
bot.set_auto_renew("ar_expired", 2001, True)
_n_before2 = len(bot.load_json(bot.ORDERS_PATH))
bot.maybe_auto_renew_subs("<redacted>", {"ADMIN_IDS": "111"})
check("auto-renew: a sub expiring in 30 days and an expired sub are both skipped",
      len(bot.load_json(bot.ORDERS_PATH)) == _n_before2, "")
# Gift sub auto-renews at full price (no renew discount).
bot.maybe_auto_renew_subs("<redacted>", {"ADMIN_IDS": "111"})
_ar_gift_orders = [o for o in bot.load_json(bot.ORDERS_PATH).values()
                   if o.get("type") == "renew" and o.get("panel_username") == "ar_gift" and o.get("auto_renew")]
check("auto-renew: a gift sub renews at full price (10GB/1m = 150,000 T, no discount)",
      len(_ar_gift_orders) == 1 and _ar_gift_orders[0].get("total_toman") == 150000
      and bot.get_wallet_balance(2004) == 500000 - 150000, str(_ar_gift_orders))
# A trial entry forced on directly (bypassing the toggle validation) is
# still never renewed by the worker.
_ar_all = bot.load_json(bot.AUTO_RENEW_PATH)
_ar_all["ar_trial"] = {"user_id": 2001, "enabled": True, "last_attempt_at": 0}
bot.save_json(bot.AUTO_RENEW_PATH, _ar_all)
_n_before3 = len(bot.load_json(bot.ORDERS_PATH))
bot.maybe_auto_renew_subs("<redacted>", {"ADMIN_IDS": "111"})
check("auto-renew: a trial is never renewed, even with a forced-on entry",
      len(bot.load_json(bot.ORDERS_PATH)) == _n_before3, "")
bot.panel_request = _ar_orig_panel
bot.send_qr_with_sub = _ar_orig_qr
bot.send_message = _parity_orig_send
bot.edit_message = _parity_orig_edit
bot.tg_api = _parity_orig_tg

# --- Inline share: send a sub like the chat (QR photo + full caption) -------
_share_orders = bot.load_json(bot.ORDERS_PATH)
_share_orders["SHARE1"] = {
    "id": "SHARE1", "user_id": 3001, "status": "approved", "type": "buy",
    "panel_username": "share_sub", "gb": 50, "months": 1,
    "sub_url": "https://panel.example/sub/abc", "created_at": int(time.time()),
    "total_toman": 750000,
}
bot.save_json(bot.ORDERS_PATH, _share_orders)
_share_env = {"ADMIN_IDS": "111", "MINIAPP_URL": "https://drhomes.ir/vpnapp/"}
_share_calls = []
_share_orig_tg = bot.tg_api
_share_orig_panel = bot.panel_request
bot.tg_api = lambda token, method, payload=None, timeout=35: _share_calls.append((method, payload or {})) or {"ok": True}
bot.panel_request = lambda env, path, method="GET", payload=None: {
    "status": "active",
    "used_traffic": int(12.5 * 1024 ** 3),
    "data_limit": 50 * 1024 ** 3,
    "expire": int(time.time()) + 24 * 86400,
    "subscription_url": "https://panel.example/sub/abc",
}
bot.handle_inline_query("tok", _share_env, {"id": "iq1", "query": "sub:share_sub", "from": {"id": 3001}})
_share_res = _share_calls[-1][1].get("results") or []
check("inline share: owner gets the QR photo result",
      _share_calls[-1][0] == "answerInlineQuery" and len(_share_res) == 1
      and _share_res[0].get("type") == "photo"
      and _share_res[0].get("photo_url", "").startswith("https://drhomes.ir/vpnapp/api/qr?text="),
      str(_share_calls[-1]))
_share_cap = _share_res[0].get("caption", "") if _share_res else ""
check("inline share: caption has every detail and the link in monospace",
      "<code>https://panel.example/sub/abc</code>" in _share_cap
      and "۵۰GB / ۱ ماه" in _share_cap and "وضعیت: فعال" in _share_cap
      and "باقی‌مانده: ۳۷٫۵ گیگابایت" in _share_cap and "روز باقی‌مانده" in _share_cap,
      _share_cap)
check("inline share: app-import buttons ride along",
      len((_share_res[0].get("reply_markup") or {}).get("inline_keyboard") or []) == 4,
      str(_share_res))
bot.handle_inline_query("tok", _share_env, {"id": "iq2", "query": "sub:share_sub", "from": {"id": 3002}})
check("inline share: a stranger gets no result",
      (_share_calls[-1][1].get("results") or []) == [], str(_share_calls[-1]))
bot.handle_inline_query("tok", _share_env, {"id": "iq3", "query": "hello", "from": {"id": 3001}})
check("inline share: an unrelated query gets no result",
      (_share_calls[-1][1].get("results") or []) == [], str(_share_calls[-1]))
bot.handle_inline_query("tok", _share_env, {"id": "iq4", "query": "sub:share_sub", "from": {"id": 111}})
check("inline share: an admin can send any sub",
      len(_share_calls[-1][1].get("results") or []) == 1, str(_share_calls[-1]))
bot.tg_api = _share_orig_tg
bot.panel_request = _share_orig_panel

print(f"\n{len(FAILED)} failed" if FAILED else "\nALL SERVER-FIX TESTS PASSED")
sys.exit(1 if FAILED else 0)
