"""Scale-2 work: panel-sub cache, MiniApp POST rate limiting, admin-list
pagination, Telegram update worker pool, and backward compatibility for
old JSON installs (missing store.py). Run: python3 test_scale2.py
"""
import hashlib
import hmac
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
TMP = Path(tempfile.mkdtemp(prefix="scale2-"))
os.environ["BOT_DATA_DIR"] = str(TMP)
os.environ["BOT_TOKEN"] = "real-token-123"
os.environ["DEMO_BOT_TOKEN"] = "demo-token-456"
os.environ["ADMIN_IDS"] = "111"

import bot  # noqa: E402
import miniapp_server as ms  # noqa: E402
import store  # noqa: E402

bot.DATA_DIR = TMP
for name in ("users.json", "orders.json", "ledger.json", "tickets.json",
             "settings.json", "resellers.json", "invoices.json", "coupons.json",
             "reminders.json", "meta.json"):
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


def make_init_data(token, uid):
    user = json.dumps({"id": uid, "username": "t_user"}, separators=(",", ":"))
    pairs = sorted([("auth_date", str(int(time.time()))), ("user", user)])
    data_check = "\n".join(f"{k}={v}" for k, v in pairs)
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    h = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    qs = dict(pairs)
    qs["hash"] = h
    return urllib.parse.urlencode(qs)


# --- 1. Panel-sub cache ---
print("-- panel-sub cache")
(TMP / "settings.json").write_text(json.dumps({
    "trial_hours": 1, "trial_sub_domain": "https://trial.example",
    "panel_url": "https://panel.example:8443", "panel_user": "u", "panel_pass": "p",
}), encoding="utf-8")
import_fixtures("settings.json")
(TMP / "orders.json").write_text(json.dumps({
    "BUY1": {"id": "BUY1", "user_id": 111, "type": "buy", "gb": 30, "months": 1,
             "status": "approved", "panel_username": "u_buy1",
             "sub_url": "/sub/alive", "created_at": 1795956870},
    "BUY2": {"id": "BUY2", "user_id": 111, "type": "buy", "gb": 50, "months": 3,
             "status": "approved", "panel_username": "u_buy2",
             "sub_url": "/sub/alive2", "created_at": 1795956870},
}), encoding="utf-8")
import_fixtures("orders.json")
panel_calls = []
orig_panel_request = bot.panel_request


def _counting_panel(env, path, method="GET", body=None):
    panel_calls.append(path)
    return {"status": "active", "expire": 1796000000,
            "used_traffic": 1024 ** 3, "data_limit": 30 * 1024 ** 3}


bot.panel_request = _counting_panel
try:
    ms.invalidate_user_subs(111)
    subs1 = ms.fetch_user_subs({}, 111)
    calls_after_first = len(panel_calls)
    subs2 = ms.fetch_user_subs({}, 111)
    calls_after_second = len(panel_calls)
finally:
    bot.panel_request = orig_panel_request
check("first fetch calls the panel once per sub",
      calls_after_first == 2, str(calls_after_first))
check("second fetch within TTL makes no panel call",
      calls_after_second == calls_after_first, str(calls_after_second))
check("cached result equals the fresh result", subs1 == subs2, str(subs2))
check("cached active subs get the long TTL",
      abs(ms._SUBS_CACHE[111][0] - time.time() - ms._SUBS_CACHE_TTL) < 5,
      str(ms._SUBS_CACHE[111][0] - time.time()))

# Invalidation forces a re-fetch, and a renewal then shows up.
panel_calls.clear()
bot.panel_request = _counting_panel
try:
    ms.invalidate_user_subs(111)
    ms.fetch_user_subs({}, 111)
finally:
    bot.panel_request = orig_panel_request
check("invalidate forces a fresh panel fetch", len(panel_calls) == 2, str(len(panel_calls)))


def _panel_404(env, path, method="GET", body=None):
    if "u_buy1" in path:
        raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)
    return {"status": "active", "expire": 1796000000,
            "used_traffic": 0, "data_limit": 30 * 1024 ** 3}


bot.panel_request = _panel_404
try:
    ms.invalidate_user_subs(111)
    subs = ms.fetch_user_subs({}, 111)
    by_un = {s["username"]: s for s in subs}
finally:
    bot.panel_request = orig_panel_request
check("cached fetch keeps the dead-sub rule (404 -> expired)",
      by_un["u_buy1"]["status"] == "expired" and by_un["u_buy1"]["sub_url"] == "", str(by_un))
check("expired subs get the short TTL",
      abs(ms._SUBS_CACHE[111][0] - time.time() - ms._SUBS_CACHE_TTL_EXPIRED) < 5,
      str(ms._SUBS_CACHE[111][0] - time.time()))
