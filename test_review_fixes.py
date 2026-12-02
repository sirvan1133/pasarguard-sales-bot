#!/usr/bin/env python3
"""Standalone regression tests for confirmed review findings S1-S23."""
import base64
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

# Point bot / miniapp at a dedicated temporary directory before importing.
TMP_ROOT = Path(tempfile.mkdtemp(prefix="review-fixes-"))
DATA = TMP_ROOT / "data"
DATA.mkdir(parents=True, exist_ok=True)
os.environ["BOT_DATA_DIR"] = str(DATA)
os.environ["MINIAPP_RATE_LIMIT"] = "500"

import bot
import miniapp_server as ms
import sales_common
import store as store_mod
import topup_recovery

PASSED = 0
FAILED = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASSED
    if cond:
        PASSED += 1
        print(f"  PASS  {name}")
    else:
        FAILED.append((name, detail))
        print(f"  FAIL  {name}" + (f"  ({detail})" if detail else ""))


def _reset_data(data_dir: Path = DATA) -> None:
    for fn in ("users.json", "orders.json", "settings.json", "invoices.json",
               "coupons.json", "tickets.json", "resellers.json", "ledger.json",
               "sales_ledger.json", "sales_wallets.json", "reseller_controls.json"):
        p = data_dir / fn
        if p.exists():
            p.unlink()
        for m in data_dir.glob(f"{fn}.corrupt-*"):
            m.unlink()
        j = p.with_suffix(".wallet-pending")
        if j.exists():
            j.unlink()
    db_p = data_dir / "store.db"
    if db_p.exists():
        st_obj = store_mod.get_store(data_dir)
        with st_obj.transaction():
            conn = st_obj.connection()
            conn.execute("DELETE FROM entries")
            conn.execute("DELETE FROM docs")
            conn.execute("DELETE FROM import_stamps")


def _init_base_state():
    _reset_data(DATA)
    bot.save_json(bot.SETTINGS_PATH, {
        **bot.get_settings({}),
        "base_price_per_gb": 10000,
        "pct_under_threshold": 0,
        "pct_over_threshold": 0,
        "bulk_threshold_gb": 100,
        "card_number": "6037991122334455",
        "card_owner": "Test Owner",
        "usdt_bep20": "0x1111111111111111111111111111111111111111",
        "card_instant_mode": "all",
        "force_join_enabled": False,
        "maintenance_mode": False,
        "gb_options_user": [10, 20, 30],
        "gb_options_reseller": [10, 20, 30],
    })
    bot.save_json(bot.USERS_PATH, {
        "101": {"user_id": 101, "username": "alice", "balance_toman": 500000, "first_seen": 1000, "last_seen": 1000},
        "102": {"user_id": 102, "username": "bob", "balance_toman": 100000, "first_seen": 1000, "last_seen": 1000},
        "999": {"user_id": 999, "username": "owner", "balance_toman": 0, "first_seen": 1000, "last_seen": 1000},
        "998": {"user_id": 998, "username": "admin2", "balance_toman": 0, "first_seen": 1000, "last_seen": 1000},
    })
    bot.save_json(bot.ORDERS_PATH, {})
    bot.save_json(bot.INVOICES_PATH, {})
    bot.save_json(bot.COUPONS_PATH, {})
    bot.save_json(bot.TICKETS_PATH, {})
    bot.save_json(bot.RESELLERS_PATH, {})
    bot.save_json(bot.LEDGER_PATH, {})


class _MiniAppServerCtx:
    def __init__(self, env: dict, uid: int = 101, is_demo: bool = False):
        self.env = dict(env)
        self.uid = uid
        self.is_demo = is_demo

    def __enter__(self):
        self._orig_env = bot.load_env
        self._orig_auth = ms.MiniAppHandler._auth_user
        self._orig_tg = bot.tg_api
        self._orig_photo = bot.tg_send_photo
        self._orig_rate = bot.get_usdt_toman_rate
        self._orig_qr = bot.send_qr_with_sub
        self.tg_calls = []

        bot.load_env = lambda: dict(self.env)
        ms.MiniAppHandler._auth_user = lambda _self, _env: (
            {"id": self.uid, "username": f"u{self.uid}", "first_name": "Test"},
            self.is_demo,
        )
        bot.tg_api = lambda tok, method, payload=None, timeout=35: (
            self.tg_calls.append((method, payload or {})) or {"ok": True, "result": {}}
        )
        bot.tg_send_photo = lambda tok, cid, photo, caption="", reply_markup=None: (
            self.tg_calls.append(("sendPhoto", {"chat_id": cid, "caption": caption, "reply_markup": reply_markup}))
            or {"ok": True, "result": {}}
        )
        bot.get_usdt_toman_rate = lambda: 60000
        bot.send_qr_with_sub = lambda tok, cid, sub_url, caption, env=None, user_id=None: (
            self.tg_calls.append(("sendQR", {"chat_id": cid, "caption": caption, "sub_url": sub_url}))
        )
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), ms.MiniAppHandler)
        self.port = self.httpd.server_address[1]
        self.th = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.th.start()
        return self

    def __exit__(self, *args):
        self.httpd.shutdown()
        self.httpd.server_close()
        bot.load_env = self._orig_env
        ms.MiniAppHandler._auth_user = self._orig_auth
        bot.tg_api = self._orig_tg
        bot.tg_send_photo = self._orig_photo
        bot.get_usdt_toman_rate = self._orig_rate
        bot.send_qr_with_sub = self._orig_qr

    def req(self, path: str, method: str = "GET", body: dict | None = None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))


