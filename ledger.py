"""The tier-call ledger (issue #130): one row per cheap-tier model call — routing, clarify, the
write-intent classifiers, verify/supervise samples, plan, memory GC.

An audit row exists only for an execution attempt, so the calls that decide what a run DOES left
no record beyond an aggregate cost. `gateway.complete` writes a row per call and the caller
annotates it with the parsed outcome via `gateway.decided`.

Telemetry, not the trail: its own table (never rows in `audit`, whose denominators `scorecard`
depends on), TTL'd like transcripts. It holds the DECISION only, never the prompt or the reply —
transcripts already carry that content, scrubbed and TTL'd, and this must not be a second copy.

Best-effort throughout: a ledger that can't write must never fail the tier call it describes.
"""
import contextlib
import datetime
import sqlite3
import time

import config
import privacy
import storage

DECISION_CHARS = 80
_GC_EVERY_S = 3600
_last_gc = [0.0]


def schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS tier_calls (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        wid TEXT,
        tier TEXT NOT NULL,
        model TEXT,
        duration_ms INTEGER,
        cost_usd REAL,
        tokens INTEGER,
        ok INTEGER NOT NULL,
        fell_back INTEGER,
        error TEXT,
        decision TEXT,
        out_tokens INTEGER
    )""")
    # a table made before `out_tokens` existed: add it rather than lose the history
    if "out_tokens" not in [r[1] for r in conn.execute("PRAGMA table_info(tier_calls)")]:
        conn.execute("ALTER TABLE tier_calls ADD COLUMN out_tokens INTEGER")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tier_calls_at ON tier_calls(at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tier_calls_wid ON tier_calls(wid)")


@contextlib.contextmanager
def _conn():
    conn = storage.sqlite_connect(config.DB_PATH)
    try:
        schema(conn)
        yield conn
    finally:
        conn.close()


def _clean(text, limit):
    if text is None:
        return None
    text = " ".join(str(text).split())
    text = privacy.redact(text) or ""
    return text if len(text) <= limit else text[:limit - 1] + "…"


def record(*, wid, tier, model, duration_ms, cost_usd=0, tokens=0, ok=True, fell_back=False,
           error=None, out_tokens=0):
    """Append one call; returns its row id, or None if the ledger couldn't be written."""
    at = datetime.datetime.now().isoformat(timespec="seconds")
    try:
        with _conn() as conn:
            cur = conn.execute(
                "INSERT INTO tier_calls (at, wid, tier, model, duration_ms, cost_usd, tokens, ok,"
                " fell_back, error, out_tokens) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (at, wid, tier, model, int(duration_ms), float(cost_usd or 0), int(tokens or 0),
                 1 if ok else 0, 1 if fell_back else 0, _clean(error, 200), int(out_tokens or 0)))
            row = cur.lastrowid
        _maybe_gc()
        return row
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return None


def decide(row_id, value):
    """Attach the caller's parsed outcome to a row. Redacted and clipped: it is short by design."""
    if row_id is None or value is None:
        return
    try:
        with _conn() as conn:
            conn.execute("UPDATE tier_calls SET decision = ? WHERE id = ?",
                         (_clean(value, DECISION_CHARS), row_id))
    except (sqlite3.Error, OSError):
        pass


def calls(wid=None, tier=None, limit=200, since=None):
    """Newest-first rows as dicts, optionally filtered by run, tier and/or `at >= since`."""
    where, args = [], []
    if since:
        where.append("at >= ?")
        args.append(since)
    if wid:
        where.append("wid = ?")
        args.append(wid)
    if tier:
        where.append("tier = ?")
        args.append(tier)
    sql = "SELECT * FROM tier_calls" + (" WHERE " + " AND ".join(where) if where else "")
    sql += " ORDER BY id DESC LIMIT ?"
    try:
        with _conn() as conn:
            return [dict(r) for r in conn.execute(sql, (*args, int(limit))).fetchall()]
    except sqlite3.Error:
        return []


def spent_by_day():
    """{day: usd} for every call still held. The audit trail's cost rows never include these."""
    try:
        with _conn() as conn:
            return {d: round(usd or 0, 4) for d, usd in conn.execute(
                "SELECT substr(at, 1, 10), SUM(cost_usd) FROM tier_calls GROUP BY 1").fetchall()}
    except sqlite3.Error:
        return {}


def oldest_at():
    """When the oldest row still held was written — how far back the ledger reaches."""
    try:
        with _conn() as conn:
            row = conn.execute("SELECT MIN(at) FROM tier_calls").fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None


def gc(ttl_h=None):
    """Delete rows older than the TTL; returns how many went."""
    ttl_h = config.TIER_LEDGER_TTL_H if ttl_h is None else ttl_h
    cutoff = (datetime.datetime.now() - datetime.timedelta(hours=ttl_h)).isoformat(timespec="seconds")
    try:
        with _conn() as conn:
            return conn.execute("DELETE FROM tier_calls WHERE at < ?", (cutoff,)).rowcount
    except sqlite3.Error:
        return 0


def _maybe_gc():
    now = time.time()
    if now - _last_gc[0] >= _GC_EVERY_S:
        _last_gc[0] = now
        gc()


def last_id():
    """Newest row id (0 when empty) — a bookmark for `spent_since`."""
    try:
        with _conn() as conn:
            return conn.execute("SELECT COALESCE(MAX(id), 0) FROM tier_calls").fetchone()[0]
    except sqlite3.Error:
        return 0


def spent_since(row_id):
    """(calls, usd) booked after the bookmark — how `bench.py` prices one case."""
    try:
        with _conn() as conn:
            n, usd = conn.execute("SELECT COUNT(*), COALESCE(SUM(cost_usd), 0) FROM tier_calls "
                                  "WHERE id > ?", (row_id,)).fetchone()
        return n, usd
    except sqlite3.Error:
        return 0, 0.0


def since(row_id):
    """Rows booked after the bookmark (oldest first): how `bench.py` splits a case's calls into the
    ones the candidate served and the ones a Claude fallback answered."""
    try:
        with _conn() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM tier_calls WHERE id > ? ORDER BY id", (row_id,)).fetchall()]
    except sqlite3.Error:
        return []
