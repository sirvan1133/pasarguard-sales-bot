"""SQLite-backed store for the sales bot's JSON data files.

This module replaces the JSON files on disk as the live store, while keeping
the exact same load_json/save_json API the rest of the code uses. No call
site changes: bot.py and miniapp_server.py keep calling load_json(path) /
save_json(path, data) and keep seeing the same plain dicts.

Why this design, and what it does and does not do
-------------------------------------------------
* Every known data file lives in one SQLite file (store.db, WAL mode) in the
  data directory. Hot dict files (users/orders/invoices/ledger) are stored
  per-key, one row per record; small/cold files (settings/meta/reminders/
  coupons/resellers/tickets/reseller-user-controls/idempotency) are stored
  whole, one row per file. Loads assemble a whole doc in a single query
  (json_group_object) and parse it once; saves rewrite a doc's rows in one
  transaction (DELETE + executemany). The hot paths never load/save a whole
  doc: track_user reads and writes a single user row through the
  per-record API (get_entry/upsert_entry), ~0.5 ms instead of rewriting
  users.json on every message.
* Reads and writes are atomic per save and per lock: the file-lock context
  managers (users_file_lock, orders_lock, ...) now open a SQLite transaction
  (BEGIN IMMEDIATE, re-entrant per thread) instead of an flock. Multi-file
  sequences inside one lock commit or roll back together — the crash window
  that stranded orders in "crediting" (S3 class) is closed for anything done
  inside a lock. The legacy wallet journal (users.wallet-pending) still works
  unchanged as a plain file.
* Compatibility with the existing tests and with the on-disk JSON files is
  deliberate: on load, a JSON file is imported only the first time (no
  import stamp yet) — that is the one-time migration. After that the store
  is the source of truth and a changed or replaced JSON file is never
  re-imported automatically, so a stale copy dropped into the folder can
  no longer silently overwrite newer store data. The only way a JSON file
  overwrites store data afterwards is the explicit import_file() (used by
  the backup-restore path and by test fixtures); a corrupt file is still
  quarantined and raises exactly like load_json always did. The JSON files
  serve as a frozen backup.
* Rollback is trivial: delete store.db (and store.db-wal / store.db-shm)
  and the code falls back to the untouched JSON files.
* Anything that is NOT a known data file (the wallet journal, renewal
  cooldowns, any future file) keeps the old plain-file behaviour untouched.

Only stdlib is used (sqlite3). This module imports nothing from bot.py, so
the Mini App can use it even when bot.py is broken.
"""

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

# Files stored per-key (one row per dict key): the hot ones, where a full
# rewrite per change is the scaling problem.
ENTRY_FILES = frozenset({
    "users.json",
    "orders.json",
    "invoices.json",
    "ledger.json",
})

# Files stored whole (one row per file): small or cold enough that a whole
# rewrite is trivial.
DOC_FILES = frozenset({
    "settings.json",
    "meta.json",
    "reminders.json",
    "coupons.json",
    "resellers.json",
    "tickets.json",
    "reseller-user-controls.json",
    "idempotency.json",
})

KNOWN_FILES = ENTRY_FILES | DOC_FILES