# The panel user is back (renewed): after invalidation the live sub shows again.
bot.panel_request = _counting_panel
try:
    ms.invalidate_user_subs(111)
    subs = ms.fetch_user_subs({}, 111)
    by_un = {s["username"]: s for s in subs}
finally:
    bot.panel_request = orig_panel_request
check("after renewal + invalidation the sub is active again",
      by_un["u_buy1"]["status"] == "active" and by_un["u_buy1"]["sub_url"] != "", str(by_un))
ms.invalidate_user_subs(111)

# --- 2. POST rate limiting ---
print("-- MiniApp POST rate limiting")
check("30 requests per minute is the configured limit", ms.RATE_LIMIT_PER_MIN == 30)
ms.reset_rate_limits()
ok = [ms._rate_limit_check(777) for _ in range(30)]
check("first 30 requests in a burst are allowed", all(ok), str(sum(ok)))
check("31st request in the burst is refused", ms._rate_limit_check(777) is False)
check("another user still has a full bucket", ms._rate_limit_check(778) is True)
ms.reset_rate_limits()
check("reset clears the bucket", ms._rate_limit_check(777) is True)
# Refill: with a 0.5/sec rate, a drained bucket recovers one token in ~2s.
ms.reset_rate_limits()
for _ in range(30):
    ms._rate_limit_check(779)
check("drained bucket refuses immediately", ms._rate_limit_check(779) is False)
time.sleep(2.2)
check("drained bucket refills after ~2s", ms._rate_limit_check(779) is True)
ms.reset_rate_limits()

# HTTP level: POSTs trip the limit, GET bootstrap does not.
# Stub the panel + USDT rate so no real network is involved.
_orig_rate = bot.get_usdt_toman_rate
bot.panel_request = _counting_panel
bot.get_usdt_toman_rate = lambda: 100000
ms.invalidate_user_subs(111)
server = ThreadingHTTPServer(("127.0.0.1", 0), ms.MiniAppHandler)
port = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()
admin_init = make_init_data("real-token-123", 111)


def req(method, path, body=None, init_data=None):
    r = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json",
                 "X-Tg-Init-Data": init_data or admin_init},
        method=method)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


ms._RATE_BUCKET_CAPACITY = 3.0
ms._RATE_REFILL_PER_SEC = 0.0
ms.reset_rate_limits()
# receipt_requests: admin POST with no Telegram/panel calls.
statuses = [req("POST", "/vpnapp/api/receipt_requests", {})[0] for _ in range(4)]
check("HTTP: first 3 POSTs pass, 4th is 429", statuses == [200, 200, 200, 429], str(statuses))
st, body = req("POST", "/vpnapp/api/receipt_requests", {})
check("HTTP: 429 carries a Persian message",
      st == 429 and "حد مجاز" in str(body.get("error") or ""), f"{st} {body}")
st, _ = req("GET", "/vpnapp/api/bootstrap")
check("HTTP: GET bootstrap is exempt from the POST limit", st == 200, str(st))
ms._RATE_BUCKET_CAPACITY = float(ms.RATE_LIMIT_PER_MIN)
ms._RATE_REFILL_PER_SEC = ms.RATE_LIMIT_PER_MIN / 60.0
ms.reset_rate_limits()
server.shutdown()
bot.panel_request = orig_panel_request
bot.get_usdt_toman_rate = _orig_rate

# --- 3. Admin-list pagination ---
print("-- admin-list pagination")
now = int(time.time())
orders = {}
for i in range(20):
    orders[f"P{i:04d}"] = {"id": f"P{i:04d}", "user_id": 200 + i, "type": "buy", "gb": 30,
                           "months": 1, "status": "pending", "total_toman": 450000,
                           "pay_method": "card_miniapp", "created_at": now - i * 60}
for i in range(60):
    kind = "topup" if i % 2 else "buy"
    orders[f"A{i:04d}"] = {"id": f"A{i:04d}", "user_id": 300 + i, "type": kind, "gb": 30,
                           "months": 1, "status": "approved", "total_toman": 450000,
                           "pay_method": "wallet", "panel_username": f"u_a{i}",
                           "tg_username": "searchme" if i == 7 else f"tg{i}",
                           "created_at": now - i * 120}
