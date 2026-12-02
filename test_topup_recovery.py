"""Isolated tests for the spent-top-up reversal (topup_recovery patch).

No real Telegram/panel: panel_request is replaced by an in-memory fake and
all state lives in a temporary BOT_DATA_DIR. Run with:
    python3 test_topup_recovery.py
"""
import importlib
import json
import os
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import store

GB = 1024 ** 3
NOW = int(time.time())
UID = 111
ADMIN = 999


class FakePanel:
    """In-memory panel. PUT applies immediately; with cut_after_put the GET
    that confirms the PUT raises, simulating a cut response."""

    def __init__(self, users, cut_after_put=False):
        self.users = users
        self.cut_after_put = cut_after_put
        self.cut_armed = False
        self.puts = 0

    def request(self, env, path, method="GET", body=None):
        uname = urllib.parse.unquote(path.rsplit("/", 1)[-1])
        if method == "GET":
            if self.cut_after_put and self.cut_armed:
                self.cut_armed = False
                raise RuntimeError("connection cut after panel PUT")
            return dict(self.users[uname])
        if method == "PUT":
            self.users[uname].update(body or {})
            self.puts += 1
            if self.cut_after_put:
                self.cut_armed = True
            return dict(self.users[uname])
        if method == "DELETE":
            del self.users[uname]
            return {}
        raise AssertionError(method)


def load_bot(data_dir):
    os.environ["BOT_DATA_DIR"] = str(data_dir)
    for name in ("bot", "topup_recovery"):
        sys.modules.pop(name, None)
    return importlib.import_module("bot")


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


def ledger_entry(delta, balance, note, **extra):
    entry = {"ts": NOW, "delta": delta, "balance": balance, "note": note}
    entry.update(extra)
    return entry


def base_env(data_dir):
    return {"ADMIN_IDS": str(ADMIN), "ROOT_DIR": str(data_dir),
            "PANEL_URL": "http://127.0.0.1:9", "PANEL_USER": "x", "PANEL_PASS": "y"}


def make_data_dir(users, ledger, orders, resellers=None):
    tmp = Path(tempfile.mkdtemp(prefix="topup-test-"))
    (tmp / "tenants").mkdir(exist_ok=True)
    write_json(tmp / "users.json", users)
    write_json(tmp / "ledger.json", ledger)
    write_json(tmp / "orders.json", orders)
    write_json(tmp / "resellers.json", resellers or {})
    write_json(tmp / "settings.json", {})
    return tmp


def user_rec(balance=0, **extra):
    rec = {"balance_toman": balance, "first_seen": NOW, "last_seen": NOW, "username": "buyer"}
    rec.update(extra)
    return rec


def order(oid, otype, total, status="approved", pay_method="wallet", gb=0, months=1,
          username=None, created_at=None, **extra):
    rec = {"id": oid, "type": otype, "user_id": UID, "total_toman": total,
           "status": status, "pay_method": pay_method, "gb": gb, "months": months,
           "created_at": NOW - 100 if created_at is None else created_at}
    if username:
        rec["panel_username"] = username
    rec.update(extra)
    return rec


def settlement_entries(data_dir, topup_id):
    ledger = read_json(data_dir / "ledger.json")
    op = f"spent-topup-reversal:{topup_id}"
    return [e for e in ledger.get(str(UID), []) if e.get("operation_id") == op]


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(f"{name}: {detail}")