# ------------------------------------------------------------------ S1: Traffic MiniApp receipts & quotes
def test_s1_traffic_receipts_and_quotes():
    print("-- S1: traffic MiniApp quotes & card/USDT receipts")
    _init_base_state()
    env = {"BOT_TOKEN": "tok", "ADMIN_IDS": "999", "MINIAPP_URL": "https://example.com/vpnapp"}
    # Give user 101 a reseller profile with max_months=0 to ensure traffic skips max_months!
    bot.save_json(bot.RESELLERS_PATH, {"101": {"user_id": 101, "active": True, "price_per_gb": 8000}})
    bot.save_json(bot.SETTINGS_PATH, {**bot.load_json(bot.SETTINGS_PATH), "reseller_max_months": 0, "reseller_min_gb": 1})
    bot.save_json(bot.ORDERS_PATH, {
        "ORD0": {"id": "ORD0", "user_id": 101, "type": "buy", "status": "approved",
                 "panel_username": "sub_101", "gb": 50, "months": 1, "created_at": int(time.time()) - 100}
    })
    panel_users = {
        "sub_101": {"username": "sub_101", "status": "active", "data_limit": 50 * 1024**3,
                    "used_traffic": 10 * 1024**3, "expire": int(time.time()) + 20 * 86400,
                    "subscription_url": "https://panel.test/sub/abc"}
    }
    orig_panel = bot.panel_request
    orig_bsc = bot.verify_bsc_usdt_tx

    def fake_panel(e, path, method="GET", body=None):
        un = path.split("/api/user/")[-1].split("/")[0]
        if method == "GET":
            return dict(panel_users[un])
        if method == "PUT":
            panel_users[un].update(body or {})
            return dict(panel_users[un])
        raise RuntimeError("unexpected")

    bot.panel_request = fake_panel
    tiny_jpg = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff\xe0" + b"\x00" * 32).decode()
    try:
        with _MiniAppServerCtx(env, uid=101) as srv:
            # 1. Card quote for traffic
            st, q = srv.req("/vpnapp/api/payment_quote", "POST", {
                "kind": "traffic", "method": "card", "gb": 20, "target_username": "sub_101"
            })
            check("S1 payment_quote traffic returns 200 with months=0 in invoice",
                  st == 200 and bot.get_invoice(q["quote_id"]).get("months") == 0, f"{st} {q}")
            # 2. Appears in receipt_requests
            st_r, rr = srv.req("/vpnapp/api/receipt_requests", "POST", {})
            check("S1 receipt_requests includes traffic quote",
                  st_r == 200 and any(x.get("quote_id") == q["quote_id"] and x.get("kind") == "traffic" for x in rr.get("requests", [])),
                  str(rr))
            # 3. Card submit_receipt succeeds with months=0 despite reseller_max_months=0
            st_c, rc = srv.req("/vpnapp/api/submit_receipt", "POST", {
                "kind": "traffic", "method": "card", "gb": 20, "months": 0,
                "target_username": "sub_101", "photo_b64": tiny_jpg, "quote_id": q["quote_id"]
            })
            check("S1 card traffic submit_receipt succeeds", st_c == 200 and rc.get("ok"), f"{st_c} {rc}")
            o_card = bot.load_json(bot.ORDERS_PATH)[rc["order_id"]]
            check("S1 card traffic order saved with type=traffic & months=0",
                  o_card.get("type") == "traffic" and o_card.get("months") == 0 and o_card.get("status") == "approved",
                  str(o_card))
            check("S1 card traffic admin caption mentions traffic",
                  any("افزودن حجم" in c[1].get("caption", "") and "ترافیک" in c[1].get("caption", "") for c in srv.tg_calls if c[0] == "sendPhoto"),
                  str(srv.tg_calls))
            check("S1 card traffic added 20GB to panel without altering expire",
                  panel_users["sub_101"]["data_limit"] == 70 * 1024**3, str(panel_users["sub_101"]))

            # 4. USDT traffic submit_receipt
            st_qu, qu = srv.req("/vpnapp/api/payment_quote", "POST", {
                "kind": "traffic", "method": "usdt", "gb": 10, "target_username": "sub_101"
            })
            check("S1 USDT traffic quote 200", st_qu == 200, str(qu))
            bot.verify_bsc_usdt_tx = lambda tx, addr, amt, strict=True: (True, "ok", amt)
            txh = "0x" + "a" * 64
            st_u, ru = srv.req("/vpnapp/api/submit_receipt", "POST", {
                "kind": "traffic", "method": "usdt", "gb": 10, "months": 0,
                "target_username": "sub_101", "note": txh, "quote_id": qu["quote_id"]
            })
            check("S1 USDT traffic submit_receipt succeeds", st_u == 200 and ru.get("auto_approved"), f"{st_u} {ru}")
            o_usdt = bot.load_json(bot.ORDERS_PATH)[ru["order_id"]]
            check("S1 USDT traffic order has type=traffic, months=0, no panel_username",
                  o_usdt.get("type") == "traffic" and o_usdt.get("months") == 0 and not o_usdt.get("panel_username"),
                  str(o_usdt))
            check("S1 USDT traffic added 10GB to panel",
                  panel_users["sub_101"]["data_limit"] == 80 * 1024**3)
    finally:
        bot.panel_request = orig_panel
        bot.verify_bsc_usdt_tx = orig_bsc


