"""Isolated tests for round-3 fixes (other-agent regressions + Mini App time).

No real Telegram/panel/server: all state lives in temporary dirs, the panel
is faked where needed. Run with:
    python3 test_round3.py
"""
import json
import os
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
sys.path.insert(0, str(HERE))

NOW = int(time.time())


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(f"{name}: {detail}")


def write_json(path, data):
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def fresh_bot_modules():
    for name in ("miniapp_server", "bot", "sales_common", "topup_recovery"):
        sys.modules.pop(name, None)


def make_data_dir(resellers=None, users=None, orders=None, ledger=None):
    tmp = Path(tempfile.mkdtemp(prefix="round3-test-"))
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


# ---------------------------------------------------------------- R3-1
def _fake_run_factory(show_stdout=None, show_error=None):
    """Fake subprocess.run for deactivate_reseller: disable always fails
    with CalledProcessError; show answers from show_stdout or raises."""
    calls = []

    class FakeResult:
        def __init__(self, stdout=""):
            self.returncode = 0
            self.stdout = stdout

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        if argv[1] == "disable":
            raise subprocess.CalledProcessError(1, argv)
        if argv[1] == "show":
            if show_error is not None:
                raise show_error
            return FakeResult(show_stdout or "")
        raise AssertionError(f"unexpected systemctl call: {argv}")

    return fake_run, calls


def _deactivate_setup(resellers):
    data = make_data_dir(resellers=resellers)
    fresh_bot_modules()
    os.environ["BOT_DATA_DIR"] = str(data)
    import bot
    return data, bot


def test_r3_1a_deactivate_reseller_missing_unit_ok():
    """disable fails but the tenant unit is gone (LoadState=not-found):
    deactivation must succeed instead of erroring (R3-1)."""
    print("R3-1a: deactivate_reseller tolerates a missing tenant unit")
    data, bot = _deactivate_setup({
        "123": {"user_id": 123, "active": True, "sub_bot_service": "sales-bot-t-123.service",
                "created_at": NOW}})
    fake_run, calls = _fake_run_factory("LoadState=not-found\nActiveState=inactive\n")
    orig_run = bot.subprocess.run
    bot.subprocess.run = fake_run
    try:
        bot.deactivate_reseller(123)
    finally:
        bot.subprocess.run = orig_run
    check("record marked inactive", bot.load_json(data / "resellers.json")["123"]["active"] is False)
    check("state was queried through _systemctl_cmd (no bare systemctl)",
          any(c[0] == "systemctl" and c[1] == "show" for c in calls), f"calls={calls}")
    check("no bare systemctl literal left in bot.py",
          '"systemctl", "show"' not in (HERE / "bot.py").read_text(encoding="utf-8"))


def test_r3_1b_deactivate_reseller_active_unit_raises():
    """disable fails and the tenant unit is loaded+active: fail closed,
    do not mark the reseller inactive (R3-1)."""
    print("R3-1b: deactivate_reseller fails closed when the unit is alive")
    data, bot = _deactivate_setup({
        "123": {"user_id": 123, "active": True, "sub_bot_service": "sales-bot-t-123.service",
                "created_at": NOW}})
    fake_run, _ = _fake_run_factory("LoadState=loaded\nActiveState=active\n")
    orig_run = bot.subprocess.run
    bot.subprocess.run = fake_run
    try:
        raised = None
        try:
            bot.deactivate_reseller(123)
        except subprocess.CalledProcessError as exc:
            raised = exc
    finally:
        bot.subprocess.run = orig_run
    check("CalledProcessError propagates", raised is not None)
    check("record stays active", bot.load_json(data / "resellers.json")["123"]["active"] is True)


def test_r3_1c_deactivate_reseller_show_error_fails_closed():
    """disable fails and the state query itself errors (timeout): the
    original disable error must surface, not the query error (R3-1)."""
    print("R3-1c: deactivate_reseller fails closed when the state query errors")
    data, bot = _deactivate_setup({
        "123": {"user_id": 123, "active": True, "sub_bot_service": "sales-bot-t-123.service",
                "created_at": NOW}})
    fake_run, _ = _fake_run_factory(show_error=subprocess.TimeoutExpired("systemctl", 5))
    orig_run = bot.subprocess.run
    bot.subprocess.run = fake_run
    try:
        raised = None
        try:
            bot.deactivate_reseller(123)
        except BaseException as exc:  # noqa: BLE001 - assert the type below
            raised = exc
    finally:
        bot.subprocess.run = orig_run
    check("original CalledProcessError surfaces, not TimeoutExpired",
          isinstance(raised, subprocess.CalledProcessError), f"got {type(raised).__name__}")
    check("record stays active", bot.load_json(data / "resellers.json")["123"]["active"] is True)


# ---------------------------------------------------------------- R3-2
def test_r3_2_removed_resellers_visible_in_deleted_tab():
    """Permanently-removed resellers must appear in the inactive summary
    (the deleted tab's restore path); the bot owner stays hidden (R3-2)."""
    print("R3-2: management_removed resellers listed in the inactive summary")
    resellers = {
        "111": {"user_id": 111, "active": True, "created_at": NOW},
        "222": {"user_id": 222, "active": False, "created_at": NOW},
        "333": {"user_id": 333, "active": False, "management_removed": True, "created_at": NOW},
        "999": {"user_id": 999, "active": False, "management_removed": True, "created_at": NOW},
    }
    users = {str(i): {"balance_toman": 0} for i in (111, 222, 333, 999)}
    data = make_data_dir(resellers=resellers, users=users)
    fresh_bot_modules()
    os.environ["BOT_DATA_DIR"] = str(data)
    os.environ["ADMIN_IDS"] = "999"
    import miniapp_server as ms
    env = {"ADMIN_IDS": "999"}
    active = ms._build_resellers_summary(env, active_only=True)
    inactive = ms._build_resellers_summary(env, active_only=False)
    active_ids = {row["user_id"] for row in active}
    inactive_ids = {row["user_id"] for row in inactive}
    check("active list has only the active reseller", active_ids == {"111"}, f"got {active_ids}")
    check("inactive list has inactive + removed resellers",
          inactive_ids == {"222", "333"}, f"got {inactive_ids}")
    removed = [row for row in inactive if row["user_id"] == "333"]
    check("removed row is flagged management_removed",
          bool(removed) and removed[0].get("management_removed") is True)
    check("bot owner stays out of reseller management", "999" not in active_ids and "999" not in inactive_ids)


