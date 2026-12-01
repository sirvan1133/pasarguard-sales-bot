"""Simulated end-to-end tests for the PasarGuard sales bot (rebase v2).

No real Telegram, no real PasarGuard panel, no live server, no customer
data. Everything runs against:
  * a fake Telegram Bot API (bot.tg_api monkeypatched, calls recorded),
  * a fake in-memory PasarGuard panel (bot.panel_request monkeypatched),
  * a fake BSC JSON-RPC (bot.bsc_rpc monkeypatched),
  * a real local Mini App HTTP server on 127.0.0.1 (ThreadingHTTPServer),
  * isolated state in one temporary BOT_DATA_DIR.

Scenarios: chat /start + purchase + renewal; Mini App buy_wallet purchase
+ renewal over real HTTP; admin cancel of a 550k purchase with 300k fake
top-up credit via the real Mini App /admin/revert_order endpoint (refund
exactly 250k, once); shared-renewal rollback (original sub stays active);
panel-cut + process restart resuming exactly once; double-settlement
prevention (claim_invoice / tx_hash / repeated resume); USDT exact-amount
rule end-to-end; save_json quarantine guard + admin restore; wallet-journal
crash recovery; two-process race (Mini App HTTP vs a bot subprocess) on
settings.json; invalid-input rejection; USDT rate-down behaviour; real
Telegram WebApp init-data HMAC validation (local, no network).

Run with:  python3 test_simulated_e2e.py
"""
import hashlib
import hmac
import importlib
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
import store

TMP = Path(tempfile.mkdtemp(prefix="e2e-"))
DATA = TMP / "data"
DATA.mkdir()
(DATA / "tenants").mkdir(exist_ok=True)
os.environ["BOT_DATA_DIR"] = str(DATA)
os.environ["BOT_TOKEN"] = "test-token-123"
os.environ["DEMO_BOT_TOKEN"] = "demo-token-123"
os.environ["ADMIN_IDS"] = "999"

import bot  # noqa: E402
import miniapp_server  # noqa: E402

GB = 1024 ** 3
NOW = int(time.time())
UID = 111
ADMIN = 999
TOKEN = "test-token-123"
ENV = {"BOT_TOKEN": TOKEN, "ADMIN_IDS": "999", "ROOT_DIR": str(DATA),
       "PANEL_URL": "http://127.0.0.1:9", "PANEL_USER": "x", "PANEL_PASS": "y"}

PASSED, FAILED = [], []


def check(name, cond, detail=""):
    if cond:
        PASSED.append(name)
        print(f"  PASS  {name}")
    else:
        FAILED.append(name)
        print(f"  FAIL  {name} -- {detail}")


# ---------------------------------------------------------------- fakes
class FakePanel:
    """In-memory PasarGuard panel. PUT applies immediately; with
    cut_after_put the confirming GET raises, simulating a cut response."""

    def __init__(self, users=None, cut_after_put=False):
        self.users = users or {}
        self.cut_after_put = cut_after_put
        self.cut_armed = False
        self.puts = 0

    def request(self, env, path, method="GET", body=None):
        if path == "/api/user":
            uname = (body or {}).get("username")
        elif path.startswith("/api/user/"):
            uname = urllib.parse.unquote(path.rsplit("/", 1)[-1])
        else:
            raise AssertionError(f"unexpected panel path {path}")
        if method == "GET":
            if self.cut_after_put and self.cut_armed:
                self.cut_armed = False
                raise RuntimeError("connection cut after panel PUT")
            if uname not in self.users:
                raise RuntimeError("panel user not found")
            return dict(self.users[uname])
        if method == "POST":
            rec = dict(body or {})
            rec.setdefault("subscription_url", f"https://panel.example/sub/{uname}")
            self.users[uname] = rec
            return dict(rec)
        if method == "PUT":
            self.users[uname].update(body or {})
            self.puts += 1
            if self.cut_after_put:
                self.cut_armed = True
            return dict(self.users[uname])
        if method == "DELETE":
            self.users.pop(uname, None)
            return {}
        raise AssertionError(method)


TG_CALLS = []


def fake_tg_api(token, method, payload=None, timeout=35):
    TG_CALLS.append((method, payload))
    if method == "getChatMember":
        return {"ok": True, "result": {"status": "member"}}
    if method == "getUpdates":
        return {"ok": True, "result": []}
    return {"ok": True, "result": {"message_id": len(TG_CALLS)}}