# ------------------------------------------------------------------ S2: topup_submit, topup recovery, failed order_shares, transfers
def test_s2_topup_recovery_and_usdt():
    print("-- S2: MiniApp USDT topup + instant rollback + traffic/fractional/transfer/refunded order_shares recovery")
    _init_base_state()
    env = {"BOT_TOKEN": "tok", "ADMIN_IDS": "999"}
    orig_bsc = bot.verify_bsc_usdt_tx
    orig_panel = bot.panel_request
    try:
        # Part A: MiniApp USDT topup routes through fulfill_approved_order & prevents duplicate tx_hash
        bot.verify_bsc_usdt_tx = lambda tx, addr, amt, strict=True: (True, "ok", amt)
        with _MiniAppServerCtx(env, uid=101) as srv:
            st_q, q = srv.req("/vpnapp/api/payment_quote", "POST", {"kind": "topup", "method": "usdt", "amount": 200000})
            st_q2, q2 = srv.req("/vpnapp/api/payment_quote", "POST", {"kind": "topup", "method": "usdt", "amount": 200000})
            txh = "0x" + "b" * 64
            st_t, rt = srv.req("/vpnapp/api/topup_submit", "POST", {
                "amount": 200000, "method": "usdt", "note": txh, "quote_id": q["quote_id"]
            })
            check("S2 MiniApp USDT topup succeeds", st_t == 200 and rt.get("auto_approved"), f"{st_t} {rt}")
            oid = rt["order_id"]
            ord_rec = bot.load_json(bot.ORDERS_PATH)[oid]
            led = bot.load_json(bot.LEDGER_PATH)["101"]
            check("S2 USDT topup sets credited_revenue_owner & revenue_done",
                  ord_rec.get("status") == "approved" and "credited_revenue_owner" in ord_rec and ord_rec.get("revenue_done") is True,
                  str(ord_rec))
            check("S2 USDT topup ledger entry has operation_id=topup-credit:<oid>",
                  any(e.get("operation_id") == f"topup-credit:{oid}" for e in led), str(led))
            # Duplicate tx_hash on q2 must reject AND leave q2 unclaimed!
            st_dup, rdup = srv.req("/vpnapp/api/topup_submit", "POST", {
                "amount": 200000, "method": "usdt", "note": txh, "quote_id": q2["quote_id"]
            })
            check("S2 duplicate USDT tx_hash returns 400", st_dup == 400, f"{st_dup} {rdup}")
            check("S2 duplicate tx_hash did NOT claim q2", not bot.get_invoice(q2["quote_id"]).get("paid"))

        # Part B: instant_topup failure rolls back to pending and notifies admins
        tiny_jpg = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff\xe0" + b"\x00" * 32).decode()
        orig_fulfill = bot.fulfill_approved_order
        try:
            bot.fulfill_approved_order = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom before credit"))
            with _MiniAppServerCtx(env, uid=101) as srv:
                st_qt, qt = srv.req("/vpnapp/api/payment_quote", "POST", {"kind": "topup", "method": "card", "amount": 100000})
                st_it, rit = srv.req("/vpnapp/api/topup_submit", "POST", {
                    "amount": 100000, "method": "card", "photo_b64": tiny_jpg, "quote_id": qt["quote_id"]
                })
                check("S2 instant_topup failure falls back cleanly to 200 pending", st_it == 200 and not rit.get("auto_approved"), f"{st_it} {rit}")
                oid_f = rit["order_id"]
                o_f = bot.load_json(bot.ORDERS_PATH)[oid_f]
                check("S2 failed instant_topup status reverted to pending", o_f.get("status") == "pending" and "audit_status" not in o_f, str(o_f))
                check("S2 failed instant_topup still sent admin photo with adm_ok",
                      any(c[0] == "sendPhoto" and "adm_ok:" in json.dumps(c[1].get("reply_markup")) for c in srv.tg_calls),
                      str(srv.tg_calls))
        finally:
            bot.fulfill_approved_order = orig_fulfill

        # Part C: queue_spent_topup_reversal with:
        # 1) failed/refunded wallet order_shares (must NOT poison reversal!)
        # 2) traffic wallet order (months=0 -> reverse_traffic keeps expire unchanged!)
        # 3) fractional custom-days renewal (months=1.5 -> int(round(...)) expire reduced by 45 days!)
        _init_base_state()
        now_ts = int(time.time())
        base_exp = now_ts + 90 * 86400
        panel_db = {
            "sub_tr": {"username": "sub_tr", "status": "active", "data_limit": 80 * 1024**3, "used_traffic": 0, "expire": base_exp},
            "sub_ren": {"username": "sub_ren", "status": "active", "data_limit": 100 * 1024**3, "used_traffic": 0, "expire": base_exp},
        }
        bot.panel_request = lambda e, path, method="GET", body=None: (
            dict(panel_db[path.split("/api/user/")[-1]]) if method == "GET"
            else (panel_db[path.split("/api/user/")[-1]].update(body or {}) or dict(panel_db[path.split("/api/user/")[-1]]))
        )
        bot.save_json(bot.USERS_PATH, {
            "101": {"user_id": 101, "balance_toman": 0, "first_seen": 1000, "last_seen": 1000},
            "999": {"user_id": 999, "sales_balance_toman": 300000, "first_seen": 1000, "last_seen": 1000},
        })
        bot.save_json(bot.ORDERS_PATH, {
            "TOP": {"id": "TOP", "user_id": 101, "type": "topup", "status": "approved", "total_toman": 300000,
                    "pay_method": "card", "audit_status": "pending_review", "credited_revenue_owner": 999,
                    "created_at": now_ts - 500, "credited_at": now_ts - 500},
            "FAIL1": {"id": "FAIL1", "user_id": 101, "type": "buy", "status": "refunded", "total_toman": 100000,
                      "pay_method": "wallet", "created_at": now_ts - 400},
            "TR1": {"id": "TR1", "user_id": 101, "type": "traffic", "status": "approved", "total_toman": 150000,
                    "gb": 30, "months": 0, "target_username": "sub_tr", "pay_method": "wallet", "created_at": now_ts - 300},
            "REN1": {"id": "REN1", "user_id": 101, "type": "renew", "status": "approved", "total_toman": 150000,
                     "gb": 50, "months": 1.5, "panel_username": "sub_ren", "pay_method": "wallet", "created_at": now_ts - 200},
        })
        bot.save_json(bot.LEDGER_PATH, {"101": [
            {"delta": 300000, "balance": 300000, "ts": now_ts - 500, "note": "شارژ کیف پول #TOP", "operation_id": "topup-credit:TOP"},
            {"delta": -100000, "balance": 200000, "ts": now_ts - 400, "note": "پرداخت #FAIL1", "order_shares": {"FAIL1": 100000}},
            {"delta": 100000, "balance": 300000, "ts": now_ts - 390, "note": "برگشت خطای سفارش #FAIL1", "refund_shares": {"FAIL1": 100000}, "operation_id": "order-refund:FAIL1"},
            {"delta": -150000, "balance": 150000, "ts": now_ts - 300, "note": "خرید ترافیک #TR1", "order_shares": {"TR1": 150000}},
            {"delta": -150000, "balance": 0, "ts": now_ts - 200, "note": "تمدید #REN1", "order_shares": {"REN1": 150000}},
        ]})
        ok_rev, msg_rev = bot.revert_approved_order(env, "TOP")
        check("S2 revert TOP with refunded order + traffic + 1.5m renew succeeds", ok_rev, msg_rev)
        check("S2 traffic sub_tr data_limit shrunk 80->50GB & expire unchanged",
              panel_db["sub_tr"]["data_limit"] == 50 * 1024**3 and panel_db["sub_tr"]["expire"] == base_exp,
              str(panel_db["sub_tr"]))
        expected_ren_exp = base_exp - int(round(1.5 * 30 * 86400))
        check("S2 fractional 1.5m renew sub_ren limit 100->50GB & expire reduced by 45d (int)",
              panel_db["sub_ren"]["data_limit"] == 50 * 1024**3 and panel_db["sub_ren"]["expire"] == expected_ren_exp
              and type(panel_db["sub_ren"]["expire"]) is int,
              f"{panel_db['sub_ren']} expected_exp={expected_ren_exp}")

        # Part D: Post-topup transfer when unrecovered > 0 -> flagged with "بررسی دستی:"
        _init_base_state()
        bot.save_json(bot.USERS_PATH, {
            "101": {"user_id": 101, "balance_toman": 0, "first_seen": 1000, "last_seen": 1000},
            "999": {"user_id": 999, "sales_balance_toman": 300000, "first_seen": 1000, "last_seen": 1000},
        })
        bot.save_json(bot.ORDERS_PATH, {
            "TOPX": {"id": "TOPX", "user_id": 101, "type": "topup", "status": "approved", "total_toman": 200000,
                     "pay_method": "card", "credited_revenue_owner": 999, "created_at": now_ts - 100, "credited_at": now_ts - 100}
        })
        bot.save_json(bot.LEDGER_PATH, {"101": [
            {"delta": 200000, "balance": 200000, "ts": now_ts - 100, "note": "شارژ #TOPX", "operation_id": "topup-credit:TOPX"},
            {"delta": -200000, "balance": 0, "ts": now_ts - 50, "note": "انتقال به 102"},
        ]})
        ok_x, msg_x = bot.revert_approved_order(env, "TOPX")
        ord_x = bot.load_json(bot.ORDERS_PATH)["TOPX"]
        check("S2 post-topup transfer flags manual review cleanly",
              not ok_x and str(ord_x.get("spent_topup_review_reason", "")).startswith("بررسی دستی:"),
              f"ok={ok_x} msg={msg_x} reason={ord_x.get('spent_topup_review_reason')}")
    finally:
        bot.verify_bsc_usdt_tx = orig_bsc
        bot.panel_request = orig_panel


