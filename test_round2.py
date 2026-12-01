"""Isolated tests for round-2 fixes on the live bot (items 2-4, 7a).

No real Telegram/panel/server: all state lives in temporary dirs, the panel
is faked where needed. Run with:
    python3 test_round2.py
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
import store
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

NOW = int(time.time())
UID = 111


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(f"{name}: {detail}")


def write_json(path, data):
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    # The store only auto-imports a file once; a fixture rewrite in a
    # directory that already has a store must be imported explicitly.
    _p = Path(path)
    if (_p.parent / "store.db").exists() and _p.name in store.KNOWN_FILES:
        store.get_store(_p.parent).import_file(_p)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def make_data_dir(resellers=None):
    tmp = Path(tempfile.mkdtemp(prefix="round2-test-"))
    (tmp / "tenants").mkdir(exist_ok=True)
    write_json(tmp / "users.json", {str(UID): {"balance_toman": 0, "first_seen": NOW, "last_seen": NOW}})
    write_json(tmp / "ledger.json", {})
    write_json(tmp / "orders.json", {})
    write_json(tmp / "resellers.json", resellers or {
        str(UID): {"user_id": UID, "total_gb_sold": 0, "accounts_created": 0,
                   "active": True, "created_at": NOW}})
    write_json(tmp / "settings.json", {})
    return tmp


# ---------------------------------------------------------------- R1
def test_r1_resellers_two_process_race_no_lost_updates():
    """Two separate bot processes incrementing reseller sales concurrently
    must not lose updates (cross-process fcntl lock on resellers.json)."""
    print("R1: resellers.json two-process race (2 x 25 increments -> 50)")
    data = make_data_dir()
    worker = (
        "import os, sys\n"
        "sys.path.insert(0, os.environ['BOT_DIR'])\n"
        "os.environ['BOT_DATA_DIR'] = os.environ['BOT_DATA']\n"
        "import bot\n"
        "for _ in range(25):\n"
        "    bot.record_reseller_sale(111, 1, count=0)\n"
    )
    reader = (
        "import os, sys\n"
        "sys.path.insert(0, os.environ['BOT_DIR'])\n"
        "os.environ['BOT_DATA_DIR'] = os.environ['BOT_DATA']\n"
        "import miniapp_server as ms\n"
        "for _ in range(25):\n"
        "    with ms.bot.resellers_file_lock():\n"
        "        ms.bot.load_json(ms.bot.RESELLERS_PATH)\n"
    )
    env = dict(os.environ, BOT_DIR=str(HERE), BOT_DATA=str(data))
    procs = [subprocess.Popen([sys.executable, "-c", worker], env=env) for _ in range(2)]
    procs.append(subprocess.Popen([sys.executable, "-c", reader], env=env))
    for proc in procs:
        rc = proc.wait(timeout=120)
        check("worker process exits cleanly", rc == 0, f"rc={rc}")
    rec = store.load_json(data / "resellers.json")[str(UID)]
    check("no lost updates: total_gb_sold == 50", rec["total_gb_sold"] == 50,
          f"got {rec['total_gb_sold']}")
    check("accounts_created untouched", rec["accounts_created"] == 0)


def _copy_code_dir(break_bot=False, remove_bot=False):
    """Copy the isolated code to a temp dir (webapp included) with a fresh
    temp data dir. Optionally break bot.py (syntax error) or remove it."""
    code = Path(tempfile.mkdtemp(prefix="round2-code-"))
    for name in ("bot.py", "miniapp_server.py", "sales_common.py",
                 "topup_recovery.py"):
        shutil.copy2(HERE / name, code / name)
    shutil.copytree(HERE / "webapp", code / "webapp")
    if break_bot:
        with open(code / "bot.py", "a", encoding="utf-8") as fh:
            fh.write("\nthis is not valid python (((\n")
    if remove_bot:
        (code / "bot.py").unlink()
    data = Path(tempfile.mkdtemp(prefix="round2-data-"))
    (data / "tenants").mkdir(exist_ok=True)
    write_json(data / "users.json", {})
    write_json(data / "ledger.json", {})
    write_json(data / "orders.json", {})
    write_json(data / "resellers.json", {})
    write_json(data / "settings.json", {})
    return code, data


def _run_python(code, data, script, extra_env=None):
    env = dict(os.environ, BOT_DATA_DIR=str(data))
    if extra_env:
        env.update(extra_env)
    return subprocess.run([sys.executable, "-c", script], cwd=str(code),
                          env=env, capture_output=True, text=True, timeout=60)


# ---------------------------------------------------------------- D1
def test_d1_miniapp_imports_with_broken_bot():
    """import miniapp_server must succeed when bot.py is broken or missing."""
    print("D1: miniapp_server imports with bot.py broken / removed")
    for label, kwargs in (("broken bot.py", {"break_bot": True}),
                          ("missing bot.py", {"remove_bot": True})):
        code, data = _copy_code_dir(**kwargs)
        res = _run_python(code, data,
                          "import miniapp_server as ms; "
                          "print(ms.TICKETS_PATH); "
                          "print('IMPORT_OK')")
        check(f"import ok with {label}", res.returncode == 0 and "IMPORT_OK" in res.stdout,
              res.stderr[-500:] if res.returncode else res.stdout)
        check(f"TICKETS_PATH points at data dir ({label})",
              str(data / "tickets.json") in res.stdout, res.stdout)


# ---------------------------------------------------------------- D2
def test_d2_miniapp_serves_without_bot():
    """With bot.py broken the server still starts: static / -> 200,
    bot-dependent API -> 503 (not a crash / restart loop)."""
    print("D2: mini-app serves static 200 + API 503 with bot.py broken")
    code, data = _copy_code_dir(break_bot=True)
    env = dict(os.environ, BOT_DATA_DIR=str(data),
               MINIAPP_HOST="127.0.0.1", MINIAPP_PORT="18765")
    proc = subprocess.Popen([sys.executable, "miniapp_server.py"], cwd=str(code),
                            env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    try:
        def get(path):
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:18765{path}", timeout=5) as resp:
                    return resp.status, resp.read()
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read()

        deadline = time.time() + 15
        status = None
        while time.time() < deadline:
            try:
                status, _ = get("/")
                break
            except Exception:
                time.sleep(0.3)
        check("server starts with broken bot.py", status == 200, f"status={status}")
        status, _ = get("/vpnapp/api/public_calc?gb=50&months=1")
        check("bot-dependent API answers 503", status == 503, f"status={status}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


# ---------------------------------------------------------------- D3
def test_d3_lazy_proxy_reaches_bot_when_healthy():
    """With a healthy bot.py, bot.* through the proxy behaves like before."""
    print("D3: lazy proxy reaches the real bot module when healthy")
    data = make_data_dir()
    for name in ("miniapp_server", "bot", "sales_common", "topup_recovery"):
        sys.modules.pop(name, None)
    os.environ["BOT_DATA_DIR"] = str(data)
    import miniapp_server as ms
    check("proxy resolves _safe_int", ms.bot._safe_int("42") == 42)
    check("proxy resolves DATA_DIR", str(ms.bot.DATA_DIR) == str(data))
    import sales_common
    check("sales_common resolves the same data dir",
          sales_common.resolve_data_dir() == data)
    check("sales_common safe_int", sales_common.safe_int("abc", 7) == 7)


def test_i4_install_sh_creates_demo_service():
    """install.sh creates the demo service (mirroring the live unit) only
    when a demo token is given; the generated unit is valid and complete."""
    print("I4: install.sh creates the demo service")
    sh = (HERE / "install.sh").read_text(encoding="utf-8")
    check("demo token prompt exists", "DEMO_BOT_TOKEN" in sh)
    check("demo dir defined", 'DEMO_DIR="/opt/sales-bot-demo"' in sh)
    check("demo unit path defined", "DEMO_SERVICE_FILE" in sh)
    check("demo setup guarded by token", 'if [[ -n "$DEMO_BOT_TOKEN" ]]' in sh)
    check("demo .env sets DEMO_MODE=1", "DEMO_MODE=1" in sh)
    check("demo unit runs main bot.py with demo data dir",
          "Environment=BOT_DATA_DIR=$DEMO_DIR" in sh
          and "ExecStart=/usr/bin/python3 $INSTALL_DIR/bot.py" in sh)
    check("demo unit runs as salesbot", sh.count("User=salesbot") >= 3,
          f"User=salesbot appears {sh.count('User=salesbot')} times")
    check("demo unit restarts always", "Restart=always" in sh)
    check("demo service enabled/restarted with the rest",
          "systemctl enable sales-bot.service sales-miniapp.service $DEMO_SERVICES" in sh)
    res = subprocess.run(["bash", "-n", str(HERE / "install.sh")],
                         capture_output=True, text=True, timeout=30)
    check("bash -n install.sh clean", res.returncode == 0, res.stderr)


def _load_bot_fresh():
    data = make_data_dir()
    for name in ("bot", "sales_common", "topup_recovery"):
        sys.modules.pop(name, None)
    os.environ["BOT_DATA_DIR"] = str(data)
    import bot
    return bot, data


# ---------------------------------------------------------------- S1
def test_s1_systemctl_cmd_sudo_prefix():
    """_systemctl_cmd: plain systemctl as root, sudo -n as salesbot,
    read-only queries never sudoed."""
    print("S1: _systemctl_cmd sudo prefix by euid")
    import unittest.mock as mock
    bot, _ = _load_bot_fresh()
    with mock.patch("os.geteuid", return_value=0):
        check("root: plain restart", bot._systemctl_cmd("restart", "sales-bot-t-1.service")
              == ["systemctl", "restart", "sales-bot-t-1.service"])
    with mock.patch("os.geteuid", return_value=1000):
        check("non-root: sudo helper restart",
              bot._systemctl_cmd("restart", "sales-bot-t-1.service")
              == ["sudo", "-n", "/usr/local/bin/salesbot-systemctl", "restart", "sales-bot-t-1.service"])
        check("non-root: sudo helper daemon-reload",
              bot._systemctl_cmd("daemon-reload")
              == ["sudo", "-n", "/usr/local/bin/salesbot-systemctl", "daemon-reload"])
        check("non-root: is-active stays plain",
              bot._systemctl_cmd("is-active", "sales-bot-t-1.service")
              == ["systemctl", "is-active", "sales-bot-t-1.service"])
        check("non-root: list-units stays plain",
              bot._systemctl_cmd("list-units", "--type=service")
              == ["systemctl", "list-units", "--type=service"])


# ---------------------------------------------------------------- S2
def test_s2_write_systemd_unit_via_sudo_tee():
    """_write_systemd_unit: direct write as root, sudo helper write-unit
    as salesbot, RuntimeError when the helper fails."""
    print("S2: _write_systemd_unit direct vs sudo helper")
    import unittest.mock as mock
    bot, data = _load_bot_fresh()

    class _Proc:
        def __init__(self, rc, err=b""):
            self.returncode = rc
            self.stderr = err

    target = data / "sales-bot-t-123.service"
    with mock.patch("os.geteuid", return_value=0):
        bot._write_systemd_unit(target, "[Unit]\n")
        check("root writes directly", target.read_text() == "[Unit]\n")
    calls = []

    def fake_run(cmd, input=None, capture_output=None, timeout=None):
        calls.append((cmd, input))
        return _Proc(0)

    with mock.patch("os.geteuid", return_value=1000), \
            mock.patch("subprocess.run", side_effect=fake_run):
        bot._write_systemd_unit(target, "[Unit]\nX=1\n")
    check("non-root uses sudo helper write-unit",
          calls and calls[0][0] == ["sudo", "-n", "/usr/local/bin/salesbot-systemctl",
                                    "write-unit", str(target)]
          and calls[0][1] == b"[Unit]\nX=1\n", str(calls))

    def fake_fail(cmd, input=None, capture_output=None, timeout=None):
        return _Proc(1, b"sudo: a password is required")

    with mock.patch("os.geteuid", return_value=1000), \
            mock.patch("subprocess.run", side_effect=fake_fail):
        try:
            bot._write_systemd_unit(target, "x")
            raised = False
        except RuntimeError:
            raised = True
    check("sudo helper failure raises RuntimeError", raised)


# ---------------------------------------------------------------- H1
def test_h1_salesbot_systemctl_helper_allowlists():
    """The privileged helper forwards only the fixed allowlist and refuses
    everything else (main service, non-digit units, extra flags, traversal)."""
    print("H1: salesbot-systemctl helper allowlist")
    tmp = Path(tempfile.mkdtemp(prefix="round2-helper-"))
    unit_dir = tmp / "units"
    unit_dir.mkdir()
    fake = tmp / "fake-systemctl"
    log = tmp / "calls.log"
    fake.write_text("#!/bin/sh\necho \"$@\" >> " + str(log) + "\nexit ${FAKE_RC:-0}\n")
    fake.chmod(0o755)
    env = dict(os.environ, SALESBOT_SYSTEMCTL=str(fake),
               SALESBOT_UNIT_DIR=str(unit_dir))
    helper = str(HERE / "salesbot-systemctl")

    def run(args, inp=None, rc_env=None):
        e = dict(env)
        if rc_env is not None:
            e["FAKE_RC"] = str(rc_env)
        return subprocess.run([sys.executable, helper, *args], input=inp,
                              env=e, capture_output=True, timeout=30)

    def calls():
        return log.read_text().strip().splitlines() if log.exists() else []

    res = run(["daemon-reload"])
    check("daemon-reload forwarded", res.returncode == 0 and calls() == ["daemon-reload"], res.stderr.decode())
    res = run(["restart", "sales-bot-t-123.service"])
    check("tenant restart forwarded",
          res.returncode == 0 and calls()[-1] == "restart sales-bot-t-123.service")
    res = run(["restart", "sales-bot-demo.service", "sales-miniapp.service"])
    check("demo+miniapp restart forwarded",
          res.returncode == 0 and calls()[-1] == "restart sales-bot-demo.service sales-miniapp.service")
    res = run(["enable", "--now", "sales-bot-t-9.service"])
    check("tenant enable forwarded", res.returncode == 0 and calls()[-1] == "enable --now sales-bot-t-9.service")
    res = run(["disable", "--now", "sales-bot-t-9.service"])
    check("tenant disable forwarded", res.returncode == 0 and calls()[-1] == "disable --now sales-bot-t-9.service")
    res = run(["stop", "sales-bot-t-9.service"])
    check("tenant stop forwarded", res.returncode == 0 and calls()[-1] == "stop sales-bot-t-9.service")
    res = run(["daemon-reload"], rc_env=3)
    check("helper passes through systemctl exit code", res.returncode == 3)
    before = len(calls())
    for bad in ([], ["restart", "sales-bot.service"],
                ["restart", "sales-bot-t-abc.service"],
                ["restart", "sales-bot-t-1.service", "--force"],
                ["enable", "sales-bot-t-1.service"],
                ["write-unit", "/etc/passwd"],
                ["write-unit", "/etc/systemd/system/../../etc/passwd"],
                ["status", "sales-bot.service"],
                ["restart", "sales-bot-t-1.service; rm -rf /"]):
        res = run(bad)
        check(f"refused: {bad or '(no args)'}", res.returncode == 2, res.stderr.decode())
    check("refused calls never reach systemctl", len(calls()) == before)
    res = run(["write-unit", str(unit_dir / "sales-bot-t-77.service")],
              inp=b"[Unit]\nDescription=x\n")
    written = unit_dir / "sales-bot-t-77.service"
    # The helper ignores the caller-supplied body and writes the fixed
    # tenant template (F22): a compromised bot must not be able to smuggle
    # an arbitrary unit (e.g. User=root) into /etc/systemd/system.
    expected_unit = (
        "[Unit]\nDescription=Sales Bot Tenant 77\nAfter=network-online.target\n\n"
        "[Service]\nType=simple\nWorkingDirectory=/opt/sales-bot/tenants/77\n"
        "Environment=BOT_DATA_DIR=/opt/sales-bot/tenants/77\n"
        "ExecStart=/usr/bin/python3 /opt/sales-bot/bot.py\n"
        "Restart=always\nRestartSec=5\nUser=salesbot\nGroup=salesbot\n\n"
        "[Install]\nWantedBy=multi-user.target\n"
    )
    check("write-unit writes the fixed tenant template (caller body ignored)",
          res.returncode == 0 and written.read_text() == expected_unit,
          res.stderr.decode())
    res = run(["restart-installed"])
    check("restart-installed with no active units returns 1",
          res.returncode == 1, res.stderr.decode())


# ---------------------------------------------------------------- S3
def test_s3_tenant_template_and_sudoers():
    """New tenant units run as salesbot; install.sh installs the exact
    sudoers rules and validates them."""
    print("S3: tenant template User=salesbot + sudoers in install.sh")
    src = (HERE / "bot.py").read_text(encoding="utf-8")
    check("no tenant template runs as root", '"User=root' not in src)
    check("tenant templates run as salesbot", src.count('"User=salesbot') == 2,
          f"count={src.count(chr(34) + 'User=salesbot')}")
    check("no bare systemctl call left in bot.py",
          '"systemctl", ' not in src.replace('["systemctl", *args]', '')
          .replace('["sudo", "-n", "systemctl", *args]', ''))
    sh = (HERE / "install.sh").read_text(encoding="utf-8")
    check("sudoers allows only the helper script",
          "salesbot ALL=(ALL) NOPASSWD: /usr/local/bin/salesbot-systemctl" in sh)
    check("no wildcard in sudoers rules (sudo rejects them)",
          "sales-bot-t-*" not in sh)
    check("helper installed root-owned 755",
          "chown root:root /usr/local/bin/salesbot-systemctl" in sh
          and "chmod 755 /usr/local/bin/salesbot-systemctl" in sh)
    check("helper downloaded by the installer",
          '"$REPO_RAW/salesbot-systemctl"' in sh)
    check("sudoers file mode 0440", "chmod 0440 /etc/sudoers.d/salesbot" in sh)
    check("sudoers validated with visudo", "visudo -cf /etc/sudoers.d/salesbot" in sh)
    res = subprocess.run(["bash", "-n", str(HERE / "install.sh")],
                         capture_output=True, text=True, timeout=30)
    check("bash -n install.sh clean", res.returncode == 0, res.stderr)


# ---------------------------------------------------------------- V1
def test_v1_save_settings_unknown_key_400():
    """save_settings: known keys save with 200; an unknown key is a 400
    and nothing is saved (no silent drop)."""
    print("V1: save_settings rejects unknown keys with 400")
    data = make_data_dir()
    for name in ("miniapp_server", "bot", "sales_common", "topup_recovery"):
        sys.modules.pop(name, None)
    os.environ["BOT_DATA_DIR"] = str(data)
    os.environ["BOT_TOKEN"] = "test-token-123"
    os.environ["ADMIN_IDS"] = "999"
    write_json(data / "settings.json", {"trial_gb": 1, "base_price_per_gb": 5000})
    import miniapp_server as ms
    orig_auth = ms.MiniAppHandler._auth_user
    ms.MiniAppHandler._auth_user = lambda self, env: ({"id": 999}, False)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), ms.MiniAppHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        def post(payload):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/vpnapp/api/admin/save_settings",
                data=json.dumps(payload).encode(), method="POST",
                headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return resp.status, json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read())

        def settings():
            return json.loads((data / "settings.json").read_text())

        status, _ = post({"trial_gb": 5})
        check("known key saves with 200", status == 200, f"status={status}")
        check("known key actually stored", settings().get("trial_gb") == 5)
        status, body = post({"base_price_per_gb_typo": 100})
        check("unknown key is a 400", status == 400, f"status={status} body={body}")
        check("unknown key not stored", "base_price_per_gb_typo" not in settings())
        check("known value untouched by rejected save", settings().get("trial_gb") == 5)
        status, body = post({"trial_gb": 9, "nope_key": 1})
        check("mixed known+unknown is a 400", status == 400, f"status={status} body={body}")
        check("mixed save stores nothing", settings().get("trial_gb") == 5)
    finally:
        httpd.shutdown()
        httpd.server_close()
        ms.MiniAppHandler._auth_user = orig_auth


def main():
    tests = [test_r1_resellers_two_process_race_no_lost_updates,
             test_d1_miniapp_imports_with_broken_bot,
             test_d2_miniapp_serves_without_bot,
             test_d3_lazy_proxy_reaches_bot_when_healthy,
             test_i4_install_sh_creates_demo_service,
             test_s1_systemctl_cmd_sudo_prefix,
             test_s2_write_systemd_unit_via_sudo_tee,
             test_h1_salesbot_systemctl_helper_allowlists,
             test_s3_tenant_template_and_sudoers,
             test_v1_save_settings_unknown_key_400]
    passed = 0
    for test in tests:
        try:
            test()
            passed += 1
        except Exception as exc:
            print(f"  [FAIL] {test.__name__}: {exc}")
            raise
    print(f"\n{passed}/{len(tests)} round-2 tests passed")


if __name__ == "__main__":
    main()
