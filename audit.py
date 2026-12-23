"""The audit trail: Otto's immutable run record, plus every engine-owned table's schema.

Extracted from engine.py (which re-exports everything here — callers and tests keep using
engine.X). Two tables it owns outright: `audit` (operational metadata — model, duration, cost,
outcome) and `audit_content` (full request/result text, kept separate so the Audit tab and the
compliance trail aren't dominated by chat-shaped content, correlated by workflow id + `at`/
`attempt`). It also owns _schema/_conn for the shared WAL-mode SQLite db (issue #103) that the
memory/solutions/behaviors stores (still in engine.py) share.
"""
import contextlib
import datetime
import json
import math
import os
import re
import sqlite3

import config
import facade
import gateway
import ledger
import policy
import privacy
import registry
import storage
import workstreams
from ui import trace


_eng = facade.eng   # the ONE implementation (see facade.py)


def audit_repo_changes(wid, request, changed):
    """Audit in-place edits a non-repo-mode run made to a registered repo's LIVE checkout — the
    unsafe path that isolated workspaces are meant to replace (issue #59). Written as a normal
    audit row (so the Audit tab renders it) flagged with `in_place`/`repos`."""
    if not changed:
        return
    os.makedirs(config.DATA_DIR, exist_ok=True)
    names = ", ".join(c["name"] for c in changed)
    summary = ("In-place edit detected — this run modified live checkout(s) OUTSIDE an isolated "
               f"workspace: {names}. Select the repo in the composer to run in a clone + PR instead.")
    at = datetime.datetime.now().isoformat(timespec="seconds")
    entry = {
        "at": at, "workflow": wid,
        "capability": "guard:in-place-edit", "risk": "write", "outcome": "ran",
        "cost_usd": 0, "in_place": True, "repos": [c["name"] for c in changed],
    }
    _append_audit(entry)
    _append_content(wid, at, request=request, result=summary, detail=changed)
    trace("GUARD", f"in-place repo edit flagged: {names}")


def audit_mcp_change(action, name, entry=None, actor="admin", detail=None):
    """Audit a change to the MCP server registry: `add`, `edit`, `activate` or `remove` — or
    `safe-tools`, a change to which tools skip the gate (issue #193), described by `detail`.

    Registering a command and running it are two separate acts (policy.add_mcp_def), and this is
    the durable record of both — it is the only place the exact command line that became runnable
    is written down. Config changes have no run behind them, so the row mints a wid the documented
    way (engine._next_wid) rather than inventing an id scheme."""
    os.makedirs(config.DATA_DIR, exist_ok=True)
    cmdline = policy.mcp_command_line(entry) if entry else ""
    # Environment variable NAMES, never values. What became runnable is the argv AND the env
    # it is handed — a def can carry a credential or override PATH — but this trail is
    # immutable, so a literal secret written here could never be taken back out.
    env_keys = policy.mcp_env_keys(entry) if entry else []
    env_note = (" env: " + ", ".join(env_keys)) if env_keys else ""
    at = datetime.datetime.now().isoformat(timespec="seconds")
    wid = _eng()._next_wid()
    entry_row = {
        "at": at, "workflow": wid, "capability": f"{actor}:mcp-{action}",
        "risk": "write", "outcome": "ran", "cost_usd": 0,
        "mcp": {"action": action, "name": name, "command": cmdline, "env": env_keys},
    }
    if detail:
        entry_row["mcp"]["detail"] = detail
    _append_audit(entry_row)
    _append_content(wid, at, request=f"MCP server {action}: {name}",
                    result=(detail or (f"`{cmdline}`{env_note}" if cmdline
                                       else f"removed `{name}`")))
    trace("MCP", f"{action} {name}" + (f" -> {cmdline}" if cmdline else ""))
    return wid