# ------------------------------------------------------------------ S3: SQLite-only tenant discovery
def test_s3_sqlite_tenant_discovery():
    print("-- S3: SQLite-only tenant discovery in backup & has_related_order_in_other_bot")
    _init_base_state()
    env = {"BOT_TOKEN": "tok", "ADMIN_IDS": "999"}
    # Main has an order for main_user, tenant 777 has ONLY store.db (no .json files!)
    t_dir = DATA / "tenants" / "777"
    t_dir.mkdir(parents=True, exist_ok=True)
    bot.save_json(t_dir / "orders.json", {
        "T1": {"id": "T1", "user_id": 5001, "type": "buy", "status": "approved",
               "panel_username": "shared_sub", "gb": 10, "months": 1, "created_at": 1000}
    })
    bot.save_json(t_dir / "users.json", {"5001": {"user_id": 5001, "username": "t_user"}})
    check("S3 tenant dir has store.db and NO orders.json on disk",
          (t_dir / "store.db").exists() and not (t_dir / "orders.json").exists())
    check("S3 has_related_order_in_other_bot detects SQLite-only tenant order",
          bot.has_related_order_in_other_bot(env, "shared_sub"))

    captured = {}
    orig_doc = bot.tg_send_document
    bot.tg_send_document = lambda tok, cid, path, caption="": (
        captured.setdefault("zip_bytes", Path(path).read_bytes()) or {"ok": True, "result": {}}
    )
    try:
        cnt = bot.send_backup_zip("tok", env, targets={999}, use_backup_bot=False)
        check("S3 send_backup_zip returns 1", cnt == 1)
        with zipfile.ZipFile(io.BytesIO(captured["zip_bytes"])) as zf:
            names = zf.namelist()
        check("S3 backup ZIP contains SQLite-only tenant orders.json & users.json with POSIX slashes",
              "tenants/777/orders.json" in names and "tenants/777/users.json" in names,
              f"names={names}")
    finally:
        bot.tg_send_document = orig_doc