# ---------------------------------------------------------------- R3-3
def test_r3_3_fmt_ts_tehran():
    """Mini App times must be Asia/Tehran, not UTC (R3-3)."""
    print("R3-3: fmt_ts renders Asia/Tehran time")
    fresh_bot_modules()
    os.environ["BOT_DATA_DIR"] = str(make_data_dir())
    import miniapp_server as ms
    ts = int(datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc).timestamp())
    check("noon UTC is 15:30 Tehran (Jalali date)", ms.fmt_ts(ts) == "1405-09-09 15:30", f"got {ms.fmt_ts(ts)}")
    check("zero ts is a dash", ms.fmt_ts(0) == "-")


# ---------------------------------------------------------------- R3-4
def test_r3_4_reseller_activity_merge_and_guards():
    """reseller_activity: a wallet-paid order merges with its single ledger
    share (one entry, balance attached); other ledger rows stay separate;
    non-admin gets 403, bad id 400, unknown reseller 404 (R3-4)."""
    print("R3-4: reseller_activity merges wallet share, guards access")
    orders = {"o1": {"user_id": 111, "type": "buy", "status": "approved",
                     "pay_method": "wallet", "panel_username": "u1",
                     "total_toman": 50000, "created_at": NOW - 100}}
    ledger = {"111": [
        {"order_shares": {"o1": 50000}, "delta": -50000, "balance": 10000,
         "ts": NOW - 50, "note": "پرداخت فاکتور #o1"},
        {"delta": 20000, "balance": 30000, "ts": NOW - 10, "note": "شارژ دستی"},
    ]}
    resellers = {"111": {"user_id": 111, "active": True, "created_at": NOW}}
    data = make_data_dir(resellers=resellers, orders=orders, ledger=ledger)
    fresh_bot_modules()
    os.environ["BOT_DATA_DIR"] = str(data)
    os.environ["BOT_TOKEN"] = "test-token-123"
    os.environ["ADMIN_IDS"] = "999"
    import miniapp_server as ms

    def run_as(uid):
        orig_auth = ms.MiniAppHandler._auth_user
        ms.MiniAppHandler._auth_user = lambda self, env: ({"id": uid}, False)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), ms.MiniAppHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()

        def post(payload):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/vpnapp/api/admin/reseller_activity",
                data=json.dumps(payload).encode(), method="POST",
                headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return resp.status, json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read())

        def stop():
            httpd.shutdown()
            httpd.server_close()
            ms.MiniAppHandler._auth_user = orig_auth

        return post, stop

    post, stop_admin = run_as(999)
    status, body = post({"user_id": 111, "page": 1})
    check("admin gets 200", status == 200, f"status={status} body={body}")
    entries = body.get("entries", [])
    order_entries = [e for e in entries if e.get("kind") == "order"]
    wallet_entries = [e for e in entries if e.get("kind") == "wallet"]
    check("order entry merged with its wallet share (exactly 1 order entry)",
          len(order_entries) == 1, f"entries={entries}")
    check("merged entry carries the wallet balance after payment",
          order_entries and order_entries[0].get("wallet_balance") == 10000, f"entries={entries}")
    check("no duplicate wallet entry for the merged share",
          len(wallet_entries) == 1 and wallet_entries[0].get("amount") == 20000,
          f"entries={entries}")
    check("wallet entry keeps its own balance",
          wallet_entries and wallet_entries[0].get("balance") == 30000)
    status, _ = post({"user_id": "abc"})
    check("non-numeric reseller id is a 400", status == 400, f"status={status}")
    status, _ = post({"user_id": 222})
    check("unknown reseller is a 404", status == 404, f"status={status}")
    stop_admin()
    post_non_admin, stop_non_admin = run_as(555)
    status, _ = post_non_admin({"user_id": 111})
    check("non-admin gets 403", status == 403, f"status={status}")
    stop_non_admin()


# ---------------------------------------------------------------- R3-5
def test_r3_5_no_crlf_line_endings():
    """Live-edited files must use LF like GitHub main, so the final
    SHA-256 comparison is byte-identical (R3-5)."""
    print("R3-5: no CRLF line endings in edited files")
    for name in ("miniapp_server.py", "webapp/index.html"):
        raw = (HERE / name).read_bytes()
        check(f"{name} has no CR bytes", b"\r" not in raw,
              f"{raw.count(bytes([13]))} CR bytes")


def main():
    tests = [test_r3_1a_deactivate_reseller_missing_unit_ok,
             test_r3_1b_deactivate_reseller_active_unit_raises,
             test_r3_1c_deactivate_reseller_show_error_fails_closed,
             test_r3_2_removed_resellers_visible_in_deleted_tab,
             test_r3_3_fmt_ts_tehran,
             test_r3_4_reseller_activity_merge_and_guards,
             test_r3_5_no_crlf_line_endings]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - report and continue
            failed += 1
            print(f"  [FAIL] {fn.__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} round-3 tests passed")
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
