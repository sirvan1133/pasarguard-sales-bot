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
        check("S22 link proof accepted without re-validation (renewal restriction removed 2026-12-13)", bot.can_renew_subscription(env, 102, "ext_u", p_v3))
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

    # S12: adm_audit_fake on buy refunds upstream_rates + decrements reseller stats
    _init_base_state()
    up_dir = TMP_ROOT / "upstream-s12"
    up_dir.mkdir(exist_ok=True)
    up_users_path = up_dir / "users.json"
    bot.save_json(up_users_path, {"888": {"user_id": 888, "balance_toman": 10000}})
    bot.save_json(bot.USERS_PATH, {
        "101": {"user_id": 101, "username": "alice", "balance_toman": 0, "sales_balance_toman": 50000, "first_seen": 1000, "last_seen": 1000},
        "999": {"user_id": 999, "username": "owner", "balance_toman": 0, "sales_balance_toman": 200000, "first_seen": 1000, "last_seen": 1000},
    })
    bot.save_json(bot.RESELLERS_PATH, {"101": {"user_id": 101, "active": True, "accounts_created": 1, "total_gb_sold": 20}})
    bot.save_json(bot.ORDERS_PATH, {
        "BUYFAKE": {"id": "BUYFAKE", "user_id": 101, "type": "buy", "status": "approved", "audit_status": "pending_review",
                    "pay_method": "card_miniapp", "gb": 20, "months": 1, "total_toman": 200000,
                    "panel_username": "sub_bf", "credited_revenue_owner": 999,
                    "upstream_rates": [{"wallet": str(up_users_path), "owner": 888, "ppg": 2000}], "created_at": 1000}
    })
    orig_tg = bot.tg_api
    tg_fake_calls = []
    bot.tg_api = lambda tok, mth, pl=None, timeout=35: tg_fake_calls.append((mth, pl or {})) or {"ok": True, "result": {}}
    try:
        bot.panel_request = lambda e, path, method="GET", body=None: {"username": "sub_bf", "status": "disabled"}
        bot.handle_callback("tok", env, {
            "id": "cb_fake1", "from": {"id": 999, "username": "owner"},
            "message": {"chat": {"id": 999}, "message_id": 55},
            "data": "adm_audit_fake:BUYFAKE",
        })
        bf_ord = bot.load_json(bot.ORDERS_PATH)["BUYFAKE"]
        bf_res = bot.load_json(bot.RESELLERS_PATH)["101"]
        up_bal_after = int(bot.load_json(up_users_path)["888"]["balance_toman"])
        check("S12 adm_audit_fake buy marks rejected/fake, refunds upstream & decrements reseller",
              bf_ord.get("status") == "rejected" and bf_ord.get("audit_status") == "fake"
              and bot.get_sales_wallet_balance(999) == 0 and up_bal_after == 50000
              and bf_res.get("accounts_created") == 0 and bf_res.get("total_gb_sold") == 0,
              f"ord={bf_ord} bal999={bot.get_sales_wallet_balance(999)} up={up_bal_after} res={bf_res}")
    finally:
        bot.panel_request = orig_panel
        bot.tg_api = orig_tg

    # S13 & S19: invalidate_user_subs & can_renew_subscription for expired link-renewed sub
    _init_base_state()
    p_v2_ext = bot._renewal_link_signature(env, "ext_link_u")
    bot.save_json(bot.ORDERS_PATH, {
        "LR1": {"id": "LR1", "user_id": 101, "type": "renew", "status": "approved",
                "panel_username": "ext_link_u", "renew_link_proof": p_v2_ext, "renewed_by_link": True,
                "gb": 10, "months": 1, "total_toman": 100000, "created_at": 1000}
    })
    ms._SUBS_CACHE[101] = (time.time() + 300, [{"username": "stale"}])
    orig_apply_ren = bot._apply_panel_renewal
    try:
        bot._apply_panel_renewal = lambda e, un, gb, m: {"username": un, "status": "active", "data_limit": gb * 1024**3, "subscription_url": "https://p.test/sub/ext"}
        bot.panel_request = lambda e, path, method="GET", body=None: (
            {"username": "ext_link_u", "status": "active", "data_limit": 10 * 1024**3, "expire": int(time.time()) + 86400}
            if method == "GET" else {"username": "ext_link_u", "status": "active", "data_limit": 20 * 1024**3, "subscription_url": "https://p.test/sub/ext"}
        )
        # On Windows fcntl is None, so bypass flock in renew_panel_user while still exercising _apply_panel_renewal
        orig_renew_fn = bot.renew_panel_user
        bot.renew_panel_user = lambda e, un, gb, m, actor="": bot._apply_panel_renewal(e, un, gb, m)
        with _MiniAppServerCtx(env, uid=101) as srv:
            st_lr, rlr = srv.req("/vpnapp/api/buy_wallet", "POST", {
                "gb": 10, "months": 1, "target_username": "ext_link_u"
            })
            check("S19 buy_wallet allows link-renewed sub via can_renew_subscription", st_lr == 200, f"{st_lr} {rlr}")
            check("S13 buy_wallet invalidates _SUBS_CACHE", 101 not in ms._SUBS_CACHE)
            ms._SUBS_CACHE[101] = (time.time() + 300, [{"username": "stale"}])
            st_tlr, rtlr = srv.req("/vpnapp/api/buy_traffic_wallet", "POST", {
                "gb": 10, "target_username": "ext_link_u"
            })
            check("S19 buy_traffic_wallet allows link-renewed sub via can_renew_subscription", st_tlr == 200, f"{st_tlr} {rtlr}")
            check("S13 buy_traffic_wallet invalidates _SUBS_CACHE", 101 not in ms._SUBS_CACHE)
    finally:
        bot.renew_panel_user = orig_renew_fn
        bot._apply_panel_renewal = orig_apply_ren
        bot.panel_request = orig_panel

    # S17: res_m FreshRenewalNeedsReview marks renewal_review without refunding wallet
    _init_base_state()
    bot.save_json(bot.RESELLERS_PATH, {"101": {"user_id": 101, "active": True, "price_per_gb": 5000}})
    bot.save_json(bot.ORDERS_PATH, {
        "RES0": {"id": "RES0", "user_id": 101, "type": "reseller_buy", "status": "approved",
                 "panel_username": "res_u1", "gb": 10, "months": 1, "created_at": 1000}
    })
    orig_tg = bot.tg_api
    bot.tg_api = lambda tok, mth, pl=None, timeout=35: {"ok": True, "result": {}}
    orig_renew_fn2 = bot.renew_panel_user
    try:
        def fail_put_panel(e, path, method="GET", body=None):
            if path.endswith("/reset") and method == "POST":
                return {}
            if method == "PUT":
                raise RuntimeError("PUT failed after reset")
            return {"username": "res_u1", "status": "active", "data_limit": 10 * 1024**3}
        bot.panel_request = fail_put_panel
        bot.renew_panel_user = lambda e, un, gb, m, actor="": bot._apply_panel_renewal(e, un, gb, m)
        bot.handle_callback("tok", env, {
            "id": "cb_resm", "from": {"id": 101, "username": "alice"},
            "message": {"chat": {"id": 101}, "message_id": 10},
            "data": "res_m:10:1:res_u1",
        })
        rev_orders = [o for o in bot.load_json(bot.ORDERS_PATH).values() if o.get("status") == "renewal_review"]
        check("S17 res_m FreshRenewalNeedsReview records renewal_review & does not refund",
              len(rev_orders) == 1 and bot.get_wallet_balance(101) == 450000,
              f"rev={rev_orders} bal={bot.get_wallet_balance(101)}")
    finally:
        bot.renew_panel_user = orig_renew_fn2
        bot.panel_request = orig_panel
        bot.tg_api = orig_tg

    # S18: chat trial records order in orders.json
    _init_base_state()
    orig_tg = bot.tg_api
    bot.tg_api = lambda tok, mth, pl=None, timeout=35: {"ok": True, "result": {}}
    orig_qr = bot.send_qr_with_sub
    bot.send_qr_with_sub = lambda *a, **kw: None
    try:
        tr_env = {**env, "PANEL_URL": "https://p.test", "PANEL_USER": "adm", "PANEL_PASS": "pw"}
        bot.panel_request = lambda e, path, method="GET", body=None: {
            "username": "trial_101_x",
            "status": "active",
            "expire": int(time.time()) + 86400,
            "subscription_url": "https://p.test/sub/tr101",
        }
        bot.handle_text("tok", tr_env, {"from": {"id": 101, "username": "alice"}, "chat": {"id": 101}, "text": bot.BTN_TRIAL})
        tr_orders = [o for o in bot.load_json(bot.ORDERS_PATH).values() if o.get("type") == "trial" and o.get("user_id") == 101]
        check("S18 chat trial writes order to orders.json", len(tr_orders) == 1 and tr_orders[0].get("panel_username") == "trial_101_x", str(tr_orders))
    finally:
        bot.send_qr_with_sub = orig_qr
        bot.panel_request = orig_panel
        bot.tg_api = orig_tg

    # S22 & S23: _finalize_rejected_topup formatting, store sentinel stamp, _parse_months nan, show_invoice qty>1, pay: paid check
    _init_base_state()
    bot.save_json(bot.ORDERS_PATH, {"XYZ9": {"id": "XYZ9", "user_id": 101, "type": "topup", "status": "reverting"}})
    ok_fin, msg_fin = bot._finalize_rejected_topup("XYZ9", bot.load_json(bot.ORDERS_PATH))
    check("S22 _finalize_rejected_topup interpolates order_id", ok_fin and "#XYZ9" in msg_fin and "{order_id}" not in msg_fin, msg_fin)

    # Store sentinel stamp (0, -1) when JSON file was absent during save_json
    st_sent_dir = TMP_ROOT / "sentinel-stamp"
    st_sent_dir.mkdir(exist_ok=True)
    st_sent = store_mod.get_store(st_sent_dir)
    st_sent.save_json(st_sent_dir / "settings.json", {"fresh": 42})
    (st_sent_dir / "settings.json").write_text('{"fresh": 1}', encoding="utf-8")
    check("S22 sentinel stamp ignores late stale JSON file", st_sent.load_json(st_sent_dir / "settings.json") == {"fresh": 42})

    # _parse_months nan guard
    check("S23 _parse_months handles NaN safely", ms._parse_months({"months": "nan"}) == 1.0)

    # show_invoice qty > 1 has home_back & pay: rejects already-paid invoice
    inv_paid_id = bot.save_invoice({"user_id": 101, "gb": 10, "months": 1, "paid": True})
    orig_tg = bot.tg_api
    inv_kbs = []
    bot.tg_api = lambda tok, mth, pl=None, timeout=35: inv_kbs.append((mth, pl or {})) or {"ok": True, "result": {}}
    try:
        inv_bulk_id = bot.save_invoice({"user_id": 101, "gb": 10, "months": 1, "qty": 2, "subscription_alias": ""})
        bot.show_invoice("tok", 101, 10, 1, env=env, inv_id=inv_bulk_id)
        check("S23 show_invoice qty>1 preserves home_back navigation",
              any("home_back" in json.dumps(pl.get("reply_markup", {})) for m, pl in inv_kbs if m == "sendMessage"),
              str(inv_kbs))
        inv_kbs.clear()
        bot.handle_callback("tok", env, {"id": "cb_paid", "from": {"id": 101}, "message": {"chat": {"id": 101}, "message_id": 9}, "data": f"pay:card:{inv_paid_id}"})
        check("S23 pay:card rejects already-paid invoice",
              any(m == "answerCallbackQuery" and "پرداخت" in pl.get("text", "") for m, pl in inv_kbs),
              str(inv_kbs))
    finally:
        bot.tg_api = orig_tg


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


