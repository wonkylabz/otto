"""Model-benchmark results (`bench.py`): one row per case per run, in `data/otto.db`.

Telemetry like `ledger`: its own table, never rows in `audit` (whose denominators `scorecard`
depends on). A row holds the OUTCOME only — pass counts, time, cost — never a prompt or a reply.
Best-effort on read, loud on write: a bench that cannot record its result has produced nothing.
"""
import contextlib
import datetime
import json
import os
import sqlite3

import config
import storage

# Captured at import, BEFORE `bench.py` re-points the record sinks at a temp dir for its cases —
# results are the one thing that must outlive the process (`test_support._DATA_STORES`).
_DB = config.DB_PATH


def schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS bench_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL,
        at TEXT NOT NULL,
        label TEXT NOT NULL,
        model TEXT,
        case_id TEXT NOT NULL,
        area TEXT NOT NULL,
        n INTEGER NOT NULL,
        passes INTEGER NOT NULL,
        ms INTEGER,
        cost_usd REAL,
        fell_back INTEGER,
        detail TEXT,
        what TEXT,
        fallback_usd REAL,
        node_ms INTEGER,
        unmeasured INTEGER,
        out_tokens INTEGER
    )""")
    # a table made before `what` existed: add it rather than lose the history
    have = [r[1] for r in conn.execute("PRAGMA table_info(bench_runs)")]
    for col, kind in (("what", "TEXT"), ("fallback_usd", "REAL"), ("node_ms", "INTEGER"),
                      ("unmeasured", "INTEGER"), ("out_tokens", "INTEGER")):
        if col not in have:
            conn.execute(f"ALTER TABLE bench_runs ADD COLUMN {col} {kind}")
    # What a model's node costs per hour. Kept apart from the pool entry: it is a bench input, and
    # the pool is keyed by an editable label, so a rename strands it rather than corrupts the pool.
    conn.execute("""CREATE TABLE IF NOT EXISTS bench_prices (
        label TEXT PRIMARY KEY, usd_per_hour REAL NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bench_run ON bench_runs(run_id)")
    # One row: the bench in flight (or the last one). Single-flight is enforced on it.
    conn.execute("""CREATE TABLE IF NOT EXISTS bench_status (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        run_id TEXT, label TEXT, total INTEGER, done INTEGER, pid INTEGER,
        state TEXT, started TEXT, error TEXT)""")


@contextlib.contextmanager
def _conn():
    conn = storage.sqlite_connect(_DB)
    try:
        schema(conn)
        yield conn
    finally:
        conn.close()


def new_run_id():
    return datetime.datetime.now().strftime("%Y%m%d-%H%M%S")


def add(run_id, label, model, case_id, area, *, n, passes, ms, cost_usd, fell_back, detail="",
        what="", fallback_usd=0.0, node_ms=0, unmeasured=False, out_tokens=0):
    with _conn() as conn, storage.tx(conn):
        conn.execute(
            "INSERT INTO bench_runs (run_id, at, label, model, case_id, area, n, passes, ms,"
            " cost_usd, fell_back, detail, what, fallback_usd, node_ms, unmeasured, out_tokens)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, datetime.datetime.now().isoformat(timespec="seconds"), label, model, case_id,
             area, n, passes, int(ms), float(cost_usd or 0), 1 if fell_back else 0,
             json.dumps(detail)[:500] if not isinstance(detail, str) else detail[:500],
             (what or "")[:240], float(fallback_usd or 0), int(node_ms or 0),
             1 if unmeasured else 0, int(out_tokens or 0)))


def rows(run_id=None, label=None):
    sql, args = "SELECT * FROM bench_runs", []
    where = [(c, v) for c, v in (("run_id", run_id), ("label", label)) if v]
    if where:
        sql += " WHERE " + " AND ".join(f"{c} = ?" for c, _ in where)
        args = [v for _, v in where]
    try:
        with _conn() as conn:
            return [dict(r) for r in conn.execute(sql + " ORDER BY id", args).fetchall()]
    except sqlite3.Error:
        return []


