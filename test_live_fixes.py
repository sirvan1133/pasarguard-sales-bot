"""Live-port tests (L-series): fixes made when porting v2 onto the LIVE
main-server code (ec72dd1 + uncommitted changes), on top of the v2 suites.

  L1  BrokenPipeError / ConnectionResetError in the Mini App: a client that
      disconnects mid-response must not produce a Traceback (live incident
      2026-11-30 01:12:29 UTC, do_GET / _send_json).
  L2  Exactly one settings_file_lock definition (the merge produced two);
      every settings write uses exclusive=True; tickets_file_lock exists
      and is usable from bot and miniapp.
  L3  USDT rate: Nobitex 403 falls back to Wallex (live behaviour); both
      down + empty cache raises (no fake rate); stale cache <= 1h is used;
      miniapp _safe_usdt_rate() returns None (never a fake 100000).
  L4  No fake 100000 Toman rate anywhere in the merged tree.

No real Telegram/panel/server. All state lives in a temp BOT_DATA_DIR.

Run with:  python3 test_live_fixes.py
"""
import io
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

TMP = Path(tempfile.mkdtemp(prefix="livefixes-"))
DATA = TMP / "data"
DATA.mkdir()
os.environ["BOT_DATA_DIR"] = str(DATA)
os.environ["BOT_TOKEN"] = "test-token-123"
os.environ["DEMO_BOT_TOKEN"] = "demo-token-123"
os.environ["ADMIN_IDS"] = "999"

import bot  # noqa: E402
import miniapp_server  # noqa: E402

PASSED, FAILED = [], []


def check(name, cond, detail=""):
    (PASSED if cond else FAILED).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not cond else ""))


class RaisingWFile:
    def __init__(self, exc):
        self._exc = exc

    def write(self, data):
        raise self._exc


def make_handler(wfile=None, send_raises=None):
    h = object.__new__(miniapp_server.MiniAppHandler)
    h.wfile = wfile if wfile is not None else io.BytesIO()
    h._sent = []
    if send_raises is not None:
        def _send_response(code, message=None):
            raise send_raises
        h.send_response = _send_response
    else:
        h.send_response = lambda code, message=None: h._sent.append(("response", code))
    h.send_header = lambda k, v: h._sent.append((k, v))
    h.end_headers = lambda: h._sent.append(("end_headers",))
    return h


# ---------------------------------------------------------------- L1
def test_l1_send_json_broken_pipe():
    h = make_handler(wfile=RaisingWFile(BrokenPipeError(32, "Broken pipe")))
    try:
        h._send_json(200, {"ok": True})
        check("L1 _send_json swallows BrokenPipeError", True)
    except BrokenPipeError:
        check("L1 _send_json swallows BrokenPipeError", False, "raised")


def test_l1_send_json_conn_reset():
    h = make_handler(wfile=RaisingWFile(ConnectionResetError(104, "reset")))
    try:
        h._send_json(200, {"ok": True})
        check("L1 _send_json swallows ConnectionResetError", True)
    except ConnectionResetError:
        check("L1 _send_json swallows ConnectionResetError", False, "raised")


def test_l1_send_json_broken_pipe_on_headers():
    h = make_handler(send_raises=BrokenPipeError(32, "Broken pipe"))
    try:
        h._send_json(200, {"ok": True})
        check("L1 _send_json swallows BrokenPipeError in send_response", True)
    except BrokenPipeError:
        check("L1 _send_json swallows BrokenPipeError in send_response", False, "raised")


def test_l1_do_get_broken_pipe():
    h = object.__new__(miniapp_server.MiniAppHandler)
    h.path = "/vpnapp/api/me"

    def _raise():
        raise BrokenPipeError(32, "Broken pipe")
    h._handle_get = _raise
    try:
        h.do_GET()
        check("L1 do_GET swallows BrokenPipeError without traceback", True)
    except BrokenPipeError:
        check("L1 do_GET swallows BrokenPipeError without traceback", False, "raised")


def test_l1_do_post_broken_pipe():
    h = object.__new__(miniapp_server.MiniAppHandler)
    h.path = "/vpnapp/api/buy"

    def _raise():
        raise ConnectionResetError(104, "reset")
    h._handle_post = _raise
    try:
        h.do_POST()
        check("L1 do_POST swallows ConnectionResetError without traceback", True)
    except ConnectionResetError:
        check("L1 do_POST swallows ConnectionResetError without traceback", False, "raised")


# ---------------------------------------------------------------- L2
def test_l2_single_lock_definition():
    src = (HERE / "bot.py").read_text(encoding="utf-8")
    n = len(re.findall(r"^def settings_file_lock\(", src, re.M))
    check("L2 exactly one settings_file_lock definition", n == 1, f"found {n}")
    check("L2 settings_file_lock has exclusive param",
          "def settings_file_lock(exclusive: bool = False):" in src)