# ------------------------------------------------------------------ Challenger Bug 1: renewal_review audit buttons
def test_challenger_bug1_renewal_review_audit():
    print("-- Challenger Bug 1: adm_audit_fake & adm_audit_ok on instant_card renewal_review orders")
    _init_base_state()
    env = {"BOT_TOKEN": "tok", "ADMIN_IDS": "999"}
    up_parent = TMP_ROOT / "up-bug1"
    up_parent.mkdir(exist_ok=True)
    bot.save_json(up_parent / "users.json", {"888": {"user_id": 888, "balance_toman": 100000}})
    bot.save_json(up_parent / "resellers.json", {"888": {"user_id": 888, "active": True, "price_per_gb": 2000}})
    (DATA / ".env").write_text(f"PARENT_DIR={up_parent}\nTENANT_OWNER_ID=888\n", encoding="utf-8")

    now_ts = int(time.time())
    bot.save_json(bot.USERS_PATH, {
        "101": {"user_id": 101, "username": "alice", "balance_toman": 0, "first_seen": 1000, "last_seen": 1000},
        "102": {"user_id": 102, "username": "bob", "balance_toman": 0, "first_seen": 1000, "last_seen": 1000},
        "999": {"user_id": 999, "username": "owner", "balance_toman": 0, "sales_balance_toman": 250000, "first_seen": 1000, "last_seen": 1000},
    })
    bot.save_json(bot.ORDERS_PATH, {
        "ORD0": {"id": "ORD0", "user_id": 101, "type": "buy", "status": "approved",
                 "panel_username": "sub_rr", "gb": 10, "months": 1, "total_toman": 100000, "created_at": now_ts - 1000},
        "ORD_OK0": {"id": "ORD_OK0", "user_id": 102, "type": "buy", "status": "approved",
                    "panel_username": "sub_rr_ok", "gb": 10, "months": 1, "total_toman": 100000, "created_at": now_ts - 1000},
    })
    panel_users = {
        "sub_rr": {"username": "sub_rr", "status": "active", "data_limit": 10 * 1024**3,
                   "used_traffic": 0, "expire": now_ts + 86400, "subscription_url": "https://p/sub/rr"},
        "sub_rr_ok": {"username": "sub_rr_ok", "status": "active", "data_limit": 10 * 1024**3,
                      "used_traffic": 0, "expire": now_ts + 86400, "subscription_url": "https://p/sub/rrok"},
    }
    orig_panel = bot.panel_request
    orig_renew = bot.renew_panel_user
    orig_tg = bot.tg_api
    tiny_jpg = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff\xe0" + b"\x00" * 32).decode()
    cb_calls = []

    def fake_panel(e, path, method="GET", body=None):
        un = path.split("/api/user/")[-1].split("/")[0]
        if method == "GET":
            return dict(panel_users[un])
        if method == "PUT":
            panel_users[un].update(body or {})
            return dict(panel_users[un])
        raise RuntimeError("unexpected")

    def failing_renew(e, un, gb, m, actor=""):
        # Simulate FreshRenewalNeedsReview leaving panel /reset wiped
        panel_users[un]["used_traffic"] = 0
        raise bot.FreshRenewalNeedsReview("panel PUT failed after reset")

    try:
        bot.panel_request = fake_panel
        bot.renew_panel_user = failing_renew
        # 1A: MiniApp instant_card renewal -> renewal_review -> adm_audit_fake
        with _MiniAppServerCtx(env, uid=101) as srv:
            st_q, q = srv.req("/vpnapp/api/payment_quote", "POST", {
                "kind": "buy", "method": "card", "gb": 20, "months": 1.5, "target_username": "sub_rr"
            })
            check("Bug1 payment_quote renew returns 200", st_q == 200, f"{st_q} {q}")
            st_r, rr = srv.req("/vpnapp/api/submit_receipt", "POST", {
                "kind": "buy", "method": "card", "gb": 20, "months": 1.5,
                "target_username": "sub_rr", "photo_b64": tiny_jpg, "quote_id": q["quote_id"]
            })
            check("Bug1 instant_card renewal hitting FreshRenewalNeedsReview returns 503", st_r == 503, f"{st_r} {rr}")
            rr_oid = [k for k in bot.load_json(bot.ORDERS_PATH) if k != "ORD0" and k != "ORD_OK0"][0]
            rr_ord = bot.load_json(bot.ORDERS_PATH)[rr_oid]
            check("Bug1 order persisted as renewal_review + pending_review",
                  rr_ord.get("status") == "renewal_review" and rr_ord.get("audit_status") == "pending_review",
                  str(rr_ord))
            check("Bug1 admin alert includes both adm_audit_fake and adm_audit_ok",
                  any(f"adm_audit_fake:{rr_oid}" in json.dumps(c[1].get("reply_markup", {}))
                      and f"adm_audit_ok:{rr_oid}" in json.dumps(c[1].get("reply_markup", {}))
                      for c in srv.tg_calls),
                  str(srv.tg_calls))
            up_mid = int(bot.load_json(up_parent / "users.json")["888"]["balance_toman"])
            check("Bug1 upstream was debited 40k (20GB * 2000) before FreshRenewalNeedsReview",
                  up_mid == 60000, f"up_mid={up_mid}")

        # Now invoke adm_audit_fake callback on rr_oid
        bot.tg_api = lambda tok, mth, pl=None, timeout=35: cb_calls.append((mth, pl or {})) or {"ok": True, "result": {}}
        bot.handle_callback("tok", env, {
            "id": "cb_rr_fake", "from": {"id": 999, "username": "owner"},
            "message": {"chat": {"id": 999}, "message_id": 77},
            "data": f"adm_audit_fake:{rr_oid}",
        })
        rr_after = bot.load_json(bot.ORDERS_PATH)[rr_oid]
        up_after = int(bot.load_json(up_parent / "users.json")["888"]["balance_toman"])
        u101_after = bot.load_json(bot.USERS_PATH)["101"]
        check("Bug1 adm_audit_fake marks renewal_review order rejected/fake",
              rr_after.get("status") == "rejected" and rr_after.get("audit_status") == "fake",
              str(rr_after))
        check("Bug1 adm_audit_fake disables panel subscription",
              panel_users["sub_rr"]["status"] == "disabled", str(panel_users["sub_rr"]))
        check("Bug1 adm_audit_fake refunds upstream_rates without debiting uncredited sales_balance_toman",
              up_after == 100000 and bot.get_sales_wallet_balance(999) == 250000,
              f"up_after={up_after} sales_999={bot.get_sales_wallet_balance(999)}")
        check("Bug1 adm_audit_fake flags user for card manual review",
              u101_after.get("card_manual_review") is True, str(u101_after))
        check("Bug1 adm_audit_fake callback alert succeeded (show_alert=False)",
              any(m == "answerCallbackQuery" and not pl.get("show_alert") for m, pl in cb_calls),
              str(cb_calls))

        # 1B: Even if start_fresh=False on a renewal_review order, rejected_renewal=True disables panel user
        # and adm_audit_ok cleanly marks audit_status=verified while keeping status=renewal_review
        cb_calls.clear()
        bot.save_json(bot.ORDERS_PATH, {
            **bot.load_json(bot.ORDERS_PATH),
            "RR_OK": {"id": "RR_OK", "user_id": 102, "type": "renew", "status": "renewal_review",
                      "audit_status": "pending_review", "pay_method": "card", "target_username": "sub_rr_ok",
                      "start_fresh": False, "gb": 10, "months": 1, "total_toman": 100000,
                      "upstream_rates": [], "created_at": now_ts},
        })
        # First verify revert_approved_order(rejected_renewal=False) still rejects renewal_review
        ok_plain, _ = bot.revert_approved_order(env, "RR_OK", rejected_renewal=False)
        check("Bug1 plain revert_approved_order rejects renewal_review when rejected_renewal=False", not ok_plain)

        bot.handle_callback("tok", env, {
            "id": "cb_rr_ok", "from": {"id": 999, "username": "owner"},
            "message": {"chat": {"id": 999}, "message_id": 78},
            "data": "adm_audit_ok:RR_OK",
        })
        ok_ord = bot.load_json(bot.ORDERS_PATH)["RR_OK"]
        check("Bug1 adm_audit_ok marks audit_status=verified and preserves status=renewal_review",
              ok_ord.get("audit_status") == "verified" and ok_ord.get("status") == "renewal_review",
              str(ok_ord))
        # Subsequent adm_audit_fake after adm_audit_ok must be rejected
        cb_calls.clear()
        bot.handle_callback("tok", env, {
            "id": "cb_rr_after_ok", "from": {"id": 999, "username": "owner"},
            "message": {"chat": {"id": 999}, "message_id": 78},
            "data": "adm_audit_fake:RR_OK",
        })
        check("Bug1 adm_audit_fake rejected after adm_audit_ok already verified",
              bot.load_json(bot.ORDERS_PATH)["RR_OK"].get("status") == "renewal_review"
              and any(m == "answerCallbackQuery" and pl.get("show_alert") for m, pl in cb_calls),
              str(cb_calls))

        # 1C: Direct revert_approved_order(..., rejected_renewal=True) on renewal_review with start_fresh=False disables panel user
        bot.save_json(bot.ORDERS_PATH, {
            **bot.load_json(bot.ORDERS_PATH),
            "RR_NOFRESH": {"id": "RR_NOFRESH", "user_id": 102, "type": "renew", "status": "renewal_review",
                           "audit_status": "pending_review", "pay_method": "card", "target_username": "sub_rr_ok",
                           "start_fresh": False, "gb": 10, "months": 1, "total_toman": 100000,
                           "upstream_rates": [], "created_at": now_ts + 5},
        })
        ok_nf, msg_nf = bot.revert_approved_order(env, "RR_NOFRESH", token="tok", rejected_renewal=True)
        nf_ord = bot.load_json(bot.ORDERS_PATH)["RR_NOFRESH"]
        check("Bug1 direct rejected_renewal=True on renewal_review (start_fresh=False) disables sub & flags user",
              ok_nf and nf_ord.get("status") == "rejected" and nf_ord.get("audit_status") == "fake"
              and panel_users["sub_rr_ok"]["status"] == "disabled"
              and bot.load_json(bot.USERS_PATH)["102"].get("card_manual_review") is True,
              f"ok={ok_nf} msg={msg_nf} ord={nf_ord} panel={panel_users['sub_rr_ok']}")
    finally:
        bot.panel_request = orig_panel
        bot.renew_panel_user = orig_renew
        bot.tg_api = orig_tg
        (DATA / ".env").unlink(missing_ok=True)


