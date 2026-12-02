"""Isolated tests for the full-file bug sweep (post-topup phase).

Covers the C1-C10 / I1-I9 / M-fixes applied to bot.py, miniapp_server.py,
topup_recovery.py (unchanged), webapp, install.sh, README and .env.example.
No real Telegram/panel: network calls are monkeypatched or served by a
local in-process HTTP server on 127.0.0.1. All state lives in temp dirs.

Run with:  python3 test_all_files.py
"""
import hashlib
import hmac
import importlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

TMP = Path(tempfile.mkdtemp(prefix="allfiles-"))
DATA = TMP / "data"
DATA.mkdir()
os.environ["BOT_DATA_DIR"] = str(DATA)
os.environ["BOT_TOKEN"] = "test-token-123"
os.environ["DEMO_BOT_TOKEN"] = "demo-token-123"
os.environ["ADMIN_IDS"] = "999"

import bot  # noqa: E402
import miniapp_server  # noqa: E402

ENV = {"BOT_TOKEN": "test-token-123", "ADMIN_IDS": "999",
       "PANEL_URL": "https://panel.example.com:8443",
       "PANEL_USER": "sales_bot", "PANEL_PASS": "secret"}

PASSED, FAILED = [], []


def check(name, cond, detail=""):
    (PASSED if cond else FAILED).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not cond else ""))


class FakeResp:
    def __init__(self, body: bytes, status: int = 200):
        self._body = body
        self.status = status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# ---------------------------------------------------------------- C1: token
def test_c1_missing_token():
    try:
        bot.require_bot_token({})
        check("C1 missing BOT_TOKEN raises RuntimeError", False)
    except RuntimeError as e:
        check("C1 missing BOT_TOKEN raises RuntimeError", "BOT_TOKEN" in str(e), str(e))
    check("C1 require_bot_token returns the token",
          bot.require_bot_token({"BOT_TOKEN": "x"}) == "x")


# ---------------------------------------------------------------- C2: corrupt json
def test_c2_corrupt_users_json():
    bot.save_json(bot.USERS_PATH, {"111": {"user_id": 111}})
    bot.USERS_PATH.write_text("{not valid json", encoding="utf-8")
    try:
        bot.load_json(bot.USERS_PATH)
        check("C2 corrupt users.json raises (no silent wipe)", False)
    except ValueError:
        quarantined = list(DATA.glob("users.json.corrupt-*"))
        kept = quarantined and quarantined[0].read_text(encoding="utf-8") == "{not valid json"
        check("C2 corrupt users.json raises (no silent wipe)", bool(kept),
              f"quarantine files: {[p.name for p in quarantined]}")
    # Restoring the data requires clearing the quarantine marker first:
    # that is the explicit admin action, so a later write cannot silently
    # replace the quarantined file with a partial one.
    for marker in DATA.glob("users.json.corrupt-*"):
        marker.unlink()
    bot.save_json(bot.USERS_PATH, {"111": {"user_id": 111}})


# --------------------------------- C2b: quarantine must block the next write
def test_c2b_quarantine_blocks_next_write():
    bot.save_json(bot.USERS_PATH, {"111": {"user_id": 111, "balance_toman": 5000},
                                   "222": {"user_id": 222, "balance_toman": 7000}})
    bot.USERS_PATH.write_text("{not valid json", encoding="utf-8")
    try:
        bot.load_json(bot.USERS_PATH)
        check("C2b corrupt users.json raises on load", False)
    except ValueError:
        check("C2b corrupt users.json raises on load", True)
    # The next request (a new user arriving) must NOT create a fresh,
    # partial users.json in place of the quarantined one.
    try:
        bot.track_user({"id": 333, "username": "newcomer"}, env=ENV)
        check("C2b next write after quarantine is refused (no empty/partial ledger)", False)
    except ValueError:
        check("C2b next write after quarantine is refused (no empty/partial ledger)", True)
    kept = [p for p in DATA.glob("users.json.corrupt-*")
            if p.read_text(encoding="utf-8") == "{not valid json"]
    check("C2b quarantined content is still intact",
          bool(kept) and not bot.USERS_PATH.exists(), f"kept={[p.name for p in kept]}")
    # Admin clears the marker and restores the data -> writes work again.
    for marker in DATA.glob("users.json.corrupt-*"):
        marker.unlink()
    bot.save_json(bot.USERS_PATH, {"111": {"user_id": 111, "balance_toman": 5000},
                                   "222": {"user_id": 222, "balance_toman": 7000}})