def test_l2_exclusive_write_and_shared_read():
    with bot.settings_file_lock(exclusive=True):
        cfg = bot.load_json(bot.SETTINGS_PATH)
        cfg["live_lock_probe"] = 42
        bot.save_json(bot.SETTINGS_PATH, cfg)
    with bot.settings_file_lock():
        cfg = bot.load_json(bot.SETTINGS_PATH)
    check("L2 write under exclusive lock + read under shared lock",
          cfg.get("live_lock_probe") == 42)


def test_l2_tickets_lock_exists_and_works():
    check("L2 bot.tickets_file_lock exists", hasattr(bot, "tickets_file_lock"))
    check("L2 miniapp can use bot.tickets_file_lock",
          hasattr(miniapp_server.bot, "tickets_file_lock"))
    with bot.tickets_file_lock():
        tk = bot.load_json(bot.TICKETS_PATH)
        tk["LIVE-PROBE"] = {"id": "LIVE-PROBE", "user_id": 1}
        bot.save_json(bot.TICKETS_PATH, tk)
    check("L2 ticket write under tickets_file_lock",
          bot.load_json(bot.TICKETS_PATH).get("LIVE-PROBE", {}).get("user_id") == 1)


# ---------------------------------------------------------------- L3
class FakeResp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _reset_rate_cache():
    with bot.rate_lock:
        bot.rate_cache["rate"] = 0
        bot.rate_cache["ts"] = 0.0


def test_l3_nobitex_403_falls_back_to_wallex():
    _reset_rate_cache()
    real_urlopen = urllib.request.urlopen

    def fake_urlopen(req, timeout=8):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if "nobitex" in url:
            raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)
        if "wallex" in url:
            body = json.dumps({"result": {"symbols": {"USDTTMN": {"stats": {"lastPrice": "299357"}}}}}).encode()
            return FakeResp(body)
        raise AssertionError(f"unexpected url {url}")

    urllib.request.urlopen = fake_urlopen
    try:
        rate = bot.get_usdt_toman_rate()
    finally:
        urllib.request.urlopen = real_urlopen
    check("L3 Nobitex 403 falls back to Wallex rate", rate == 299357, f"rate={rate}")


def test_l3_both_down_raises_no_fake_rate():
    _reset_rate_cache()
    real_urlopen = urllib.request.urlopen

    def fake_urlopen(req, timeout=8):
        raise urllib.error.URLError("down")
    urllib.request.urlopen = fake_urlopen
    try:
        try:
            bot.get_usdt_toman_rate()
            raised = False
        except RuntimeError:
            raised = True
    finally:
        urllib.request.urlopen = real_urlopen
    check("L3 both providers down raises RuntimeError (no fake rate)", raised)


def test_l3_stale_cache_used_when_both_down():
    import time as _time
    _reset_rate_cache()
    with bot.rate_lock:
        bot.rate_cache["rate"] = 299000
        bot.rate_cache["ts"] = _time.time() - 1800  # 30 min old: within 1h
    real_urlopen = urllib.request.urlopen

    def fake_urlopen(req, timeout=8):
        raise urllib.error.URLError("down")
    urllib.request.urlopen = fake_urlopen
    try:
        rate = bot.get_usdt_toman_rate()
    finally:
        urllib.request.urlopen = real_urlopen
    check("L3 stale cache (30 min) used when both providers down", rate == 299000, f"rate={rate}")


def test_l3_safe_rate_returns_none():
    _reset_rate_cache()
    real_fn = bot.get_usdt_toman_rate
    bot.get_usdt_toman_rate = lambda: (_ for _ in ()).throw(RuntimeError("down"))
    try:
        val = miniapp_server._safe_usdt_rate()
    finally:
        bot.get_usdt_toman_rate = real_fn
    check("L3 miniapp _safe_usdt_rate returns None on failure (never 100000)", val is None, f"val={val}")


# ---------------------------------------------------------------- L4
def test_l4_no_fake_rate_in_tree():
    bad = []
    for name in ("bot.py", "miniapp_server.py"):
        src = (HERE / name).read_text(encoding="utf-8")
        if re.search(r"return 100000\b", src):
            bad.append(name)
    check("L4 no fake 100000 Toman rate in merged code", not bad, f"in {bad}")


if __name__ == "__main__":
    test_l1_send_json_broken_pipe()
    test_l1_send_json_conn_reset()
    test_l1_send_json_broken_pipe_on_headers()
    test_l1_do_get_broken_pipe()
    test_l1_do_post_broken_pipe()
    test_l2_single_lock_definition()
    test_l2_exclusive_write_and_shared_read()
    test_l2_tickets_lock_exists_and_works()
    test_l3_nobitex_403_falls_back_to_wallex()
    test_l3_both_down_raises_no_fake_rate()
    test_l3_stale_cache_used_when_both_down()
    test_l3_safe_rate_returns_none()
    test_l4_no_fake_rate_in_tree()
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    if FAILED:
        print("FAILED:", FAILED)
        raise SystemExit(1)
    print("ALL LIVE-FIX TESTS PASSED")