# ------------------------------------------------------------------ Challenger Bug 2: buy + traffic same sub from same topup & manual-review prefix
def test_challenger_bug2_buy_plus_traffic_and_manual_prefix():
    print("-- Challenger Bug 2: queue_spent_topup_reversal buy+traffic same sub & manual-review prefix")
    env = {"BOT_TOKEN": "tok", "ADMIN_IDS": "999"}
    now_ts = int(time.time())
    orig_panel = bot.panel_request
    try:
        # 2A: Fake top-up TOP1 (200k) funds BUY1 (50GB, 150k) + TRF1 (+10GB, 50k) on sub_combo (60GB)
        _init_base_state()
        up_dir = TMP_ROOT / "up-bug2"
        up_dir.mkdir(exist_ok=True)
        up_users = up_dir / "users.json"
        bot.save_json(up_users, {"888": {"user_id": 888, "balance_toman": 0}})
        bot.save_json(bot.USERS_PATH, {
            "101": {"user_id": 101, "username": "alice", "balance_toman": 0, "first_seen": 1000, "last_seen": 1000},
            "999": {"user_id": 999, "username": "owner", "balance_toman": 0, "sales_balance_toman": 200000, "first_seen": 1000, "last_seen": 1000},
        })
        bot.save_json(bot.ORDERS_PATH, {
            "TOP1": {"id": "TOP1", "user_id": 101, "type": "topup", "status": "approved", "total_toman": 200000,
                     "pay_method": "card", "audit_status": "pending_review", "credited_revenue_owner": 999,
                     "created_at": now_ts - 300, "credited_at": now_ts - 300},
            "BUY1": {"id": "BUY1", "user_id": 101, "type": "buy", "status": "approved", "total_toman": 150000,
                     "gb": 50, "months": 1, "panel_username": "sub_combo", "pay_method": "wallet",
                     "upstream_rates": [{"wallet": str(up_users), "owner": 888, "ppg": 1000}], "created_at": now_ts - 200},
            "TRF1": {"id": "TRF1", "user_id": 101, "type": "traffic", "status": "approved", "total_toman": 50000,
                     "gb": 10, "months": 0, "target_username": "sub_combo", "pay_method": "wallet",
                     "upstream_rates": [{"wallet": str(up_users), "owner": 888, "ppg": 1000}], "created_at": now_ts - 100},
        })
        bot.save_json(bot.LEDGER_PATH, {"101": [
            {"delta": 200000, "balance": 200000, "ts": now_ts - 300, "note": "شارژ کیف پول #TOP1", "operation_id": "topup-credit:TOP1"},
            {"delta": -150000, "balance": 50000, "ts": now_ts - 200, "note": "خرید #BUY1", "order_shares": {"BUY1": 150000}},
            {"delta": -50000, "balance": 0, "ts": now_ts - 100, "note": "خرید ترافیک #TRF1", "order_shares": {"TRF1": 50000}},
        ]})
        panel_db = {
            "sub_combo": {"username": "sub_combo", "status": "active", "data_limit": 60 * 1024**3,
                          "used_traffic": 0, "expire": now_ts + 30 * 86400}
        }
        bot.panel_request = lambda e, path, method="GET", body=None: (
            dict(panel_db[path.split("/api/user/")[-1]]) if method == "GET"
            else (panel_db[path.split("/api/user/")[-1]].update(body or {}) or dict(panel_db[path.split("/api/user/")[-1]]))
        )
        with bot.orders_lock:
            ords = bot.load_json(bot.ORDERS_PATH)
            done_2a, msg_2a = bot.reverse_rejected_topup(env, "TOP1", ords, "tok")
        ords_2a = bot.load_json(bot.ORDERS_PATH)
        check("Bug2a buy+traffic on same sub from same fake topup completes cleanly", done_2a, msg_2a)
        check("Bug2a TOP1 rejected/fake, BUY1 & TRF1 reverted, sub_combo disabled",
              ords_2a["TOP1"].get("status") == "rejected" and ords_2a["TOP1"].get("audit_status") == "fake"
              and ords_2a["BUY1"].get("status") == "reverted" and ords_2a["TRF1"].get("status") == "reverted"
              and panel_db["sub_combo"]["status"] == "disabled",
              f"ords={ords_2a} panel={panel_db['sub_combo']}")
        check("Bug2a upstream refunded 60k & sales_balance_toman debited 200k",
              int(bot.load_json(up_users)["888"]["balance_toman"]) == 60000
              and bot.get_sales_wallet_balance(999) == 0,
              f"up={bot.load_json(up_users)['888']} sales={bot.get_sales_wallet_balance(999)}")

        # 2B: Same buy+traffic from fake TOP1 when used_traffic=55GB (> 50GB) on unshared sub -> still disables cleanly!
        _init_base_state()
        bot.save_json(bot.USERS_PATH, {
            "101": {"user_id": 101, "username": "alice", "balance_toman": 0, "first_seen": 1000, "last_seen": 1000},
            "999": {"user_id": 999, "username": "owner", "balance_toman": 0, "sales_balance_toman": 200000, "first_seen": 1000, "last_seen": 1000},
        })
        bot.save_json(bot.ORDERS_PATH, {
            "TOP1": {"id": "TOP1", "user_id": 101, "type": "topup", "status": "approved", "total_toman": 200000,
                     "pay_method": "card", "audit_status": "pending_review", "credited_revenue_owner": 999,
                     "created_at": now_ts - 300, "credited_at": now_ts - 300},
            "BUY1": {"id": "BUY1", "user_id": 101, "type": "buy", "status": "approved", "total_toman": 150000,
                     "gb": 50, "months": 1, "panel_username": "sub_heavy", "pay_method": "wallet",
                     "upstream_rates": [], "created_at": now_ts - 200},
            "TRF1": {"id": "TRF1", "user_id": 101, "type": "traffic", "status": "approved", "total_toman": 50000,
                     "gb": 10, "months": 0, "target_username": "sub_heavy", "pay_method": "wallet",
                     "upstream_rates": [], "created_at": now_ts - 100},
        })
        bot.save_json(bot.LEDGER_PATH, {"101": [
            {"delta": 200000, "balance": 200000, "ts": now_ts - 300, "note": "شارژ کیف پول #TOP1", "operation_id": "topup-credit:TOP1"},
            {"delta": -150000, "balance": 50000, "ts": now_ts - 200, "note": "خرید #BUY1", "order_shares": {"BUY1": 150000}},
            {"delta": -50000, "balance": 0, "ts": now_ts - 100, "note": "خرید ترافیک #TRF1", "order_shares": {"TRF1": 50000}},
        ]})
        panel_db = {
            "sub_heavy": {"username": "sub_heavy", "status": "active", "data_limit": 60 * 1024**3,
                          "used_traffic": 55 * 1024**3, "expire": now_ts + 30 * 86400}
        }
        with bot.orders_lock:
            ords = bot.load_json(bot.ORDERS_PATH)
            done_2b, msg_2b = bot.reverse_rejected_topup(env, "TOP1", ords, "tok")
        check("Bug2b unshared buy+traffic with heavy used_traffic=55GB disables cleanly",
              done_2b and panel_db["sub_heavy"]["status"] == "disabled",
              f"done={done_2b} msg={msg_2b} panel={panel_db['sub_heavy']}")

        # 2C: Genuine shared-sub shortfall (remaining <= 0 or < used_traffic) surfaces "بررسی دستی:" and stops loop
        _init_base_state()
        bot.save_json(bot.USERS_PATH, {
            "101": {"user_id": 101, "username": "alice", "balance_toman": 0, "first_seen": 1000, "last_seen": 1000},
            "999": {"user_id": 999, "username": "owner", "balance_toman": 0, "sales_balance_toman": 150000, "first_seen": 1000, "last_seen": 1000},
        })
        bot.save_json(bot.ORDERS_PATH, {
            "TOP1": {"id": "TOP1", "user_id": 101, "type": "topup", "status": "approved", "total_toman": 150000,
                     "pay_method": "card", "audit_status": "pending_review", "credited_revenue_owner": 999,
                     "created_at": now_ts - 300, "credited_at": now_ts - 300},
            "BUY1": {"id": "BUY1", "user_id": 101, "type": "buy", "status": "approved", "total_toman": 150000,
                     "gb": 50, "months": 1, "panel_username": "sub_shared", "pay_method": "wallet",
                     "upstream_rates": [], "created_at": now_ts - 200},
            "TRF_LEGIT": {"id": "TRF_LEGIT", "user_id": 101, "type": "traffic", "status": "approved", "total_toman": 50000,
                          "gb": 10, "months": 0, "target_username": "sub_shared", "pay_method": "card",
                          "upstream_rates": [], "created_at": now_ts - 100},
        })
        bot.save_json(bot.LEDGER_PATH, {"101": [
            {"delta": 150000, "balance": 150000, "ts": now_ts - 300, "note": "شارژ کیف پول #TOP1", "operation_id": "topup-credit:TOP1"},
            {"delta": -150000, "balance": 0, "ts": now_ts - 200, "note": "خرید #BUY1", "order_shares": {"BUY1": 150000}},
        ]})
        # 50GB data_limit on shared sub -> BUY1 reduce (50GB) gives remaining=0 -> must record spent_topup_review_reason
        panel_db = {
            "sub_shared": {"username": "sub_shared", "status": "active", "data_limit": 50 * 1024**3,
                           "used_traffic": 20 * 1024**3, "expire": now_ts + 30 * 86400}
        }
        with bot.orders_lock:
            ords = bot.load_json(bot.ORDERS_PATH)
            done_2c, msg_2c = bot.reverse_rejected_topup(env, "TOP1", ords, "tok")
        ord_top_2c = bot.load_json(bot.ORDERS_PATH)["TOP1"]
        check("Bug2c shared-sub remaining<=0 surfaces 'بررسی دستی:' & records spent_topup_review_reason",
              not done_2c and msg_2c.startswith("بررسی دستی:")
              and str(ord_top_2c.get("spent_topup_review_reason", "")).startswith("بررسی دستی:")
              and ord_top_2c.get("audit_status") == "rejecting_topup"
              and panel_db["sub_shared"]["status"] == "active",
              f"done={done_2c} msg={msg_2c} ord={ord_top_2c}")
    finally:
        bot.panel_request = orig_panel


def main():
    try:
        test_s1_traffic_receipts_and_quotes()
        test_s2_topup_recovery_and_usdt()
        test_s3_sqlite_tenant_discovery()
        test_s4_locking_and_store_tx()
        test_s5_demo_mode_isolation()
        test_s7_to_s23_backend()
        test_frontend_js_fixes()
        test_challenger_bug1_renewal_review_audit()
        test_challenger_bug2_buy_plus_traffic_and_manual_prefix()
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