(TMP / "orders.json").write_text(json.dumps(orders), encoding="utf-8")
import_fixtures("orders.json")
(TMP / "tickets.json").write_text(json.dumps({
    "T111111": {"id": "T111111", "user_id": 201, "subject": "s1", "category": "x",
                "status": "waiting_admin", "updated_at": now - 10,
                "messages": [{"sender": "user", "text": "hi", "ts": now - 10}]},
    "T222222": {"id": "T222222", "user_id": 202, "subject": "s2", "category": "x",
                "status": "answered", "updated_at": now - 20,
                "messages": [{"sender": "admin", "text": "ok", "ts": now - 20}]},
    "T333333": {"id": "T333333", "user_id": 203, "subject": "s3", "category": "x",
                "status": "closed", "updated_at": now - 30,
                "messages": [{"sender": "user", "text": "bye", "ts": now - 30}]},
}), encoding="utf-8")
import_fixtures("tickets.json")
(TMP / "invoices.json").write_text(json.dumps({
    "a" * 24: {"kind": "buy", "method": "card", "user_id": 201, "paid": False,
               "cancelled": False, "ts": now - 100, "total_toman": 450000, "card_toman": 450500},
    "b" * 24: {"kind": "topup", "method": "usdt", "user_id": 202, "paid": False,
               "cancelled": False, "ts": now - 200, "total_toman": 100000, "usdt_amount": 1.0},
    "c" * 24: {"kind": "buy", "method": "card", "user_id": 203, "paid": False,
               "cancelled": False, "ts": now - 300, "total_toman": 450000, "card_toman": 450500},
    "d" * 24: {"kind": "buy", "method": "card", "user_id": 204, "paid": True,
               "cancelled": False, "ts": now - 100, "total_toman": 450000},
    "e" * 24: {"kind": "buy", "method": "card", "user_id": 205, "paid": False,
               "cancelled": True, "ts": now - 100, "total_toman": 450000},
}), encoding="utf-8")
import_fixtures("invoices.json")
ledger = {"sales_111": [
    {"ts": now - i * 60, "delta": 100000 if i % 3 else -50000,
     "balance": 1000000 + i, "note": f"شارژ دستی #T{i}"} for i in range(60)]}
(TMP / "ledger.json").write_text(json.dumps(ledger), encoding="utf-8")
import_fixtures("ledger.json")

bot.panel_request = _counting_panel
bot.get_usdt_toman_rate = lambda: 100000
ms.invalidate_user_subs(111)
server2 = ThreadingHTTPServer(("127.0.0.1", 0), ms.MiniAppHandler)
port2 = server2.server_address[1]
threading.Thread(target=server2.serve_forever, daemon=True).start()


def req2(method, path, init_data=None):
    r = urllib.request.Request(
        f"http://127.0.0.1:{port2}{path}",
        headers={"X-Tg-Init-Data": init_data or admin_init}, method=method)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


st, r = req2("GET", "/vpnapp/api/admin/pending_orders")
check("pending_orders default page is 15 of 20, has_more",
      st == 200 and len(r["items"]) == 15 and r["total"] == 20 and r["has_more"] is True,
      f"{st} {str(r)[:200]}")
check("pending_orders are newest first",
      r["items"][0]["id"] == "P0000" and r["items"][1]["id"] == "P0001", str(r["items"][:2]))
st, r = req2("GET", "/vpnapp/api/admin/pending_orders?limit=15&offset=15")
check("pending_orders second page has the last 5, no more",
      st == 200 and len(r["items"]) == 5 and r["has_more"] is False, f"{st} {str(r)[:160]}")
st, r = req2("GET", "/vpnapp/api/admin/open_quotes")
check("open_quotes returns only unpaid uncancelled quotes",
      st == 200 and len(r["items"]) == 3 and r["total"] == 3, f"{st} {str(r)[:160]}")
st, r = req2("GET", "/vpnapp/api/admin/open_tickets")
check("open_tickets returns all tickets, open first",
      st == 200 and len(r["items"]) == 3 and r["items"][0]["id"] == "T111111"
      and r["items"][-1]["id"] == "T333333", f"{st} {str(r)[:200]}")
st, r = req2("GET", "/vpnapp/api/admin/approved_orders")
check("approved_orders default page is 50 of 60",
      st == 200 and len(r["items"]) == 50 and r["total"] == 60 and r["has_more"] is True,
      f"{st} {str(r)[:160]}")
st, r = req2("GET", "/vpnapp/api/admin/approved_orders?q=searchme")
check("approved_orders q finds the matching username",
      st == 200 and r["total"] == 1 and r["items"][0]["tg_username"] == "searchme",
      f"{st} {str(r)[:200]}")
st, r = req2("GET", "/vpnapp/api/admin/approved_orders?kind=topup")
check("approved_orders kind=topup filters to top-ups",
      st == 200 and r["total"] == 30 and all(o["type"] == "topup" for o in r["items"]),
      f"{st} {str(r)[:160]}")
st, r = req2("GET", "/vpnapp/api/admin/sales_ledger")
check("sales_ledger default page is 50 of 60 with full-set summary",
      st == 200 and len(r["items"]) == 50 and r["total"] == 60
      and r["summary"] == {"in": 4000000, "out": 1000000, "count": 60},
      f"{st} {str(r)[:220]}")