bot.tg_api = fake_tg_api
ORIG_RATE = bot.get_usdt_toman_rate
bot.get_usdt_toman_rate = lambda: 100000


def write_json(path, data):
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    # The store only auto-imports a file once; a fixture rewrite in a
    # directory that already has a store must be imported explicitly.
    _p = Path(path)
    if (_p.parent / "store.db").exists() and _p.name in store.KNOWN_FILES:
        store.get_store(_p.parent).import_file(_p)


def read_json(path):
    path = Path(path)
    if path.name in store.KNOWN_FILES:
        return store.load_json(path)
    return json.loads(path.read_text(encoding="utf-8"))


def user_rec(balance=0, **extra):
    rec = {"balance_toman": balance, "first_seen": NOW, "last_seen": NOW, "username": "buyer"}
    rec.update(extra)
    return rec


def ledger_entry(delta, balance, note, **extra):
    entry = {"ts": NOW, "delta": delta, "balance": balance, "note": note}
    entry.update(extra)
    return entry


def order(oid, otype, total, status="approved", pay_method="wallet", gb=0, months=1,
          username=None, created_at=None, **extra):
    rec = {"id": oid, "type": otype, "user_id": UID, "total_toman": total,
           "status": status, "pay_method": pay_method, "gb": gb, "months": months,
           "created_at": NOW - 100 if created_at is None else created_at}
    if username:
        rec["panel_username"] = username
    rec.update(extra)
    return rec


def reset_data(users=None, ledger=None, orders=None, settings=None, resellers=None):
    for marker in DATA.glob("*.corrupt-*"):
        marker.unlink(missing_ok=True)
    (DATA / "users.wallet-pending").unlink(missing_ok=True)
    shutil.rmtree(DATA / "renewal-cooldowns", ignore_errors=True)
    write_json(DATA / "users.json", users or {})
    write_json(DATA / "ledger.json", ledger or {})
    write_json(DATA / "orders.json", orders or {})
    write_json(DATA / "settings.json", settings or {})
    write_json(DATA / "resellers.json", resellers or {})
    write_json(DATA / "invoices.json", {})


def settlement_entries(topup_id):
    ledger = read_json(DATA / "ledger.json")
    op = f"spent-topup-reversal:{topup_id}"
    return [e for e in ledger.get(str(UID), []) if e.get("operation_id") == op]


def t1_data():
    """550k purchase, 300k of it spent from fake top-up TOP1."""
    return dict(
        users={str(UID): user_rec(0), str(ADMIN): user_rec(0, sales_balance_toman=300000)},
        ledger={str(UID): [
            ledger_entry(300000, 300000, "شارژ کیف پول #TOP1", operation_id="topup-credit:TOP1"),
            ledger_entry(250000, 550000, "شارژ کیف پول #TOP2"),
            ledger_entry(-550000, 0, "پرداخت فاکتور 50GB/1M", order_shares={"ORD1": 550000}),
        ]},
        orders={
            "TOP1": order("TOP1", "topup", 300000, pay_method="card", gb=0, months=0,
                          created_at=NOW - 90, credited_at=NOW - 90, credited_revenue_owner=ADMIN),
            "TOP2": order("TOP2", "topup", 250000, pay_method="card", gb=0, months=0,
                          created_at=NOW - 80, credited_at=NOW - 80),
            "ORD1": order("ORD1", "buy", 550000, gb=50, months=1, username="user_a",
                          created_at=NOW - 50, upstream_rates=[]),
        })


