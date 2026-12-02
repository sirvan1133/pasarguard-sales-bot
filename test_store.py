"""SQLite store (store.py) — the JSON -> SQLite migration.
Run: python3 test_store.py
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
TMP = Path(tempfile.mkdtemp(prefix="store-test-"))
os.environ["BOT_DATA_DIR"] = str(TMP)
os.environ["BOT_TOKEN"] = "real-token-123"
os.environ["DEMO_BOT_TOKEN"] = "demo-token-456"
os.environ["ADMIN_IDS"] = "111"

import bot  # noqa: E402
import store  # noqa: E402

bot.DATA_DIR = TMP

FAILED = []


def check(name, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


def write_json(name, data):
    (TMP / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


# --- 1. fresh dir: load {} / save / load, store file created ---
print("-- fresh store")
check("load of a missing file is {}", bot.load_json(TMP / "users.json") == {})
bot.save_json(TMP / "users.json", {"1": {"username": "a", "last_seen": 10}})
check("store.db created on first save", (TMP / "store.db").exists())
check("round trip through the store",
      bot.load_json(TMP / "users.json") == {"1": {"username": "a", "last_seen": 10}})
check("JSON file not created by a store save", not (TMP / "users.json").exists())

# --- 2. lazy import of existing JSON files ---
print("-- lazy import")
D2 = Path(tempfile.mkdtemp(prefix="store-import-"))
(D2 / "users.json").write_text('{"10": {"username": "u10"}, "20": {"username": "u20"}}', encoding="utf-8")
(D2 / "orders.json").write_text('{"AB12CD34": {"status": "approved", "total_toman": 5}}', encoding="utf-8")
(D2 / "settings.json").write_text('{"trial_hours": 1}', encoding="utf-8")
users_before = (D2 / "users.json").read_bytes()
check("imported users from the JSON file",
      bot.load_json(D2 / "users.json") == {"10": {"username": "u10"}, "20": {"username": "u20"}})
check("imported orders from the JSON file",
      bot.load_json(D2 / "orders.json") == {"AB12CD34": {"status": "approved", "total_toman": 5}})
check("imported settings from the JSON file",
      bot.load_json(D2 / "settings.json") == {"trial_hours": 1})
check("JSON files untouched by the import",
      (D2 / "users.json").read_bytes() == users_before)
check("store counts match the files",
      store.get_store(D2).count_all()["users.json"] == 2
      and store.get_store(D2).count_all()["orders.json"] == 1)

# --- 3. a rewritten fixture is NOT picked up automatically ---
# The store is the source of truth after the first import: a stale JSON
# file dropped into the folder (fresh mtime, old content) must never
# silently overwrite newer store data. Only an explicit import does.
print("-- stale JSON is ignored; explicit import picks it up")
(D2 / "users.json").write_text('{"10": {"username": "u10-new"}, "30": {"username": "u30"}}', encoding="utf-8")
check("rewritten fixture is NOT re-imported on next load",
      bot.load_json(D2 / "users.json") == {"10": {"username": "u10"}, "20": {"username": "u20"}})
store.get_store(D2).import_file(D2 / "users.json")
check("explicit import picks the rewritten fixture up",
      bot.load_json(D2 / "users.json") == {"10": {"username": "u10-new"}, "30": {"username": "u30"}})

# --- 4. full-rewrite save + per-record API ---
print("-- save and per-record API")
D4 = Path(tempfile.mkdtemp(prefix="store-diff-"))
users = {str(i): {"username": f"u{i}", "last_seen": 100} for i in range(50)}
bot.save_json(D4 / "users.json", users)
users["7"]["last_seen"] = 999
bot.save_json(D4 / "users.json", users)
check("full-rewrite save keeps every row",
      bot.load_json(D4 / "users.json")["7"]["last_seen"] == 999
      and bot.load_json(D4 / "users.json")["8"]["last_seen"] == 100)
del users["9"]
bot.save_json(D4 / "users.json", users)
check("deleted key is gone from the store",
      "9" not in bot.load_json(D4 / "users.json"))
# Per-record: only the touched row changes.
conn = sqlite3.connect(str(D4 / "store.db"))
before = dict(conn.execute("SELECT key, body FROM entries WHERE doc='users.json'").fetchall())
store.upsert_entry(D4 / "users.json", "7", {"username": "u7", "last_seen": 555})
after = dict(conn.execute("SELECT key, body FROM entries WHERE doc='users.json'").fetchall())
changed = [k for k in before if before[k] != after.get(k)]
check("per-record upsert touches only that row", changed == ["7"], str(changed))
check("get_entry reads one row",
      store.get_entry(D4 / "users.json", "7") == {"username": "u7", "last_seen": 555})
check("get_entry returns None for a missing key",
      store.get_entry(D4 / "users.json", "nope") is None)
store.delete_entry(D4 / "users.json", "7")
check("delete_entry removes the row",
      store.get_entry(D4 / "users.json", "7") is None
      and "7" not in bot.load_json(D4 / "users.json"))
conn.close()
# track_user uses the per-record path: one row, no full rewrite.
D4b = Path(tempfile.mkdtemp(prefix="store-track-"))
_orig_users_path = bot.USERS_PATH
bot.USERS_PATH = D4b / "users.json"
bot.track_user({"id": 42, "username": "alice"})
bot.track_user({"id": 42, "username": "alice2"})
bot.track_user({"id": 43, "username": "bob"})
check("track_user creates one row per user",
      set(bot.load_json(D4b / "users.json")) == {"42", "43"})
check("track_user updates last_seen/username in place",
      bot.load_json(D4b / "users.json")["42"]["username"] == "alice2")
bot.USERS_PATH = _orig_users_path

# --- 5. corrupt file: quarantine + refuse to write ---
print("-- corruption quarantine")
D5 = Path(tempfile.mkdtemp(prefix="store-corrupt-"))
(D5 / "users.json").write_text("{not valid json", encoding="utf-8")
try:
    bot.load_json(D5 / "users.json")
    _raised = False
except ValueError:
    _raised = True
markers = list(D5.glob("users.json.corrupt-*"))
check("corrupt file raises and is quarantined", _raised and len(markers) == 1)
try:
    bot.save_json(D5 / "users.json", {"1": {}})
    _refused = False
except ValueError:
    _refused = True
check("save refuses while the quarantine marker exists", _refused)
# track_user (per-record path) must also refuse, not create fresh data.
_orig_up = bot.USERS_PATH
bot.USERS_PATH = D5 / "users.json"
try:
    bot.track_user({"id": 333, "username": "newcomer"})
    _track_refused = False
except ValueError:
    _track_refused = True
bot.USERS_PATH = _orig_up
check("track_user refuses while the quarantine marker exists", _track_refused)
check("quarantined content still intact after the refused writes",
      len(list(D5.glob("users.json.corrupt-*"))) == 1
      and list(D5.glob("users.json.corrupt-*"))[0].read_text() == "{not valid json")

# --- 6. nested locks commit together; an error rolls back ---
print("-- nested transactions")
D6 = Path(tempfile.mkdtemp(prefix="store-tx-"))
bot.save_json(D6 / "users.json", {"1": {"balance_toman": 0}})
bot.save_json(D6 / "orders.json", {})
with bot.orders_lock:
    with bot.users_file_lock(D6 / "users.json"):
        u = bot.load_json(D6 / "users.json")
        u["1"]["balance_toman"] = 5000
        bot.save_json(D6 / "users.json", u)
        o = bot.load_json(D6 / "orders.json")
        o["AAAA0001"] = {"status": "pending"}
        bot.save_json(D6 / "orders.json", o)
check("nested locks commit both files",
      bot.load_json(D6 / "users.json")["1"]["balance_toman"] == 5000
      and "AAAA0001" in bot.load_json(D6 / "orders.json"))
try:
    with bot.orders_lock:
        with bot.users_file_lock(D6 / "users.json"):
            u = bot.load_json(D6 / "users.json")
            u["1"]["balance_toman"] = 9999
            bot.save_json(D6 / "users.json", u)
            raise RuntimeError("boom")
except RuntimeError:
    pass
check("an error inside nested locks rolls both files back",
      bot.load_json(D6 / "users.json")["1"]["balance_toman"] == 5000)

# --- 7. cross-process writers: no lost updates, no lock errors ---
print("-- cross-process concurrency")
D7 = Path(tempfile.mkdtemp(prefix="store-conc-"))
(D7 / "users.json").write_text("{}", encoding="utf-8")
WORKER = (
    "import os, sys\n"
    "sys.path.insert(0, %r)\n"
    "os.environ['BOT_DATA_DIR'] = %r\n"
    "import bot\n"
    "n = int(sys.argv[1])\n"
    "for i in range(20):\n"
    "    uid = str(n * 1000 + i)\n"
    "    with bot.users_file_lock():\n"
    "        users = bot.load_json(bot.USERS_PATH)\n"
    "        users[uid] = {'username': 'w' + uid, 'last_seen': i}\n"
    "        bot.save_json(bot.USERS_PATH, users)\n"
) % (str(HERE), str(D7))
procs = [subprocess.Popen([sys.executable, "-c", WORKER, str(n)],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
         for n in range(4)]
errs = []
for p in procs:
    _, err = p.communicate()
    if p.returncode != 0:
        errs.append(err[-500:])
check("4 concurrent writers finish without errors", not errs, "; ".join(errs)[:300])
check("all 80 concurrent writes landed",
      len(bot.load_json(D7 / "users.json")) == 80,
      str(len(bot.load_json(D7 / "users.json"))))

# --- 7b. concurrent first connection on a fresh database ---
# Startup race (found by the update worker pool): 8 threads connecting
# to a fresh store at once raced on PRAGMA journal_mode=WAL and one of
# them got "database is locked" (8/50 before the fix). Connection setup
# is now serialised per store.
print("-- concurrent first connection")
_race_fails = 0
for _trial in range(20):
    _rd = Path(tempfile.mkdtemp(prefix="store-race-"))
    _rs = store.get_store(_rd)
    _rerrs = []

    def _race_worker(_s=_rs, _errs=_rerrs):
        try:
            _s.connection()
        except Exception as e:  # noqa: BLE001 - record any failure
            _errs.append(e)

    _rts = [threading.Thread(target=_race_worker) for _ in range(8)]
    for _t in _rts:
        _t.start()
    for _t in _rts:
        _t.join()
    if _rerrs:
        _race_fails += 1
check("8 threads connecting to a fresh store never fail",
      _race_fails == 0, f"{_race_fails}/20 trials failed")

# --- 8. wallet journal replay in the migration ---
print("-- journal replay")
D8 = Path(tempfile.mkdtemp(prefix="store-journal-"))
(D8 / "users.json").write_text('{"1": {"balance_toman": 100}}', encoding="utf-8")
(D8 / "ledger.json").write_text('{"1": [{"delta": 100, "balance": 100}]}', encoding="utf-8")
(D8 / "users.wallet-pending").write_text(json.dumps({
    "users": {"1": {"balance_toman": 250}},
    "ledger": {"1": [{"delta": 100, "balance": 100}, {"delta": 150, "balance": 250}]},
}), encoding="utf-8")
rep = store.migrate_all(D8)
check("migration report is ok for every file", all(v["ok"] for v in rep.values()), str(rep))
check("journal state wins over the stale JSON files",
      bot.load_json(D8 / "users.json") == {"1": {"balance_toman": 250}})
check("journal file removed by the migration", not (D8 / "users.wallet-pending").exists())

# --- 9. migration CLI + rollback ---
print("-- migration CLI and rollback")
D9 = Path(tempfile.mkdtemp(prefix="store-cli-"))
(D9 / "users.json").write_text('{"1": {"username": "a"}, "2": {"username": "b"}}', encoding="utf-8")
(D9 / "orders.json").write_text('{"O1": {"status": "approved"}}', encoding="utf-8")
(D9 / "settings.json").write_text('{"trial_hours": 2}', encoding="utf-8")
before_bytes = {n: (D9 / n).read_bytes() for n in ("users.json", "orders.json", "settings.json")}
res = subprocess.run([sys.executable, str(HERE / "store.py"), str(D9)],
                     capture_output=True, text=True)
check("store.py CLI exits 0", res.returncode == 0, res.stderr[-300:])
check("CLI report shows the counts", "users.json" in res.stdout and "store=2" in res.stdout, res.stdout)
check("JSON files byte-identical after the CLI migration",
      all((D9 / n).read_bytes() == b for n, b in before_bytes.items()))
check("CLI-migrated data loads from the store",
      bot.load_json(D9 / "users.json") == {"1": {"username": "a"}, "2": {"username": "b"}})
for suffix in ("", "-wal", "-shm"):
    (D9 / ("store.db" + suffix)).unlink(missing_ok=True)
check("rollback: deleting store.db falls back to the JSON files",
      bot.load_json(D9 / "users.json") == {"1": {"username": "a"}, "2": {"username": "b"}}
      and bot.load_json(D9 / "settings.json") == {"trial_hours": 2})

# --- 10. backup zip reads the store, not the stale JSON files ---
print("-- backup export")
D10 = Path(tempfile.mkdtemp(prefix="store-backup-"))
(D10 / "users.json").write_text('{"1": {"balance_toman": 1}}', encoding="utf-8")
(D10 / "ledger.json").write_text('{"1": []}', encoding="utf-8")
(D10 / "settings.json").write_text('{"trial_hours": 1}', encoding="utf-8")
bot.DATA_DIR = D10
bot.USERS_PATH = D10 / "users.json"
bot.LEDGER_PATH = D10 / "ledger.json"
bot.SETTINGS_PATH = D10 / "settings.json"
bot.ORDERS_PATH = D10 / "orders.json"
bot.TENANTS_DIR = D10 / "tenants"
# Migrate, then change the store WITHOUT touching the JSON files.
store.migrate_all(D10)
bot.save_json(D10 / "idempotency.json",
              {"1:key-abc": {"created_at": 1796150000, "status": "done", "result": {"order_id": "X1"}}})
with bot.users_file_lock(D10 / "users.json"):
    u = bot.load_json(D10 / "users.json")
    u["1"]["balance_toman"] = 777
    bot.save_json(D10 / "users.json", u)
captured = {}


def _fake_send(token, chat_id, file_path, caption="", **kw):
    with zipfile.ZipFile(file_path) as zf:
        captured["names"] = zf.namelist()
        captured["users"] = json.loads(zf.read("users.json"))
        captured["idempotency"] = json.loads(zf.read("idempotency.json"))
    return {"ok": True}


bot.tg_send_document = _fake_send
env = {"BOT_TOKEN": "real-token-123", "ADMIN_IDS": "111"}
sent = bot.send_backup_zip("real-token-123", env)
check("backup sent", sent >= 1, str(sent))
check("backup zip holds the store's users (not the stale JSON)",
      captured.get("users") == {"1": {"balance_toman": 777}}, str(captured.get("users")))
check("backup zip includes the idempotency keys (24h replay window)",
      captured.get("idempotency") == {"1:key-abc": {"created_at": 1796150000, "status": "done", "result": {"order_id": "X1"}}},
      str(captured.get("idempotency")))

# S5: the backup ZIP must not carry panel credentials. settings.json is
# still backed up (prices, trial, ...) but panel_pass / panel_user /
# backup_bot_token are stripped; a restore needs them re-entered.
(D10 / "settings.json").write_text(json.dumps({
    "trial_hours": 1, "panel_url": "https://panel.example:8443",
    "panel_user": "paneladmin", "panel_pass": "SECRET-PANEL-PASS",
    "backup_bot_token": "123456:SECRET-BACKUP-TOKEN",
}), encoding="utf-8")
store.get_store(D10).import_file(D10 / "settings.json")


def _fake_send_s5(token, chat_id, file_path, caption="", **kw):
    with zipfile.ZipFile(file_path) as zf:
        captured["settings"] = json.loads(zf.read("settings.json"))
    return {"ok": True}


bot.tg_send_document = _fake_send_s5
sent = bot.send_backup_zip("real-token-123", env)
_s5 = captured.get("settings", {})
check("S5 backup settings.json drops panel_pass", "panel_pass" not in _s5, str(_s5))
check("S5 backup settings.json drops panel_user", "panel_user" not in _s5, str(_s5))
check("S5 backup settings.json drops backup_bot_token", "backup_bot_token" not in _s5, str(_s5))
check("S5 backup settings.json keeps non-secret settings",
      _s5.get("trial_hours") == 1 and _s5.get("panel_url") == "https://panel.example:8443", str(_s5))
check("S5 no secret value leaks into the backup blob",
      "SECRET-PANEL-PASS" not in json.dumps(_s5) and "SECRET-BACKUP-TOKEN" not in json.dumps(_s5))

# --- 11. stale JSON with a fresh mtime never reverts store data ---
# (reproduces the reported bug: balance 100 -> 500 in the store, then an
# old users.json with a new mtime is dropped in the folder)
print("-- stale JSON re-import guard")
D11 = Path(tempfile.mkdtemp(prefix="store-stale-"))
(D11 / "users.json").write_text('{"1": {"balance_toman": 100}}', encoding="utf-8")
store.migrate_all(D11)
bot.save_json(D11 / "users.json", {"1": {"balance_toman": 500}})
time.sleep(0.02)
(D11 / "users.json").write_text('{"1": {"balance_toman": 100}}', encoding="utf-8")
os.utime(D11 / "users.json", None)  # fresh mtime, stale content
check("stale JSON with a fresh mtime does not revert the balance",
      bot.load_json(D11 / "users.json")["1"]["balance_toman"] == 500)
check("explicit import still works when the admin really means it",
      store.get_store(D11).import_file(D11 / "users.json")["1"]["balance_toman"] == 100
      and bot.load_json(D11 / "users.json")["1"]["balance_toman"] == 100)

# --- 12. nested transactions: inner failure rolls back only the inner part ---
# (reproduces the reported bug: inner ROLLBACK ended the whole transaction,
# the next write auto-committed, and the outer COMMIT failed with
# "cannot commit - no transaction is active")
print("-- nested transaction savepoints")
D12 = Path(tempfile.mkdtemp(prefix="store-nested-"))
(D12 / "users.json").write_text('{"1": {"balance_toman": 0}}', encoding="utf-8")
s12 = store.get_store(D12)
s12.load_json(D12 / "users.json")
outer_ok = True
outer_err = ""
try:
    with s12.transaction():
        s12.upsert_entry(D12 / "users.json", "1", {"balance_toman": 200})
        try:
            with s12.transaction():
                s12.upsert_entry(D12 / "users.json", "2", {"balance_toman": 300})
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        s12.upsert_entry(D12 / "users.json", "3", {"balance_toman": 400})
except Exception as exc:  # noqa: BLE001 - the old bug raised here
    outer_ok = False
    outer_err = str(exc)
check("outer commit succeeds after a caught inner failure",
      outer_ok, outer_err)
final12 = s12.load_json(D12 / "users.json")
check("inner partial writes are rolled back",
      "2" not in final12, str(final12))
check("outer writes are committed",
      final12.get("1", {}).get("balance_toman") == 200
      and final12.get("3", {}).get("balance_toman") == 400, str(final12))
try:
    with s12.transaction():
        s12.upsert_entry(D12 / "users.json", "4", {"balance_toman": 1})
        with s12.transaction():
            s12.upsert_entry(D12 / "users.json", "5", {"balance_toman": 1})
            raise RuntimeError("boom")
except RuntimeError:
    pass
final12b = s12.load_json(D12 / "users.json")
check("uncaught inner failure rolls the whole transaction back",
      "4" not in final12b and "5" not in final12b, str(final12b))

print(f"\n{len(FAILED)} failed" if FAILED else "\nALL STORE TESTS PASSED")
sys.exit(1 if FAILED else 0)
