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
from topup_recovery import plan_topup_recovery  # noqa: E402

bot.DATA_DIR = TMP
for name in ("users.json", "orders.json", "ledger.json", "tickets.json",
             "settings.json", "resellers.json", "invoices.json"):
    (TMP / name).write_text("{}", encoding="utf-8")
ms.TICKETS_PATH = TMP / "tickets.json"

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
tickets = json.loads((TMP / "tickets.json").read_text())
check("no real ticket was created", tickets == {}, str(tickets))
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
(TMP / "orders.json").write_text(json.dumps({
    "TRIAL1": {"id": "TRIAL1", "user_id": 111, "type": "trial", "gb": 1,
               "months": 0, "status": "approved", "panel_username": "trial_111_x",
               "sub_url": "https://demo.example/sub/dead", "created_at": created},
    "BUY1": {"id": "BUY1", "user_id": 111, "type": "buy", "gb": 30,
             "months": 1, "status": "approved", "panel_username": "u_buy1",
             "sub_url": "https://panel.example/sub/alive", "created_at": created},
}), encoding="utf-8")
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
    subs = ms.fetch_user_subs({}, 111)
finally:
    bot.panel_request = orig_panel_request
trial = {s["username"]: s for s in subs}.get("trial_111_x", {})
check("panel-reported expired sub stays expired", trial.get("status") == "expired", str(trial))
check("panel-reported expiry is shown",
      trial.get("expire_text") == ms.fmt_ts(created + 7200), str(trial))

print(f"\n{len(FAILED)} failed" if FAILED else "\nALL SERVER-FIX TESTS PASSED")
sys.exit(1 if FAILED else 0)