class _Server:
    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), miniapp_server.MiniAppHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def req(self, method, path, body=None, headers=None, raw=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(url, data=data, method=method)
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()


def set_auth(uid):
    miniapp_server.MiniAppHandler._auth_user = lambda self, env: ({"id": uid}, False)


def real_init_data(token, uid):
    """Telegram WebApp init data, HMAC-signed exactly as
    miniapp_server.verify_tg_init_data expects (local only)."""
    user = json.dumps({"id": uid, "username": "buyer", "first_name": "Buyer"},
                      separators=(",", ":"))
    auth_date = str(int(time.time()))
    pairs = sorted([("auth_date", auth_date), ("user", user)])
    data_check = "\n".join(f"{k}={v}" for k, v in pairs)
    secret = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    digest = hmac.new(secret, data_check.encode("utf-8"), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode({"auth_date": auth_date, "user": user, "hash": digest})


SRV = _Server()
ORIG_AUTH = miniapp_server.MiniAppHandler._auth_user


# ---------------------------------------------------------------- E1: chat /start
def test_e1_chat_start_and_no_sender():
    print("-- E1 chat /start through handle_text (fake Telegram)")
    reset_data(users={str(UID): user_rec(0)})
    TG_CALLS.clear()
    m = {"message_id": 1, "from": {"id": UID, "username": "buyer", "first_name": "Buyer"},
         "chat": {"id": UID}, "date": NOW, "text": "/start"}
    bot.handle_text(TOKEN, ENV, m)
    sent = [c for c in TG_CALLS if c[0] == "sendMessage"]
    check("E1 /start sends a welcome message via (fake) Telegram",
          len(sent) >= 1 and sent[0][1].get("chat_id") == UID, f"calls={TG_CALLS[:2]}")
    n_before = len(TG_CALLS)
    bot.handle_text(TOKEN, ENV, {"message_id": 2, "chat": {"id": UID}, "date": NOW, "text": "hi"})
    check("E1 update without a sender is ignored, no crash, no Telegram call",
          len(TG_CALLS) == n_before, f"extra calls={TG_CALLS[n_before:]}")


# ------------------------------------------------- E2: chat purchase + renewal
def test_e2_chat_purchase_and_renewal():
    print("-- E2 chat purchase + renewal (fake Telegram + fake panel)")
    reset_data(users={str(UID): user_rec(2000000)})
    panel = FakePanel()
    bot.panel_request = panel.request
    p = bot.calc_price(50, 1, env=ENV)
    total = int(p["total_toman"])
    ok, new_bal = bot.adjust_wallet_balance(UID, -total, "خرید 50GB/1M از چت",
                                            order_shares={"CHAT1": total})
    check("E2 wallet debit succeeds for the chat purchase", ok and new_bal == 2000000 - total,
          f"ok={ok} bal={new_bal} total={total}")
    pu = bot.create_panel_user(ENV, "CHAT1", UID, 50, 1, "wallet")
    check("E2 fake panel creates an active 50GB subscription",
          pu.get("status") == "active" and pu.get("data_limit") == 50 * GB
          and pu.get("expire", 0) > NOW, str(pu))
    uname = pu["username"]
    with bot.orders_lock:
        orders = bot.load_json(bot.ORDERS_PATH)
        orders["CHAT1"] = order("CHAT1", "buy", total, gb=50, months=1, username=uname)
        bot.save_json(bot.ORDERS_PATH, orders)
    saved = read_json(DATA / "orders.json")
    check("E2 purchase order is recorded approved with the panel username",
          saved.get("CHAT1", {}).get("status") == "approved"
          and saved["CHAT1"].get("panel_username") == uname, str(saved.get("CHAT1")))
    before_limit = panel.users[uname]["data_limit"]
    before_exp = panel.users[uname]["expire"]
    pu2 = bot.renew_panel_user(ENV, uname, 50, 1, actor="buyer")
    check("E2 renewal grows the same subscription (50GB more, later expiry)",
          pu2.get("data_limit") == before_limit + 50 * GB and pu2.get("expire") > before_exp,
          f"limit {before_limit // GB}->{pu2.get('data_limit', 0) // GB}GB")
    check("E2 renewed subscription stays active on the panel",
          panel.users[uname]["status"] == "active")


# --------------------------------------- E3: Mini App buy_wallet + renewal
def test_e3_miniapp_buy_and_renew():
    print("-- E3 Mini App buy_wallet purchase + renewal over real HTTP")
    reset_data(users={str(UID): user_rec(2000000)})
    panel = FakePanel()
    bot.panel_request = panel.request
    set_auth(UID)
    try:
        p = bot.calc_price(50, 1, env=ENV)
        total = int(p["total_toman"])
        st, body = SRV.req("POST", "/vpnapp/api/buy_wallet", {"gb": 50, "months": 1})
        d = json.loads(body) if body else {}
        check("E3 Mini App buy_wallet returns 200", st == 200, f"status={st} body={body[:200]}")
        orders = read_json(DATA / "orders.json")
        buys = [o for o in orders.values() if o.get("status") == "approved" and o.get("type") == "buy"]
        check("E3 exactly one approved buy order is recorded", len(buys) == 1, f"orders={orders}")
        uname = buys[0]["panel_username"] if buys else ""
        check("E3 panel subscription is active with 50GB",
              panel.users.get(uname, {}).get("status") == "active"
              and panel.users.get(uname, {}).get("data_limit") == 50 * GB,
              f"uname={uname} panel={panel.users.get(uname)}")
        check("E3 wallet was debited by the exact price",
              read_json(DATA / "users.json")[str(UID)]["balance_toman"] == 2000000 - total,
              f"balance={read_json(DATA / 'users.json')[str(UID)]['balance_toman']} total={total}")
        first_exp = panel.users[uname]["expire"]
        st, body = SRV.req("POST", "/vpnapp/api/buy_wallet",
                           {"gb": 50, "months": 1, "target_username": uname})
        check("E3 Mini App renewal of the same subscription returns 200",
              st == 200, f"status={st} body={body[:200]}")
        check("E3 renewal grows the same subscription, original stays active",
              panel.users[uname]["status"] == "active"
              and panel.users[uname]["data_limit"] == 100 * GB
              and panel.users[uname]["expire"] > first_exp,
              f"panel={panel.users[uname]}")
        orders = read_json(DATA / "orders.json")
        rens = [o for o in orders.values() if o.get("status") == "approved" and o.get("type") == "renew"]
        check("E3 renewal order is recorded as approved", len(rens) == 1, f"orders={orders}")
    finally:
        miniapp_server.MiniAppHandler._auth_user = ORIG_AUTH


# --------------------------- E4: admin cancel 550k/300k via Mini App endpoint
def test_e4_miniapp_admin_cancel_550k():
    print("-- E4 admin cancel via Mini App /admin/revert_order: 550k/300k -> 250k")
    d = t1_data()
    reset_data(**d)
    panel = FakePanel({"user_a": {"status": "active", "data_limit": 50 * GB,
                                  "used_traffic": 0, "expire": NOW + 30 * 86400}})
    bot.panel_request = panel.request
    set_auth(ADMIN)
    try:
        st, body = SRV.req("POST", "/vpnapp/api/admin/revert_order", {"order_id": "TOP1"})
        check("E4 admin revert_order endpoint returns 200", st == 200,
              f"status={st} body={body[:200]}")
    finally:
        miniapp_server.MiniAppHandler._auth_user = ORIG_AUTH
    entries = settlement_entries("TOP1")
    check("E4 exactly one settlement entry", len(entries) == 1, f"got {len(entries)}")
    check("E4 refund is exactly 250000 Toman",
          entries and entries[0]["delta"] == 250000,
          f"got {entries[0]['delta'] if entries else None}")
    check("E4 user balance is 250000 after the refund",
          read_json(DATA / "users.json")[str(UID)]["balance_toman"] == 250000)
    check("E4 panel subscription is disabled",
          panel.users["user_a"]["status"] == "disabled")
    orders = read_json(DATA / "orders.json")
    check("E4 purchase order and top-up are both reverted",
          orders["ORD1"]["status"] == "reverted" and orders["TOP1"]["status"] == "reverted")


# --------------------------------------- E6: shared renewal rollback
def test_e6_shared_renewal_rollback():
    print("-- E6 shared-subscription renewal rollback (original stays active)")
    expire_base = NOW + 30 * 86400
    reset_data(
        users={str(UID): user_rec(0), str(ADMIN): user_rec(0, sales_balance_toman=100000)},
        ledger={str(UID): [
            ledger_entry(200000, 200000, "شارژ کیف پول #TOPL"),
            ledger_entry(-200000, 0, "پرداخت فاکتور 100GB/1M", order_shares={"BASE": 200000}),
            ledger_entry(100000, 100000, "شارژ کیف پول #TOPF", operation_id="topup-credit:TOPF"),
            ledger_entry(-100000, 0, "پرداخت فاکتور 50GB/1M", order_shares={"REN1": 100000}),
        ]},
        orders={
            "TOPL": order("TOPL", "topup", 200000, pay_method="card", gb=0, months=0,
                          created_at=NOW - 1000, credited_at=NOW - 1000),
            "BASE": order("BASE", "buy", 200000, gb=100, months=1, username="shared9",
                          created_at=NOW - 900, upstream_rates=[]),
            "TOPF": order("TOPF", "topup", 100000, pay_method="card", gb=0, months=0,
                          created_at=NOW - 100, credited_at=NOW - 100, credited_revenue_owner=ADMIN),
            "REN1": order("REN1", "renew", 100000, gb=50, months=1, username="shared9",
                          target_username="shared9", created_at=NOW - 50, upstream_rates=[]),
        })
    panel = FakePanel({"shared9": {"status": "active", "data_limit": 150 * GB,
                                   "used_traffic": 0, "expire": expire_base + 30 * 86400}})
    bot.panel_request = panel.request
    ok, msg = bot.revert_approved_order(ENV, "TOPF", token="")
    sub = panel.users["shared9"]
    check("E6 cancel returns True", ok, msg)
    check("E6 original subscription stays active", sub["status"] == "active", sub["status"])
    check("E6 limit shrinks by the renewal only (150->100GB)",
          sub["data_limit"] == 100 * GB, f"got {sub['data_limit'] // GB}GB")
    check("E6 expiry shrinks by the renewal only", sub["expire"] == expire_base,
          f"got {sub['expire']}")
    orders = read_json(DATA / "orders.json")
    check("E6 base order untouched, renewal reverted",
          orders["BASE"]["status"] == "approved" and orders["REN1"]["status"] == "reverted")
    check("E6 no wallet refund for a pure renewal rollback",
          sum(e["delta"] for e in settlement_entries("TOPF")) == 0)


# --------------------------------------- E7: double-settlement prevention
def test_e7_double_settlement():
    print("-- E7 double-settlement prevention")
    d = t1_data()
    reset_data(**d)
    panel = FakePanel({"user_a": {"status": "active", "data_limit": 50 * GB,
                                  "used_traffic": 0, "expire": NOW + 30 * 86400}})
    bot.panel_request = panel.request
    ok, _ = bot.revert_approved_order(ENV, "TOP1", token="")
    check("E7 first cancel succeeds", ok)
    ok2, _ = bot.revert_approved_order(ENV, "TOP1", token="")
    check("E7 cancelling the same top-up again still leaves exactly one settlement",
          len(settlement_entries("TOP1")) == 1, f"second ok={ok2}")
    inv_id, quote = bot.save_payment_quote(
        {"user_id": UID, "method": "usdt", "total_toman": 550000,
         "usdt_amount": 5.5, "usdt_rate": 100000})
    first = bot.claim_invoice(inv_id)
    second = bot.claim_invoice(inv_id)
    check("E7 one invoice can be claimed only once", first is not None and second is None)
    orders = {"O1": {"tx_hash": "0xabc123", "tx_key": "0xabc123"}}
    check("E7 a tx hash already in orders is recognised as used",
          miniapp_server._has_usdt_transaction(orders, "0xabc123")
          and not miniapp_server._has_usdt_transaction(orders, "0xother"))


# --------------------------------------- E8: USDT exact-amount end to end
def test_e8_usdt_exact_end_to_end():
    print("-- E8 USDT exact amount: quote -> on-chain verify -> claim once")
    reset_data(users={str(UID): user_rec(0)})
    set_auth(UID)
    try:
        p = bot.calc_price(50, 1, env=ENV)
        total = int(p["total_toman"])
        expected = round(total / 100000, 2)
        st, body = SRV.req("POST", "/vpnapp/api/payment_quote",
                           {"method": "usdt", "kind": "buy", "gb": 50, "months": 1})
        d = json.loads(body) if body else {}
        check("E8 payment quote returns 200 with the exact amount and recorded rate",
              st == 200 and d.get("usdt_amount") == expected and d.get("usdt_rate") == 100000,
              f"status={st} body={body[:200]} expected={expected}")
        quote_id = d.get("quote_id")
    finally:
        miniapp_server.MiniAppHandler._auth_user = ORIG_AUTH
    receipt = {"blockNumber": "0x100", "blockHash": "0xabc", "status": "0x1",
               "logs": [{"address": bot.BSC_USDT_CONTRACT,
                         "topics": [bot.TRANSFER_TOPIC, "0x" + "0" * 24 + "ab" * 20,
                                    "0x" + "0" * 24 + "00" * 19 + "99"],
                         "data": "0x0"}]}
    wallet = "0x" + "00" * 19 + "99"

    def fake_rpc(rpc, method, params):
        if method == "eth_getTransactionReceipt":
            return dict(receipt)
        if method == "eth_blockNumber":
            return "0x10c"
        if method == "eth_getBlockByNumber":
            return {"hash": "0xabc"}
        raise AssertionError(method)

    orig_rpc = bot.bsc_rpc
    bot.bsc_rpc = fake_rpc
    try:
        receipt["logs"][0]["data"] = hex(int(expected * 10 ** 18))
        ok, msg, paid = bot.verify_bsc_usdt_tx("0xhash", wallet, expected, strict=True)
        check("E8 exact on-chain payment verifies", ok, msg)
        receipt["logs"][0]["data"] = hex(int((expected - 0.0005) * 10 ** 18))
        ok2, msg2, _ = bot.verify_bsc_usdt_tx("0xhash", wallet, expected, strict=True)
        check("E8 0.0005 shortfall is NOT auto-approved (admin review, no cancel)",
              (not ok2) and "بازبینی" in msg2 and "لغو شد" not in msg2, msg2)
        inv = bot.get_invoice(quote_id) if quote_id else None
        check("E8 invoice is neither paid nor cancelled after the mismatch",
              inv is not None and not inv.get("paid") and not inv.get("cancelled"), str(inv))
        receipt["logs"][0]["data"] = hex(int((expected + 0.01) * 10 ** 18))
        ok3, msg3, _ = bot.verify_bsc_usdt_tx("0xhash", wallet, expected, strict=True)
        check("E8 overpayment is NOT auto-approved either",
              (not ok3) and "بازبینی" in msg3, msg3)
    finally:
        bot.bsc_rpc = orig_rpc
    first = bot.claim_invoice(quote_id)
    second = bot.claim_invoice(quote_id)
    check("E8 the same invoice cannot be claimed (credited) twice",
          first is not None and second is None)


# --------------------------- E9: quarantine guard + admin restore
def test_e9_quarantine_guard_and_restore():
    print("-- E9 save_json quarantine guard, then admin restore")
    reset_data(users={str(UID): user_rec(12345)})
    (DATA / "users.json").write_text("{not json", encoding="utf-8")
    try:
        # A corrupt file is only noticed on an explicit import now: loads
        # never re-import a stamped file (a stale copy must not overwrite
        # newer store data). The restore path uses this same import.
        store.get_store(DATA).import_file(DATA / "users.json")
        raised = False
    except ValueError:
        raised = True
    check("E9 corrupt users.json raises on import (no silent wipe)", raised)
    markers = list(DATA.glob("users.json.corrupt-*"))
    check("E9 corrupt file is quarantined aside", len(markers) == 1, f"markers={markers}")
    try:
        bot.save_json(bot.USERS_PATH, {str(UID): user_rec(999)})
        refused = False
    except ValueError:
        refused = True
    check("E9 the next write after quarantine is refused (no empty ledger)",
          refused)
    check("E9 quarantined content is still intact",
          markers and markers[0].read_text(encoding="utf-8") == "{not json")
    # Admin restores the quarantined file, then writes work again.
    markers[0].rename(DATA / "users.json")
    bot.save_json(bot.USERS_PATH, {str(UID): user_rec(777)})
    check("E9 after admin restore, saving works and data is intact",
          read_json(DATA / "users.json")[str(UID)]["balance_toman"] == 777)


# --------------------------- E10: journal crash + two-process settings race
def test_e10_journal_crash_and_settings_race():
    print("-- E10 wallet-journal crash recovery + Mini App vs bot settings race")
    reset_data(users={str(UID): user_rec(1000)},
               ledger={str(UID): [ledger_entry(1000, 1000, "seed")]})
    pending_users = {str(UID): user_rec(5000)}
    pending_ledger = {str(UID): [ledger_entry(1000, 1000, "seed"),
                                 ledger_entry(4000, 5000, "top-up in flight")]}
    write_json(DATA / "users.wallet-pending",
               {"users": pending_users, "ledger": pending_ledger})
    bot.recover_wallet_write(bot.USERS_PATH)
    check("E10 a journal left by a crash is committed on recovery (users)",
          read_json(DATA / "users.json")[str(UID)]["balance_toman"] == 5000)
    check("E10 a journal left by a crash is committed on recovery (ledger)",
          len(read_json(DATA / "ledger.json")[str(UID)]) == 2)
    check("E10 the journal file is removed after recovery",
          not (DATA / "users.wallet-pending").exists())
    # Two processes, one file: Mini App (HTTP, this process) vs a bot subprocess.
    reset_data(settings={})
    helper = TMP / "settings_writer.py"
    helper.write_text(
        "import os, sys\n"
        "sys.path.insert(0, os.environ['PROJ'])\n"
        "import bot\n"
        "for i in range(20):\n"
        "    bot.update_setting({}, 'race_bot_key', i)\n",
        encoding="utf-8")
    env = dict(os.environ, PROJ=str(HERE))
    set_auth(ADMIN)
    proc = subprocess.Popen([sys.executable, str(helper)], env=env)
    try:
        codes = []
        for i in range(20):
            # save_settings only persists allow-listed settings keys, so the
            # Mini App side races on a real one (base_price_per_gb).
            st, _ = SRV.req("POST", "/vpnapp/api/admin/save_settings",
                            {"base_price_per_gb": 20000 + i})
            codes.append(st)
        proc.wait(timeout=120)
    finally:
        miniapp_server.MiniAppHandler._auth_user = ORIG_AUTH
    final = bot.load_json(bot.SETTINGS_PATH)
    check("E10 Mini App + bot subprocess race: no lost update on either key",
          proc.returncode == 0 and all(c == 200 for c in codes)
          and final.get("race_bot_key") == 19 and final.get("base_price_per_gb") == 20019,
          f"rc={proc.returncode} codes={set(codes)} final={final}")


# --------------------------------------- E11: invalid input rejection
def test_e11_invalid_input():
    print("-- E11 invalid input is rejected (Mini App HTTP)")
    reset_data(users={str(UID): user_rec(2000000)})
    panel = FakePanel()
    bot.panel_request = panel.request
    set_auth(UID)
    try:
        st, body = SRV.req("POST", "/vpnapp/api/buy_wallet", {"gb": "abc", "months": 1})
        check("E11 buy_wallet with gb='abc' returns 400, not 500",
              st == 400, f"status={st} body={body[:120]}")
        st, body = SRV.req("POST", "/vpnapp/api/buy_wallet", raw=b"{not json")
        check("E11 malformed JSON body returns 400", st == 400, f"status={st}")
        st, body = SRV.req("POST", "/vpnapp/api/payment_quote",
                           {"method": "cash", "kind": "buy", "gb": 50, "months": 1})
        check("E11 payment_quote with an unknown method returns 400",
              st == 400, f"status={st} body={body[:120]}")
        st, body = SRV.req("GET", "/vpnapp/api/public_calc?gb=abc&months=1")
        check("E11 public_calc with gb='abc' returns 400", st == 400, f"status={st}")
    finally:
        miniapp_server.MiniAppHandler._auth_user = ORIG_AUTH


# --------------------------------------- E12: USDT rate down
def test_e12_rate_down_no_fake_quote():
    print("-- E12 no USDT rate -> no fake quote (503, not 0 USDT)")
    reset_data(users={str(UID): user_rec(0)})
    bot.get_usdt_toman_rate = lambda: (_ for _ in ()).throw(RuntimeError("providers down"))
    set_auth(UID)
    try:
        st, body = SRV.req("POST", "/vpnapp/api/payment_quote",
                           {"method": "usdt", "kind": "buy", "gb": 50, "months": 1})
        check("E12 USDT buy quote with no rate returns 503 (not a 0-USDT quote)",
              st == 503, f"status={st} body={body[:160]}")
        st, body = SRV.req("POST", "/vpnapp/api/payment_quote",
                           {"method": "usdt", "kind": "topup", "amount": 100000})
        check("E12 USDT top-up quote with no rate returns 503",
              st == 503, f"status={st} body={body[:160]}")
    finally:
        miniapp_server.MiniAppHandler._auth_user = ORIG_AUTH
        bot.get_usdt_toman_rate = lambda: 100000


# --------------------------------------- E13: real Telegram init-data auth
def test_e13_real_init_data_auth():
    print("-- E13 real Telegram WebApp init-data HMAC validation (local)")
    reset_data(users={str(UID): user_rec(0)})
    orig_send = bot.send_message
    bot.send_message = lambda *a, **k: None
    try:
        init = real_init_data(TOKEN, UID)
        st, body = SRV.req("GET", "/vpnapp/api/bootstrap",
                           headers={"X-Tg-Init-Data": init})
        d = json.loads(body) if body else {}
        check("E13 correctly HMAC-signed init data authenticates as the real user",
              st == 200 and d.get("user", {}).get("id") == UID
              and d.get("user", {}).get("is_admin") is False,
              f"status={st} body={body[:160]}")
        # Flip the first hex digit of the hash value (robust tamper).
        import re as _re
        m = _re.search(r"hash=([0-9a-f]+)", init)
        bad = init[:m.start(1)] + ("0" if m.group(1)[0] != "0" else "1") + init[m.end(1):]
        st2, body2 = SRV.req("GET", "/vpnapp/api/bootstrap",
                             headers={"X-Tg-Init-Data": bad})
        check("E13 tampered init data is rejected with 401",
              st2 == 401, f"status={st2} body={body2[:120]}")
    finally:
        bot.send_message = orig_send


# --------------------------------------- E5: panel cut + restart (LAST)
def test_e5_cut_then_restart_settles_once():
    print("-- E5 panel PUT applied, confirm GET cut, bot 'restart' -> settles once")
    d = t1_data()
    reset_data(**d)
    panel_users = {"user_a": {"status": "active", "data_limit": 50 * GB,
                              "used_traffic": 0, "expire": NOW + 30 * 86400}}
    panel = FakePanel(panel_users, cut_after_put=True)
    bot.panel_request = panel.request
    ok, msg = bot.revert_approved_order(ENV, "TOP1", token="")
    check("E5 cancel schedules a retry after the cut (returns True)", ok, msg)
    check("E5 panel sub was disabled despite the cut response",
          panel.users["user_a"]["status"] == "disabled")
    check("E5 no settlement yet before the restart",
          len(settlement_entries("TOP1")) == 0)
    check("E5 top-up is still 'reverting' (resume record kept)",
          read_json(DATA / "orders.json")["TOP1"]["status"] == "reverting")
    # --- simulate a bot restart: reload the bot module, re-attach fakes ---
    importlib.reload(bot)
    bot.tg_api = fake_tg_api
    bot.get_usdt_toman_rate = lambda: 100000
    panel2 = FakePanel(panel_users, cut_after_put=False)
    bot.panel_request = panel2.request
    bot.retry_rejected_topups("", ENV)
    entries = settlement_entries("TOP1")
    check("E5 after restart the operation resumes and settles exactly once",
          len(entries) == 1, f"got {len(entries)}")
    check("E5 refund after restart is still exactly 250000",
          entries and entries[0]["delta"] == 250000,
          f"got {entries[0]['delta'] if entries else None}")
    check("E5 top-up is reverted after the restart",
          read_json(DATA / "orders.json")["TOP1"]["status"] == "reverted")
    bot.retry_rejected_topups("", ENV)
    check("E5 a second retry still leaves exactly one settlement",
          len(settlement_entries("TOP1")) == 1)


def main():
    global bot
    try:
        test_e1_chat_start_and_no_sender()
        test_e2_chat_purchase_and_renewal()
        test_e3_miniapp_buy_and_renew()
        test_e4_miniapp_admin_cancel_550k()
        test_e6_shared_renewal_rollback()
        test_e7_double_settlement()
        test_e8_usdt_exact_end_to_end()
        test_e9_quarantine_guard_and_restore()
        test_e10_journal_crash_and_settings_race()
        test_e11_invalid_input()
        test_e12_rate_down_no_fake_quote()
        test_e13_real_init_data_auth()
        test_e5_cut_then_restart_settles_once()
    finally:
        SRV.stop()
        miniapp_server.MiniAppHandler._auth_user = ORIG_AUTH
        bot.get_usdt_toman_rate = ORIG_RATE
    print(f"\n{PASSED.__len__()} passed, {len(FAILED)} failed")
    if FAILED:
        print("FAILED:")
        for name in FAILED:
            print(f"  - {name}")
        sys.exit(1)
    print("ALL SIMULATED E2E TESTS PASSED")


if __name__ == "__main__":
    main()