STORE_FILENAME = "store.db"
# How long a writer waits for another process/thread's transaction before
# failing. The old flock-based locks waited indefinitely; 30s matches the
# slowest lock-held operation (a panel call inside an order approval) while
# still failing fast on a genuine stuck lock instead of hanging forever.
BUSY_TIMEOUT_MS = 30000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS docs (
    name TEXT PRIMARY KEY,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entries (
    doc TEXT NOT NULL,
    key TEXT NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY (doc, key)
);
CREATE TABLE IF NOT EXISTS import_stamps (
    name TEXT PRIMARY KEY,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL
);
"""

# Files that are not part of the store keep the legacy plain-file path.
# (Kept as a constant so bot.py's fallback and this module agree.)


def _canonical(value) -> str:
    """Deterministic compact JSON: the stored form."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _quarantine(path: Path, exc: Exception) -> Path:
    """Move a corrupt JSON file aside, exactly like bot.load_json does."""
    backup = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
    try:
        path.rename(backup)
    except OSError:
        backup = path
    return backup


class Store:
    """One SQLite database per data directory, one connection per thread."""

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir).resolve()
        self.db_path = self.data_dir / STORE_FILENAME
        self._local = threading.local()
        self._tx_depth: dict[int, int] = {}
        # First-time connection setup (PRAGMA journal_mode=WAL + schema)
        # must be serialised: several threads connecting to a fresh
        # database at once raced on the journal-mode change and one of
        # them got "database is locked" (8/50 repro with 8 threads).
        # Setup happens once per thread, so the lock costs nothing later.
        self._connect_lock = threading.Lock()

    # -- connections -----------------------------------------------------
    def connection(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            with self._connect_lock:
                self.data_dir.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(str(self.db_path), timeout=BUSY_TIMEOUT_MS / 1000.0)
                conn.isolation_level = None  # autocommit; we BEGIN/COMMIT explicitly
                try:
                    for attempt in range(40):
                        try:
                            conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
                            conn.execute("PRAGMA journal_mode = WAL")
                            conn.execute("PRAGMA synchronous = FULL")
                            conn.execute("PRAGMA foreign_keys = OFF")
                            conn.executescript(_SCHEMA)
                            break
                        except sqlite3.OperationalError as exc:
                            msg = str(exc).lower()
                            if attempt < 39 and ("locked" in msg or "busy" in msg):
                                time.sleep(0.05)
                                continue
                            raise
                except BaseException:
                    conn.close()
                    raise
                self._local.conn = conn
        return conn

    def exists(self) -> bool:
        return self.db_path.exists()

    # -- transactions (re-entrant per thread) ----------------------------
    @contextmanager
    def _tx(self, begin_sql: str):
        """Open a transaction (BEGIN IMMEDIATE for writes, BEGIN for
        reads). Nested acquires use SAVEPOINTs: an inner failure rolls
        back only the inner part, and only the outermost exit commits
        (or rolls back on error). This matters because callers catch an
        inner error and carry on: with a plain depth counter the inner
        ROLLBACK ended the whole transaction, the next write then
        auto-committed, and the outer COMMIT failed with "cannot commit
        - no transaction is active". A deferred transaction upgrades to
        a write transaction on its first write, so a write nested
        inside a read transaction still works."""
        tid = threading.get_ident()
        depth = self._tx_depth.get(tid, 0)
        conn = self.connection()
        if depth == 0:
            conn.execute(begin_sql)
            savepoint = None
        else:
            savepoint = f"_sp_{depth}"
            conn.execute(f"SAVEPOINT {savepoint}")
        self._tx_depth[tid] = depth + 1
        try:
            yield
        except BaseException:
            if depth == 0:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            else:
                try:
                    conn.execute(f"ROLLBACK TO {savepoint}")
                    conn.execute(f"RELEASE {savepoint}")
                except sqlite3.Error:
                    pass
            raise
        else:
            try:
                if depth == 0:
                    conn.execute("COMMIT")
                else:
                    conn.execute(f"RELEASE {savepoint}")
            except BaseException:
                if depth == 0:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                else:
                    try:
                        conn.execute(f"ROLLBACK TO {savepoint}")
                        conn.execute(f"RELEASE {savepoint}")
                    except sqlite3.Error:
                        pass
                raise
        finally:
            if depth == 0:
                self._tx_depth.pop(tid, None)
            else:
                self._tx_depth[tid] = depth

    @contextmanager
    def transaction(self):
        """Write transaction (BEGIN IMMEDIATE)."""
        with self._tx("BEGIN IMMEDIATE"):
            yield

    @contextmanager
    def read_transaction(self):
        """Read transaction (BEGIN): one consistent snapshot across
        several SELECTs, without taking the writer lock."""
        with self._tx("BEGIN"):
            yield

    def _in_transaction(self) -> bool:
        return self._tx_depth.get(threading.get_ident(), 0) > 0

    @contextmanager
    def _own_write_tx(self):
        """Run the body in a write transaction if the caller is not
        already in one (a lone save is its own atomic transaction)."""
        if self._in_transaction():
            yield
        else:
            with self.transaction():
                yield

    # -- import stamps ---------------------------------------------------
    def _stamp(self, conn: sqlite3.Connection, name: str):
        row = conn.execute(
            "SELECT mtime_ns, size FROM import_stamps WHERE name = ?", (name,)
        ).fetchone()
        return (row[0], row[1]) if row else None

    def _set_stamp(self, conn: sqlite3.Connection, name: str, path: Path) -> None:
        st = path.stat()
        conn.execute(
            "INSERT OR REPLACE INTO import_stamps (name, mtime_ns, size)"
            " VALUES (?, ?, ?)",
            (name, st.st_mtime_ns, st.st_size),
        )

    def _import_file(self, conn: sqlite3.Connection, path: Path) -> dict:
        """Read a JSON file into the store (quarantining it if corrupt, like
        load_json always did) and stamp it. Returns the parsed dict."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            backup = _quarantine(path, exc)
            raise ValueError(
                f"Corrupt JSON file: {path} (moved aside to {backup})"
            ) from exc
        if not isinstance(data, dict):
            backup = _quarantine(path, ValueError("not an object"))
            raise ValueError(
                f"JSON file is not an object: {path} (moved aside to {backup})"
            )
        self._write_doc(conn, path.name, data)
        self._set_stamp(conn, path.name, path)
        return data

    def _maybe_import(self, conn: sqlite3.Connection, path: Path) -> dict | None:
        """Import the JSON file only when it was never imported before
        (the one-time migration). Once a stamp exists the store is the
        source of truth: a changed or replaced JSON file is a frozen
        backup and is NOT re-imported on load — otherwise a stale copy
        dropped into the folder (fresh mtime, old content) would
        silently overwrite newer store data. Explicit re-imports go
        through import_file() (restore, test fixtures).
        If the store was written before any JSON file existed on disk
        (sentinel stamp (0, -1)), a corrupt JSON file later dropped on
        disk is still quarantined and rejected while a valid JSON file
        never overwrites existing store data."""
        if not path.exists():
            return None
        stamp = self._stamp(conn, path.name)
        if stamp == (0, -1):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception as exc:
                backup = _quarantine(path, exc)
                raise ValueError(
                    f"Corrupt JSON file: {path} (moved aside to {backup})"
                ) from exc
            if not isinstance(data, dict):
                backup = _quarantine(path, ValueError("not an object"))
                raise ValueError(
                    f"JSON file is not an object: {path} (moved aside to {backup})"
                )
            self._set_stamp(conn, path.name, path)
            return None
        if stamp is not None:
            return None
        return self._import_file(conn, path)

    def import_file(self, path: Path) -> dict:
        """Explicitly (re-)import a JSON file into the store — the ONLY
        way a JSON file overwrites store data after the first import.
        Used by the backup-restore path and by test fixtures. A corrupt
        file is quarantined and raises ValueError, like the old
        auto-import did."""
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(f"No such JSON file to import: {path}")
        _check_not_quarantined(path)
        conn = self.connection()
        with self._own_write_tx():
            return self._import_file(conn, path)

    # -- low-level doc/entry IO ------------------------------------------
    def _write_doc(self, conn: sqlite3.Connection, name: str, data: dict) -> None:
        if name in ENTRY_FILES:
            # Full rewrite of the doc's rows in one transaction. DELETE +
            # executemany INSERT is ~25 ms for 10k rows — far cheaper than
            # hashing every value to diff it, and the hot paths never use
            # this: they use upsert_entry() for a single row instead.
            conn.execute("DELETE FROM entries WHERE doc = ?", (name,))
            conn.executemany(
                "INSERT INTO entries (doc, key, body) VALUES (?, ?, ?)",
                [(name, str(key), _canonical(value)) for key, value in data.items()],
            )
        else:
            if data:
                conn.execute(
                    "INSERT OR REPLACE INTO docs (name, body) VALUES (?, ?)",
                    (name, _canonical(data)),
                )
            else:
                conn.execute("DELETE FROM docs WHERE name = ?", (name,))

    def _read_doc(self, conn: sqlite3.Connection, name: str) -> dict:
        if name in ENTRY_FILES:
            # One query, one parse: SQLite assembles the whole doc as JSON
            # (json_group_object) and Python parses it once — as fast as
            # parsing the old JSON file, without the per-row json.loads
            # overhead. Empty docs come back as '{}'.
            row = conn.execute(
                "SELECT json_group_object(key, json(body)) FROM entries"
                " WHERE doc = ?",
                (name,),
            ).fetchone()
            return json.loads(row[0]) if row and row[0] else {}
        row = conn.execute(
            "SELECT body FROM docs WHERE name = ?", (name,)
        ).fetchone()
        return json.loads(row[0]) if row else {}

    def _needs_import(self, conn: sqlite3.Connection, path: Path) -> bool:
        """True when the JSON file exists and was never imported (the
        one-time migration) or appeared after an initial store write.
        A changed file with a real stamp is a frozen backup and is never
        re-imported automatically (see _maybe_import)."""
        if not path.exists():
            return False
        stamp = self._stamp(conn, path.name)
        return stamp is None or stamp == (0, -1)

    # -- public API (path-based, mirrors bot.load_json/save_json) --------
    def load_json(self, path: Path) -> dict:
        """Load a known data file from the store, importing its JSON file
        first when the file is new or changed since the last import.
        Fast path (no import needed): plain snapshot reads, no writer lock."""
        conn = self.connection()
        if self._in_transaction():
            fresh = self._maybe_import(conn, path)
            return fresh if fresh is not None else self._read_doc(conn, path.name)
        if not self._needs_import(conn, path):
            return self._read_doc(conn, path.name)
        with self.transaction():
            fresh = self._maybe_import(conn, path)
            return fresh if fresh is not None else self._read_doc(conn, path.name)

    def _mark_store_authoritative(self, conn: sqlite3.Connection, path: Path) -> None:
        if path.exists():
            self._set_stamp(conn, path.name, path)
        elif self._stamp(conn, path.name) is None:
            conn.execute(
                "INSERT OR IGNORE INTO import_stamps (name, mtime_ns, size) VALUES (?, 0, -1)",
                (path.name,),
            )

    def save_json(self, path: Path, data: dict, *, allow_quarantined: bool = False) -> None:
        _check_not_quarantined(path, allow_quarantined=allow_quarantined)
        conn = self.connection()
        with self._own_write_tx():
            self._write_doc(conn, path.name, data)
            # The store now supersedes the on-disk file at its current
            # version: stamp it, so a later load does not re-import the
            # (possibly stale or corrupt) file over the saved data. This
            # is what makes the admin-restore flow work — after the admin
            # puts a quarantined file back, a save replaces it, exactly
            # like the old code overwrote the file. A save deliberately
            # never imports: every caller loads before saving.
            self._mark_store_authoritative(conn, path)

    # -- per-record API (hot paths: one row, no full load/save) ---------
    def get_entry(self, path: Path, key: str):
        """One record from a per-key file (users/orders/invoices/ledger),
        or None when absent. Raises ValueError for whole-doc files."""
        if path.name not in ENTRY_FILES:
            raise ValueError(f"{path.name} is not a per-key file")
        conn = self.connection()
        if self._in_transaction():
            self._maybe_import(conn, path)
        elif self._needs_import(conn, path):
            with self.transaction():
                self._maybe_import(conn, path)
        row = conn.execute(
            "SELECT body FROM entries WHERE doc = ? AND key = ?",
            (path.name, str(key)),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def upsert_entry(self, path: Path, key: str, value) -> None:
        """Write one record of a per-key file. Joins the caller's
        transaction when inside a lock, else its own atomic transaction."""
        if path.name not in ENTRY_FILES:
            raise ValueError(f"{path.name} is not a per-key file")
        _check_not_quarantined(path)
        conn = self.connection()
        with self._own_write_tx():
            self._maybe_import(conn, path)
            conn.execute(
                "INSERT OR REPLACE INTO entries (doc, key, body) VALUES (?, ?, ?)",
                (path.name, str(key), _canonical(value)),
            )
            self._mark_store_authoritative(conn, path)

    def delete_entry(self, path: Path, key: str) -> None:
        """Delete one record of a per-key file."""
        if path.name not in ENTRY_FILES:
            raise ValueError(f"{path.name} is not a per-key file")
        _check_not_quarantined(path)
        conn = self.connection()
        with self._own_write_tx():
            self._maybe_import(conn, path)
            conn.execute(
                "DELETE FROM entries WHERE doc = ? AND key = ?",
                (path.name, str(key)),
            )
            self._mark_store_authoritative(conn, path)

    # -- whole-store helpers ----------------------------------------------
    def load_all(self) -> dict[str, dict]:
        """Every known doc, for the backup export (one read transaction)."""
        conn = self.connection()
        with self.read_transaction():
            out: dict[str, dict] = {}
            for name in sorted(KNOWN_FILES):
                out[name] = self._read_doc(conn, name)
            return out

    def count_all(self) -> dict[str, int]:
        """Key counts per file (verification / reporting)."""
        conn = self.connection()
        counts: dict[str, int] = {}
        for name in sorted(KNOWN_FILES):
            if name in ENTRY_FILES:
                counts[name] = conn.execute(
                    "SELECT COUNT(*) FROM entries WHERE doc = ?", (name,)
                ).fetchone()[0]
            else:
                row = conn.execute(
                    "SELECT body FROM docs WHERE name = ?", (name,)
                ).fetchone()
                counts[name] = len(json.loads(row[0])) if row else 0
        return counts


def _check_not_quarantined(path: Path, *, allow_quarantined: bool = False) -> None:
    """Refuse to write a file that was quarantined as corrupt (the admin
    must restore it or delete the marker first). Same rule as
    bot.save_json; it lives here too because the per-record API
    (upsert_entry/delete_entry, used by track_user) bypasses bot.save_json
    and must not silently create fresh data in place of quarantined data.
    recover_wallet_write is exempt: it restores committed data, it does
    not invent a fresh file."""
    if allow_quarantined or path.name == "users.wallet-pending":
        return
    markers = list(path.parent.glob(f"{path.name}.corrupt-*"))
    if markers:
        raise ValueError(
            f"Refusing to write {path}: it was quarantined as corrupt "
            f"({markers[0].name}); restore it or delete the marker first")


# -- module-level cache: one Store per resolved data directory ------------
_stores: dict[Path, Store] = {}
_stores_lock = threading.Lock()


def get_store(data_dir: Path | str) -> Store:
    key = Path(data_dir).resolve()
    with _stores_lock:
        store = _stores.get(key)
        if store is None:
            store = Store(key)
            _stores[key] = store
        return store


def load_json(path: Path) -> dict:
    return get_store(path.parent).load_json(Path(path))


def import_file(path: Path | str) -> dict:
    """Explicitly (re-)import a JSON file into its store (restore path,
    test fixtures). The only way a JSON file overwrites store data
    after the first import."""
    return get_store(Path(path).parent).import_file(Path(path))


def save_json(path: Path, data: dict, *, allow_quarantined: bool = False) -> None:
    get_store(path.parent).save_json(Path(path), data, allow_quarantined=allow_quarantined)


def get_entry(path: Path, key: str):
    """One record from a per-key file (users/orders/invoices/ledger)."""
    return get_store(path.parent).get_entry(Path(path), key)


def upsert_entry(path: Path, key: str, value) -> None:
    """Write one record of a per-key file."""
    get_store(path.parent).upsert_entry(Path(path), key, value)


def delete_entry(path: Path, key: str) -> None:
    """Delete one record of a per-key file."""
    get_store(path.parent).delete_entry(Path(path), key)


@contextmanager
def transaction(data_dir: Path | str):
    """Re-entrant write transaction for a data directory (used by the file
    lock managers in bot.py)."""
    with get_store(data_dir).transaction():
        yield


def migrate_all(data_dir: Path | str, *, replay_journal: bool = True) -> dict:
    """One-time migration: import every known JSON file into the store and
    verify the round trip. Leaves the JSON files untouched (frozen backup).

    If a legacy wallet journal (users.wallet-pending) exists, its users +
    ledger are the newest state and are used as the import source for those
    two files; the journal is then removed (bot.recover_wallet_write would
    otherwise replay it again on the next lock, which is also safe — this
    just does it once, up front).
    Returns a report dict: {name: {"json_keys": n, "store_keys": n, "ok": bool}}.
    Raises ValueError on a corrupt file (the file is quarantined, like
    load_json always did) and aborts before writing anything for it.
    """
    data_dir = Path(data_dir).resolve()
    store = get_store(data_dir)
    conn = store.connection()
    report: dict[str, dict] = {}

    journal = data_dir / "users.wallet-pending"
    journal_data: dict | None = None
    if replay_journal and journal.exists():
        try:
            pending = json.loads(journal.read_text(encoding="utf-8"))
            users_data, ledger_data = pending["users"], pending["ledger"]
            if not isinstance(users_data, dict) or not isinstance(ledger_data, dict):
                raise ValueError("wallet journal is not an object")
            journal_data = {"users.json": users_data, "ledger.json": ledger_data}
        except Exception as exc:
            backup = _quarantine(journal, exc)
            raise ValueError(
                f"Corrupt wallet journal: {journal} (moved aside to {backup})"
            ) from exc

    with store.transaction():
        for name in sorted(KNOWN_FILES):
            path = data_dir / name
            if journal_data and name in journal_data:
                data = journal_data[name]
                store._write_doc(conn, name, data)
                # Stamp the JSON file as imported so a later load does not
                # re-import the stale on-disk file over the journal state.
                if path.exists():
                    store._set_stamp(conn, name, path)
                json_keys = len(data)
            elif path.exists():
                data = store._import_file(conn, path)
                json_keys = len(data)
            else:
                json_keys = 0
            store_keys = store._read_doc(conn, name)
            report[name] = {
                "json_keys": json_keys,
                "store_keys": len(store_keys),
                "ok": len(store_keys) == json_keys,
            }
            if not report[name]["ok"]:
                raise ValueError(f"Migration mismatch for {name}: {report[name]}")
        if journal_data:
            journal.unlink()
    return report


def cli() -> int:
    """python3 store.py [data_dir] — migrate and print a verification report."""
    import sys

    data_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd()
    print(f"Migrating {data_dir} to {data_dir / STORE_FILENAME} ...")
    try:
        report = migrate_all(data_dir)
    except ValueError as exc:
        print(f"FAILED: {exc}")
        return 1
    total = 0
    for name in sorted(report):
        r = report[name]
        total += r["store_keys"]
        print(f"  {name:<28} json={r['json_keys']:<6} store={r['store_keys']:<6} ok={r['ok']}")
    print(f"Done: {total} records across {len(report)} files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