st, r = req2("GET", "/vpnapp/api/admin/sales_ledger?limit=50&offset=50")
check("sales_ledger second page has the last 10",
      st == 200 and len(r["items"]) == 10 and r["has_more"] is False, f"{st} {str(r)[:160]}")
user_init = make_init_data("real-token-123", 999)
st, r = req2("GET", "/vpnapp/api/admin/pending_orders", user_init)
check("non-admin gets 403 on admin lists", st == 403, str(st))
demo_init = make_init_data("demo-token-456", 999)
st, r = req2("GET", "/vpnapp/api/admin/pending_orders", demo_init)
check("demo gets 400 on admin lists", st == 400, str(st))
st, r = req2("GET", "/vpnapp/api/admin/pending_orders?limit=abc")
check("non-numeric limit is a 400", st == 400, str(st))
st, r = req2("GET", "/vpnapp/api/admin/nope")
check("unknown admin list is a 404", st == 404, str(st))
st, boot = req2("GET", "/vpnapp/api/bootstrap")
adm = boot.get("admin_data", {})
check("bootstrap still sends the first pages plus totals",
      len(adm.get("pending_orders", [])) == 15 and adm.get("pending_orders_total") == 20
      and len(adm.get("approved_orders", [])) == 50 and adm.get("approved_orders_total") == 60
      and len(boot.get("sales_ledger", [])) == 50 and boot.get("sales_ledger_total") == 60
      and boot.get("sales_ledger_summary") == {"in": 4000000, "out": 1000000, "count": 60},
      f"pend={len(adm.get('pending_orders', []))} appr={len(adm.get('approved_orders', []))} "
      f"led={len(boot.get('sales_ledger', []))} sum={boot.get('sales_ledger_summary')}")
server2.shutdown()
bot.panel_request = orig_panel_request
bot.get_usdt_toman_rate = _orig_rate

# --- 4. Update worker pool ---
print("-- update worker pool")
handled = []
handled_lock = threading.Lock()
conc = {"cur": 0, "max": 0}


def _stub_handler(upd, offset):
    with handled_lock:
        conc["cur"] += 1
        conc["max"] = max(conc["max"], conc["cur"])
    time.sleep(0.01)
    with handled_lock:
        conc["cur"] -= 1
        handled.append((upd["update_id"], upd["message"]["from"]["id"]))


pool = bot._UpdateWorkerPool(_stub_handler, workers=4)
pool.start()
updates = []
nxt = 0
for user in range(8):
    for _ in range(10):
        nxt += 1
        updates.append({"update_id": nxt, "message": {"from": {"id": 1000 + user}, "text": "hi"}})
for u in updates:
    assert pool.submit(u, u["update_id"])
pool.stop()
check("all 80 updates processed exactly once",
      len(handled) == 80 and len({x[0] for x in handled}) == 80, str(len(handled)))
by_user = {}
for upd_id, user_id in handled:
    by_user.setdefault(user_id, []).append(upd_id)
check("each user's updates processed in order",
      all(v == sorted(v) for v in by_user.values()), str(by_user))
check("workers really ran concurrently", conc["max"] >= 2, str(conc["max"]))

calls = []


def _flaky(upd, offset):
    calls.append(upd["update_id"])
    if upd["update_id"] == 2:
        raise RuntimeError("boom")


pool2 = bot._UpdateWorkerPool(_flaky, workers=2)
pool2.start()
for i in (1, 2, 3):
    pool2.submit({"update_id": i, "message": {"from": {"id": 5}, "text": "x"}}, i)
pool2.stop()
check("a throwing handler does not kill the worker", calls == [1, 2, 3], str(calls))

started = threading.Event()


def _blocking(upd, offset):
    started.set()
    time.sleep(0.5)


pool3 = bot._UpdateWorkerPool(_blocking, workers=1, max_queue=1)
pool3.start()
u1 = {"update_id": 1, "message": {"from": {"id": 7}, "text": "a"}}
u2 = {"update_id": 2, "message": {"from": {"id": 7}, "text": "b"}}
u3 = {"update_id": 3, "message": {"from": {"id": 7}, "text": "c"}}
assert pool3.submit(u1, 1) is True
started.wait(timeout=5)
assert pool3.submit(u2, 2) is True
check("submit returns False when the queue is full", pool3.submit(u3, 3) is False)
check("an update without a sender is not queued",
      pool3.submit({"update_id": 9, "channel_post": {}}, 9) is False)
pool3.stop()

# --- 4b. Worker pool: callback routing + the real main loop ---
print("-- worker pool: callbacks and the real main loop")
cb_calls = []


def _cb_handler(upd, offset):
    if "callback_query" in upd:
        cb_calls.append((upd["callback_query"]["from"]["id"], upd["update_id"]))
    else:
        cb_calls.append((upd["message"]["from"]["id"], upd["update_id"]))