# ----------------------- C9b: two processes adjusting the wallet at once
def test_c9b_wallet_two_processes():
    bot.save_json(bot.USERS_PATH, {"111": {"user_id": 111, "balance_toman": 10000}})
    bot.save_json(bot.LEDGER_PATH, {"111": []})
    script = (
        "import os, sys\n"
        "sys.path.insert(0, %r)\n"
        "os.environ['BOT_DATA_DIR'] = %r\n"
        "import bot\n"
        "ok, bal = bot.adjust_wallet_balance_at(bot.USERS_PATH, 111, 1000, note='race', operation_id='race:' + sys.argv[1])\n"
        "print(ok, bal)\n" % (str(HERE), str(DATA))
    )
    procs = [subprocess.Popen([sys.executable, "-c", script, str(i)],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for i in range(4)]
    outs = [p.communicate(timeout=30) for p in procs]
    ok_all = all(p.returncode == 0 and o[0].strip().startswith("True") for p, o in zip(procs, outs))
    final = bot.load_json(bot.USERS_PATH).get("111", {}).get("balance_toman")
    entries = bot.load_json(bot.LEDGER_PATH).get("111", [])
    check("C9b two-process wallet race: 4 x +1000, no lost update",
          ok_all and final == 14000 and len(entries) == 4,
          f"final={final} entries={len(entries)} outs={outs}")


# ------------------------------------------------- C3: corrupt wallet journal
def test_c3_corrupt_wallet_journal():
    journal = bot.USERS_PATH.with_suffix(".wallet-pending")
    journal.write_text("garbage{{{", encoding="utf-8")
    bot.save_json(bot.USERS_PATH, {"111": {"user_id": 111, "balance": 5000}})
    try:
        bot.recover_wallet_write(bot.USERS_PATH)
        ok = True
    except Exception as e:  # noqa: BLE001
        ok = False
        print("   recover raised:", e)
    quarantined = list(DATA.glob("users.wallet-pending.corrupt-*"))
    users_ok = bot.load_json(bot.USERS_PATH).get("111", {}).get("balance") == 5000
    check("C3 corrupt .wallet-pending quarantined, wallet ops keep working",
          ok and bool(quarantined) and users_ok)
    if journal.exists():
        journal.unlink()


# ------------------------------------------------------- C10: no MINIAPP_URL
def test_c10_no_miniapp_url():
    env = {"BOT_TOKEN": "x", "ADMIN_IDS": "999"}
    kb = bot.build_home_inline_keyboard(111, env)
    has_webapp = any("web_app" in b for row in kb.get("inline_keyboard", []) for b in row)
    check("C10 no MINIAPP_URL -> no Mini App button", not has_webapp)
    env2 = dict(env, MINIAPP_URL="https://example.com/vpnapp/")
    kb2 = bot.build_home_inline_keyboard(111, env2)
    has_webapp2 = any("web_app" in b for row in kb2.get("inline_keyboard", []) for b in row)
    check("C10 MINIAPP_URL set -> Mini App button present", has_webapp2)


# ------------------------------------------------------------ I1: .env parsing
def test_i1_env_parsing():
    p = TMP / "test.env"
    p.write_text(
        'export BOT_TOKEN="tok en" # inline comment\n'
        "QUOTED='a=b=c'\n"
        "PLAIN=hello # trailing\n"
        "# full comment\n"
        "EMPTY=\n",
        encoding="utf-8",
    )
    d = bot.load_env_file(p)
    check("I1 .env parsing (quotes/export/inline comments)",
          d.get("BOT_TOKEN") == "tok en" and d.get("QUOTED") == "a=b=c"
          and d.get("PLAIN") == "hello" and d.get("EMPTY") == "",
          str(d))


# ------------------------------------------------- I7: message without sender
def test_i7_no_sender():
    calls = []
    orig_tg = bot.tg_api
    bot.tg_api = lambda *a, **k: calls.append(a) or {"ok": True, "result": {}}
    try:
        bot.handle_text("tok", ENV, {"chat": {"id": 111}, "text": "hi"})
        bot.handle_receipt_submission("tok", ENV, {"message_id": 5, "chat": {"id": 111}}, {})
        check("I7 message without 'from' is skipped, no crash, no Telegram call",
              calls == [])
    except Exception as e:  # noqa: BLE001
        check("I7 message without 'from' is skipped, no crash, no Telegram call",
              False, f"{type(e).__name__}: {e}")
    finally:
        bot.tg_api = orig_tg


# ------------------------------------------------- I3: panel + Telegram errors
def test_i3_panel_and_tg_errors():
    orig_open = urllib.request.urlopen
    urllib.request.urlopen = lambda *a, **k: FakeResp(b"this is not json")
    try:
        bot.panel_get_token(ENV, force_refresh=True)
        check("I3 panel non-JSON token response raises RuntimeError", False)
    except RuntimeError as e:
        check("I3 panel non-JSON token response raises RuntimeError", True, str(e))
    except Exception as e:  # noqa: BLE001
        check("I3 panel non-JSON token response raises RuntimeError", False,
              f"wrong exception {type(e).__name__}: {e}")
    finally:
        urllib.request.urlopen = orig_open

    urllib.request.urlopen = lambda *a, **k: FakeResp(
        json.dumps({"ok": False, "description": "Forbidden: bot blocked"}).encode())
    try:
        bot.tg_api("tok", "sendMessage", {"chat_id": 1, "text": "x"})
        check("I3 Telegram ok:false raises RuntimeError", False)
    except RuntimeError:
        check("I3 Telegram ok:false raises RuntimeError", True)
    finally:
        urllib.request.urlopen = orig_open
    # send_message must swallow the Telegram error instead of crashing callers
    urllib.request.urlopen = lambda *a, **k: FakeResp(
        json.dumps({"ok": False, "description": "Forbidden"}).encode())
    try:
        got2 = bot.send_message("tok", 111, "hello", env=ENV, user_id=111)
        check("I3 send_message returns None on Telegram error", got2 is None, f"got={got2!r}")
    finally:
        urllib.request.urlopen = orig_open


# --------------------------------- C4 (revised): unique USDT amount, exact verification
# Instruction: the USDT amount shown to the user is made unique per invoice
# (4 random digits in the 3rd-6th decimal place, e.g. 0.5 -> 0.503154), so
# one tx hash can only ever match one invoice. calc_price itself stays
# deterministic (same total+rate -> same base amount); the unique suffix is
# fixed once at invoice/quote creation. Verification still requires an exact
# on-chain match; under/over-payment is never auto-approved, and one
# transaction is never credited twice.
def test_c4_exact_usdt():
    check("C4 a unique-USDT-amount helper exists",
          hasattr(bot, "unique_usdt_amount"))
    check("C4 unique_usdt_amount gives a different amount each time (same base)",
          bot.unique_usdt_amount(0.5) != bot.unique_usdt_amount(0.5)
          and 0.500000 < bot.unique_usdt_amount(0.5) < 0.510000)
    orig_rate = bot.get_usdt_toman_rate
    bot.get_usdt_toman_rate = lambda: 100000
    try:
        p1 = bot.calc_price(50, 1, env=ENV)
        p2 = bot.calc_price(50, 1, env=ENV)
        check("C4 calc_price is deterministic: same total+rate -> same exact amount",
              p1["usdt_amount"] == p2["usdt_amount"]
              and p1["usdt_amount"] == round(p1["total_toman"] / 100000, 2)
              and p1["usdt_rate"] == 100000,
              f"p1={p1.get('usdt_amount')} p2={p2.get('usdt_amount')}")
    finally:
        bot.get_usdt_toman_rate = orig_rate

    # verify_bsc_usdt_tx with a fake BSC RPC: exact match only.
    orig_rpc = bot.bsc_rpc
    receipt = {
        "blockNumber": "0x100", "blockHash": "0xabc", "status": "0x1",
        "logs": [{
            "address": bot.BSC_USDT_CONTRACT,
            "topics": [bot.TRANSFER_TOPIC, "0x" + "0" * 24 + "ab" * 20,
                       "0x" + "0" * 24 + "00" * 19 + "99"],
            "data": "0x0",
        }],
    }
    wallet = "0x" + "00" * 19 + "99"
    expected = 5.5

    def fake_rpc(rpc, method, params):
        if method == "eth_getTransactionReceipt":
            return dict(receipt)
        if method == "eth_blockNumber":
            return "0x10c"  # 13 confirmations
        if method == "eth_getBlockByNumber":
            return {"hash": "0xabc"}
        raise AssertionError(method)

    bot.bsc_rpc = fake_rpc
    try:
        receipt["logs"][0]["data"] = hex(int(expected * 10 ** 18))
        ok, msg, paid = bot.verify_bsc_usdt_tx("0xhash", wallet, expected, strict=True)
        check("C4 verify accepts the exact invoice amount", ok, f"ok={ok} msg={msg}")
        # 0.0005 USDT short: NOT auto-approved, goes to review, invoice not cancelled.
        receipt["logs"][0]["data"] = hex(int((expected - 0.0005) * 10 ** 18))
        ok2, msg2, paid2 = bot.verify_bsc_usdt_tx("0xhash", wallet, expected, strict=True)
        check("C4 verify rejects 0.0005 shortfall as review (no auto-approval, no cancel)",
              (not ok2) and "بازبینی" in msg2 and "لغو شد" not in msg2, msg2)
        # Overpayment is not auto-approved either.
        receipt["logs"][0]["data"] = hex(int((expected + 0.01) * 10 ** 18))
        ok3, msg3, paid3 = bot.verify_bsc_usdt_tx("0xhash", wallet, expected, strict=True)
        check("C4 verify rejects overpayment as review (no auto-approval)",
              (not ok3) and "بازبینی" in msg3, msg3)
    finally:
        bot.bsc_rpc = orig_rpc

    # No double credit: one invoice can be claimed once, and one tx hash
    # already recorded in orders is recognised as used.
    inv_id, quote = bot.save_payment_quote(
        {"user_id": 111, "method": "usdt", "total_toman": 550000,
         "usdt_amount": 5.5, "usdt_rate": 100000})
    check("C4 payment quote records the exact amount and its rate",
          quote.get("usdt_amount") == 5.5 and quote.get("usdt_rate") == 100000
          and quote.get("total_toman") == 550000, str(quote))
    first = bot.claim_invoice(inv_id)
    second = bot.claim_invoice(inv_id)
    check("C4 one invoice can be claimed only once (no double credit)",
          first is not None and second is None)
    orders = {"O1": {"tx_hash": "0xabc123", "tx_key": "0xabc123"}}
    check("C4 a tx hash already in orders is recognised as used",
          miniapp_server._has_usdt_transaction(orders, "0xabc123")
          and not miniapp_server._has_usdt_transaction(orders, "0xother"))


# ------------------------------------------- I4: calc_price without a rate
def test_i4_calc_price_no_rate():
    orig = bot.get_usdt_toman_rate
    bot.get_usdt_toman_rate = lambda: (_ for _ in ()).throw(RuntimeError("providers down"))
    try:
        p = bot.calc_price(50, 1, env=ENV)
        check("I4 calc_price with no rate: Toman price kept, USDT is None",
              p["total_toman"] > 0 and p["usdt_amount"] is None and p["usdt_rate"] is None,
              str({k: p[k] for k in ("total_toman", "usdt_rate", "usdt_amount")}))
        check("I4 _safe_usdt_rate returns None (no fake 100000)",
              miniapp_server._safe_usdt_rate() is None)
    finally:
        bot.get_usdt_toman_rate = orig


# ------------------------------------------- C9: cross-process settings writes
def test_c9_cross_process_settings():
    helper = TMP / "settings_writer.py"
    helper.write_text(
        "import os, sys\n"
        "sys.path.insert(0, os.environ['PROJ'])\n"
        "import bot\n"
        "key = sys.argv[1]\n"
        "for i in range(20):\n"
        "    bot.update_setting({}, key, i)\n",
        encoding="utf-8",
    )
    env = dict(os.environ, PROJ=str(HERE))
    bot.save_json(bot.SETTINGS_PATH, {})
    p1 = subprocess.Popen([sys.executable, str(helper), "key_alpha"], env=env)
    p2 = subprocess.Popen([sys.executable, str(helper), "key_beta"], env=env)
    rc1, rc2 = p1.wait(timeout=120), p2.wait(timeout=120)
    final = bot.load_json(bot.SETTINGS_PATH)
    check("C9 concurrent settings writes from two processes lose nothing",
          rc1 == 0 and rc2 == 0 and final.get("key_alpha") == 19 and final.get("key_beta") == 19,
          f"rc={rc1},{rc2} final={final}")
    bot.save_json(bot.SETTINGS_PATH, {})


# ------------------------------------------------- C7: backup/restore .env
def test_c7_backup_restore_env():
    (DATA / ".env").write_text("BOT_TOKEN=secret-token\n", encoding="utf-8")
    bot.save_json(bot.USERS_PATH, {"111": {"user_id": 111}})
    captured = {}

    def fake_send_document(tok, chat_id, path, caption=""):
        captured["zip"] = TMP / "captured-backup.zip"
        captured["zip"].write_bytes(Path(path).read_bytes())
        return {"ok": True, "result": {}}

    orig = bot.tg_send_document
    bot.tg_send_document = fake_send_document
    try:
        bot.send_backup_zip("tok", ENV, targets={999})
    finally:
        bot.tg_send_document = orig
    names = []
    if captured.get("zip"):
        with zipfile.ZipFile(captured["zip"]) as zf:
            names = zf.namelist()
    check("C7 backup zip contains no .env",
          captured.get("zip") is not None and not any(n.endswith(".env") for n in names)
          and any(n.endswith("users.json") for n in names),
          f"names={names}")

    evil = TMP / "evil.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr(".env", "BOT_TOKEN=stolen\n")
        zf.writestr("users.json", json.dumps({"222": {"user_id": 222}}))
    data2 = TMP / "data2"
    data2.mkdir(exist_ok=True)
    bot.restore_from_backup_zip(evil, data2, HERE / "bot.py")
    check("C7 restore never writes .env from a zip",
          not (data2 / ".env").exists() and (data2 / "users.json").exists(),
          f"data2 files: {[p.name for p in data2.iterdir()]}")
    (DATA / ".env").unlink(missing_ok=True)


# ------------------------------------------------------- C8: pinned update gate
def test_c8_bot_update_refused():
    calls = []

    def fake_tg(token, method, payload=None, timeout=35):
        calls.append((method, payload or {}))
        return {"ok": True, "result": {}}

    orig_tg = bot.tg_api
    orig_open = urllib.request.urlopen
    bot.tg_api = fake_tg
    urllib.request.urlopen = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("network fetch must not happen without a pinned commit"))
    try:
        env = {"BOT_TOKEN": "x", "ADMIN_IDS": "999"}
        cb = {"id": "cb1", "from": {"id": 999}, "data": "adm_update_bot",
              "message": {"chat": {"id": 999}, "message_id": 1}}
        bot.handle_callback("tok", env, cb)
    except Exception as e:  # noqa: BLE001
        check("C8 bot self-update refused without UPDATE_PINNED_COMMIT", False,
              f"{type(e).__name__}: {e}")
        return
    finally:
        bot.tg_api = orig_tg
        urllib.request.urlopen = orig_open
    alert = [p for m, p in calls if m == "answerCallbackQuery"]
    ok = any("UPDATE_PINNED_COMMIT" in str(p.get("text", "")) for p in alert)
    check("C8 bot self-update refused without UPDATE_PINNED_COMMIT", ok,
          f"callback answers: {alert}")


