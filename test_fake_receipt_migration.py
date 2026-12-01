"""Isolated tests for the fake-receipt migration (round 2, item 1).

The old path (debit_rejected_topup + disable_rejected_topup_subscriptions)
debited the FULL top-up amount and disabled every subscription created after
the top-up, with no per-subscription record or resume. The new path routes a
fake top-up rejection through the ledger-based spent-top-up reversal
(queue_spent_topup_reversal + resume_spent_topup_reversal).

No real Telegram/panel: panel_request is replaced by an in-memory fake and
all state lives in a temporary BOT_DATA_DIR. Run with:
    python3 test_fake_receipt_migration.py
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
    tmp = Path(tempfile.mkdtemp(prefix="fake-receipt-test-"))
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


def reverse_under_lock(bot, env, order_id):
    with bot.orders_lock:
        orders = bot.load_json(bot.ORDERS_PATH)
        return bot.reverse_rejected_topup(env, order_id, orders, "")


def fake_topup_scenario(data, panel_state, cut_after_put=False):
    """550k buy paid from a 300k fake top-up (+250k legit top-up)."""
    data_dir = make_data_dir(
        users={str(UID): user_rec(0), str(ADMIN): user_rec(0, sales_balance_toman=300000)},
        ledger={str(UID): [
            ledger_entry(300000, 300000, "شارژ کیف پول #TOP1", operation_id="topup-credit:TOP1"),
            ledger_entry(250000, 550000, "شارژ کیف پول #TOP2"),
            ledger_entry(-550000, 0, "پرداخت فاکتور 50GB/1M", order_shares={"ORD1": 550000}),
        ]},
        orders={
            "TOP1": order("TOP1", "topup", 300000, pay_method="card", gb=0, months=0,
                          created_at=NOW - 90, credited_at=NOW - 90,
                          credited_revenue_owner=ADMIN, audit_status="pending_review"),
            "TOP2": order("TOP2", "topup", 250000, pay_method="card", gb=0, months=0,
                          created_at=NOW - 80, credited_at=NOW - 80),
            "ORD1": order("ORD1", "buy", 550000, gb=50, months=1, username="user_a",
                          created_at=NOW - 50, upstream_rates=[]),
        })
    bot = load_bot(data_dir)
    bot.panel_request = FakePanel(panel_state, cut_after_put=cut_after_put).request
    return data_dir, bot


# ---------------------------------------------------------------- F1
def test_f1_admin_reject_550_300_refunds_only_250k():
    print("F1: fake top-up rejection 550k buy / 300k fake spent -> refund exactly 250k, once")
    panel_state = {"user_a": {"status": "active", "data_limit": 50 * GB,
                              "used_traffic": 0, "expire": NOW + 30 * 86400}}
    data, bot = fake_topup_scenario(None, panel_state)
    env = base_env(data)
    done, msg = reverse_under_lock(bot, env, "TOP1")
    check("rejection done", done, msg)
    entries = settlement_entries(data, "TOP1")
    check("settlement exactly once", len(entries) == 1, f"got {len(entries)}")
    check("refund exactly 250000", entries[0]["delta"] == 250000 if entries else False)
    users = read_json(data / "users.json")
    check("balance 250000 after refund", users[str(UID)]["balance_toman"] == 250000,
          str(users[str(UID)]["balance_toman"]))
    check("revenue deducted 300000", users[str(ADMIN)]["sales_balance_toman"] == 0)
    check("sub disabled on panel", panel_state["user_a"]["status"] == "disabled")
    orders = read_json(data / "orders.json")
    check("buy reverted", orders["ORD1"]["status"] == "reverted")
    check("topup rejected", orders["TOP1"]["status"] == "rejected")
    check("topup audit fake", orders["TOP1"]["audit_status"] == "fake")
    check("card manual review flagged", users[str(UID)].get("card_manual_review") is True)
    check("no old full-debit marker",
          not any(e.get("note", "").startswith("رد شارژ فوری #")
                  for e in read_json(data / "ledger.json").get(str(UID), [])))
    # --- second call must be a no-op ---
    done2, _ = reverse_under_lock(bot, env, "TOP1")
    check("second rejection still done", done2)
    check("still exactly one settlement", len(settlement_entries(data, "TOP1")) == 1)


# ---------------------------------------------------------------- F2
def test_f2_shared_renewal_only_reduced():
    print("F2: fake top-up spent on a shared-subscription renewal only shrinks that renewal")
    expire_base = NOW + 60 * 86400
    data = make_data_dir(
        users={str(UID): user_rec(0), str(ADMIN): user_rec(0, sales_balance_toman=200000)},
        ledger={str(UID): [
            ledger_entry(200000, 200000, "شارژ کیف پول #TOP1", operation_id="topup-credit:TOP1"),
            ledger_entry(-200000, 0, "پرداخت فاکتور تمدید 50GB/1M", order_shares={"ORD_REN": 200000}),
        ]},
        orders={
            "TOP1": order("TOP1", "topup", 200000, pay_method="card", gb=0, months=0,
                          created_at=NOW - 90, credited_at=NOW - 90,
                          credited_revenue_owner=ADMIN, audit_status="pending_review"),
            "ORD_OLD": order("ORD_OLD", "buy", 400000, pay_method="card", gb=100, months=1,
                             username="user_b", created_at=NOW - 500, upstream_rates=[]),
            "ORD_REN": order("ORD_REN", "renew", 200000, gb=50, months=1, username="user_b",
                             created_at=NOW - 50, upstream_rates=[]),
        })
    panel_state = {"user_b": {"status": "active", "data_limit": 150 * GB,
                              "used_traffic": 0, "expire": expire_base}}
    bot = load_bot(data)
    bot.panel_request = FakePanel(panel_state).request
    done, msg = reverse_under_lock(bot, base_env(data), "TOP1")
    check("rejection done", done, msg)
    check("sub stays active", panel_state["user_b"]["status"] == "active")
    check("limit reduced 150->100GB", panel_state["user_b"]["data_limit"] == 100 * GB,
          str(panel_state["user_b"]["data_limit"]))
    check("expiry reduced by one month", panel_state["user_b"]["expire"] == expire_base - 30 * 86400,
          str(panel_state["user_b"]["expire"]))
    orders = read_json(data / "orders.json")
    check("renewal reverted", orders["ORD_REN"]["status"] == "reverted")
    check("original order still approved", orders["ORD_OLD"]["status"] == "approved")
    check("topup rejected/fake", orders["TOP1"]["status"] == "rejected"
          and orders["TOP1"]["audit_status"] == "fake")
    entries = settlement_entries(data, "TOP1")
    check("no wallet refund for a fully fake renewal", len(entries) == 1 and entries[0]["delta"] == 0,
          str(entries))


# ---------------------------------------------------------------- F3
def test_f3_cut_then_restart_settles_once():
    print("F3: panel PUT applied but confirm GET cut + restart -> settles exactly once")
    panel_state = {"user_a": {"status": "active", "data_limit": 50 * GB,
                              "used_traffic": 0, "expire": NOW + 30 * 86400}}
    data, bot = fake_topup_scenario(None, panel_state, cut_after_put=True)
    env = base_env(data)
    done, msg = reverse_under_lock(bot, env, "TOP1")
    check("first attempt not done (scheduled)", not done, msg)
    check("panel sub was disabled despite cut", panel_state["user_a"]["status"] == "disabled")
    orders = read_json(data / "orders.json")
    check("topup still reverting", orders["TOP1"]["status"] == "reverting", orders["TOP1"]["status"])
    check("no settlement yet", settlement_entries(data, "TOP1") == [])
    check("panel not yet confirmed", not orders["TOP1"]["spent_topup_reversal"]["changes"][0].get("panel_confirmed"))
    # --- simulated restart: fresh module, fresh state read from disk ---
    bot2 = load_bot(data)
    bot2.panel_request = FakePanel(panel_state).request
    bot2.retry_rejected_topups("", env)
    entries = settlement_entries(data, "TOP1")
    check("settlement exactly once after restart", len(entries) == 1, f"got {len(entries)}")
    check("refund still exactly 250000", entries[0]["delta"] == 250000 if entries else False)
    orders = read_json(data / "orders.json")
    check("topup rejected/fake after restart", orders["TOP1"]["status"] == "rejected"
          and orders["TOP1"]["audit_status"] == "fake")
    bot2.retry_rejected_topups("", env)
    check("second retry still one settlement", len(settlement_entries(data, "TOP1")) == 1)


# ---------------------------------------------------------------- F4
def test_f4_unmatchable_withdrawal_manual_review():
    print("F4: withdrawal without a valid order link stays for manual review, nothing moves")
    data = make_data_dir(
        users={str(UID): user_rec(100000), str(ADMIN): user_rec(0, sales_balance_toman=300000)},
        ledger={str(UID): [
            ledger_entry(300000, 300000, "شارژ کیف پول #TOP1", operation_id="topup-credit:TOP1"),
            ledger_entry(-100000, 200000, "پرداخت فاکتور 50GB/1M"),
            ledger_entry(-100000, 100000, "پرداخت فاکتور 50GB/1M"),
        ]},
        orders={
            "TOP1": order("TOP1", "topup", 300000, pay_method="card", gb=0, months=0,
                          created_at=NOW - 90, credited_at=NOW - 90,
                          credited_revenue_owner=ADMIN, audit_status="pending_review"),
        })
    panel = FakePanel({"user_a": {"status": "active", "data_limit": 50 * GB,
                                  "used_traffic": 0, "expire": NOW + 30 * 86400}})
    bot = load_bot(data)
    bot.panel_request = panel.request
    before = read_json(data / "ledger.json")
    done, msg = reverse_under_lock(bot, base_env(data), "TOP1")
    check("not done", not done, msg)
    check("manual review reason recorded", msg.startswith("بررسی دستی:"), msg)
    orders = read_json(data / "orders.json")
    check("review reason stored on order",
          orders["TOP1"].get("spent_topup_review_reason", "").startswith("بررسی دستی:"))
    check("topup still approved", orders["TOP1"]["status"] == "approved")
    check("still rejecting_topup for admin", orders["TOP1"]["audit_status"] == "rejecting_topup")
    check("balance untouched", read_json(data / "users.json")[str(UID)]["balance_toman"] == 100000)
    check("ledger untouched", read_json(data / "ledger.json") == before)
    check("panel never touched", panel.puts == 0)


# ---------------------------------------------------------------- F5
def test_f5_legacy_old_marker_finishes_per_sub():
    print("F5: legacy order with the old full-debit marker finishes panel work per sub, no double debit")
    panel_state = {"user_a": {"status": "disabled", "data_limit": 50 * GB,
                              "used_traffic": 0, "expire": NOW + 30 * 86400},
                   "user_b": {"status": "active", "data_limit": 50 * GB,
                              "used_traffic": 0, "expire": NOW + 30 * 86400}}
    data = make_data_dir(
        users={str(UID): user_rec(0, card_manual_review=True),
               str(ADMIN): user_rec(0, sales_balance_toman=0)},
        ledger={str(UID): [
            ledger_entry(300000, 300000, "شارژ کیف پول #TOP1", operation_id="topup-credit:TOP1"),
            ledger_entry(-300000, 0, "رد شارژ فوری #TOP1"),
        ]},
        orders={
            "TOP1": order("TOP1", "topup", 300000, pay_method="card", gb=0, months=0,
                          created_at=NOW - 90, credited_at=NOW - 90,
                          credited_revenue_owner=ADMIN, audit_status="rejecting_topup",
                          rejection_subscriptions=["user_a", "user_b"]),
        })
    panel = FakePanel(panel_state)
    bot = load_bot(data)
    bot.panel_request = panel.request
    done, msg = reverse_under_lock(bot, base_env(data), "TOP1")
    check("legacy rejection done", done, msg)
    check("only the pending sub was PUT", panel.puts == 1, f"puts={panel.puts}")
    check("user_b now disabled", panel_state["user_b"]["status"] == "disabled")
    orders = read_json(data / "orders.json")
    check("both disables recorded", orders["TOP1"].get("rejection_disabled") == ["user_a", "user_b"],
          str(orders["TOP1"].get("rejection_disabled")))
    check("topup rejected/fake", orders["TOP1"]["status"] == "rejected"
          and orders["TOP1"]["audit_status"] == "fake")
    check("balance untouched", read_json(data / "users.json")[str(UID)]["balance_toman"] == 0)
    check("no ledger-route settlement", settlement_entries(data, "TOP1") == [])


# ---------------------------------------------------------------- F6
def test_f6_fresh_shared_purchase_reduced_not_disabled():
    print("F6: fresh purchase on a shared subscription is reduced, sub stays active")
    panel_state = {"user_a": {"status": "active", "data_limit": 100 * GB,
                              "used_traffic": 0, "expire": NOW + 60 * 86400}}
    data = make_data_dir(
        users={str(UID): user_rec(0), str(ADMIN): user_rec(0, sales_balance_toman=300000)},
        ledger={str(UID): [
            ledger_entry(300000, 300000, "شارژ کیف پول #TOP1", operation_id="topup-credit:TOP1"),
            ledger_entry(250000, 550000, "شارژ کیف پول #TOP2"),
            ledger_entry(-550000, 0, "پرداخت فاکتور 50GB/1M", order_shares={"ORD1": 550000}),
        ]},
        orders={
            "TOP1": order("TOP1", "topup", 300000, pay_method="card", gb=0, months=0,
                          created_at=NOW - 90, credited_at=NOW - 90,
                          credited_revenue_owner=ADMIN, audit_status="pending_review"),
            "TOP2": order("TOP2", "topup", 250000, pay_method="card", gb=0, months=0,
                          created_at=NOW - 80, credited_at=NOW - 80),
            "ORD1": order("ORD1", "buy", 550000, gb=50, months=1, username="user_a",
                          created_at=NOW - 50, upstream_rates=[]),
            "ORD_OTHER": order("ORD_OTHER", "buy", 500000, pay_method="card", gb=50, months=1,
                               username="user_a", created_at=NOW - 500, upstream_rates=[]),
        })
    bot = load_bot(data)
    bot.panel_request = FakePanel(panel_state).request
    done, msg = reverse_under_lock(bot, base_env(data), "TOP1")
    check("rejection done", done, msg)
    check("sub stays active", panel_state["user_a"]["status"] == "active")
    check("limit reduced 100->50GB", panel_state["user_a"]["data_limit"] == 50 * GB,
          str(panel_state["user_a"]["data_limit"]))
    check("expiry unchanged", panel_state["user_a"]["expire"] == NOW + 60 * 86400)
    orders = read_json(data / "orders.json")
    check("fake-paid order reverted", orders["ORD1"]["status"] == "reverted")
    check("other order still approved", orders["ORD_OTHER"]["status"] == "approved")
    entries = settlement_entries(data, "TOP1")
    check("refund exactly 250000", len(entries) == 1 and entries[0]["delta"] == 250000, str(entries))


# ---------------------------------------------------------------- F7
def test_f7_admin_callback_rejects_fake_topup():
    print("F7: admin 'fake receipt' callback routes through the ledger reversal")
    panel_state = {"user_a": {"status": "active", "data_limit": 50 * GB,
                              "used_traffic": 0, "expire": NOW + 30 * 86400}}
    data, bot = fake_topup_scenario(None, panel_state)
    env = base_env(data)
    calls = []
    sent = []

    def fake_tg_api(token, method, payload=None, timeout=35):
        calls.append((method, payload or {}))
        return {"ok": True, "result": {}}

    bot.tg_api = fake_tg_api
    bot.send_message = lambda token, chat_id, text, **kw: sent.append((chat_id, text))
    bot.panel_request = FakePanel(panel_state).request
    cb = {"id": "cb1", "from": {"id": ADMIN}, "data": "adm_audit_fake:TOP1",
          "message": {"chat": {"id": ADMIN}, "message_id": 7, "text": "audit"}}
    bot.handle_callback("", env, cb)
    orders = read_json(data / "orders.json")
    check("topup rejected/fake via callback", orders["TOP1"]["status"] == "rejected"
          and orders["TOP1"]["audit_status"] == "fake")
    check("refund exactly 250000 via callback",
          len(settlement_entries(data, "TOP1")) == 1
          and settlement_entries(data, "TOP1")[0]["delta"] == 250000)
    check("sub disabled via callback", panel_state["user_a"]["status"] == "disabled")
    check("callback answered 'receipt rejected'",
          any(m == "answerCallbackQuery" and "رسید رد شد" in (p.get("text") or "")
              for m, p in calls), str(calls))
    check("user notified", any(chat == UID and "تأیید نشد" in text for chat, text in sent),
          str(sent))


def main():
    tests = [test_f1_admin_reject_550_300_refunds_only_250k,
             test_f2_shared_renewal_only_reduced,
             test_f3_cut_then_restart_settles_once,
             test_f4_unmatchable_withdrawal_manual_review,
             test_f5_legacy_old_marker_finishes_per_sub,
             test_f6_fresh_shared_purchase_reduced_not_disabled,
             test_f7_admin_callback_rejects_fake_topup]
    passed = 0
    for test in tests:
        try:
            test()
            passed += 1
        except Exception as exc:
            print(f"  [FAIL] {test.__name__}: {exc}")
            raise
    print(f"\n{passed}/{len(tests)} fake-receipt migration tests passed")


if __name__ == "__main__":
    main()