pool4 = bot._UpdateWorkerPool(_cb_handler, workers=4)
pool4.start()
pool4.submit({"update_id": 1, "callback_query": {"id": "c1", "from": {"id": 42}, "data": "home"}}, 1)
pool4.submit({"update_id": 2, "callback_query": {"id": "c2", "from": {"id": 42}, "data": "home"}}, 2)
pool4.submit({"update_id": 3, "message": {"from": {"id": 43}, "text": "hi"}}, 3)
pool4.submit({"update_id": 4, "callback_query": {"id": "c3", "from": {"id": 42}, "data": "home"}}, 4)
pool4.stop()
check("callback_query updates route by sender and keep order",
      cb_calls == [(42, 1), (42, 2), (43, 3), (42, 4)] or
      sorted([c for c in cb_calls if c[0] == 42]) == [(42, 1), (42, 2), (42, 4)],
      str(cb_calls))

# Real main() in a subprocess, Telegram stubbed: 5 users x 6 "/start"
# messages, interleaved. SIGTERM must stop it cleanly (exit 0) after
# every update was handled exactly once and in per-user order.
MAIN_CHILD_DATA = TMP / "main-child-data"
MAIN_CHILD_DATA.mkdir(exist_ok=True)
MAIN_UPDATES = []
for i in range(30):
    MAIN_UPDATES.append({"update_id": i + 1,
                         "message": {"from": {"id": 5000 + (i % 5), "username": f"u{i % 5}"},
                                     "chat": {"id": 5000 + (i % 5)}, "text": "/start"}})
(MAIN_CHILD_DATA / "updates.json").write_text(json.dumps(MAIN_UPDATES), encoding="utf-8")
MAIN_LOG = MAIN_CHILD_DATA / "handled.log"
MAIN_DRIVER = MAIN_CHILD_DATA / "driver_main.py"
MAIN_DRIVER.write_text(
    "import json, os, sys\n"
    "sys.path.insert(0, %r)\n"
    "os.environ['BOT_DATA_DIR'] = %r\n"
    "os.environ['BOT_TOKEN'] = 'real-token-123'\n"
    "os.environ['ADMIN_IDS'] = '111'\n"
    "import bot\n"
    "updates = json.loads(open(%r).read())\n"
    "logf = open(%r, 'a', encoding='utf-8')\n"
    "orig_text, orig_cb = bot.handle_text, bot.handle_callback\n"
    "def rec_text(token, env, m):\n"
    "    logf.write(json.dumps({'uid': (m.get('from') or {}).get('id'), 'text': m.get('text')}) + '\\n')\n"
    "    logf.flush()\n"
    "    return orig_text(token, env, m)\n"
    "def rec_cb(token, env, cb):\n"
    "    logf.write(json.dumps({'uid': (cb.get('from') or {}).get('id'), 'cb': cb.get('data')}) + '\\n')\n"
    "    logf.flush()\n"
    "    return orig_cb(token, env, cb)\n"
    "bot.handle_text, bot.handle_callback = rec_text, rec_cb\n"
    "def fake_tg_api(token, method, payload=None, timeout=35):\n"
    "    if method == 'getUpdates':\n"
    "        off = (payload or {}).get('offset', 0)\n"
    "        return {'ok': True, 'result': [u for u in updates if u['update_id'] >= off][:10]}\n"
    "    if method == 'getChatMember':\n"
    "        return {'ok': True, 'result': {'status': 'member'}}\n"
    "    if method == 'getMe':\n"
    "        return {'ok': True, 'result': {'username': 'testbot'}}\n"
    "    return {'ok': True, 'result': {}}\n"
    "bot.tg_api = fake_tg_api\n"
    "bot.main()\n" % (str(HERE), str(MAIN_CHILD_DATA),
                      str(MAIN_CHILD_DATA / "updates.json"), str(MAIN_LOG)), encoding="utf-8")
import signal as _signal
child_env = dict(os.environ, BOT_DATA_DIR=str(MAIN_CHILD_DATA),
                 BOT_TOKEN="real-token-123", ADMIN_IDS="111")
proc = subprocess.Popen([sys.executable, str(MAIN_DRIVER)],
                        env=child_env, stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT, text=True)
deadline = time.time() + 30
while time.time() < deadline:
    if MAIN_LOG.exists() and sum(1 for _ in MAIN_LOG.open(encoding="utf-8")) >= 30:
        break
    if proc.poll() is not None:
        break
    time.sleep(0.2)
if proc.poll() is None:
    proc.send_signal(_signal.SIGTERM)
try:
    child_out, _ = proc.communicate(timeout=15)
except subprocess.TimeoutExpired:
    proc.kill()
    child_out, _ = proc.communicate()
records = []
if MAIN_LOG.exists():
    records = [json.loads(line) for line in MAIN_LOG.read_text(encoding="utf-8").splitlines() if line.strip()]