# ------------------------------------------------- M4: base64 photo validation
def test_m4_b64_photo():
    good_jpg = "data:image/jpeg;base64," + __import__("base64").b64encode(
        b"\xff\xd8\xff\xe0" + b"\x00" * 100).decode()
    bad_b64 = "data:image/jpeg;base64,!!!not-base64!!!"
    not_image = "data:image/jpeg;base64," + __import__("base64").b64encode(b"hello world").decode()
    huge = "data:image/jpeg;base64," + __import__("base64").b64encode(b"\xff\xd8\xff" + b"\x00" * (6 * 1024 * 1024)).decode()
    r_good = miniapp_server._decode_b64_tmp_photo(good_jpg)
    check("M4 valid JPEG photo decodes", r_good is not None and Path(r_good).exists())
    if r_good:
        Path(r_good).unlink(missing_ok=True)
    check("M4 malformed base64 rejected", miniapp_server._decode_b64_tmp_photo(bad_b64) is None)
    check("M4 non-image bytes rejected", miniapp_server._decode_b64_tmp_photo(not_image) is None)
    check("M4 >5MB photo rejected", miniapp_server._decode_b64_tmp_photo(huge) is None)


# ------------------------------------------------- miniapp: live local server
class _Server:
    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), miniapp_server.MiniAppHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def req(self, method, path, body=None, headers=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode() if body is not None else None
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


def _demo_init_data(token, uid=777):
    user = json.dumps({"id": uid, "username": "demouser", "first_name": "Demo"},
                      separators=(",", ":"))
    auth_date = str(int(time.time()))
    pairs = sorted([("auth_date", auth_date), ("user", user)])
    data_check = "\n".join(f"{k}={v}" for k, v in pairs)
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    q = urllib.parse.urlencode({"auth_date": auth_date, "user": user, "hash": digest})
    return q


def test_miniapp_live():
    srv = _Server()
    try:
        # C5: bad query value -> 400, not 500.
        st, _ = srv.req("GET", "/vpnapp/api/public_calc?gb=abc&months=1")
        check("C5 public_calc ?gb=abc returns 400", st == 400, f"status={st}")
        # I4: rate down -> 503, not a fake price.
        orig_rate = bot.get_usdt_toman_rate
        bot.get_usdt_toman_rate = lambda: (_ for _ in ()).throw(RuntimeError("down"))
        try:
            st, body = srv.req("GET", "/vpnapp/api/public_calc?gb=50&months=1")
            check("I4 public_calc with no USDT rate returns 503", st == 503, f"status={st}")
        finally:
            bot.get_usdt_toman_rate = orig_rate
        # control: rate available -> 200 with the real rate.
        bot.get_usdt_toman_rate = lambda: 100000
        try:
            st, body = srv.req("GET", "/vpnapp/api/public_calc?gb=50&months=1")
            d = json.loads(body) if st == 200 else {}
            check("I4 public_calc with a rate returns 200 + real rate",
                  st == 200 and d.get("usdt_rate") == 100000, f"status={st} body={body[:120]}")
        finally:
            bot.get_usdt_toman_rate = orig_rate
        # I5: avatar without auth -> 401.
        st, _ = srv.req("GET", "/vpnapp/api/avatar?uid=999")
        check("I5 /api/avatar without auth returns 401", st == 401, f"status={st}")
        # I5: /go to an arbitrary host -> 400 (open-redirect guard).
        st, _ = srv.req("GET", "/vpnapp/go?app=hiddify&url=" + urllib.parse.quote("https://evil.example.com/x"))
        check("I5 /go to an arbitrary host returns 400", st == 400, f"status={st}")
        # I5: /go to the panel host -> 200.
        os.environ["PANEL_URL"] = "https://panel.example.com:8443"
        try:
            st, body = srv.req("GET", "/vpnapp/go?app=hiddify&url=" + urllib.parse.quote("https://panel.example.com:8443/sub/abc"))
            check("I5 /go to the panel host returns 200", st == 200, f"status={st}")
        finally:
            os.environ.pop("PANEL_URL", None)
        # I5: /api/qr rate limit -> 429 after 10 in a minute.
        codes = [srv.req("GET", "/vpnapp/api/qr?text=hello")[0] for _ in range(11)]
        check("I5 /api/qr rate-limited (11th request 429)", codes[10] == 429, f"codes={codes}")
        # I9 + site placeholder: no BOT_USERNAME -> demo bot fallback, no placeholder left.
        st, body = srv.req("GET", "/vpnapp/site")
        txt = body.decode("utf-8", "ignore")
        check("I9 landing page substitutes {{BOT_USERNAME}} (no placeholder left)",
              st == 200 and "{{BOT_USERNAME}}" not in txt and "vpnnnVipbot" not in txt,
              f"status={st}")
        # Admin POSTs with a faked admin auth.
        orig_auth = miniapp_server.MiniAppHandler._auth_user
        miniapp_server.MiniAppHandler._auth_user = lambda self, env: ({"id": 999}, False)
        orig_admins = bot.get_admin_ids
        bot.get_admin_ids = lambda env: [999]
        try:
            # I6: bad / out-of-range settings -> 400; valid -> 200 + saved.
            st, _ = srv.req("POST", "/vpnapp/api/admin/save_settings", {"base_price_per_gb": "abc"})
            check("I6 save_settings non-numeric value returns 400", st == 400, f"status={st}")
            st, _ = srv.req("POST", "/vpnapp/api/admin/save_settings", {"base_price_per_gb": 999999999})
            check("I6 save_settings out-of-range value returns 400", st == 400, f"status={st}")
            st, _ = srv.req("POST", "/vpnapp/api/admin/save_settings", {"base_price_per_gb": 20000})
            saved = bot.load_json(bot.SETTINGS_PATH).get("base_price_per_gb")
            check("I6 save_settings valid value returns 200 and is saved",
                  st == 200 and saved == 20000, f"status={st} saved={saved}")
            # C8 miniapp: update without a pinned commit -> 403.
            st, _ = srv.req("POST", "/vpnapp/api/admin/update_bot", {})
            check("C8 miniapp update_bot refused without UPDATE_PINNED_COMMIT", st == 403,
                  f"status={st}")
        finally:
            miniapp_server.MiniAppHandler._auth_user = orig_auth
            bot.get_admin_ids = orig_admins
        # I8 + I9: demo bootstrap is not a real admin and has no referral link.
        orig_send = bot.send_message
        bot.send_message = lambda *a, **k: None
        orig_rate2 = bot.get_usdt_toman_rate
        bot.get_usdt_toman_rate = lambda: 100000
        try:
            init = _demo_init_data("demo-token-123")
            st, body = srv.req("GET", "/vpnapp/api/bootstrap",
                               headers={"X-Tg-Init-Data": init})
            d = json.loads(body) if st == 200 else {}
            u = d.get("user", {})
            check("I8 demo bootstrap: is_admin False, demo preview flagged",
                  st == 200 and u.get("is_admin") is False and u.get("is_demo_admin_preview") is True,
                  f"status={st} user={u}")
            check("I9 demo bootstrap referral link points at the demo bot",
                  st == 200 and d.get("referral_link") == "https://t.me/pasarguardsalesbot?start=ref_777",
                  f"referral={d.get('referral_link')!r}")
            # Real bootstrap (admin uid 999, real token): no BOT_USERNAME in
            # env, so the referral link must be empty, not another bot's name.
            init_real = _demo_init_data("test-token-123", uid=999)
            st, body = srv.req("GET", "/vpnapp/api/bootstrap",
                               headers={"X-Tg-Init-Data": init_real})
            d = json.loads(body) if st == 200 else {}
            check("I9 real bootstrap referral link empty when BOT_USERNAME unset",
                  st == 200 and d.get("referral_link") == "",
                  f"status={st} referral={d.get('referral_link')!r}")
        finally:
            bot.send_message = orig_send
            bot.get_usdt_toman_rate = orig_rate2
    finally:
        srv.stop()


# ------------------------------------------------- C6: _read_json validation
def test_c6_read_json():
    h = miniapp_server.MiniAppHandler.__new__(miniapp_server.MiniAppHandler)
    h.rfile = io.BytesIO(b"not json")
    h.headers = {"Content-Length": "8"}
    try:
        h._read_json()
        check("C6 _read_json invalid JSON raises ValueError", False)
    except ValueError:
        check("C6 _read_json invalid JSON raises ValueError", True)
    h.rfile = io.BytesIO(b"{}")
    h.headers = {"Content-Length": "abc"}
    try:
        h._read_json()
        check("C6 _read_json non-int Content-Length raises ValueError", False)
    except ValueError:
        check("C6 _read_json non-int Content-Length raises ValueError", True)


# ------------------------------------------------- static files / installer
def test_static_files():
    idx = (HERE / "webapp" / "index.html").read_text(encoding="utf-8")
    site = (HERE / "webapp" / "site.html").read_text(encoding="utf-8")
    check("webapp index.html has isAdminUser gating (I8)",
          "function isAdminUser(u)" in idx and "is_demo_admin_preview" in idx)
    check("webapp has no hardcoded vpnnnVipbot left (I9)",
          "vpnnnVipbot" not in idx and "vpnnnVipbot" not in site
          and "vpnnnVipbot" not in (HERE / "miniapp_server.py").read_text(encoding="utf-8")
          and "vpnnnVipbot" not in (HERE / "bot.py").read_text(encoding="utf-8"))
    check("webapp site.html uses {{BOT_USERNAME}} placeholder (I9)",
          site.count("{{BOT_USERNAME}}") == 6)
    example = (HERE / ".env.example").read_text(encoding="utf-8")
    needed = ["BOT_TOKEN", "ADMIN_IDS", "PANEL_URL", "MINIAPP_URL", "BOT_USERNAME",
              "MINIAPP_HOST", "MINIAPP_PORT", "DEMO_MODE", "DEMO_BOT_TOKEN",
              "BACKUP_BOT_TOKEN", "BACKUP_CHAT_ID", "BOT_DATA_DIR",
              "TENANT_OWNER_ID", "WHOLESALE_PPG", "UPDATE_PINNED_COMMIT"]
    missing = [k for k in needed if k not in example]
    check("I1 .env.example lists all variables", not missing, f"missing={missing}")
    r = subprocess.run(["bash", "-n", str(HERE / "install.sh")],
                       capture_output=True, text=True)
    sh = (HERE / "install.sh").read_text(encoding="utf-8")
    check("install.sh passes bash -n", r.returncode == 0, r.stderr[:200])
    check("install.sh runs services as salesbot + EnvironmentFile (M7)",
          "User=salesbot" in sh and "EnvironmentFile=" in sh)
    check("install.sh prompts MINIAPP_URL/BOT_USERNAME, installs nginx+certbot (C10)",
          "MINIAPP_URL" in sh and "BOT_USERNAME" in sh and "nginx" in sh
          and "certbot" in sh and "git" in sh)


def main():
    print("== test_all_files.py ==")
    for fn in (test_c1_missing_token, test_c2_corrupt_users_json,
               test_c2b_quarantine_blocks_next_write,
               test_c3_corrupt_wallet_journal, test_c10_no_miniapp_url,
               test_i1_env_parsing, test_i7_no_sender,
               test_i3_panel_and_tg_errors, test_c4_exact_usdt,
               test_i4_calc_price_no_rate, test_c9_cross_process_settings,
               test_c9b_wallet_two_processes,
               test_c7_backup_restore_env, test_c8_bot_update_refused,
               test_m4_b64_photo, test_miniapp_live, test_c6_read_json,
               test_static_files):
        print(f"-- {fn.__name__}")
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            FAILED.append(fn.__name__ + f" (exception: {e})")
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    if FAILED:
        print("FAILED:")
        for f in FAILED:
            print(" -", f)
        sys.exit(1)
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
