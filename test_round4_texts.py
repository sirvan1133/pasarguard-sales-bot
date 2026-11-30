"""Round 4: clear Persian texts (display only) + one card per wallet payment.

Screenshot case first: in the reseller activity feed every wallet-paid
purchase and every top-up used to show TWICE — once as an order card and
once as a separate wallet card with the same amount and the same time.
The backend now merges each ledger row into its order card (exact match
only: order_shares, or an old "پرداخت فاکتور" debit with the same second +
amount, or a top-up credit linked by operation_id / note / manual pairing),
so one payment makes exactly one card and the shown withdrawals add up to
the real total instead of double. Balance labels are unified to
"موجودی بعد: X تومان" everywhere.

Run: python3 test_round4_texts.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
NOW = int(datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc).timestamp())
FAILED = []


def check(name, cond, detail=""):
    print(("  ok  " if cond else "FAIL  ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def fresh_bot_modules():
    for name in ("miniapp_server", "bot", "sales_common", "topup_recovery"):
        sys.modules.pop(name, None)


def make_data_dir(resellers=None, users=None, orders=None, ledger=None):
    tmp = Path(tempfile.mkdtemp(prefix="round4-test-"))
    (tmp / "tenants").mkdir(exist_ok=True)
    write_json(tmp / "users.json", users or {})
    write_json(tmp / "ledger.json", ledger or {})
    write_json(tmp / "orders.json", orders or {})
    write_json(tmp / "resellers.json", resellers or {})
    write_json(tmp / "settings.json", {})
    write_json(tmp / "reseller-user-controls.json", {})
    write_json(tmp / "coupons.json", {})
    write_json(tmp / "tickets.json", {})
    write_json(tmp / "invoices.json", {})
    return tmp


def run_activity(data_dir, reseller_id, admin_uid=999):
    """Start the real miniapp server on the given data dir and call
    reseller_activity once as admin. Returns (status, body)."""
    fresh_bot_modules()
    os.environ["BOT_DATA_DIR"] = str(data_dir)
    os.environ["BOT_TOKEN"] = "test-token-123"
    os.environ["ADMIN_IDS"] = str(admin_uid)
    import miniapp_server as ms
    orig_auth = ms.MiniAppHandler._auth_user
    ms.MiniAppHandler._auth_user = lambda self, env: ({"id": admin_uid}, False)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), ms.MiniAppHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/vpnapp/api/admin/reseller_activity",
            data=json.dumps({"user_id": reseller_id, "page": 1}).encode(),
            method="POST", headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())
    finally:
        httpd.shutdown()
        httpd.server_close()
        ms.MiniAppHandler._auth_user = orig_auth


def shown_withdrawals(entries):
    """Total wallet money shown as paid out, counting each card once."""
    total = 0
    for e in entries:
        if e.get("kind") == "order" and e.get("type") in ("buy", "renew", "reseller_buy", "reseller_renew") \
                and e.get("pay_method") in ("wallet", "wallet_miniapp", "reseller_wallet", "reseller_miniapp"):
            total += int(e.get("amount") or 0)
        elif e.get("kind") == "wallet" and int(e.get("amount") or 0) < 0:
            total += -int(e.get("amount") or 0)
    return total


# ---------------------------------------------------------------- R4-1
def test_r4_1_screenshot_case_real_data():
    """The screenshot user (reseller 169416799): 5 wallet purchases +
    2 top-ups in the copied live data must give exactly 7 order cards,
    0 separate wallet cards, and shown withdrawals of 1,500,000 Toman
    (the real total, not double)."""
    print("R4-1: screenshot case — one card per purchase/topup (real copied data)")
    data = make_data_dir()
    for name in ("users.json", "ledger.json", "orders.json", "resellers.json"):
        shutil.copy(HERE / name, data / name)
    status, body = run_activity(data, 169416799)
    check("admin gets 200", status == 200, f"status={status} body={body}")
    entries = body.get("entries", [])
    orders = [e for e in entries if e.get("kind") == "order"]
    wallets = [e for e in entries if e.get("kind") == "wallet"]
    check("exactly 7 order cards (5 buys + 2 top-ups)", len(orders) == 7, f"entries={entries}")
    check("no separate wallet card for the same payments", len(wallets) == 0, f"wallets={wallets}")
    by_id = {e.get("id"): e for e in orders}
    expected_balances = {"F2B54500": 850000, "1D3C5A92": 650000, "A332F50D": 150000,
                         "CA579BB7": 1650000, "3518842D": 1500000,
                         "C7F9A97D": 1000000, "562F1E52": 2150000}
    for oid, bal in expected_balances.items():
        got = (by_id.get(oid) or {}).get("wallet_balance")
        check(f"order {oid} carries its balance after payment ({bal:,})", got == bal,
              f"got={got}")
    check("shown withdrawals equal the real total 1,500,000 (not double)",
          shown_withdrawals(entries) == 1500000, f"got={shown_withdrawals(entries)}")
    check("top-up card shows the credit time (money time, 00:23) for C7F9A97D",
          (by_id.get("C7F9A97D") or {}).get("time") == "2026-11-29 00:23",
          f"got={(by_id.get('C7F9A97D') or {}).get('time')}")


# ---------------------------------------------------------------- R4-2
def test_r4_2_ambiguous_debit_is_not_guessed():
    """Two wallet orders, same amount, same second, one debit row: the
    row matches neither (ambiguous) — both orders stay without a balance
    and the debit stays its own wallet card. A guessed merge would put
    the same money on the wrong order."""
    print("R4-2: ambiguous debit is not guessed onto an order")
    orders = {
        "o1": {"user_id": 111, "type": "buy", "status": "approved", "pay_method": "wallet",
               "panel_username": "u1", "total_toman": 50000, "created_at": NOW - 100},
        "o2": {"user_id": 111, "type": "buy", "status": "approved", "pay_method": "wallet",
               "panel_username": "u2", "total_toman": 50000, "created_at": NOW - 100},
    }
    ledger = {"111": [{"delta": -50000, "balance": 50000, "ts": NOW - 100,
                       "note": "پرداخت فاکتور 10GB/1M"}]}
    resellers = {"111": {"user_id": 111, "active": True, "created_at": NOW}}
    data = make_data_dir(resellers=resellers, orders=orders, ledger=ledger)
    _, body = run_activity(data, 111)
    entries = body.get("entries", [])
    check("both orders stay separate", len([e for e in entries if e.get("kind") == "order"]) == 2,
          f"entries={entries}")
    check("neither order got the ambiguous balance",
          all("wallet_balance" not in e for e in entries if e.get("kind") == "order"),
          f"entries={entries}")
    check("the debit stays its own wallet card",
          len([e for e in entries if e.get("kind") == "wallet"]) == 1, f"entries={entries}")


# ---------------------------------------------------------------- R4-3
def test_r4_3_manual_credit_without_order_stays():
    """A truly manual admin credit (no top-up order for it) stays its own
    wallet card titled 'تغییر دستی موجودی' — it is only hidden when it
    really is the credit of a top-up order."""
    print("R4-3: manual credit without a top-up order stays its own card")
    orders = {"o1": {"user_id": 111, "type": "buy", "status": "approved", "pay_method": "wallet",
                     "panel_username": "u1", "total_toman": 50000, "created_at": NOW - 100}}
    ledger = {"111": [
        {"delta": 100000, "balance": 100000, "ts": NOW - 200, "note": "تنظیم دستی ادمین از مینی‌اپ"},
        {"delta": -50000, "balance": 50000, "ts": NOW - 100, "note": "پرداخت فاکتور 10GB/1M"},
    ]}
    resellers = {"111": {"user_id": 111, "active": True, "created_at": NOW}}
    data = make_data_dir(resellers=resellers, orders=orders, ledger=ledger)
    _, body = run_activity(data, 111)
    entries = body.get("entries", [])
    wallets = [e for e in entries if e.get("kind") == "wallet"]
    check("the manual credit stays as one wallet card",
          len(wallets) == 1 and wallets[0].get("amount") == 100000, f"entries={entries}")
    check("the buy still merges with its debit (one order card, balance attached)",
          any(e.get("kind") == "order" and e.get("wallet_balance") == 50000 for e in entries),
          f"entries={entries}")


# ---------------------------------------------------------------- R4-4
def test_r4_4_group_purchase_and_topup_by_operation_id():
    """A group debit (one ledger row, shares for 2 orders) merges into
    both order cards; a card/USDT top-up credited later (different ts,
    linked by operation_id + note) merges into its top-up card."""
    print("R4-4: group debit merges into every order; top-up merges by operation_id")
    orders = {
        "g1": {"user_id": 111, "type": "buy", "status": "approved", "pay_method": "wallet",
               "panel_username": "u1", "total_toman": 100000, "created_at": NOW - 300},
        "g2": {"user_id": 111, "type": "buy", "status": "approved", "pay_method": "wallet",
               "panel_username": "u2", "total_toman": 100000, "created_at": NOW - 300},
        "t9": {"user_id": 111, "type": "topup", "status": "approved", "pay_method": "card",
               "panel_username": "", "total_toman": 700000, "created_at": NOW - 500},
    }
    ledger = {"111": [
        {"delta": -200000, "balance": 800000, "ts": NOW - 300,
         "note": "پرداخت فاکتور 20GB/1M", "order_shares": {"g1": 100000, "g2": 100000}},
        {"delta": 700000, "balance": 1500000, "ts": NOW - 50,
         "note": "شارژ کیف پول #t9", "operation_id": "topup-credit:t9"},
    ]}
    resellers = {"111": {"user_id": 111, "active": True, "created_at": NOW}}
    data = make_data_dir(resellers=resellers, orders=orders, ledger=ledger)
    _, body = run_activity(data, 111)
    entries = body.get("entries", [])
    by_id = {e.get("id"): e for e in entries if e.get("kind") == "order"}
    check("3 order cards, no wallet cards", len(entries) == 3 and len(by_id) == 3, f"entries={entries}")
    check("both group orders carry the balance after the group payment",
          by_id.get("g1", {}).get("wallet_balance") == 800000
          and by_id.get("g2", {}).get("wallet_balance") == 800000, f"entries={entries}")
    check("top-up merges by operation_id even though the credit came later",
          by_id.get("t9", {}).get("wallet_balance") == 1500000, f"entries={entries}")
    check("shown withdrawals are 200,000 (the real group debit, once)",
          shown_withdrawals(entries) == 200000, f"got={shown_withdrawals(entries)}")


# ---------------------------------------------------------------- R4-5
def test_r4_5_frontend_labels_unified():
    """webapp/index.html: one balance label everywhere, top-up cards say
    'واریز', the scope fallback is 'ربات اصلی', old confusing phrases gone."""
    print("R4-5: frontend labels unified, old phrases gone")
    html = (HERE / "webapp" / "index.html").read_text(encoding="utf-8")
    check("balance label is 'موجودی بعد:' (unified)", "موجودی بعد:" in html)
    for old in ("موجودی بعد از برداشت", "موجودی بعد از واریز", "موجودی بعد از پرداخت",
                "فروش شاخه", "کل فروش:"):
        check(f"old phrase gone from webapp: '{old}'", old not in html)
    check("top-up order card uses amount label 'واریز'",
          "(item.type === 'topup' ? 'واریز' : 'مبلغ سفارش')" in html)
    check("scope fallback is 'ربات اصلی'", "item.scope || 'ربات اصلی'" in html)
    check("wallet-note title helper exists", "clearWalletNoteTitle" in html)
    check("dedicated sales labelled with whose customers they are",
          "فروش ربات اختصاصی (سفارش‌های تاییدشدهٔ مشتریان آن ربات)" in html)
    check("reseller volume labelled as sold volume, with GB unit",
          "کل حجم فروخته‌شده" in html and "گیگابایت" in html)
    check("finance review shows type, pay method, order date and manual-review reason",
          "دلیل بررسی دستی: " in html and "تاریخ ثبت سفارش:" in html
          and "روش پرداخت: " in html)
    check("sales totals are labelled reseller-only",
          "فروش نمایندگان (فقط نماینده‌ها)" in html
          and "فروش مستقیم به کاربران عادی در این دو عدد نیست" in html)
    check("revert dialog explains what cancelling does",
          "اشتراک غیرفعال می‌شود (در تمدید، فقط حجم و مدت اضافه‌شده کم می‌شود)" in html)
    check("admin activity is 'شارژ دستی کیف پول' with 'مبلغ شارژ'",
          "activityRecord('شارژ دستی کیف پول'" in html and "'مبلغ شارژ'" in html)


# ---------------------------------------------------------------- R4-6
def test_r4_6_bot_texts_clear():
    """bot.py: report/ledger/cancel texts carry full labels, units and
    Tehran dates; the old confusing wordings are gone (display only —
    no stored note or reason prefix was renamed)."""
    print("R4-6: bot.py texts clear, old wordings gone")
    src = (HERE / "bot.py").read_text(encoding="utf-8")
    check("sales report says the money line is the current wallet balance, not period sales",
          "موجودی فعلی کیف پول‌ها" in src and "جمع فروش همین بازه نیست" in src)
    check("admin panel totals carry their period",
          "فروش کل {sales_period}" in src and "سفارش‌های تاییدشده {appr_period}" in src)
    check("reseller panel says sold volume in GB, not 'کل فروش'",
          "کل حجم فروخته‌شده" in src)
    check("ledger uses the clear-note helper and the unified balance label",
          "_clear_ledger_note(" in src and "موجودی بعد:" in src)
    check("ledger dates carry the year (Tehran, %Y-%m-%d %H:%M)",
          'strftime("%Y-%m-%d %H:%M")' in src)
    check("clear-note helper translates an invoice payment with units",
          'return f"پرداخت فاکتور سفارش: {int(m.group(1)):,} گیگابایت / {int(m.group(2))} ماهه"' in src)
    check("cancel return message is per payment method, not 'لغو و در حسابداری کسر شد'",
          "لغو و در حسابداری کسر شد" not in src and "به کیف پول کاربر برگشت خورد" in src)
    check("cancel user notice says what was refunded / disabled",
          "تمدید اشتراک" in src and "در پنل غیرفعال شد" in src)
    check("finance review rows carry type and Tehran order time",
          '"time_text": datetime.fromtimestamp(created, _tehran)' in src)
    check("sales tree explains direct vs dedicated-branch sales",
          "فروش مستقیم این نماینده در ربات اصلی" in src
          and "فروش ربات اختصاصی زیرمجموعهٔ این نماینده" in src)
    check("manual-review reasons keep the 'بررسی دستی:' prefix (tests rely on it)",
          src.count('"بررسی دستی:') >= 7)
    check("old ledger wording '| مانده:' is gone", "| مانده: <code>" not in src)
    check("reseller detail says whose balance/charge/spending it is",
          "موجودی کیف پول این نماینده" in src and "تعرفهٔ این نماینده" in src)
    check("fake-top-up finalize names the order and the unspent share",
          "رسید رد شد؛ شارژ #{order_id} لغو شد" in src)
    check("approve/reject messages name the amount and that no subscription was created",
          "هیچ اشتراکی برای آن ساخته نشد" in src)


# ---------------------------------------------------------------- R4-7
def test_r4_7_miniapp_texts_clear():
    """miniapp_server.py: manual wallet adjustment says the direction,
    the amount and the balance after — not just 'موجودی تغییر یافت'."""
    print("R4-7: miniapp_server.py texts clear")
    src = (HERE / "miniapp_server.py").read_text(encoding="utf-8")
    check("wallet adjust says how much was added/removed and the balance after",
          "به کیف پول کاربر {t_uid} اضافه شد؛ موجودی بعد:" in src
          and "از کیف پول کاربر {t_uid} کسر شد؛ موجودی بعد:" in src)
    check("old 'موجودی کاربر … تغییر یافت' wording is gone",
          "تغییر یافت" not in src)


# ---------------------------------------------------------------- R4-8
def test_r4_8_clear_ledger_note_unit():
    """_clear_ledger_note: display mapping only — stored notes unchanged,
    order ids preserved, unknown notes pass through."""
    print("R4-8: _clear_ledger_note unit checks")
    fresh_bot_modules()
    os.environ["BOT_DATA_DIR"] = str(make_data_dir())
    import bot
    cases = [
        ("پرداخت فاکتور 100GB/1M", "پرداخت فاکتور سفارش: 100 گیگابایت / 1 ماهه"),
        ("شارژ کیف پول #CA579BB7", "شارژ کیف پول · سفارش #CA579BB7"),
        ("کسر شارژ جعلی #TOP1", "کسر شارژ ردشده (فیش جعلی) · سفارش #TOP1"),
        ("بازگردانی سفارش #A332F50D", "بازگردانی وجه سفارش لغوشده #A332F50D"),
        ("تنظیم دستی ادمین از مینی‌اپ", "تغییر دستی موجودی توسط ادمین (مینی‌اپ)"),
        ("انتقال به 123456", "انتقال کیف پول به کاربر 123456"),
        ("یادداشت ناشناخته", "یادداشت ناشناخته"),
        ("", "تراکنش کیف پول"),
    ]
    for note, expected in cases:
        got = bot._clear_ledger_note(note)
        check(f"note {note!r} -> {expected!r}", got == expected, f"got={got!r}")


def main():
    tests = [test_r4_1_screenshot_case_real_data,
             test_r4_2_ambiguous_debit_is_not_guessed,
             test_r4_3_manual_credit_without_order_stays,
             test_r4_4_group_purchase_and_topup_by_operation_id,
             test_r4_5_frontend_labels_unified,
             test_r4_6_bot_texts_clear,
             test_r4_7_miniapp_texts_clear,
             test_r4_8_clear_ledger_note_unit]
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - report as failure, keep going
            import traceback
            traceback.print_exc()
            check(f"{fn.__name__} raised", False, repr(exc))
    print()
    if FAILED:
        print(f"FAILED: {len(FAILED)} check(s): {FAILED}")
        sys.exit(1)
    print("ALL ROUND-4 TEXT CHECKS PASSED")


if __name__ == "__main__":
    main()