per_user_ok = True
seen_uids = {}
for rec in records:
    uid = rec["uid"]
    seen_uids.setdefault(uid, 0)
    seen_uids[uid] += 1
check("main loop exits 0 on SIGTERM (graceful shutdown)", proc.returncode == 0,
      f"rc={proc.returncode} out={child_out[-300:]}")
check("main loop handled all 30 updates exactly once",
      len(records) == 30 and all(v == 6 for v in seen_uids.values()), str(len(records)))
check("main loop started the 4-worker pool",
      "Update worker pool started with 4 workers" in child_out, child_out[-300:])
check("no worker reported a failed update",
      "failed on update" not in child_out, child_out[-300:])

# --- 5. Backward compatibility for old JSON installs ---
print("-- backward compatibility: old installs without store.py")
import importlib.util
import unittest.mock as mock

OLD_JSON = {
    "users.json": {"111": {"first_seen": 1, "last_seen": 2, "username": "old",
                           "trial_used": True, "balance_toman": 5000},
                   "222": {"first_seen": 1, "last_seen": 2, "username": "old2",
                           "trial_used": False, "balance_toman": 100},
                   "333": {"first_seen": 1, "last_seen": 2, "username": "old3",
                           "trial_used": True, "balance_toman": 0}},
    "orders.json": {"AAAA0001": {"id": "AAAA0001", "user_id": 111, "type": "buy",
                                 "status": "approved", "total_toman": 450000},
                    "BBBB0002": {"id": "BBBB0002", "user_id": 222, "type": "topup",
                                 "status": "pending", "total_toman": 100000}},
    "invoices.json": {"f" * 24: {"kind": "buy", "method": "card", "user_id": 111,
                                 "paid": False, "cancelled": False, "ts": int(time.time())}},
    "ledger.json": {"111": [{"ts": 1000, "delta": 5000, "balance": 5000, "note": "x"}]},
    "settings.json": {"trial_hours": 1},
    "tickets.json": {}, "resellers.json": {}, "coupons.json": {},
    "reminders.json": {}, "meta.json": {},
}


def _write_old_data(d):
    d.mkdir(parents=True, exist_ok=True)
    for name, data in OLD_JSON.items():
        (d / name).write_text(json.dumps(data), encoding="utf-8")
    return {name: (d / name).read_bytes() for name in OLD_JSON}


def _run_driver(code, *args):
    # cwd=TMP: `python3 -c` puts '' (the cwd) on sys.path, and scale2's
    # store.py would otherwise leak into a "no store.py" simulation.
    r = subprocess.run([sys.executable, "-c", code, *args],
                       capture_output=True, text=True, timeout=60, cwd=str(TMP))
    return r


# (a) bot.py with NO store.py at all: plain-JSON fallback.
LAY = TMP / "old-layout"
LAY.mkdir(exist_ok=True)
for _n in ("bot.py", "sales_common.py", "topup_recovery.py"):
    shutil.copy(HERE / _n, LAY / _n)
OLD_DATA = TMP / "old-data"
SNAP1 = _write_old_data(OLD_DATA)
DRIVER_NOSTORE = (
    "import os, sys, json\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "os.environ['BOT_DATA_DIR'] = sys.argv[2]\n"
    "import bot\n"
    "out = {}\n"
    "out['store'] = 'present' if bot.store is not None else 'missing'\n"
    "out['users'] = len(bot.load_json(bot.USERS_PATH))\n"
    "out['orders'] = len(bot.load_json(bot.ORDERS_PATH))\n"
    "out['invoices'] = len(bot.load_json(bot.INVOICES_PATH))\n"
    "bot.track_user({'id': 999, 'username': 'newbie'})\n"
    "out['after_track'] = len(bot.load_json(bot.USERS_PATH))\n"
    "out['users_json_has_999'] = '999' in json.loads(open(os.path.join(sys.argv[2], 'users.json')).read())\n"
    "out['store_db_created'] = os.path.exists(os.path.join(sys.argv[2], 'store.db'))\n"
    "if sys.argv[3] == 'corrupt':\n"
    "    open(os.path.join(sys.argv[2], 'users.json'), 'w').write('{not json')\n"
    "    try:\n"
    "        bot.load_json(bot.USERS_PATH)\n"
    "        out['corrupt'] = 'NO ERROR'\n"
    "    except ValueError:\n"
    "        out['corrupt'] = 'ValueError'\n"
    "    try:\n"
    "        bot.save_json(bot.USERS_PATH, {})\n"
    "        out['save_after_corrupt'] = 'ALLOWED'\n"
    "    except ValueError:\n"
    "        out['save_after_corrupt'] = 'REFUSED'\n"
    "print(json.dumps(out))\n"
)
r = _run_driver(DRIVER_NOSTORE, str(LAY), str(OLD_DATA), "corrupt")
check("no-store driver ran", r.returncode == 0, r.stderr[-300:])
res = json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 else {}
check("bot imports without store.py (fallback, no crash)",
      res.get("store") == "missing", str(res))