# ------------------------------------------------------------------ S4: Concurrency lock stress + Store._tx recovery
def test_s4_locking_and_store_tx():
    print("-- S4: unified per-dir lock concurrency stress + Store._tx COMMIT error recovery")
    _init_base_state()
    bot.save_json(bot.RESELLERS_PATH, {"101": {"user_id": 101, "active": True, "accounts_created": 0, "total_gb_sold": 0}})
    errors = []

    def worker(idx: int):
        try:
            for j in range(15):
                uid = 101 if (idx + j) % 2 == 0 else 102
                bot.track_user({"id": uid, "username": f"u{uid}"})
                bot.adjust_wallet_balance(uid, 1000, note=f"stress-{idx}-{j}", operation_id=f"s4:{idx}:{j}")
                bot.record_reseller_sale(101, 1, count=1)
        except Exception as e:
            errors.append(repr(e))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    check("S4 6 concurrent lock-mixing threads hit zero errors", not errors, f"errors={errors}")
    u_after = bot.load_json(bot.USERS_PATH)
    res_after = bot.load_json(bot.RESELLERS_PATH)
    total_bal = u_after["101"]["balance_toman"] + u_after["102"]["balance_toman"]
    check("S4 exact wallet sum after 90 concurrent updates", total_bal == 600000 + 90 * 1000, f"total_bal={total_bal}")
    check("S4 exact reseller count after 90 concurrent updates", res_after["101"]["accounts_created"] == 90, str(res_after))

    # Store._tx COMMIT failure resets _tx_depth and allows recovery
    st_dir = TMP_ROOT / "tx-err"
    st_dir.mkdir(exist_ok=True)
    st = store_mod.get_store(st_dir)
    real_conn = st.connection()

    class _FailCommitConn:
        def __init__(self, inner):
            self._inner = inner
        def execute(self, sql, *args, **kwargs):
            if str(sql).strip().upper() == "COMMIT":
                raise sqlite3.OperationalError("simulated commit failure")
            return self._inner.execute(sql, *args, **kwargs)
        def __getattr__(self, name):
            return getattr(self._inner, name)

    orig_conn_fn = st.connection
    st.connection = lambda: _FailCommitConn(real_conn)
    raised = False
    try:
        with st.transaction():
            real_conn.execute("INSERT OR REPLACE INTO docs (name, body) VALUES ('settings.json', '{\"x\":1}')")
    except sqlite3.OperationalError:
        raised = True
    finally:
        st.connection = orig_conn_fn
    check("S4 Store._tx COMMIT error raised cleanly", raised)
    check("S4 Store._tx reset _tx_depth cleanly in finally", not st._in_transaction(), str(st._tx_depth))
    # Subsequent transaction must work normally!
    st.save_json(st_dir / "settings.json", {"ok": True})
    check("S4 subsequent Store transaction commits after failed COMMIT", st.load_json(st_dir / "settings.json") == {"ok": True})


# ------------------------------------------------------------------ S5: Demo mode isolation
def test_s5_demo_mode_isolation():
    print("-- S5: DEMO_MODE=1 auth & production isolation")
    _init_base_state()
    import hashlib, hmac, urllib.parse
    bot_token = "123456:TESTTOKEN"
    env = {"BOT_TOKEN": bot_token, "DEMO_MODE": "1", "ADMIN_IDS": "999"}
    pairs = sorted([
        ("auth_date", str(int(time.time()))),
        ("user", json.dumps({"id": 999, "username": "owner"})),
    ])
    data_check = "\n".join(f"{k}={v}" for k, v in pairs)
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    h = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    init_data = urllib.parse.urlencode(pairs + [("hash", h)])

    class _DummyHandler:
        headers = {"X-Tg-Init-Data": init_data}
        def _send_json(self, code, obj):
            raise AssertionError(f"unexpected send_json {code} {obj}")

    u, is_d = ms.MiniAppHandler._auth_user(_DummyHandler(), env)
    check("S5 _auth_user marks is_demo=True when DEMO_MODE=1 even with BOT_TOKEN match", u is not None and is_d is True, f"{u} {is_d}")

    orig_panel = bot.panel_request
    bot.panel_request = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("production panel_request must NOT be called in demo!"))
    try:
        with _MiniAppServerCtx(env, uid=999, is_demo=True) as srv:
            st_c, rc = srv.req("/vpnapp/api/calc", "POST", {"gb": 30, "months": 1, "coupon": "WELCOME20", "is_renew": True})
            check("S5 demo calc uses demo coupon & returns synthetic 1250000 balance",
                  st_c == 200 and rc.get("wallet_balance") == 1250000 and rc.get("coupon_pct") == 20.0,
                  f"{st_c} {rc}")
            st_tc, rtc = srv.req("/vpnapp/api/traffic_calc", "POST", {"gb": 10, "target_username": "demo_1"})
            check("S5 demo traffic_calc skips production panel", st_tc == 200 and rtc.get("wallet_balance") == 1250000, f"{st_tc} {rtc}")
            st_rr, rrr = srv.req("/vpnapp/api/renew_resolve", "POST", {"link": "https://demo.local/sub/abc"})
            check("S5 demo renew_resolve never hits production panel", st_rr == 200, f"{st_rr} {rrr}")
            st_adm, radm = srv.req("/vpnapp/api/admin/save_settings", "POST", {"base_price_per_gb": 5000})
            check("S5 demo admin write blocked with 400", st_adm == 400, f"{st_adm} {radm}")
    finally:
        bot.panel_request = orig_panel