def _schema(conn):
    """Every engine-owned table in the shared db (issue #103). `CREATE … IF NOT EXISTS` on each
    connect, so there's no migration step to forget."""
    conn.execute("""CREATE TABLE IF NOT EXISTS audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        workflow TEXT NOT NULL,
        capability TEXT,
        verified INTEGER,
        data TEXT NOT NULL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_workflow ON audit(workflow)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_capability ON audit(capability)")
    # `needs_human` is a projection of data["needs_human"] into a column, purely so the reaper's
    # sweep can ask for the handful of rows it cares about instead of json.loads-ing the whole
    # trail every 15s. Added through ensure_columns because `CREATE TABLE IF NOT EXISTS` above
    # is a no-op on an existing db — a column declared there alone lands on fresh installs and
    # silently nowhere else (issue #57).
    if storage.ensure_columns(conn, "audit", {"needs_human": "INTEGER"}):
        # Backfill from the rows already in the trail. Without it the reaper's "already
        # surfaced" set reads as empty on every existing install and the first sweep after the
        # upgrade re-files runs a human has already seen. Best-effort: an ancient SQLite with no
        # JSON1 leaves the column NULL, which is the pre-#57 behaviour, not a broken one.
        try:
            conn.execute("UPDATE audit SET needs_human = 1 "
                         "WHERE json_extract(data, '$.needs_human') IS NOT NULL")
        except sqlite3.OperationalError:
            pass
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_needs_human "
                 "ON audit(needs_human) WHERE needs_human = 1")
    conn.execute("""CREATE TABLE IF NOT EXISTS audit_content (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        workflow TEXT NOT NULL,
        attempt INTEGER,
        data TEXT NOT NULL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_content_workflow ON audit_content(workflow)")
    # Learned facts. `namespace` NULL = the global store; a value = one project's namespace (what
    # used to be data/memory/<ns>.json). `data` keeps the whole original event dict so
    # /api/memory's {at, capability, request, facts[]} rows stay byte-identical.
    conn.execute("""CREATE TABLE IF NOT EXISTS memory (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        namespace TEXT,
        at TEXT,
        capability TEXT,
        data TEXT NOT NULL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_ns ON memory(namespace, id)")
    # Solved-task approaches and behaviour rules: flat closed-key records, so plain columns.
    # `seq` is insertion order — it drives "newest first" and the bounded-store trim.
    conn.execute("""CREATE TABLE IF NOT EXISTS solutions (
        id TEXT PRIMARY KEY,
        seq INTEGER NOT NULL,
        at TEXT,
        capability TEXT,
        request TEXT,
        approach TEXT
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS behaviors (
        id TEXT PRIMARY KEY,
        seq INTEGER NOT NULL,
        at TEXT,
        scope TEXT,
        rule TEXT
    )""")
    # Swarm-board cards for CLOSED runs (issue #13). The board's live source is Temporal
    # visibility, which DELETES a closed execution at the namespace retention TTL (24h on the dev
    # server) — so a finished card had a hard expiry no board-side paging could reach past. This
    # is the durable copy: the exact enriched card `server._board()` already built, keyed on the
    # workflow id, filed by CLOSE time (what the Finished column orders on) and pruned to
    # config.BOARD_RETENTION_H. Doubles as a CACHE — a closed run's result never changes, so a
    # card already archived under the same run_id is served from here instead of re-fetching the
    # workflow result on every 3.5s poll.
    conn.execute("""CREATE TABLE IF NOT EXISTS board_cards (
        wid TEXT PRIMARY KEY,
        run_id TEXT,
        closed_at TEXT NOT NULL,
        data TEXT NOT NULL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_board_cards_closed ON board_cards(closed_at)")
    ledger.schema(conn)


@contextlib.contextmanager
def _conn():
    conn = storage.sqlite_connect(_eng()._DB)
    try:
        _schema(conn)
        yield conn
    finally:
        conn.close()


def _audit_conn():
    conn = storage.sqlite_connect(_eng()._DB)
    _schema(conn)
    return conn


def iter_audit_entries():
    """Every audit entry, oldest first. `data` is the full original entry dict, so this yields
    the exact same shape callers have always gotten from the JSONL-backed version."""
    conn = _audit_conn()
    try:
        rows = conn.execute("SELECT data FROM audit ORDER BY id ASC").fetchall()
    finally:
        conn.close()
    for row in rows:
        yield json.loads(row["data"])


def iter_content_entries():
    """Every audit-content entry (full request/result text), oldest first."""
    conn = _audit_conn()
    try:
        rows = conn.execute("SELECT data FROM audit_content ORDER BY id ASC").fetchall()
    finally:
        conn.close()
    for row in rows:
        yield json.loads(row["data"])


def _rows_for(table, wid):
    """One run's rows from `table`, oldest first, via the `workflow` index.

    Both indexes have existed since the SQLite move and NO reader used them: every per-run
    lookup scanned the whole trail and `json.loads`-ed each row, several of them on the board's
    15s poll (issue #57). Same yielded shape as the full iterators, so a caller swaps one line."""
    if not wid:
        return []
    conn = _audit_conn()
    try:
        rows = conn.execute(
            f"SELECT data FROM {table} WHERE workflow = ? ORDER BY id ASC", (wid,)).fetchall()
    finally:
        conn.close()
    return [json.loads(r["data"]) for r in rows]


def audit_entries_for(wid):
    """This run's audit (metadata) rows, oldest first."""
    return _rows_for("audit", wid)


def content_entries_for(wid):
    """This run's audit-content (request/result text) rows, oldest first."""
    return _rows_for("audit_content", wid)


def wids_under(prefix):
    """Every audited run id that is `prefix` or starts with `prefix-`, via the workflow index."""
    conn = _audit_conn()
    try:
        return [r[0] for r in conn.execute(
            "SELECT DISTINCT workflow FROM audit WHERE workflow = ? OR "
            "(workflow > ? AND workflow < ?)", (prefix, prefix + "-", prefix + "."))]
    finally:
        conn.close()


def run_tallies(wids, conn=None):
    """`{runs, appr, cost}` over these runs, DERIVED from the trail — a chat's footer counters.

    A run owns its own rows plus its suffixed ones (`-d1`, `-s2`, `-rev1`…), each attributed to
    the LONGEST linked wid prefixing it, so a linked `-r1` generation is never counted twice.
    `appr` = runs that passed a GATE and then ran."""
    linked = sorted({w for w in wids if w})
    owned = {}
    own = conn or _audit_conn()
    try:
        for w in linked:
            # '-' < '.', so this range is "starts with w-" and still uses the workflow index.
            for r in own.execute("SELECT id, workflow, data FROM audit WHERE workflow = ? OR "
                                 "(workflow > ? AND workflow < ?)", (w, w + "-", w + ".")):
                owned.setdefault(r["id"], (r["workflow"], json.loads(r["data"])))
    finally:
        if conn is None:
            own.close()
    runs = {}
    for wf, e in owned.values():
        root = max((w for w in linked if wf == w or wf.startswith(w + "-")), key=len)
        runs.setdefault(root, []).append(e)
    cost = sum(float(e.get("cost_usd") or 0) for es in runs.values() for e in es)
    appr = sum(1 for es in runs.values()
               if any("GATE" in (e.get("times") or {}) for e in es)
               and any(e.get("outcome") == "ran" for e in es))
    return {"runs": len(runs), "appr": appr, "cost": round(cost, 6)}


def needs_human_wids():
    """Every workflow id that recorded a needs-human row — the reaper's "already surfaced" set.

    Read off the `needs_human` column, so the sweep touches those rows only instead of decoding
    the entire trail on every schedule fire."""
    conn = _audit_conn()
    try:
        rows = conn.execute(
            "SELECT DISTINCT workflow FROM audit WHERE needs_human = 1").fetchall()
    finally:
        conn.close()
    return {r["workflow"] for r in rows}


def needs_human_reasons():
    """{wid: {reason, …}} over the needs-human rows — lets the reaper tell its OWN earlier
    `stuck_timeout` row from an unrelated one. Decoded in Python: no JSON1 dependency."""
    conn = _audit_conn()
    try:
        rows = conn.execute(
            "SELECT workflow, data FROM audit WHERE needs_human = 1").fetchall()
    finally:
        conn.close()
    out = {}
    for r in rows:
        try:
            reason = json.loads(r["data"]).get("reason")
        except (ValueError, AttributeError):
            reason = None
        out.setdefault(r["workflow"], set()).add(reason)
    return out


def archive_board_cards(cards):
    """Persist the Swarm-board cards of CLOSED runs so they outlive Temporal (issue #13).

    The board's live list comes from Temporal visibility, which deletes a closed execution once
    the namespace retention TTL expires — 24h on `temporal server start-dev`. Before this, that
    was a hard wall: a finished card simply stopped being returned and the completed work vanished
    from the board with nothing recording that it had ever been there. Each card is stored exactly
    as `server._board()` enriched it, so a card served from here is indistinguishable from a live
    one; `closed_at` is the run's own close time, which is what the Finished column orders on.

    Upsert per card (read-modify-write of one row), hence `storage.tx`: server.py polls this from
    several threads and a `BEGIN DEFERRED` writer can lose the race silently."""
    rows = [(c.get("id"), c.get("run_id"), c.get("end") or c.get("start") or "", json.dumps(c))
            for c in cards if c.get("id")]
    if not rows:
        return 0
    with _conn() as conn, storage.tx(conn):
        conn.executemany(
            "INSERT INTO board_cards (wid, run_id, closed_at, data) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(wid) DO UPDATE SET run_id=excluded.run_id, "
            "closed_at=excluded.closed_at, data=excluded.data", rows)
    return len(rows)


def archived_board_cards(since=None, limit=None):
    """Archived cards, newest close first. `since` is an ISO timestamp floor (the retention
    window); `limit` bounds the payload. Returns the card dicts as they were archived — a row
    whose JSON is unreadable is skipped rather than taking the whole board down with it."""
    sql = "SELECT wid, run_id, data FROM board_cards"
    args = []
    if since:
        sql += " WHERE closed_at >= ?"
        args.append(since)
    sql += " ORDER BY closed_at DESC"
    if limit:
        sql += " LIMIT ?"
        args.append(int(limit))
    with _conn() as conn:
        rows = conn.execute(sql, args).fetchall()
    out = []
    for row in rows:
        try:
            card = json.loads(row["data"])
        except (TypeError, ValueError):
            continue
        if isinstance(card, dict) and card.get("id"):
            out.append(card)
    return out


def prune_board_cards(before):
    """Drop archived cards that closed before `before` (ISO). The archive is a VIEW cache, not
    the audit trail — the immutable record of those runs is untouched, and a card past the
    retention window is exactly what the operator asked not to see any more."""
    if not before:
        return 0
    with _conn() as conn, storage.tx(conn):
        cur = conn.execute("DELETE FROM board_cards WHERE closed_at < ?", (before,))
        return cur.rowcount or 0


# A post-PR ROUND's own workflow id (`wf_postpr._LOOPS` mints "<run>-rev<N>" and "<run>-qa<N>";
# kept in step with the specs by `test_repo.PostPrLoopSpecTests`). Those rounds carry a judge_review/judge_qa verdict on THE
# PR, not a verify verdict on the capability that produced the review — see the `source` note at
# both call sites. Rows written before those loops stamped `verdict_source` have no field to
# read, and this is the correlate that survives in the trail: the same trick as `killed` below,
# and the same rule — retroactive only where the evidence is on the row itself.
# Their FIX rounds ("-revfix<N>", "-fix<N>") deliberately aren't here: they record `verdict:
# None`, so they never reach a verdict filter at all.
_POST_PR_WID = re.compile(r"-(rev|qa)\d+$")


def killed_attempts(entries):
    """The (workflow, attempt) pairs a supervisor KILLED, from their own outcome rows."""
    return {(e["workflow"], e.get("attempt")) for e in entries
            if e.get("outcome") == "supervisor_kill" and e.get("workflow")}


def by_judge(r, killed):
    """True when this attempt's verdict came from the VERIFIER — the one denominator every
    reliability figure is over.

    Module-level, and the ONLY copy: `scorecard` and `stage_timings` both claim to share it (on
    screen, in the docstrings and in `.claude/rules/memory-privacy.md`), and a second
    `verified is not None` spelling made that claim false — measured on the live trail, 634 runs
    against scorecard's 547, 68 of the difference post-PR rounds.

    A row written before `verdict_source` existed carries none: assume judge (that WAS the only
    verdict recorded, so history does not silently re-rate itself) unless the trail shows a
    supervisor kill for the same attempt, or the workflow id shows it was a post-PR round."""
    src = r.get("verdict_source")
    if src:
        return src == "judge"
    if _POST_PR_WID.search(r.get("workflow") or ""):
        return False
    return (r.get("workflow"), r.get("attempt")) not in killed


def scorecard(entries):
    """Per-capability reliability aggregates from the audit trail (issue #102) — the evidence
    base for the "cheapest capable model per unit of work" north star and for judging whether a
    local execution model is good enough for a given cap. Groups attempt rows (rows carrying an
    `attempt`) by workflow into RUNS, then rolls runs up per capability: verify pass rate,
    average attempts-to-pass, escalation rate, how often the chosen exec model fell back, and
    per-run cost/token averages. Runs with no verify verdict at all (pure resume/continuation)
    are excluded from the RELIABILITY aggregates — they aren't fresh judged tasks — but they DO
    count in `used`, which answers the plain "how many times has this capability run" and is the
    only figure that exists for a cap whose runs were all resumes. Pure over an iterable so it's
    unit-testable against a fixture trail; keyed on the audit `kind:name` with the bare `name`
    for UI join.

    Only a JUDGE verdict counts toward reliability. A supervisor kill and a harness death are
    both recorded as `verified=False` because the ladder needs a failed-attempt verdict to steer
    on (`judging.error_verdict`), but neither is evidence about the capability — one is Otto
    stopping the run, the other is a timeout. Counting them collapsed three different things into
    one number: measured over the trail, 98 of 291 recorded verify failures had no judge behind
    them, inflating every cap's fail rate — the very number you would tune the judge against."""
    runs, accepted_wids, killed = {}, set(), set()
    for e in entries:
        # A human-override row carries no `attempt` (it isn't an execution) — collect it before
        # the attempt filter drops it, so a failed run a human ACCEPTED can be told apart from
        # one the capability genuinely got wrong.
        if e.get("outcome") == "human_accepted" and e.get("workflow"):
            accepted_wids.add(e["workflow"])
        # Same trick for a supervisor kill, which writes its own outcome row alongside the attempt
        # row. This is what makes the correction retroactive: rows written before `verdict_source`
        # existed carry no source, but their kill row is right there in the trail (43 of the 44
        # historical kills correlate on workflow+attempt). A historical HARNESS death has no such
        # marker and stays miscounted — only `verdict_source` fixes those, going forward.
        if e.get("outcome") == "supervisor_kill" and e.get("workflow"):
            killed.add((e["workflow"], e.get("attempt")))
        if e.get("attempt") is None or not e.get("capability"):
            continue
        runs.setdefault((e["capability"], e.get("workflow")), []).append(e)
    per_cap = {}

    def _agg(cap):
        return per_cap.setdefault(cap, {
            "capability": cap, "name": cap.split(":", 1)[-1], "used": 0, "runs": 0, "passed": 0,
            "escalated": 0, "fell_back": 0, "attempts_sum": 0, "atp_sum": 0, "atp_n": 0,
            "cost_sum": 0.0, "tokens_sum": 0, "models": {}, "recent": [], "last_at": "",
            "accepted": 0})
    # `used` counts every distinct run, judged or not — so a cap that only ever gets resumed still
    # gets a card (with zero reliability figures) instead of vanishing from the table entirely.
    for (cap, _wid), rows in runs.items():
        agg = _agg(cap)
        agg["used"] += 1
        agg["last_at"] = max(agg["last_at"], max((r.get("at") or "") for r in rows))

    for (cap, wid), rows in runs.items():
        rows.sort(key=lambda r: r.get("attempt") or 0)
        judged = [r for r in rows if r.get("verified") is not None and by_judge(r, killed)]
        if not judged:
            continue
        agg = _agg(cap)
        agg["runs"] += 1
        run_attempts = max((r.get("attempt") or 0) for r in rows)
        agg["attempts_sum"] += run_attempts
        passed = any(r.get("verified") is True for r in judged)
        # A run the judges failed and a human then accepted: the JUDGE was wrong, not the cap.
        accepted = not passed and wid in accepted_wids
        if accepted:
            agg["accepted"] += 1
        if passed:
            agg["passed"] += 1
            agg["atp_sum"] += next(r["attempt"] for r in rows if r.get("verified") is True)
            agg["atp_n"] += 1
        first_model, last_model = rows[0].get("model"), rows[-1].get("model")
        if first_model and last_model and first_model != last_model:
            agg["escalated"] += 1
        if any(r.get("fallback_from") for r in rows):
            agg["fell_back"] += 1
        if first_model:
            agg["models"][first_model] = agg["models"].get(first_model, 0) + 1
        run_cost = sum((r.get("cost_usd") or 0) for r in rows)
        run_tok = sum(((r.get("tokens") or {}).get("output") or 0) for r in rows)
        agg["cost_sum"] += run_cost
        agg["tokens_sum"] += run_tok
        at = max((r.get("at") or "") for r in rows)
        agg["recent"].append({"at": at, "cost_usd": round(run_cost, 4), "tokens": run_tok,
                              "attempts": run_attempts, "passed": passed, "model": last_model,
                              "accepted": accepted})
    out = []
    for agg in per_cap.values():
        n = agg["runs"]
        # A used-but-never-judged cap keeps `used` and leaves every reliability figure empty —
        # a 0% pass rate would read as "this capability fails", not "nothing judged it".
        out.append({
            "capability": agg["capability"], "name": agg["name"], "used": agg["used"], "runs": n,
            "pass_rate": round(agg["passed"] / n, 3) if n else None,
            # Runs the judges failed but a human accepted — a low pass_rate with a high
            # false_fails is a JUDGE problem (verify prompt / supervisor), not a cap problem.
            "accepted": agg["accepted"],
            "false_fails": round(agg["accepted"] / (n - agg["passed"]), 3)
                           if n > agg["passed"] else 0.0,
            "avg_attempts": round(agg["attempts_sum"] / n, 2) if n else None,
            "avg_attempts_to_pass": round(agg["atp_sum"] / agg["atp_n"], 2) if agg["atp_n"] else None,
            "escalation_rate": round(agg["escalated"] / n, 3) if n else None,
            "fallback_rate": round(agg["fell_back"] / n, 3) if n else None,
            "avg_cost_usd": round(agg["cost_sum"] / n, 4) if n else None,
            "avg_output_tokens": int(agg["tokens_sum"] / n) if n else None,
            "models": agg["models"], "last_at": agg["last_at"],
            "recent": sorted(agg["recent"], key=lambda r: r["at"])[-12:]})
    out.sort(key=lambda c: (c["used"], c["runs"]), reverse=True)
    return out


# The pipeline's stages in the order a run passes through them — the display order for the
# aggregate below and for the run-detail drawer. A stage the trail holds but this list doesn't
# is still reported, appended after these, so adding an `_enter` label never silently drops it.
STAGE_ORDER = ("DECOMPOSE", "ROUTER", "CLARIFY", "PLAN", "GATE", "RUN", "PR", "REVIEW", "QA",
               "MERGE", "DELIVER")


def run_times(rows):
    """Merge one run's per-stage timings out of its audit rows: `{stage: {start, dur}}`.

    A run writes several rows and `_times` only ever grows, so the map is merged rather than
    taken from any single row — per stage the last CLOSED span wins, falling back to an open one
    so a stage that never finished is still visible as started. Pure; `rows` is one workflow's
    entries in trail order."""
    merged = {}
    for r in rows:
        for stage, t in (r.get("times") or {}).items():
            if not isinstance(t, dict):
                continue
            prev = merged.get(stage)
            if prev is None or (t.get("dur") is not None):
                merged[stage] = t
    return merged


def stage_timings(entries):
    """Median/p90 wall time per pipeline stage over JUDGED runs — "where does Otto's time go".

    The counterpart to `scorecard`: same trail, the SAME `by_judge` predicate (not a second
    `verified is not None` spelling of it — that counted post-PR rounds and supervisor kills),
    rolled up by STAGE instead of by capability. The PREDICATE is shared, not the unit: a run
    carrying two capabilities is two rows to `scorecard` and one pipeline to this. This
    is the number #126 has to be measured against; nothing recorded it before issue #129, so the
    question could only ever be answered from `duration_s` — the attempt, not the run around it.

    COVERAGE IS PER STAGE, and deliberately not summed into a share of the whole. Every attempt
    row is written from INSIDE the RUN span and before `_enter("PR"/"REVIEW"/"QA"/"DELIVER")`,
    so on a clean run RUN arrives open and the stages after it are ABSENT — not open, absent.
    Only a run that writes a terminal row (needs-human, from DELIVER) closes them. A proportion
    across stages would therefore divide by a different stage set per run and report PLAN at 88%
    of a total that never contained RUN; `runs` per stage is the honest reading instead.

    Pure over an iterable of audit entries, like `scorecard`, so it is testable against a
    fixture trail."""
    killed = killed_attempts(entries)
    by_wid, judged = {}, set()
    for e in entries:
        wid = e.get("workflow")
        if not wid:
            continue
        by_wid.setdefault(wid, []).append(e)
        if (e.get("attempt") is not None and e.get("verified") is not None
                and by_judge(e, killed)):
            judged.add(wid)
    per_stage, runs = {}, 0
    for wid in judged:
        merged = run_times(by_wid[wid])
        if not merged:
            continue
        runs += 1
        for stage, t in merged.items():
            agg = per_stage.setdefault(stage, {"durs": [], "open": 0})
            if t.get("dur") is None:
                agg["open"] += 1
            else:
                agg["durs"].append(t["dur"])

    def _pct(vals, q):
        # Nearest-rank on a sorted copy: index ceil(q*n)-1. Small n by design, so no
        # interpolation games — the p90 of 5 samples is the 5th. `int(q*n)` (the obvious
        # spelling) is off by one at the median: it makes the p50 of two samples the LARGER,
        # under a column headed Median.
        if not vals:
            return None
        return vals[max(0, math.ceil(q * len(vals)) - 1)]

    out = []
    for stage, agg in per_stage.items():
        durs = sorted(agg["durs"])
        out.append({"stage": stage, "runs": len(durs), "open": agg["open"],
                    "p50_ms": _pct(durs, 0.5), "p90_ms": _pct(durs, 0.9)})
    order = {s: i for i, s in enumerate(STAGE_ORDER)}
    out.sort(key=lambda r: (order.get(r["stage"], len(order)), r["stage"]))
    return {"stages": out, "runs": runs}


# Anchored to the markers the workflow appends around a PR *this run itself* opened or pushed
# to — a bare URL mention is never matched, since a run's own report routinely cites an
# unrelated PR as context. ONE pattern, shared with workstreams (`workstreams.OWN_PR`).
_PR_URL_RE = workstreams.OWN_PR


def pr_url_from_run(wid):
    """The GitHub PR URL a completed run opened or pushed to itself, recovered from its stored
    result text (audit-content log), or None. Lets a resumed repo-mode chat re-provision on the
    EXACT branch that PR lives on when the branch wasn't recorded on the chat — an agent-managed
    cap (e.g. sre-minion) pushed its OWN branch, or the chat predates git_branch capture. Pure
    over the content log (no network); the caller resolves the URL to a branch. Returns the
    freshest URL for the wid (a later QA/fix round mentions the same PR last).

    Only matches a URL anchored to one of workflows.py's own "I opened/updated this PR" markers
    — never a bare URL mentioned in prose (issue: a read-only investigation citing an unrelated
    blocking PR as context was mistaken for "the PR this run opened", sending a follow-up's
    resume onto a different chat's branch entirely)."""
    if not wid:
        return None
    found = None
    for e in _eng().content_entries_for(wid):
        for m in _PR_URL_RE.finditer(str(e.get("result") or "")):
            found = m.group(1)
    return found


# Correlation keys: a wid or cap name mangled by a false-positive match would orphan the row.
_UNSCRUBBED = frozenset({"at", "workflow", "attempt", "capability"})


def _scrubbed(value, key=None):
    """`privacy.redact` over every string in an audit entry (issue #6) — the trail is immutable, so
    a pasted secret written here stays in plaintext for good. Walks values rather than redacting
    the dumped JSON, whose escaping (a PEM's `\\n`) would hide the shape from the patterns."""
    if key in _UNSCRUBBED:
        return value
    if isinstance(value, str):
        return privacy.redact(value)
    if isinstance(value, dict):
        return {k: _scrubbed(v, k) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrubbed(v) for v in value]
    return value


def _append_audit(entry):
    """Append one audit row — at most ONE per (workflow, attempt, outcome).

    The trail is immutable by design and `scorecard` sums attempts from rows, so a duplicate is
    not a cosmetic problem: it inflates a capability's attempt count forever. The activity that
    writes these is retried by Temporal, and anything that can kill it AFTER the commit (a worker
    death, a deadline that lands between the write and the ack) produces exactly that duplicate.
    Splitting memory distillation out of `record_attempt` removed the cause we measured; this is
    the property itself, held where the row is written rather than at one caller.

    Only ATTEMPT rows are keyed — terminal rows carry no `attempt`, and several legitimately
    repeat (a retried run records `ran` again under a new wid). Read-modify-write, so it takes
    `storage.tx`'s BEGIN IMMEDIATE: with BEGIN DEFERRED two writers both read "absent" and the
    loser fails its lock upgrade, which is how a write gets silently lost."""
    entry = _scrubbed(entry)
    verified = entry.get("verified")
    row = (entry["at"], entry["workflow"], entry.get("capability"),
           None if verified is None else int(bool(verified)),
           1 if entry.get("needs_human") else None, json.dumps(entry))
    ins = ("INSERT INTO audit (at, workflow, capability, verified, needs_human, data) "
           "VALUES (?, ?, ?, ?, ?, ?)")
    conn = _audit_conn()
    try:
        if entry.get("attempt") is None:
            conn.execute(ins, row)
            conn.commit()
            return
        with storage.tx(conn):
            dup = any(
                json.loads(r["data"]).get("attempt") == entry["attempt"]
                and json.loads(r["data"]).get("outcome") == entry.get("outcome")
                for r in conn.execute("SELECT data FROM audit WHERE workflow = ?",
                                      (entry["workflow"],)).fetchall())
            if not dup:
                conn.execute(ins, row)
    finally:
        conn.close()


def _append_content(wid, at, request=None, result=None, attempt=None, detail=None, critique=None):
    """Full request/result text for one audit row, correlated back to it by workflow id + `at`
    (+ `attempt` when there is one). Also carries the verify `critique` (LLM text — belongs here,
    not in the operational metadata log) so the run-detail view can show WHY an attempt failed.
    Skips the literal 'DENIED' placeholder (already conveyed by the audit row's outcome field)
    and writes nothing at all when there's no real content to keep."""
    entry = {"at": at, "workflow": wid}
    if attempt is not None:
        entry["attempt"] = attempt
    if request:
        entry["request"] = request
    if result and result != "DENIED":
        entry["result"] = str(result)[:50000]
    if detail is not None:
        entry["detail"] = detail
    if critique:
        entry["critique"] = str(critique)[:4000]
    if len(entry) <= 2:
        return
    entry = _scrubbed(entry)
    conn = _audit_conn()
    try:
        conn.execute(
            "INSERT INTO audit_content (at, workflow, attempt, data) VALUES (?, ?, ?, ?)",
            (entry["at"], entry["workflow"], attempt, json.dumps(entry)))
        conn.commit()
    finally:
        conn.close()


def _audit(wid, request, cap, result, cost, attempt=None, verified=None, tokens=None,
           model=None, repo=None, outcome=None, reason=None, needs_human=None, duration_s=None,
           backend=None, fallback_from=None, fallback_reason=None, fallback_detail=None,
           critique=None, times=None,
           verdict_source=None, verdict_model=None, fast_lane=None):
    at = datetime.datetime.now().isoformat(timespec="seconds")
    entry = {
        "at": at, "workflow": wid,
        "capability": f"{cap.kind}:{cap.name}", "risk": cap.risk,
        # Default outcome is ran/denied; a terminal record (failure, needs-human, budget) passes
        # an explicit outcome so the Needs-you dashboard can find runs that need attention.
        "outcome": outcome or ("denied" if result == "DENIED" else "ran"),
        "cost_usd": cost,
    }
    if reason:
        entry["reason"] = reason
    if needs_human is not None:
        entry["needs_human"] = bool(needs_human)
    # The repo an isolated-workspace run targeted (issue #59) — so the audit shows it.
    if repo:
        entry["repo"] = repo
    # A run that skipped the plan preview and the gate (issue #193) says so on EVERY row, with
    # the exact grant it held instead — the only record that no human looked at it, and why.
    if fast_lane is not None:
        entry["fast_lane"] = list(fast_lane)
    # Token usage is the real resource on a subscription; model lets the Audit tab
    # segment tokens by tier (so a cheap cap silently running on Opus stays visible).
    # Normalized to the CANONICAL model id (gateway.model_id): the Claude paths hand over an id
    # and every local path hands over the pool-entry LABEL, so left raw the column holds two
    # namespaces for one model and nothing downstream can group by it. `_audit` is the funnel
    # both loops and both backends already pass through, so it is the one place that can hold
    # the invariant. The label is kept beside it when it differs — it is what the operator
    # actually configured, and it is the join key for `fallback_from` and `record_health`.
    if model:
        entry["model"] = gateway.model_id(model)
        if entry["model"] != model:
            entry["model_entry"] = model
    # Which execution backend ran the attempt, and — when the CHOSEN model couldn't run —
    # what it fell back from and why (the Audit tab surfaces both; user-requested).
    if backend:
        entry["backend"] = backend
    if fallback_from:
        entry["fallback_from"] = fallback_from
        entry["fallback_reason"] = fallback_reason or ""
        # The wall's RAW text beside the summary: `fallback_reason` is one fixed string per
        # reason, so on its own the row cannot tell a 503 from a connection refusal (issue #26).
        if fallback_detail:
            entry["fallback_detail"] = fallback_detail
    if tokens:
        entry["tokens"] = tokens
    # How long the attempt actually took to run — the operational signal that matters more than
    # the chat-shaped output itself.
    if duration_s is not None:
        entry["duration_s"] = round(duration_s, 1)
    # Per-STAGE wall time for the run around this attempt (OttoWorkflow._times) — where the run
    # actually spent itself, not just how long the model took. Computed on every run since the
    # board's stage chip shipped and, until issue #129, thrown away with the Temporal execution
    # at the retention horizon; the audit trail is the only permanent record. Written through
    # `_audit` for the same reason `model` is normalized here: it is the funnel both ladders and
    # both backends pass through. A run writes several rows and the map only grows, so every
    # consumer merges per stage, last non-null `dur` winning (`stage_timings`).
    if times:
        entry["times"] = times
    if attempt is not None:
        entry["attempt"] = attempt
    if verified is not None:
        entry["verified"] = verified
        # WHO reached the verdict — "judge", or the supervisor/harness impostors a failed attempt
        # is dressed as so the ladder can steer on it. On the entry (not just audit_content, where
        # the critique lives) because `scorecard` reads audit rows only and must be able to tell
        # a judgement about the capability from a run that simply died.
        if verdict_source:
            entry["verdict_source"] = verdict_source
        # WHICH judge reached it. `model` on this row is the model that RAN the attempt; a
        # verdict is a second model's opinion of it, and the trail recorded no way to tell them
        # apart. Without this a false_fail cannot be attributed — a bad judge model and a bad
        # capability leave identical rows.
        # Same normalization as `model` above, and the whole reason it matters: the verify
        # judge's model arrives from `gateway.last()`, which stores the LABEL, so a judge and an
        # executor on the identical model recorded two different strings and false_fails could
        # not be split by judge after all.
        if verdict_model:
            entry["verdict_model"] = gateway.model_id(verdict_model)
    _append_audit(entry)
    _append_content(wid, at, request=request, result=result, attempt=attempt, critique=critique)


def accept_run(wid, request, cap, result="", repo=None):
    """Record a human ACCEPTING a run the automated judges failed (Needs-you → Judge was wrong).

    This is the only label Otto can't produce for itself, and until it existed the click was
    indistinguishable from "seen it, nothing to do". Two consumers: `scorecard` separates a
    capability that failed from a JUDGE that failed (see `false_fails` there), and the run's
    approach joins `solutions` — a human-accepted result is a stronger signal than a verify pass,
    which is the only thing that store took before. `cap` follows record_terminal's contract (a
    `kind:name` string / dict / None) since the caller recovers it from the audit trail, not the
    registry. The audit row is the part that must land: distilling the solution is a memory-tier
    LLM call and is best-effort, so a dead gateway can't lose the acceptance."""
    if isinstance(cap, dict):
        capname, risk = f"{cap.get('kind','?')}:{cap.get('name','?')}", cap.get("risk", "?")
    elif isinstance(cap, str):
        capname, risk = cap, "?"
    else:
        capname, risk = "?:?", "?"
    at = datetime.datetime.now().isoformat(timespec="seconds")
    entry = {"at": at, "workflow": wid, "capability": capname, "risk": risk,
             "outcome": "human_accepted", "cost_usd": 0}
    if repo:
        entry["repo"] = repo
    _append_audit(entry)
    _append_content(wid, at, request=request, result=result)
    trace("ACCEPT", f"{wid} accepted by a human over the automated verdict")
    kind, _, name = capname.partition(":")
    shim = registry.Capability(kind or "?", name or capname, "")
    shim.risk = risk
    try:
        eng = _eng()
        eng._remember_solution(shim, request, eng._extract_solution(request, shim, result))
    except Exception as e:  # noqa: BLE001 - the acceptance is recorded either way
        trace("ACCEPT", f"{wid} solution not distilled: {str(e)[:120]}")
    return {"ok": True}


def record_terminal(wid, request, cap, reason, detail="", repo=None, times=None):
    """Write a durable terminal audit row for a run that ended needing a human — a FAILED/dead
    workflow, verify-exhaustion, a QA fail/inconclusive, a budget stop, or a failed delivery.

    This is the ONE durable signal for those states: a closed-failed Temporal workflow can't be
    queried, so the audit log (which the Needs-you dashboard reads) is where 'this needs you'
    lives. `cap` may be a name string, a `{kind,name,risk}` dict, or None (a failure before
    routing) — so this builds the row directly rather than requiring a full Cap object."""
    os.makedirs(config.DATA_DIR, exist_ok=True)
    if isinstance(cap, dict):
        capname = f"{cap.get('kind','?')}:{cap.get('name','?')}"
        risk = cap.get("risk", "?")
    elif isinstance(cap, str):
        capname, risk = cap, "?"
    else:
        capname, risk = "?:?", "?"
    at = datetime.datetime.now().isoformat(timespec="seconds")
    entry = {
        "at": at, "workflow": wid, "capability": capname, "risk": risk,
        "outcome": "needs_human", "reason": reason, "needs_human": True,
        "cost_usd": 0,
    }
    if repo:
        entry["repo"] = repo
    # The RICHEST timing snapshot a needs-human run produces: written from the DELIVER stage, so
    # unlike the attempt rows (audited from inside RUN) it carries RUN/REVIEW/QA closed.
    if times:
        entry["times"] = times
    _append_audit(entry)
    _append_content(wid, at, request=request, result=detail)
    why = " ".join(privacy.redact(str(detail or "")).split())[:200]
    trace("TERMINAL", f"{wid} needs-human: {reason}{' — ' + why if why else ''}")


def run_origin(wid):
    """The request text + capability + repo that started a workflow, recovered from the audit
    trail. A Needs-you card only carries the OUTCOME (result/verified/needs_human) — not what
    kicked the run off — so retrying (or writing a terminal row for) it means reconstructing the
    original ask. The capability/repo live in the `audit` table; the request text lives in
    `audit_content` (the audit table stays pure operational metadata — see _append_content).

    Also returns `reached_run`: whether any attempt under this wid actually ran (outcome "ran",
    _audit's default, never a fast-lane row) — proof the run passed its approval gate (or never needed one), as opposed
    to dying during routing/clarify/planning or being declined. A retry can only skip straight
    back to execution when this is True; there is nothing to reuse otherwise.

    The ONE implementation — server._run_origin and the reaper's general sweep both read this."""
    capname, repo, reached_run = None, None, False
    for e in _eng().audit_entries_for(wid):
        if e.get("capability"):
            capname = e["capability"]
        if e.get("repo"):
            repo = e["repo"]
        # A FAST-LANE attempt ran without a gate (issue #193): re-running it pre-authorized would
        # hand the retry the FULL write toolset nobody ever approved, so it does not count.
        if e.get("outcome") == "ran" and e.get("fast_lane") is None:
            reached_run = True
    request = None
    for e in _eng().content_entries_for(wid):
        if e.get("request"):
            request = e["request"]
    return request, capname, repo, reached_run


def record_skip(request, cap, reason="DENIED", wid=None):
    """Audit a run that was declined / skipped (no execution).

    `wid` is the run's REAL workflow id. Minting a fresh one here (the old unconditional
    behaviour) filed every denial under an orphan `wf-<hex>-NNNN`, so the row correlated with
    nothing: not the plan preview the human was reading when they declined, not the chat, not
    the board card, not `/api/run/detail`. Seven real declines sat in the trail that way, and
    the previewed runs they belonged to read as silently abandoned. The mint stays as the
    fallback for a caller with no workflow of its own."""
    _audit(wid or _eng()._next_wid(), request, cap, reason, 0)