# ---------------------------------------------------------------- T1
def test_t1_550k_300k_fake_refunds_250k():
    print("T1: 550k purchase, 300k spent from fake top-up -> refund exactly 250k")
    data = make_data_dir(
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
    bot = load_bot(data)
    panel = FakePanel({"user_a": {"status": "active", "data_limit": 50 * GB,
                                  "used_traffic": 0, "expire": NOW + 30 * 86400}})
    bot.panel_request = panel.request
    ok, msg = bot.revert_approved_order(base_env(data), "TOP1", token="")
    check("revert returns True", ok, msg)
    users = read_json(data / "users.json")
    orders = read_json(data / "orders.json")
    entries = settlement_entries(data, "TOP1")
    check("exactly one settlement entry", len(entries) == 1, f"got {len(entries)}")
    check("refund is exactly 250000", entries[0]["delta"] == 250000, f"got {entries[0]['delta']}")
    check("user balance is 250000", users[str(UID)]["balance_toman"] == 250000,
          f"got {users[str(UID)]['balance_toman']}")
    check("revenue deducted 300000", users[str(ADMIN)]["sales_balance_toman"] == 0,
          f"got {users[str(ADMIN)]['sales_balance_toman']}")
    check("sub disabled on panel", panel.users["user_a"]["status"] == "disabled")
    check("order reverted", orders["ORD1"]["status"] == "reverted")
    check("topup reverted", orders["TOP1"]["status"] == "reverted")


def test_plan_math():
    print("T0: plan_topup_recovery math 550k/300k -> 250k")
    sys.path.insert(0, str(HERE))
    from topup_recovery import plan_topup_recovery
    plan = plan_topup_recovery(300000, 0, [
        {"id": "ORD1", "sequence": 1, "paid": 550000, "gb": 50, "months": 1, "renewal": False}])
    check("wallet_debit 0", plan["wallet_debit"] == 0, str(plan))
    check("refund 250000", plan["changes"][0]["wallet_refund"] == 250000, str(plan))
    check("action disable", plan["changes"][0]["action"] == "disable")


# ---------------------------------------------------------------- T2
def test_t2_cut_response_then_restart_settles_once():
    print("T2: panel PUT applied but confirm GET cut + restart -> settles exactly once")
    data = make_data_dir(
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
    panel_state = {"user_a": {"status": "active", "data_limit": 50 * GB,
                              "used_traffic": 0, "expire": NOW + 30 * 86400}}
    bot = load_bot(data)
    bot.panel_request = FakePanel(panel_state, cut_after_put=True).request
    ok, msg = bot.revert_approved_order(base_env(data), "TOP1", token="")
    check("revert schedules retry (True)", ok, msg)
    check("panel sub was disabled despite cut", panel_state["user_a"]["status"] == "disabled")
    orders = read_json(data / "orders.json")
    check("topup still reverting", orders["TOP1"]["status"] == "reverting", orders["TOP1"]["status"])
    check("no settlement yet", settlement_entries(data, "TOP1") == [])
    check("panel not yet confirmed", not orders["TOP1"]["spent_topup_reversal"]["changes"][0].get("panel_confirmed"))
    # --- simulated restart: fresh module, fresh state read from disk ---
    bot2 = load_bot(data)
    bot2.panel_request = FakePanel(panel_state).request
    bot2.retry_rejected_topups("", base_env(data))
    entries = settlement_entries(data, "TOP1")
    check("settlement exactly once after restart", len(entries) == 1, f"got {len(entries)}")
    check("refund still exactly 250000", entries[0]["delta"] == 250000 if entries else False)
    orders = read_json(data / "orders.json")
    check("topup reverted after restart", orders["TOP1"]["status"] == "reverted")
    # --- a second retry must not settle again ---
    bot2.retry_rejected_topups("", base_env(data))
    check("second retry still one settlement", len(settlement_entries(data, "TOP1")) == 1)


# ---------------------------------------------------------------- T3
def test_t3_shared_renewal_keeps_sub_active():
    print("T3: cancelling a shared-subscription renewal only shrinks that renewal")
    expire_base = NOW + 30 * 86400
    data = make_data_dir(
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
    bot = load_bot(data)
    panel = FakePanel({"shared9": {"status": "active", "data_limit": 150 * GB,
                                   "used_traffic": 0, "expire": expire_base + 30 * 86400}})
    bot.panel_request = panel.request
    ok, msg = bot.revert_approved_order(base_env(data), "TOPF", token="")
    check("revert returns True", ok, msg)
    sub = panel.users["shared9"]
    check("sub stays active", sub["status"] == "active", sub["status"])
    check("limit shrinks by renewal only (150->100GB)", sub["data_limit"] == 100 * GB,
          f"got {sub['data_limit'] // GB}GB")
    check("expire shrinks by renewal only", sub["expire"] == expire_base, f"got {sub['expire']}")
    orders = read_json(data / "orders.json")
    check("base order untouched", orders["BASE"]["status"] == "approved")
    check("renewal reverted", orders["REN1"]["status"] == "reverted")
    check("no wallet refund", sum(e["delta"] for e in settlement_entries(data, "TOPF")) == 0)


# ---------------------------------------------------------------- T4
def _t4_data(extra_orders=None):
    orders = {
        "TOPF": order("TOPF", "topup", 200000, pay_method="card", gb=0, months=0,
                      created_at=NOW - 100, credited_at=NOW - 100, credited_revenue_owner=ADMIN),
        "F": order("F", "buy", 200000, gb=50, months=1, username="shared1",
                   created_at=NOW - 50, upstream_rates=[]),
        "H": order("H", "buy", 400000, pay_method="card", gb=100, months=1, username="shared1",
                   created_at=NOW - 5000, upstream_rates=[]),
    }
    if extra_orders:
        orders.update(extra_orders)
    return make_data_dir(
        users={str(UID): user_rec(0), str(ADMIN): user_rec(0, sales_balance_toman=200000)},
        ledger={str(UID): [
            ledger_entry(200000, 200000, "شارژ کیف پول #TOPF", operation_id="topup-credit:TOPF"),
            ledger_entry(-200000, 0, "پرداخت فاکتور 50GB/1M", order_shares={"F": 200000}),
        ]},
        orders=orders)


def test_t4_fresh_shared_purchase_reduced_not_disabled():
    print("T4: fresh purchase on a shared sub -> only its GB is removed, no manual review")
    data = _t4_data()
    bot = load_bot(data)
    panel = FakePanel({"shared1": {"status": "active", "data_limit": 150 * GB,
                                   "used_traffic": 0, "expire": NOW + 30 * 86400}})
    bot.panel_request = panel.request
    ok, msg = bot.revert_approved_order(base_env(data), "TOPF", token="")
    check("revert returns True (no manual review)", ok, msg)
    sub = panel.users["shared1"]
    check("sub stays active", sub["status"] == "active", sub["status"])
    check("limit 150->100GB", sub["data_limit"] == 100 * GB, f"got {sub['data_limit'] // GB}GB")
    check("expire untouched", sub["expire"] == NOW + 30 * 86400)
    orders = read_json(data / "orders.json")
    check("healthy order untouched", orders["H"]["status"] == "approved")
    check("fake-funded order reverted", orders["F"]["status"] == "reverted")


def test_t4b_same_second_direct_order_goes_to_manual_review():
    print("T4b: same-second direct-payment order on the same sub -> manual review, not a guess")
    data = _t4_data({"D": order("D", "buy", 300000, pay_method="card", gb=30, months=1,
                                username="shared1", created_at=NOW - 50, upstream_rates=[])})
    bot = load_bot(data)
    panel = FakePanel({"shared1": {"status": "active", "data_limit": 180 * GB,
                                   "used_traffic": 0, "expire": NOW + 30 * 86400}})
    bot.panel_request = panel.request
    ok, msg = bot.revert_approved_order(base_env(data), "TOPF", token="")
    check("revert returns False (manual review)", not ok, msg)
    check("message asks for manual review", "بررسی دستی" in msg, msg)
    orders = read_json(data / "orders.json")
    check("review reason recorded", "بررسی دستی" in (orders["TOPF"].get("spent_topup_review_reason") or ""))


# ---------------------------------------------------------------- T5
def test_t5_reseller_upstream_and_metrics_reversed_once():
    print("T5: reseller order -> upstream refunded by recorded rate, metrics reversed once")
    up_dir = Path(tempfile.mkdtemp(prefix="topup-upstream-"))
    write_json(up_dir / "users.json", {"777": user_rec(0)})
    write_json(up_dir / "ledger.json", {})
    data = make_data_dir(
        users={str(UID): user_rec(0), str(ADMIN): user_rec(0, sales_balance_toman=100000)},
        ledger={str(UID): [
            ledger_entry(100000, 100000, "شارژ کیف پول #TOPF", operation_id="topup-credit:TOPF"),
            ledger_entry(-100000, 0, "پرداخت فاکتور 20GB/1M", order_shares={"R": 100000}),
        ]},
        orders={
            "TOPF": order("TOPF", "topup", 100000, pay_method="card", gb=0, months=0,
                          created_at=NOW - 100, credited_at=NOW - 100, credited_revenue_owner=ADMIN),
            "R": order("R", "reseller_buy", 100000, pay_method="reseller_wallet", gb=20, months=1,
                       username="res_a", created_at=NOW - 50,
                       upstream_rates=[{"wallet": str(up_dir / "users.json"), "owner": 777, "ppg": 5000}]),
        },
        resellers={str(UID): {"user_id": UID, "total_gb_sold": 20, "accounts_created": 1, "active": True}})
    bot = load_bot(data)
    panel = FakePanel({"res_a": {"status": "active", "data_limit": 20 * GB,
                                 "used_traffic": 0, "expire": NOW + 30 * 86400}})
    bot.panel_request = panel.request
    ok, msg = bot.revert_approved_order(base_env(data), "TOPF", token="")
    check("revert returns True", ok, msg)
    up_users = read_json(up_dir / "users.json")
    check("upstream refunded 20GB*5000=100000", up_users["777"]["balance_toman"] == 100000,
          f"got {up_users['777']['balance_toman']}")
    up_ledger = read_json(up_dir / "ledger.json")
    eff = [e for e in up_ledger.get("777", []) if e.get("operation_id", "").endswith(":upstream:0")]
    check("upstream effect recorded once", len(eff) == 1, f"got {len(eff)}")
    res = read_json(data / "resellers.json")[str(UID)]
    check("reseller GB metric reversed", res["total_gb_sold"] == 0, str(res))
    check("reseller account metric reversed", res["accounts_created"] == 0, str(res))
    check("sub disabled", panel.users["res_a"]["status"] == "disabled")
    # resume again: everything must stay exactly-once
    orders = read_json(data / "orders.json")
    bot.resume_spent_topup_reversal(base_env(data), "TOPF", orders)
    check("upstream still 100000 after 2nd resume",
          read_json(up_dir / "users.json")["777"]["balance_toman"] == 100000)
    res = read_json(data / "resellers.json")[str(UID)]
    check("metrics still 0/0 after 2nd resume", res["total_gb_sold"] == 0 and res["accounts_created"] == 0, str(res))


# ---------------------------------------------------------------- T6
def test_t6_stale_snapshot_replans_instead_of_locking():
    print("T6: concurrent change between queue and reserve -> re-plan, never a permanent lock")
    data = make_data_dir(
        users={str(UID): user_rec(100000), str(ADMIN): user_rec(0, sales_balance_toman=300000)},
        ledger={str(UID): [
            ledger_entry(300000, 300000, "شارژ کیف پول #TOPF", operation_id="topup-credit:TOPF"),
            ledger_entry(250000, 550000, "شارژ کیف پول #TOPL"),
            ledger_entry(-450000, 100000, "پرداخت فاکتور 45GB/1M", order_shares={"A": 450000}),
        ]},
        orders={
            "TOPF": order("TOPF", "topup", 300000, pay_method="card", gb=0, months=0,
                          created_at=NOW - 100, credited_at=NOW - 100, credited_revenue_owner=ADMIN),
            "TOPL": order("TOPL", "topup", 250000, pay_method="card", gb=0, months=0,
                          created_at=NOW - 90, credited_at=NOW - 90),
            "A": order("A", "buy", 450000, gb=45, months=1, username="user_a",
                       created_at=NOW - 50, upstream_rates=[]),
        })
    bot = load_bot(data)
    panel = FakePanel({"user_a": {"status": "active", "data_limit": 45 * GB,
                                  "used_traffic": 0, "expire": NOW + 30 * 86400}})
    bot.panel_request = panel.request
    env = base_env(data)
    orders = read_json(data / "orders.json")
    bot.queue_spent_topup_reversal(env, "TOPF", orders)
    ledger = read_json(data / "ledger.json")
    reserve = [e for e in ledger[str(UID)] if e.get("operation_id") == "spent-topup-reserve:TOPF"]
    check("reserve entry exists right after queue (atomic)", len(reserve) == 1, f"got {len(reserve)}")
    check("balance reserved 100000 -> 0", read_json(data / "users.json")[str(UID)]["balance_toman"] == 0)
    # --- simulate the old race: reserve entry lost, a legitimate +50k credit lands ---
    ledger[str(UID)] = [e for e in ledger[str(UID)] if e.get("operation_id") != "spent-topup-reserve:TOPF"]
    ledger[str(UID)].append(ledger_entry(50000, 50000, "شارژ کیف پول #TOPL2"))
    write_json(data / "ledger.json", ledger)
    users = read_json(data / "users.json")
    users[str(UID)]["balance_toman"] = 50000
    write_json(data / "users.json", users)
    orders = read_json(data / "orders.json")
    bot.resume_spent_topup_reversal(env, "TOPF", orders)  # must re-plan, not raise
    entries = settlement_entries(data, "TOPF")
    check("settlement exactly once after re-plan", len(entries) == 1, f"got {len(entries)}")
    # fresh plan: balance 50k -> debit 50k, outstanding 250k, A 450k -> clean 200k
    check("refund is re-planned 200000", entries[0]["delta"] == 200000 if entries else False,
          f"got {entries[0]['delta'] if entries else None}")
    orders = read_json(data / "orders.json")
    check("topup reverted (not stuck reverting)", orders["TOPF"]["status"] == "reverted")
    check("order disabled", panel.users["user_a"]["status"] == "disabled")
    bot.retry_rejected_topups("", env)
    check("retry still one settlement", len(settlement_entries(data, "TOPF")) == 1)


# ---------------------------------------------------------------- T7
def _t7_data(extra_orders=None):
    orders = {
        "TOPF": order("TOPF", "topup", 300000, pay_method="card", gb=0, months=0,
                      created_at=NOW - 100, credited_at=NOW - 100, credited_revenue_owner=ADMIN),
        "OLD": order("OLD", "buy", 100000, gb=10, months=1, username="old_u",
                     created_at=NOW - 50, upstream_rates=[]),
        "NEW": order("NEW", "buy", 200000, gb=20, months=1, username="new_u",
                     created_at=NOW - 50, upstream_rates=[]),
    }
    if extra_orders:
        orders.update(extra_orders)
    return make_data_dir(
        users={str(UID): user_rec(0), str(ADMIN): user_rec(0, sales_balance_toman=300000)},
        ledger={str(UID): [
            ledger_entry(300000, 300000, "شارژ کیف پول #TOPF", operation_id="topup-credit:TOPF"),
            ledger_entry(-100000, 200000, "پرداخت فاکتور 10GB/1M", order_shares={"OLD": 100000}),
            ledger_entry(-200000, 0, "پرداخت فاکتور 20GB/1M", order_shares={"NEW": 200000}),
        ]},
        orders=orders)


def test_t7_same_second_orders_ordered_by_ledger():
    print("T7: two orders in the same second -> ledger sequence decides, newest first")
    data = _t7_data()
    bot = load_bot(data)
    panel = FakePanel({
        "old_u": {"status": "active", "data_limit": 10 * GB, "used_traffic": 0, "expire": NOW + 30 * 86400},
        "new_u": {"status": "active", "data_limit": 20 * GB, "used_traffic": 0, "expire": NOW + 30 * 86400},
    })
    bot.panel_request = panel.request
    env = base_env(data)
    orders = read_json(data / "orders.json")
    bot.queue_spent_topup_reversal(env, "TOPF", orders)
    plan = read_json(data / "orders.json")["TOPF"]["spent_topup_reversal"]
    got = [c["order_id"] for c in plan["changes"]]
    check("plan order is NEW then OLD (ledger order)", got == ["NEW", "OLD"], f"got {got}")
    bot.resume_spent_topup_reversal(env, "TOPF", read_json(data / "orders.json"))
    check("both subs disabled", panel.users["old_u"]["status"] == "disabled"
          and panel.users["new_u"]["status"] == "disabled")
    check("refund 0 (both fully fake-funded)",
          sum(e["delta"] for e in settlement_entries(data, "TOPF")) == 0)


def test_t7b_non_order_debit_does_not_block():
    print("T7b: a manual admin debit after the anchor does not block the cancellation")
    data = _t7_data()
    # insert a manual admin debit between the anchor and the purchases
    ledger = read_json(data / "ledger.json")
    entries = ledger[str(UID)]
    entries.insert(1, ledger_entry(-5000, 295000, "تغییر دستی مدیریت"))
    entries[2]["balance"] = 195000
    entries[3]["balance"] = -5000
    # fix balances consistently: recompute from the running total
    bal = 0
    for e in entries:
        bal += e["delta"]
        e["balance"] = bal
    write_json(data / "ledger.json", ledger)
    users = read_json(data / "users.json")
    users[str(UID)]["balance_toman"] = bal
    write_json(data / "users.json", users)
    bot = load_bot(data)
    panel = FakePanel({
        "old_u": {"status": "active", "data_limit": 10 * GB, "used_traffic": 0, "expire": NOW + 30 * 86400},
        "new_u": {"status": "active", "data_limit": 20 * GB, "used_traffic": 0, "expire": NOW + 30 * 86400},
    })
    bot.panel_request = panel.request
    ok, msg = bot.revert_approved_order(base_env(data), "TOPF", token="")
    check("revert returns True despite manual debit", ok, msg)


# ---------------------------------------------------------------- T8
def test_t8_spent_manual_topup_reverses_like_card():
    print("T8: manual admin top-up 500k, 150k spent on a wallet order -> reversal works")
    data = make_data_dir(
        users={str(UID): user_rec(350000), str(ADMIN): user_rec(0, sales_balance_toman=500000)},
        ledger={str(UID): [
            ledger_entry(500000, 500000, "شارژ کیف پول #TOP1", operation_id="topup-credit:TOP1"),
            ledger_entry(-150000, 350000, "پرداخت فاکتور 30GB/1M", order_shares={"ORD1": 150000}),
        ]},
        orders={
            "TOP1": order("TOP1", "topup", 500000, pay_method="admin_miniapp", gb=0, months=0,
                          created_at=NOW - 90, credited_at=NOW - 90, credited_revenue_owner=ADMIN),
            "ORD1": order("ORD1", "buy", 150000, gb=30, months=1, username="user_a",
                          created_at=NOW - 50, upstream_rates=[]),
        })
    bot = load_bot(data)
    panel = FakePanel({"user_a": {"status": "active", "data_limit": 30 * GB,
                                  "used_traffic": 0, "expire": NOW + 30 * 86400}})
    bot.panel_request = panel.request
    ok, msg = bot.revert_approved_order(base_env(data), "TOP1", token="")
    check("revert returns True (no manual-review block)", ok, msg)
    users = read_json(data / "users.json")
    orders = read_json(data / "orders.json")
    check("user balance is 0 (unspent 350k taken back, spent order reversed)",
          users[str(UID)]["balance_toman"] == 0, f"got {users[str(UID)]['balance_toman']}")
    check("revenue deducted 500000 (top-up credit unwound)",
          users[str(ADMIN)]["sales_balance_toman"] == 0,
          f"got {users[str(ADMIN)]['sales_balance_toman']}")
    check("sub disabled on panel", panel.users["user_a"]["status"] == "disabled")
    check("order reverted", orders["ORD1"]["status"] == "reverted")
    check("topup reverted", orders["TOP1"]["status"] == "reverted")


def main():
    tests = [test_plan_math, test_t1_550k_300k_fake_refunds_250k,
             test_t2_cut_response_then_restart_settles_once,
             test_t3_shared_renewal_keeps_sub_active,
             test_t4_fresh_shared_purchase_reduced_not_disabled,
             test_t4b_same_second_direct_order_goes_to_manual_review,
             test_t5_reseller_upstream_and_metrics_reversed_once,
             test_t6_stale_snapshot_replans_instead_of_locking,
             test_t7_same_second_orders_ordered_by_ledger,
             test_t7b_non_order_debit_does_not_block,
             test_t8_spent_manual_topup_reverses_like_card]
    failed = 0
    for test in tests:
        try:
            test()
            print(f"  => {test.__name__}: PASS\n")
        except Exception as exc:
            failed += 1
            print(f"  => {test.__name__}: FAIL: {exc!r}\n")
    print(f"{len(tests) - failed}/{len(tests)} tests passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