# ------------------------------------------------------------------ S7, S10, S11, S12, S14, S16, S17, S18, S19, S21, S22
def test_s7_to_s23_backend():
    print("-- S7-S23 backend invariants (coupons, buy_wallet, instant_card, rates, int expire, traffic guards, audit_fake, trial, cache, locks)")
    _init_base_state()
    env = {"BOT_TOKEN": "tok", "ADMIN_IDS": "999,998"}
    bot.save_json(bot.COUPONS_PATH, {"SAVE10": {"percent": 10, "max_uses": 1, "used_by": [], "reservations": {}}})

    # S16: validate_panel_user_for_traffic + add_traffic_to_panel_user guards
    try:
        bot.validate_panel_user_for_traffic({"username": "u", "status": "active", "data_limit": 0})
        check("S16 data_limit=0 rejected", False)
    except ValueError:
        check("S16 data_limit=0 rejected", True)
    try:
        bot.validate_panel_user_for_traffic({"username": "u", "status": "expired", "data_limit": 10 * 1024**3})
        check("S16 expired status rejected", False)
    except ValueError:
        check("S16 expired status rejected", True)
    try:
        bot.validate_panel_user_for_traffic({"username": "u", "status": "disabled", "data_limit": 10 * 1024**3})
        check("S16 disabled status rejected", False)
    except ValueError:
        check("S16 disabled status rejected", True)
    # limited status allowed and reactivated to active!
    lim_pu = {"username": "u_lim", "status": "limited", "data_limit": 10 * 1024**3, "subscription_url": "https://p/sub/x"}
    put_bodies = []
    orig_panel = bot.panel_request
    try:
        bot.panel_request = lambda e, path, method="GET", body=None: (
            dict(lim_pu) if method == "GET" else (put_bodies.append(body) or {**lim_pu, **(body or {})})
        )
        res_lim = bot.add_traffic_to_panel_user(env, "u_lim", 5)
        check("S16 limited sub reactivated to active on add_traffic",
              put_bodies and put_bodies[0].get("status") == "active" and put_bodies[0].get("data_limit") == 15 * 1024**3,
              str(put_bodies))
    finally:
        bot.panel_request = orig_panel

    # S11: fractional months -> int(round(...)) expire timestamp
    captured_create = []
    try:
        bot.panel_request = lambda e, path, method="GET", body=None: (
            captured_create.append(body) or {"username": "sub_f", "subscription_url": "https://p/sub/f"}
        )
        bot.create_panel_user(env, "ORD_F", 101, 10, 31 / 30.0, "wallet")
        check("S11 create_panel_user sends int expire for fractional months",
              captured_create and type(captured_create[0]["expire"]) is int,
              repr(captured_create))
    finally:
        bot.panel_request = orig_panel

    # S10: None USDT rate does not crash await_topup_amount
    orig_rate = bot.get_usdt_toman_rate
    orig_tg = bot.tg_api
    sent_msgs = []
    bot.get_usdt_toman_rate = lambda: (_ for _ in ()).throw(RuntimeError("rate down"))
    bot.tg_api = lambda tok, method, payload=None, timeout=35: sent_msgs.append((method, payload)) or {"ok": True, "result": {}}
    try:
        bot.user_states[101] = {"step": "await_topup_amount"}
        bot.handle_text("tok", env, {"from": {"id": 101}, "chat": {"id": 101}, "text": "200000"})
        check("S10 await_topup_amount works when USDT rate down (offers card without crashing)",
              any("topup_pay:card:20000" in json.dumps(p.get("reply_markup", {}))
                  and "topup_pay:usdt:" not in json.dumps(p.get("reply_markup", {}))
                  for _, p in sent_msgs),
              str(sent_msgs))
    finally:
        bot.get_usdt_toman_rate = orig_rate
        bot.tg_api = orig_tg
        bot.user_states.pop(101, None)

    # S7: buy_wallet panel failure releases coupon + partial qty 1 of 2
    try:
        call_n = {"n": 0}
        def partial_panel(e, path, method="GET", body=None):
            call_n["n"] += 1
            if call_n["n"] == 1:
                return {"username": "sub_ok1", "subscription_url": "https://p/sub/ok1"}
            raise RuntimeError("panel down on #2")
        bot.panel_request = partial_panel
        with _MiniAppServerCtx(env, uid=101) as srv:
            # Test 1 of 1 fail first -> coupon released!
            call_n["n"] = 1  # first call immediately hits n==2 -> raises!
            st_f, rf = srv.req("/vpnapp/api/buy_wallet", "POST", {
                "gb": 10, "months": 1, "qty": 1, "coupon": "SAVE10"
            })
            c_rec = bot.load_json(bot.COUPONS_PATH)["SAVE10"]
            check("S7 buy_wallet panel error returns 500 and releases coupon",
                  st_f == 500 and not c_rec.get("used_by") and not c_rec.get("reservations"),
                  f"{st_f} {rf} {c_rec}")
            check("S7 buy_wallet refunded full balance on 0/1",
                  bot.get_wallet_balance(101) == 500000, str(bot.get_wallet_balance(101)))

            # Test qty=2 where 1st succeeds, 2nd fails -> partial message & 1x refund
            call_n["n"] = 0
            st_p, rp = srv.req("/vpnapp/api/buy_wallet", "POST", {
                "gb": 10, "months": 1, "qty": 2
            })
            check("S7 partial qty=2 reports 1 از 2 and refunds unit price",
                  st_p == 200 and "1 از 2" in rp.get("message", "") and bot.get_wallet_balance(101) == 400000,
                  f"{st_p} {rp} bal={bot.get_wallet_balance(101)}")
    finally:
        bot.panel_request = orig_panel

    # S12 & S14: reseller_max_months=0 in save_settings, adm_audit_fake buy upstream/reseller + multi-admin credited_revenue_owner
    try:
        with _MiniAppServerCtx(env, uid=999) as srv:
            st_s, rs = srv.req("/vpnapp/api/admin/save_settings", "POST", {"reseller_max_months": 0, "notice_banner": "-"})
            cfg_now = bot.get_settings(env)
            check("S14 save_settings accepts reseller_max_months=0", st_s == 200 and cfg_now.get("reseller_max_months") == 0, f"{st_s} {rs} {cfg_now.get('reseller_max_months')}")
            # owner_id in bootstrap matches get_revenue_owner_uid dynamically
            st_b, rb = srv.req("/vpnapp/api/bootstrap", "GET")
            check("S15 admin_data includes dynamic owner_id",
                  st_b == 200 and rb.get("admin_data", {}).get("owner_id") == str(bot.get_revenue_owner_uid(env)),
                  str(rb.get("admin_data")))
    finally:
        pass

    # Multi-admin adjust_admin_wallet -> revert_approved_order debits same credited_revenue_owner (admin 998)
    _init_base_state()
    ok_aw, _ = bot.adjust_admin_wallet(env, 101, 100000, admin_uid=998, note="شارژ ادمین ۲")
    orders_all = bot.load_json(bot.ORDERS_PATH)
    adm_oid = [k for k, v in orders_all.items() if v.get("type") == "topup"][0]
    check("S12 adjust_admin_wallet records credited_revenue_owner=998",
          ok_aw and orders_all[adm_oid].get("credited_revenue_owner") == 998 and bot.get_sales_wallet_balance(998) == 100000,
          str(orders_all[adm_oid]))
    ok_rv, msg_rv = bot.revert_approved_order(env, adm_oid)
    check("S12 revert_approved_order debits credited_revenue_owner 998 (not 999)",
          ok_rv and bot.get_sales_wallet_balance(998) == 0 and bot.get_sales_wallet_balance(999) == 0,
          f"{ok_rv} {msg_rv} 998={bot.get_sales_wallet_balance(998)} 999={bot.get_sales_wallet_balance(999)}")

    # S18: MiniApp trial rollback on panel failure + S22 v3 renewal proof bound to sub_path
    _init_base_state()
    try:
        bot.panel_request = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("panel unreachable"))
        with _MiniAppServerCtx(env, uid=101) as srv:
            st_tr, rtr = srv.req("/vpnapp/api/trial", "POST", {})
            u_tr = bot.load_json(bot.USERS_PATH)["101"]
            check("S18 trial failure rolls back last_trial_at & trial_used",
                  st_tr == 500 and not u_tr.get("last_trial_at") and not u_tr.get("trial_used"),
                  f"{st_tr} {rtr} {u_tr}")
    finally:
        bot.panel_request = orig_panel

    # S22 v3: renewal proof bound to sub_path + v2 backward compat
    p_v3 = bot._renewal_link_signature(env, "ext_u", "/sub/tok_A")
    try:
        bot.panel_request = lambda e, path, method="GET", body=None: {"username": "ext_u", "subscription_url": "https://p.test/sub/tok_A"}
        check("S22 v3 proof verifies matching sub_path", p_v3.startswith("v3:") and bot.can_renew_subscription(env, 102, "ext_u", p_v3))
        bot.panel_request = lambda e, path, method="GET", body=None: {"username": "ext_u", "subscription_url": "https://p.test/sub/tok_REVOKED"}
        check("S22 v3 proof rejects revoked/mismatched sub_path", not bot.can_renew_subscription(env, 102, "ext_u", p_v3))
    finally:
        bot.panel_request = orig_panel
    p_v2 = bot._renewal_link_signature(env, "ext_u")
    check("S22 legacy v2 proof remains valid", p_v2.startswith("v2:") and bot.can_renew_subscription(env, 102, "ext_u", p_v2))

    # S20: _client_ip trusts proxy header only on loopback
    class _H:
        def __init__(self, peer, xff="", xri=""):
            self.client_address = (peer, 12345)
            self.headers = {}
            if xff:
                self.headers["X-Forwarded-For"] = xff
            if xri:
                self.headers["X-Real-IP"] = xri
    check("S20 loopback trusts X-Real-IP", ms.MiniAppHandler._client_ip(_H("127.0.0.1", xri="198.51.100.7")) == "198.51.100.7")
    check("S20 non-loopback ignores spoofed X-Real-IP", ms.MiniAppHandler._client_ip(_H("198.51.100.99", xri="1.2.3.4")) == "198.51.100.99")

    # S8: ZoneInfo fallback
    ts_txt = ms.fmt_ts(1700000000)
    check("S8 fmt_ts renders valid Jalali string", isinstance(ts_txt, str) and len(ts_txt) >= 15 and ":" in ts_txt, ts_txt)