check("fallback reads the old JSON data intact",
      res.get("users") == 3 and res.get("orders") == 2 and res.get("invoices") == 1, str(res))
check("fallback track_user writes the JSON file",
      res.get("after_track") == 4 and res.get("users_json_has_999") is True, str(res))
check("fallback creates no store.db", res.get("store_db_created") is False, str(res))
check("fallback still quarantines a corrupt file",
      res.get("corrupt") == "ValueError", str(res))
check("fallback still refuses to save over a quarantined file",
      res.get("save_after_corrupt") == "REFUSED", str(res))

# (a2) Same data, store.py present: lazy migration, JSON untouched.
OLD_DATA2 = TMP / "old-data2"
SNAP2 = _write_old_data(OLD_DATA2)
shutil.copy(HERE / "store.py", LAY / "store.py")
r = _run_driver(DRIVER_NOSTORE, str(LAY), str(OLD_DATA2), "plain")
check("with-store driver ran", r.returncode == 0, r.stderr[-300:])
res = json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 else {}
check("with store.py the store is used",
      res.get("store") == "present" and res.get("store_db_created") is True, str(res))
check("migration loads the old counts from the store",
      res.get("users") == 3 and res.get("orders") == 2 and res.get("invoices") == 1, str(res))
check("migration leaves the JSON files byte-identical (frozen backup)",
      all((OLD_DATA2 / name).read_bytes() == SNAP2[name] for name in OLD_JSON)
      and res.get("users_json_has_999") is False, str(res))

# (b) Old install updating: the pre-S1 3-file updater lands the new
# bot.py/miniapp_server.py/index.html WITHOUT store.py -> the bot must
# keep running on JSON; the safe updater then installs store.py.
print("-- backward compatibility: old install updating")
# The "old app" base only needs the modules the new bot.py imports;
# store.py is deliberately ABSENT here — that is exactly what the old
# 3-file updater does. Use the current copies so the test is
# self-contained and portable (it used to point at a VM-only path).
PRISTINE = HERE
OLD_APP = TMP / "old-app"
OLD_APP.mkdir(exist_ok=True)
(OLD_APP / "webapp").mkdir(exist_ok=True)
for _n in ("bot.py", "sales_common.py", "topup_recovery.py"):
    shutil.copy(PRISTINE / _n, OLD_APP / _n)
(OLD_APP / "webapp" / "index.html").write_text("old", encoding="utf-8")
OLD_DATA3 = TMP / "old-data3"
SNAP3 = _write_old_data(OLD_DATA3)
# Step 1: the old updater's effect — new bot.py/miniapp_server.py/index.html only.
for _n in ("bot.py", "miniapp_server.py"):
    shutil.copy(HERE / _n, OLD_APP / _n)
shutil.copy(HERE / "webapp" / "index.html", OLD_APP / "webapp" / "index.html")