def runs(limit=50):
    """Newest-first run summaries: one entry per (run_id, label)."""
    try:
        with _conn() as conn:
            got = conn.execute(
                "SELECT run_id, label, MAX(model) AS model, MIN(at) AS at, COUNT(*) AS cases,"
                " SUM(passes) AS passes, SUM(CASE WHEN unmeasured THEN 0 ELSE n END) AS n,"
                " SUM(COALESCE(unmeasured, 0)) AS unmeasured, SUM(cost_usd) AS cost_usd"
                " FROM bench_runs GROUP BY run_id, label ORDER BY MIN(at) DESC LIMIT ?",
                (int(limit),)).fetchall()
        return [dict(r) for r in got]
    except sqlite3.Error:
        return []


def _alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def status():
    """The bench in flight, or the last one. A `running` row whose process is gone reads as
    `died` — a crash leaves no finally behind, and a stale `running` would block every later run."""
    try:
        with _conn() as conn:
            row = conn.execute("SELECT * FROM bench_status WHERE id = 1").fetchone()
    except sqlite3.Error:
        return None
    if not row:
        return None
    st = dict(row)
    if st["state"] == "running" and not _alive(st["pid"]):
        st["state"] = "died"
    return st


def begin(run_id, label, total, pid):
    """Claim the single slot; False when a live bench already holds it."""
    cur = status()
    if cur and cur["state"] == "running":
        return False
    with _conn() as conn, storage.tx(conn):
        conn.execute("INSERT OR REPLACE INTO bench_status (id, run_id, label, total, done, pid,"
                     " state, started, error) VALUES (1,?,?,?,0,?,'running',?,NULL)",
                     (run_id, label, int(total), int(pid),
                      datetime.datetime.now().isoformat(timespec="seconds")))
    return True


def progress(done, label=None):
    with _conn() as conn, storage.tx(conn):
        conn.execute("UPDATE bench_status SET done = ?, label = COALESCE(?, label) WHERE id = 1",
                     (int(done), label))


def finish(state, error=None):
    with _conn() as conn, storage.tx(conn):
        conn.execute("UPDATE bench_status SET state = ?, error = ? WHERE id = 1",
                     (state, (error or "")[:300] or None))


def prices():
    """{label: usd_per_hour} for every model with a node price set."""
    try:
        with _conn() as conn:
            return {r["label"]: r["usd_per_hour"] for r in
                    conn.execute("SELECT label, usd_per_hour FROM bench_prices").fetchall()}
    except sqlite3.Error:
        return {}


def set_price(label, usd_per_hour):
    """Set a model's node price; None or 0 clears it."""
    with _conn() as conn, storage.tx(conn):
        if not usd_per_hour:
            conn.execute("DELETE FROM bench_prices WHERE label = ?", (label,))
        else:
            conn.execute("INSERT OR REPLACE INTO bench_prices (label, usd_per_hour) VALUES (?,?)",
                         (label, float(usd_per_hour)))


def delete_run(run_id):
    """Remove one run's results (and its finished status row); returns how many result rows went.
    The caller refuses a run that is still in flight: its process would keep writing rows."""
    with _conn() as conn, storage.tx(conn):
        n = conn.execute("DELETE FROM bench_runs WHERE run_id = ?", (run_id,)).rowcount
        conn.execute("DELETE FROM bench_status WHERE id = 1 AND run_id = ? AND state != 'running'",
                     (run_id,))
    return n


def clear():
    """Remove every result. Node prices are configuration, not results, and stay."""
    with _conn() as conn, storage.tx(conn):
        n = conn.execute("DELETE FROM bench_runs").rowcount
        conn.execute("DELETE FROM bench_status WHERE state != 'running'")
    return n