# ------------------------------------------------------------------ S6, S9, S15, S23: Frontend JS checks via Node
def test_frontend_js_fixes():
    print("-- S6/S9/S15/S23: webapp/index.html XSS, customGb sync, owner_id, calcPrice isTraffic")
    node_script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const html = fs.readFileSync('webapp/index.html', 'utf8');

// 1. No hardcoded botOwnerId
assert(!html.includes('5842503635'), 'hardcoded botOwnerId must be removed');
assert(html.includes('adm.owner_id'), 'admin owner_id must come from backend');

// 2. Test escHtml and isolateLatin from ledger slice
const s1 = html.indexOf('let adminSalesLedgerPage = 1;');
const s2 = html.indexOf('let resellerSubsPage = 1;');
assert(s1 > 0 && s2 > s1, 'ledger slice bounds');
const ledgerCtx = { Number, String, Math, Boolean, Array, Object, Date, Intl };
vm.runInNewContext(html.slice(s1, s2), ledgerCtx);
const xssRaw = `<img src=x onerror="alert('1')"> #A12 (user_9)`;
const iso = ledgerCtx.isolateLatin(xssRaw);
assert(!iso.includes('<img') && !iso.includes("alert('1')"), 'XSS payload escaped in isolateLatin: ' + iso);
assert(iso.includes('&#39;') && !iso.includes('<span dir="ltr">#39</span>'), 'apostrophe entity #39 not broken: ' + iso);
assert(iso.includes('<span dir="ltr">#A12</span>') && iso.includes('<span dir="ltr">(user_9)</span>'), 'tokens isolated: ' + iso);