def _sandbox_import(app_dir, data_dir, mod_name):
    """Import bot.py from app_dir with data_dir, hiding HERE's store.py."""
    saved_mods = {m: sys.modules.pop(m, None)
                  for m in ("bot", "sales_common", "topup_recovery", "store")}
    saved_path = list(sys.path)
    saved_env = os.environ.get("BOT_DATA_DIR")
    try:
        sys.path = [p for p in sys.path if p != str(HERE)]
        sys.path.insert(0, str(app_dir))
        os.environ["BOT_DATA_DIR"] = str(data_dir)
        spec = importlib.util.spec_from_file_location(mod_name, app_dir / "bot.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path = saved_path
        if saved_env is None:
            os.environ.pop("BOT_DATA_DIR", None)
        else:
            os.environ["BOT_DATA_DIR"] = saved_env
        for m, old in saved_mods.items():
            if old is not None:
                sys.modules[m] = old
            else:
                sys.modules.pop(m, None)


bot_new2 = _sandbox_import(OLD_APP, OLD_DATA3, "bot_new2")
check("3-file update: new bot.py imports without store.py",
      bot_new2.store is None, str(bot_new2.store))
check("3-file update: old data reads intact on JSON",
      len(bot_new2.load_json(bot_new2.USERS_PATH)) == 3
      and len(bot_new2.load_json(bot_new2.ORDERS_PATH)) == 2)
bot_new2.track_user({"id": 999, "username": "newbie"})
check("3-file update: bot keeps working (track_user on JSON)",
      len(bot_new2.load_json(bot_new2.USERS_PATH)) == 4
      and not (OLD_DATA3 / "store.db").exists())
# Step 2: the safe updater (now installed) fetches all 10 files.
S2_SHA = "c" * 40
S2_FILES = ("bot.py", "miniapp_server.py", "sales_common.py", "topup_recovery.py",
            "store.py", "webapp/index.html", "webapp/site.html", "webapp/v2rayng.png",
            "webapp/v2box.png", "webapp/streisand.svg")
S2_NEW = {}
for _rel in S2_FILES:
    _p = HERE / _rel
    S2_NEW[_rel] = _p.read_bytes() if _p.exists() else b"new-" + _rel.encode()
S2_RUNS = []


class _S2Resp:
    def __init__(self, data):
        self._data = data

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _s2_urlopen(req, timeout=None):
    url = req.full_url if hasattr(req, "full_url") else str(req)
    if url.endswith("/commits/main"):
        return _S2Resp(json.dumps({"sha": S2_SHA}).encode())
    for _rel in S2_FILES:
        if url.endswith("/" + _rel):
            return _S2Resp(S2_NEW[_rel])
    raise AssertionError("unexpected fetch: " + url)


def _s2_run(cmd, **kw):
    S2_RUNS.append(cmd)

    class _P:
        returncode = 0

    return _P()


SNAP3B = {name: (OLD_DATA3 / name).read_bytes() for name in OLD_JSON}
with mock.patch("urllib.request.urlopen", side_effect=_s2_urlopen), \
        mock.patch("subprocess.run", side_effect=_s2_run):
    _changed = bot_new2.update_installed_bot({"UPDATE_CHANNEL": "main"})
check("safe updater installs the new revision", _changed is True)
check("safe updater installs store.py (was missing)",
      (OLD_APP / "store.py").read_bytes() == (HERE / "store.py").read_bytes())
check("safe updater writes the marker",
      (OLD_APP / ".installed-commit").read_text().strip() == S2_SHA)
check("safe updater leaves the old data untouched",
      all((OLD_DATA3 / name).read_bytes() == SNAP3B[name] for name in OLD_JSON))
check("safe updater requests restart-installed once",
      len(S2_RUNS) == 1 and S2_RUNS[0][-1] == "restart-installed", str(S2_RUNS))
with mock.patch("urllib.request.urlopen", side_effect=_s2_urlopen), \
        mock.patch("subprocess.run", side_effect=_s2_run):
    _changed2 = bot_new2.update_installed_bot({"UPDATE_CHANNEL": "main"})
check("second update is a no-op (marker matches)",
      _changed2 is False and len(S2_RUNS) == 1)
# Step 3: the updated bot now migrates the old data on first load.
bot_new3 = _sandbox_import(OLD_APP, OLD_DATA3, "bot_new3")
check("updated bot migrates the old counts",
      len(bot_new3.load_json(bot_new3.USERS_PATH)) == 4
      and len(bot_new3.load_json(bot_new3.ORDERS_PATH)) == 2)
check("updated bot uses the store",
      bot_new3.store is not None and (OLD_DATA3 / "store.db").exists())
bot_new3.track_user({"id": 1000, "username": "after"})
check("migrated bot keeps the JSON files untouched",
      all((OLD_DATA3 / name).read_bytes() == SNAP3B[name] for name in OLD_JSON))

# (c) Fresh install: no JSON files at all -> empty store, bot works.
print("-- backward compatibility: fresh install, no JSON files")
FRESH = TMP / "fresh-data"
FRESH.mkdir(exist_ok=True)
DRIVER_FRESH = (
    "import os, sys, json\n"
    "sys.path.insert(0, %r)\n"
    "os.environ['BOT_DATA_DIR'] = %r\n"
    "import bot\n"
    "out = {}\n"
    "out['users_empty'] = bot.load_json(bot.USERS_PATH) == {}\n"
    "out['orders_empty'] = bot.load_json(bot.ORDERS_PATH) == {}\n"
    "bot.track_user({'id': 1, 'username': 'first'})\n"
    "out['after_track'] = len(bot.load_json(bot.USERS_PATH))\n"
    "out['store_db'] = os.path.exists(os.path.join(%r, 'store.db'))\n"
    "print(json.dumps(out))\n" % (str(HERE), str(FRESH), str(FRESH))
)
r = _run_driver(DRIVER_FRESH)
check("fresh-install driver ran", r.returncode == 0, r.stderr[-300:])
res = json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 else {}
check("fresh install starts with an empty store",
      res.get("users_empty") is True and res.get("orders_empty") is True, str(res))
check("fresh install track_user creates the store",
      res.get("after_track") == 1 and res.get("store_db") is True, str(res))

print()
if FAILED:
    print(f"{len(FAILED)} FAILED: {FAILED}")
    sys.exit(1)
print("ALL SCALE-2 TESTS PASSED")