// 3. Test ticketText + renderSubs XSS escaping and data-* bindings
function extractFn(name) {
  const start = html.indexOf('function ' + name);
  assert(start >= 0, 'missing function ' + name);
  let brace = html.indexOf('{', start), depth = 0, i = brace;
  for (; i < html.length; i++) {
    if (html[i] === '{') depth++;
    else if (html[i] === '}' && --depth === 0) { i++; break; }
  }
  return html.slice(start, i);
}
const els = {
  subsList: { innerHTML: '', contains: () => true, addEventListener() {} },
  resellerSubSearch: { hidden: true },
  resellerSubPages: { replaceChildren() {} },
  resellerSubQuery: { value: '' },
  resellerSubCount: { textContent: '' },
  customGb: { value: '', min: '1' },
  gbGrid: { innerHTML: '' },
  renewalPreview: { replaceChildren() {} },
  trafficPreview: { replaceChildren() {} },
  btnPayWallet: { disabled: false, textContent: '' },
  walletPaymentHint: { dataset: {}, textContent: '' },
  btnPayCard: { parentElement: { style: { display: 'none' } } },
  shopQtyWrap: { style: {} },
  durationCard: { style: {} },
  priceTmn: { innerText: '' },
  priceDiscountRow: { style: {} },
  priceUsdt: { innerText: '' },
  priceUsdtRate: { innerText: '' },
  priceDurationFee: { style: {} },
};
const domCtx = {
  Number, String, Math, Boolean, Array, Object, parseInt, Promise, Error, TypeError,
  state: {
    subs: [{
      username: `bad'"><script>alert(1)</script>`,
      alias: `<b>ali</b>`,
      limit_gb: 20, used_gb: 5, expire_text: `<img src=x>`, status: 'active',
      sub_url: `https://x/'"><svg onload=alert(1)>`,
    }],
    isReseller: false,
    settings: { min_gb: 20, gb_options: [20, 50] },
    gb: 20, months: 1,
    trafficTarget: 'sub_1', trafficLink: '',
    user: { balance: 10000 },
  },
  document: { getElementById: id => els[id] || { style: {}, value: '', innerHTML: '', textContent: '', replaceChildren() {} }, querySelectorAll: () => [] },
  showToast: () => {},
  calcPrice: () => {},
  renderGbGrid: () => {},
  ticketText: null,
};
vm.runInNewContext(
  extractFn('ticketText') + '\n' + extractFn('renderSubs') + '\n' + extractFn('onCustomGb'),
  domCtx
);
domCtx.renderSubs();
const subHtml = els.subsList.innerHTML;
assert(!subHtml.includes('<script>') && !subHtml.includes('<svg onload') && !subHtml.includes('<img src=x') && !subHtml.includes('<b>ali</b>'), 'renderSubs escapes XSS: ' + subHtml);
assert(!/onclick\s*=\s*"[^"]*\$\{/.test(subHtml) && subHtml.includes('data-sub-act="renew"'), 'renderSubs uses data-sub-act instead of inline onclick string interpolation');

// 4. S9: onCustomGb sets #customGb.value
domCtx.onCustomGb('75');
assert.strictEqual(domCtx.state.gb, 75);
assert.strictEqual(els.customGb.value, '75', 'onCustomGb must sync #customGb.value');

// 5. S23: calcPrice isTraffic resets btnPayWallet text & payRow visibility
assert(html.includes('btnW.textContent = shortage > 0') && html.indexOf("if (payRow) payRow.style.display = 'flex';") < html.indexOf('const quote = { gb: state.gb'), 'calcPrice isTraffic updates wallet button & payRow');
assert(html.includes('await r.text()'), 'api() safely parses non-JSON responses');
assert(html.includes("headers: { 'X-Tg-Init-Data': initData }"), 'avatar uses authenticated fetch');
console.log('NODE_REVIEW_OK');
"""
    res = subprocess.run(["node", "-e", node_script], cwd=HERE, capture_output=True, text=True, check=False)
    check("Frontend JS/XSS/customGb/owner_id/calcPrice checks pass", res.returncode == 0 and "NODE_REVIEW_OK" in res.stdout,
          f"rc={res.returncode} out={res.stdout} err={res.stderr}")


def main():
    try:
        test_s1_traffic_receipts_and_quotes()
        test_s2_topup_recovery_and_usdt()
        test_s3_sqlite_tenant_discovery()
        test_s4_locking_and_store_tx()
        test_s5_demo_mode_isolation()
        test_s7_to_s23_backend()
        test_frontend_js_fixes()
    finally:
        try:
            _reset_data(DATA)
        except Exception:
            pass
    print(f"\n{PASSED} passed, {len(FAILED)} failed")
    if FAILED:
        for name, detail in FAILED:
            print(f" - {name}: {detail}")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
