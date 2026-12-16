"""Persisted chat history — past conversations the user can reopen and continue.

Stored in `data/otto.db` (issue #103) as two tables: `chats` (one row per thread) and
`messages` (one row per turn, ordered by `seq`). This is UI-convenience state (a chat app's
sidebar), distinct from **audit** (the forensic trail) and **memory** (distilled facts). It
records what was said on screen so you can scroll back to and resume an earlier thread
(`session_id` + `cap` drive the `/api/continue` resume).

Why tables and not one JSON blob: this is the largest store, and it used to be rewritten
WHOLESALE on every save — so rendering the sidebar (`list_summaries`, which needs only a
message COUNT) loaded every message body of every thread, and one appended turn rewrote the
entire file. Now the count is a SQL aggregate and a turn touches one row.

The record shape callers see is unchanged: `{id, title, created, updated, session_id, run_id,
cap, repo, git_run_id, labels, pinned, stats, messages:[{role, text, ts, pending?}]}`.
"""
import contextlib
import datetime
import json
import re

import attachments
import config
import storage
import workstreams

_DB = config.DB_PATH
MAX_CHATS = 100        # keep the most-recent N UNPINNED chats; older ones are dropped
# Threads an ingress opens are trimmed apart from a person's own: a job, event or Slack trigger
# opens one per run, so a shared cap let a 15-minute cron evict every conversation the operator
# had in about a day. A web chat carries no label (a retry reattaching to one carries "retry"),
# so ANY other label marks an ingress thread — no allowlist for the next ingress to miss.
MAX_RUN_CHATS = 50
HUMAN_LABELS = {"retry"}
# A job's threads are pooled per JOB (its title is the runbook name), so one busy cron cannot
# evict another job's history; every other ingress is pooled per label.
_PER_TITLE = {"scheduled-job", "runbook"}


def _pool(labels, title, workstream=None):
    """None for a person's chat, else the key of the ingress pool it is trimmed in. A filed chat
    is trimmed with its workstream's peers: an ingress pool would evict the history a workstream
    exists to keep, and a person's pool would lose a slot to every run it groups."""
    ingress = [x for x in (labels or []) if x not in HUMAN_LABELS]
    if workstream:
        # Per ORIGIN: a shared pool let one busy ingress evict every other workstream's history.
        return ("workstream", ingress[0] if ingress else "")
    if not ingress:
        return None
    return (ingress[0], title if ingress[0] in _PER_TITLE else "")
MAX_WORKSTREAM_CHATS = 300
MAX_MESSAGES = 400     # per-chat safety cap


def _schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS chats (
        id TEXT PRIMARY KEY,
        seq INTEGER NOT NULL,
        title TEXT,
        created TEXT,
        updated TEXT,
        session_id TEXT,
        run_id TEXT,
        origin_run_id TEXT,
        repo TEXT,
        git_run_id TEXT,
        pinned INTEGER NOT NULL DEFAULT 0,
        cap TEXT,
        labels TEXT,
        stats TEXT
    )""")
    # Lightweight migration for a DB created before origin_run_id existed: CREATE TABLE IF NOT
    # EXISTS above is a no-op on an already-live table, so a fresh column needs its own ADD
    # COLUMN. Via storage.ensure_columns: the hand-rolled PRAGMA-then-ALTER raced, because
    # server.py and worker.py both connect at startup and both could see the column missing —
    # the loser then raised `duplicate column name` on an otherwise healthy install (issue #57).
    storage.ensure_columns(conn, "chats", {"origin_run_id": "TEXT", "workstream_id": "TEXT",
                                           "refs": "TEXT"})
    conn.execute("""CREATE TABLE IF NOT EXISTS workstreams (
        id TEXT PRIMARY KEY, title TEXT, refs TEXT, created TEXT, updated TEXT)""")
    # The sidebar's sort key, and the trim's "which are the oldest" question.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_chats_order ON chats(pinned, updated, seq)")
    conn.execute("""CREATE TABLE IF NOT EXISTS messages (
        chat_id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        role TEXT,
        text TEXT,
        ts TEXT,
        pending INTEGER NOT NULL DEFAULT 0,
        attachments TEXT,
        PRIMARY KEY (chat_id, seq)
    )""")
    storage.ensure_columns(conn, "messages", {"attachments": "TEXT"})
    # The sidebar's manual order. Its OWN table: _upsert_row is INSERT OR REPLACE, so a column
    # on `chats` is wiped by any save that doesn't carry it.
    conn.execute("CREATE TABLE IF NOT EXISTS chat_order (chat_id TEXT PRIMARY KEY, pos INTEGER NOT NULL)")
    # Which runs a chat holds — the footer counters are DERIVED from these (`stats`). Counted
    # in the browser they missed every run no tab watched: a daily job read 11 runs of 96.
    # Created WITH its backfill in one tx: created alone, a backfill that raised once never reran.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'chat_runs'").fetchone():
        with storage.tx(conn):
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'chat_runs'").fetchone():
                conn.execute("CREATE TABLE chat_runs (chat_id TEXT NOT NULL, wid TEXT NOT NULL, "
                             "PRIMARY KEY (chat_id, wid))")
                _backfill_runs(conn)


@contextlib.contextmanager
def _conn():
    conn = storage.sqlite_connect(_DB)
    try:
        _schema(conn)
        yield conn
    finally:
        conn.close()


def _now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def _decode(value):
    if value is None:
        return None
    try:
        return json.loads(value)
    except ValueError:
        return None


def _message(row):
    """Rebuild one message dict. `ts`/`pending` are omitted when unset rather than emitted as
    null/false, so a round-tripped message is byte-identical to what the writers produced."""
    m = {"role": row["role"], "text": row["text"]}
    if row["ts"] is not None:
        m["ts"] = row["ts"]
    if row["pending"]:
        m["pending"] = True
    if row["attachments"]:
        m["attachments"] = _decode(row["attachments"]) or []
    return m


def _messages(conn, cid):
    rows = conn.execute(
        "SELECT role, text, ts, pending, attachments FROM messages WHERE chat_id = ? ORDER BY seq", (cid,))
    return [_message(r) for r in rows]


def _chat(row, messages):
    return {
        "id": row["id"],
        "title": row["title"],
        "session_id": row["session_id"],
        "run_id": row["run_id"],
        "cap": _decode(row["cap"]),
        "repo": row["repo"],
        "git_run_id": row["git_run_id"],
        "labels": _decode(row["labels"]),
        "pinned": bool(row["pinned"]),
        "stats": _decode(row["stats"]),
        "workstream_id": row["workstream_id"] or None,
        "messages": messages,
        "created": row["created"],
        "updated": row["updated"],
    }


# A running chat that has a manual position: shown above it until the run ends.
_FLOATED = "(c.run_id IS NOT NULL AND c.run_id != '' AND o.pos IS NOT NULL)"


def _like(q):
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def list_summaries(q=None):
    """Lightweight list for the sidebar — no message bodies, newest first. The message count is
    a SQL aggregate, so this never reads a single message body. `q` keeps only the chats whose
    title, capability, workstream or any message holds it (case-insensitive substring)."""
    q = (q or "").strip()
    where, args = "", ()
    if q:
        where = ("WHERE c.title LIKE ?1 ESCAPE '\\' OR c.cap LIKE ?1 ESCAPE '\\' "
                 "OR w.title LIKE ?1 ESCAPE '\\' OR EXISTS (SELECT 1 FROM messages m "
                 "WHERE m.chat_id = c.id AND m.text LIKE ?1 ESCAPE '\\')")
        args = (_like(q),)
    with _conn() as conn:
        rows = conn.execute(f"""
            SELECT c.id, c.title, c.updated, c.cap, c.labels, c.run_id, c.pinned,
                   (SELECT COUNT(*) FROM messages m WHERE m.chat_id = c.id) AS n,
                   w.title AS ws_title, w.id AS ws_id, o.pos, {_FLOATED} AS floated
            FROM chats c LEFT JOIN workstreams w ON w.id = c.workstream_id
                 LEFT JOIN chat_order o ON o.chat_id = c.id
            {where}
            -- Pinned chats float to the top. Within each group: a RUNNING chat the manual order
            -- placed (it could sit behind "show more" with its spinner unseen), then a chat the
            -- order doesn't name (new since the last drag), newest first, then the dragged order.
            ORDER BY c.pinned DESC, floated DESC, (o.pos IS NULL) DESC, o.pos,
                     c.updated DESC, c.seq DESC
        """, args).fetchall()
    return [{"id": r["id"], "title": r["title"] or "", "updated": r["updated"],
             "messages": r["n"], "cap": (_decode(r["cap"]) or {}).get("name"),
             "labels": _decode(r["labels"]) or [], "run_id": r["run_id"],
             "pinned": bool(r["pinned"]), "manual": r["pos"] is not None, "pos": r["pos"],
             "floated": bool(r["floated"]),
             "workstream": {"id": r["ws_id"], "title": r["ws_title"]} if r["ws_id"] else None}
            for r in rows]


def get(cid):
    with _conn() as conn:
        row = conn.execute("SELECT * FROM chats WHERE id = ?", (cid,)).fetchone()
        if not row:
            return None
        return dict(_chat(row, _messages(conn, cid)), stats=stats(conn, cid))


def _has_audit(conn):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'audit_content'").fetchone())


def _backfill_runs(conn):
    """One-time link of chats that predate `chat_runs`: each user turn to the first unclaimed
    run whose audited request is that turn's text, at or after it. Best effort — a run that
    recorded no request (terminated early) stays unlinked."""
    import contracts
    if not _has_audit(conn):
        return
    by_req = {}
    for r in conn.execute("SELECT workflow, MIN(at) AS at, data FROM audit_content "
                          "WHERE data LIKE '%\"request\"%' GROUP BY workflow"):
        req = contracts.task_text(json.loads(r["data"]).get("request") or "")
        for framing in (contracts.DELEGATED_FRAMING, contracts.DELEGATED_FRAMING_WEB):
            req = req.removesuffix(framing)
        req = req.strip()
        if req:
            by_req.setdefault(req, []).append((_epoch(r["at"]), _root_wid(r["workflow"])))
    used, links = set(), []
    turns = conn.execute("SELECT chat_id, ts, text FROM messages WHERE role = 'user' AND ts IS NOT NULL")
    for cid, ts, text in sorted(((r[0], _epoch(r[1]), r[2]) for r in turns), key=lambda t: t[1]):
        hit = min(((at, w) for at, w in by_req.get((text or "").strip(), ())
                   if w not in used and at >= ts - 120), default=None)
        if hit:
            used.add(hit[1])
            links.append((cid, hit[1]))
    links += [(r["id"], w) for r in conn.execute("SELECT id, run_id, origin_run_id FROM chats")
              for w in (r["run_id"], r["origin_run_id"]) if w]
    conn.executemany("INSERT OR IGNORE INTO chat_runs (chat_id, wid) VALUES (?, ?)", links)


def _epoch(ts):
    """A stored stamp as epoch seconds: the browser writes UTC (`Z`), the server naive LOCAL."""
    try:
        d = datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return (d if d.tzinfo else d.astimezone()).timestamp()


_CHILD_SUFFIX = re.compile(r"-(?:s|d|rev|revfix|fix)\d+$")


def _root_wid(wid):
    """The run a child/revision row belongs to (`web-x-d1-s2` -> `web-x`); `-rN` is its own run."""
    while _CHILD_SUFFIX.search(wid):
        wid = _CHILD_SUFFIX.sub("", wid)
    return wid


def stats(conn, cid):
    """The chat's footer counters, derived from the trail over the runs it holds."""
    if not _has_audit(conn):
        return {"runs": 0, "appr": 0, "cost": 0}
    import audit
    wids = [r["wid"] for r in conn.execute("SELECT wid FROM chat_runs WHERE chat_id = ?", (cid,))]
    return audit.run_tallies(wids, conn=conn)


def _upsert_row(conn, cid, chat, *, keep_title=False, keep=()):
    """Merge one chat's ROW fields (everything but its messages) under the caller's open
    transaction. `keep` names extra fields whose None means "leave the stored value alone"
    (on top of the ones preserved unconditionally below); `keep_title` makes an existing
    title win over the supplied one, which is what the append_messages callers want —
    `title` is only ever a seed for a chat that doesn't exist yet."""
    prior = conn.execute("SELECT * FROM chats WHERE id = ?", (cid,)).fetchone()

    def kept(field):
        """A field the caller may omit to mean "leave as-is" (None = not supplied)."""
        supplied = chat.get(field)
        return supplied if supplied is not None else (prior[field] if prior else None)

    record = {
        "id": cid,
        "title": _title(chat, prior, keep_title),
        "session_id": kept("session_id") if "session_id" in keep else chat.get("session_id"),
        # In-flight Temporal workflow id for this chat (web runs only). Set while a turn is
        # running so a page reload / chat switch can reattach to the still-running workflow;
        # cleared when the turn finishes. Unattached chats and unattended runs leave it null.
        "run_id": kept("run_id") if "run_id" in keep else chat.get("run_id"),
        # The LAST non-null run_id this chat ever had — unlike run_id, never cleared. A
        # finished interactive web-* run has no server-side chat_key (the browser owns the
        # conversation), so once run_id resets to null at completion there was previously NO
        # way left to trace that workflow back to its chat — the Swarm board's Chat link
        # depends on find_by_run_origin() finding this after the fact (user-reported: some
        # finished board cards had no Chat button at all).
        "origin_run_id": chat.get("run_id") or kept("origin_run_id"),
        # Repo-mode git identity (issue #57 follow-up): `repo` is the registered repo this
        # chat's task targets; `git_run_id` is the ORIGINAL run's workflow id, whose workspace
        # path/branch name a later follow-up re-provisions on resume. Preserved across upserts
        # like `labels` — a chat turn that isn't repo-mode (or a direct-path resume, which
        # doesn't send them) must not clobber what an earlier turn established.
        "repo": kept("repo"),
        "git_run_id": kept("git_run_id"),
        # Labels (e.g. ["scheduled-job"]) tag a chat's provenance; preserved across upserts
        # unless the caller passes a new list.
        "labels": json.dumps(chat.get("labels") if chat.get("labels") is not None
                             else (_decode(prior["labels"]) if prior else None) or []),
        # Sidebar pin — preserved across upserts unless the caller passes it explicitly.
        "pinned": int(bool(chat.get("pinned")) if chat.get("pinned") is not None
                      else bool(prior["pinned"] if prior else False)),
        # Legacy column: the footer counters are derived (`stats`), never stored by a client.
        "stats": prior["stats"] if prior else None,
        "cap": json.dumps(chat["cap"]) if chat.get("cap") is not None
        else ((prior["cap"] if prior else None) if "cap" in keep else None),
        # INSERT OR REPLACE rewrites the whole row, so a column left out of `record` is WIPED:
        # both are owned by workstreams.attach/assign, never by a chat writer.
        "workstream_id": prior["workstream_id"] if prior else None,
        "refs": prior["refs"] if prior else None,
        "created": (prior["created"] if prior else None) or _now(),
        "updated": _now(),
        # Monotonic per-save counter: the deterministic tiebreaker for ordering and trimming
        # when several saves share one whole-second `updated` stamp.
        "seq": (conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM chats").fetchone()[0]),
    }
    cols = ", ".join(record)
    conn.execute(f"INSERT OR REPLACE INTO chats ({cols}) VALUES "
                 f"({', '.join(':' + c for c in record)})", record)
    # Every writer binding a run (browser setRun, start_run) passes here: the one place to link.
    conn.executemany("INSERT OR IGNORE INTO chat_runs (chat_id, wid) VALUES (?, ?)",
                     [(cid, w) for w in {record["run_id"], record["origin_run_id"]} if w])


def _title(chat, prior, keep_title):
    """The stored title. `keep_title` means an existing one wins — the appending writers pass
    `title=` only as a seed for a chat that does not exist yet, and must never rename a thread
    the user (or an earlier turn) already titled."""
    if keep_title and prior and prior["title"]:
        return prior["title"]
    return (chat.get("title") or "").strip()[:80] or "Untitled"


def _row_values(messages):
    return [(m.get("role"), m.get("text"), m.get("ts"), int(bool(m.get("pending"))),
             _attachment_refs(m.get("attachments")))
            for m in messages]


def _attachment_refs(atts):
    """The browser posts these back, so keep only the display fields of a well-formed id —
    never a path, which the chat has no use for and a client could make up."""
    refs = [{"id": a["id"], "name": str(a.get("name") or "")[:120], "type": str(a.get("type") or ""),
             "size": a.get("size") if isinstance(a.get("size"), int) else None}
            for a in atts or [] if isinstance(a, dict) and attachments.valid_id(a.get("id"))]
    return json.dumps(refs) if refs else None


def _trim_chats(conn):
    """Cap the store: keep the MAX_CHATS most-recent UNPINNED chats and drop the rest. A pin
    is the user saying "don't lose this", so a pinned chat is exempt from the cap and does
    not consume a slot — the trim ranks by recency alone, which is the sidebar's order
    within the unpinned group it is allowed to touch. Ingress threads (`_pool`) are
    capped in pools of their own, so they never evict a person's conversations or each other."""
    kept, stale = {}, []
    for r in conn.execute("SELECT id, title, labels, workstream_id FROM chats WHERE pinned = 0 "
                          "ORDER BY updated DESC, seq DESC"):
        pool = _pool(_decode(r["labels"]), r["title"], r["workstream_id"])
        cap = (MAX_CHATS if pool is None else
               MAX_WORKSTREAM_CHATS if pool[0] == "workstream" else MAX_RUN_CHATS)
        if kept.get(pool, 0) < cap:
            kept[pool] = kept.get(pool, 0) + 1
        else:
            stale.append(r["id"])
    if stale:
        marks = ", ".join("?" * len(stale))
        conn.execute(f"DELETE FROM messages WHERE chat_id IN ({marks})", stale)
        conn.execute(f"DELETE FROM chats WHERE id IN ({marks})", stale)
        workstreams.gc(conn)
        _gc_order(conn)


def _gc_order(conn):
    """Every path that deletes a chat calls this: ingress chat ids are deterministic, so a
    leftover row would hand a recreated chat the dead one's position — or its run tallies."""
    conn.execute("DELETE FROM chat_order WHERE chat_id NOT IN (SELECT id FROM chats)")
    conn.execute("DELETE FROM chat_runs WHERE chat_id NOT IN (SELECT id FROM chats)")


def _trim_messages(conn, cid):
    conn.execute("DELETE FROM messages WHERE chat_id = ? AND seq NOT IN "
                 "(SELECT seq FROM messages WHERE chat_id = ? ORDER BY seq DESC LIMIT ?)",
                 (cid, cid, MAX_MESSAGES))


def save(chat):
    """Upsert a chat by id, REPLACING its message list wholesale; returns the stored id (or
    None if no id given). Preserves the original `created`, stamps `updated`, trims messages,
    and caps total stored chats.

    Runs as ONE serialized transaction (storage.tx): the prior row is read and the new one
    written under the same write lock, so a concurrent save from the other process can't
    interleave and lose the fields this merge preserves.

    Wholesale replacement is right only for a caller that OWNS the full list — the browser,
    which holds the conversation in memory and posts it back. Anything appending a turn to a
    thread the other process may also be writing must use append_messages() instead."""
    cid = chat.get("id")
    if not cid:
        return None
    messages = (chat.get("messages") or [])[-MAX_MESSAGES:]
    with _conn() as conn, storage.tx(conn):
        _upsert_row(conn, cid, chat)
        conn.execute("DELETE FROM messages WHERE chat_id = ?", (cid,))
        conn.executemany(
            "INSERT INTO messages (chat_id, seq, role, text, ts, pending, attachments) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(cid, i) + v for i, v in enumerate(_row_values(messages))])
        workstreams.attach(conn, cid)
        _trim_chats(conn)
    return cid


def append_messages(cid, messages, *, fill_pending=False, keep=(), **fields):
    """Append turns to a chat WITHOUT reading its message list first — the whole point.

    The three run-recording writers used to `get()` the thread, append to the returned list
    and hand the result to `save()`, which deletes and rewrites every message. Those are two
    transactions on two connections, and server.py and worker.py both write the same chat id
    on a reattached thread: a browser turn landing in the gap was deleted by the worker's
    rewrite (issue #40). Here the row merge, the INSERT at `MAX(seq)+1` and both trims are one
    `storage.tx` critical section, so concurrent writers interleave turns instead of losing them.

    `fill_pending` fills start_run's `_PENDING` placeholder in place with the first message
    rather than appending it. `keep` and `**fields` go to _upsert_row (title is always
    kept — see _title). Returns the chat id, or None if none was given."""
    if not cid:
        return None
    with _conn() as conn, storage.tx(conn):
        _upsert_row(conn, cid, dict(fields, id=cid), keep_title=True, keep=keep)
        pending = messages
        if fill_pending and messages:
            # The NEWEST placeholder, not merely the trailing message: a turn appended by the
            # other process (the browser on a reattached thread) lands after it, and leaving it
            # unfilled strands a permanent "⏳ Otto is working on this" in the thread.
            held = conn.execute("SELECT seq FROM messages WHERE chat_id = ? AND role = 'otto' "
                                "AND pending = 1 ORDER BY seq DESC LIMIT 1", (cid,)).fetchone()
            if held:
                conn.execute("UPDATE messages SET role = ?, text = ?, ts = ?, pending = ?, "
                             "attachments = ? "
                             "WHERE chat_id = ? AND seq = ?",
                             _row_values(messages[:1])[0] + (cid, held["seq"]))
                pending = messages[1:]
        nxt = conn.execute("SELECT COALESCE(MAX(seq), -1) + 1 FROM messages WHERE chat_id = ?",
                           (cid,)).fetchone()[0]
        conn.executemany(
            "INSERT INTO messages (chat_id, seq, role, text, ts, pending, attachments) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(cid, nxt + i) + v for i, v in enumerate(_row_values(pending))])
        _trim_messages(conn, cid)
        workstreams.attach(conn, cid)
        _trim_chats(conn)
    return cid


def set_pinned(cid, pinned):
    """Flip a chat's sidebar pin in place without touching its title/messages (unlike save,
    which rebuilds the whole record). Returns the new pinned state, or None if no such chat."""
    if not cid:
        return None
    with _conn() as conn:
        cur = conn.execute("UPDATE chats SET pinned = ? WHERE id = ?",
                           (int(bool(pinned)), cid))
        return bool(pinned) if cur.rowcount else None


_PENDING = "_⏳ Otto is working on this…_"


def start_run(cid, request, title=None, labels=None, cap=None, run_id=None):
    """Open a chat thread at the START of an unattended run so it's visible in the sidebar while
    the run is still in flight (the board/schedule/event run has no browser to record itself).
    Appends the user's request plus a *pending* placeholder reply that finish_run() later fills
    in. A re-firing schedule (existing chat) appends a fresh turn the same way. `run_id` is the
    live Temporal workflow id: storing it lets reopening this chat reattach to the still-running
    workflow (to answer a clarification or approve a write); finish_run() clears it at the end."""
    return append_messages(
        cid,
        [{"role": "user", "text": str(request or ""), "ts": _now()},
         {"role": "otto", "text": _PENDING, "pending": True, "ts": _now()}],
        # A re-firing schedule must not re-title or un-bind the thread it is appending to, so
        # the title seeds only a new chat and session_id/cap fall back to what is stored.
        keep=("session_id", "cap"),
        title=title or str(request or "")[:80], cap=cap, labels=labels, run_id=run_id)


def finish_run(cid, result, session_id=None, cap=None, repo=None, git_run_id=None):
    """Finalize the in-flight turn opened by start_run(): replace the trailing pending
    placeholder with the real result and record session_id/cap so the thread is resumable.
    Falls back to appending a reply if no placeholder is present (start_run was skipped).

    `repo`/`git_run_id` are the run's repo-mode git identity, and recording them is what makes
    the thread resumable AT ALL for a repo-mode run: a follow-up needs them to re-provision the
    torn-down clone at the SAME path, or `claude -p --resume` runs from the wrong directory, finds
    no session history and returns nothing. A browser-driven chat gets them client-side, but a
    WORKFLOW-opened chat (`chat_key` — a needs-you retry, or any unattended run) has no browser,
    so without threading them here the follow-up dead-ends with an empty reply."""
    # fill_pending replaces start_run's placeholder in place; with no placeholder (start_run
    # was skipped, or the chat does not exist at all) the result is simply appended, so the
    # run's answer is recorded either way.
    return append_messages(
        cid, [{"role": "otto", "text": str(result or ""), "ts": _now()}],
        fill_pending=True,
        session_id=session_id, cap=cap, repo=repo, git_run_id=git_run_id)


def append_run(cid, request, result, title=None, session_id=None, cap=None, labels=None,
               repo=None, git_run_id=None):
    """Append one unattended run (a user request + Otto's result) to an existing chat,
    creating it on the first call. Used by scheduled/event runs that have no browser to
    record their own turns: the first run opens a chat keyed by `cid` (e.g. the schedule id),
    later runs append to it. `title`/`labels` are set on creation and preserved afterward."""
    return append_messages(
        cid,
        [{"role": "user", "text": str(request or ""), "ts": _now()},
         {"role": "otto", "text": str(result or ""), "ts": _now()}],
        # Keep the chat's original title once created; otherwise seed from `title`/request.
        title=title or str(request or "")[:80],
        session_id=session_id, cap=cap, labels=labels, repo=repo, git_run_id=git_run_id)


def git_identity(session_id):
    """The repo-mode git identity (`{repo, git_run_id}`) stored on the chat bound to `session_id`,
    or `{}`. The SERVER-side backstop for a resume: the browser normally sends these on
    /api/continue out of its in-memory session, but that copy is populated when the chat is opened
    and goes stale (a tab held open across a chat-row change sends `repo: undefined` forever), and
    a client that never had them cannot invent them. Missing them silently makes the follow-up
    un-resumable — no workspace is provisioned, so `claude -p --resume` runs from the wrong cwd and
    returns `(no output)` — so the store, not the client, is the authority.

    Ambiguity resolves to `{}`: a session id is bound to one chat in practice, but two rows
    claiming it means we cannot tell which clone to rebuild, and guessing risks pointing a
    follow-up at another task's workspace."""
    if not session_id:
        return {}
    with _conn() as conn:
        rows = conn.execute(
            "SELECT repo, git_run_id FROM chats WHERE session_id = ?", (session_id,)).fetchall()
    if len(rows) != 1 or not rows[0]["repo"]:
        return {}
    return {"repo": rows[0]["repo"], "git_run_id": rows[0]["git_run_id"]}


def session_attachment_ids(session_id):
    """Every attachment id sent earlier in the chat bound to `session_id`. A resumed session
    remembers those paths, so its read grant has to cover them too. Ambiguity reads as none,
    as in `git_identity`: two chats claiming one session could hand a run the other's files."""
    if not session_id:
        return []
    with _conn() as conn:
        rows = conn.execute("SELECT id FROM chats WHERE session_id = ?", (session_id,)).fetchall()
        if len(rows) != 1:
            return []
        refs = conn.execute("SELECT attachments FROM messages WHERE chat_id = ? AND "
                            "attachments IS NOT NULL ORDER BY seq", (rows[0]["id"],)).fetchall()
    return [a["id"] for r in refs for a in (_decode(r["attachments"]) or [])]


def find_by_run_origin(wid):
    """The chat id whose `origin_run_id` matches this Temporal workflow id, or None. The board's
    Chat link is normally driven by the workflow's own recorded `chat_key`, but an interactive
    web-* run and a needs-you retry's originating run never had one — this is the sticky,
    never-cleared backstop that lets a chat be found by the run it belongs to even after that
    run finished (unlike `run_id`, which finish_run()/clearRun() null out on purpose to stop the
    sidebar spinner). Ambiguity resolves to None, same as find_reattach/git_identity."""
    if not wid:
        return None
    with _conn() as conn:
        rows = conn.execute("SELECT id FROM chats WHERE origin_run_id = ?", (wid,)).fetchall()
    return rows[0]["id"] if len(rows) == 1 else None


def find_reattach(request):
    """Best-effort: the interactive chat a board-retry should append its result to, so a retry
    isn't board-only (an interactive run records CLIENT-side, so retrying from the board lost the
    result from the conversation — issue: 'the chat didn't get the final result'). Matches a chat
    whose OPENING user message equals `request` and whose LATEST reply is still an unresolved
    outcome (a needs-human banner or a pending placeholder). Returns an id only on an UNAMBIGUOUS
    single match — anything else falls back to a fresh thread rather than risk appending to the
    wrong conversation."""
    req = (request or "").strip()
    if not req:
        return None
    with _conn() as conn:
        # Only the three messages the predicate needs, per chat — not the transcripts.
        rows = conn.execute("""
            SELECT c.id,
              (SELECT m.text FROM messages m WHERE m.chat_id = c.id AND m.role = 'user'
                 ORDER BY m.seq LIMIT 1)                                  AS first_user,
              (SELECT m.role    FROM messages m WHERE m.chat_id = c.id ORDER BY m.seq DESC LIMIT 1) AS last_role,
              (SELECT m.text    FROM messages m WHERE m.chat_id = c.id ORDER BY m.seq DESC LIMIT 1) AS last_text,
              (SELECT m.pending FROM messages m WHERE m.chat_id = c.id ORDER BY m.seq DESC LIMIT 1) AS last_pending
            FROM chats c
        """).fetchall()
    hits = []
    for r in rows:
        if r["first_user"] is None or (r["first_user"] or "").strip() != req:
            continue
        awaiting = r["last_role"] == "otto" and (
            bool(r["last_pending"])
            or str(r["last_text"] or "").startswith("⚠️ **Needs human review**"))
        if awaiting:
            hits.append(r["id"])
    return hits[0] if len(hits) == 1 else None


def set_order(ids):
    """Record the sidebar's manual chat order; `[]` returns it to newest-first. Returns the
    stored ids. DISPLAY ONLY: nothing but list_summaries reads it — the trim still evicts by
    `updated`. Stored as given, pruned to known chats and deduped: a running chat is DISPLAYED
    above its position, so the client sends positions (`movedChatOrder`), never what it drew."""
    with _conn() as conn, storage.tx(conn):
        known = {r["id"] for r in conn.execute("SELECT id FROM chats")}
        clean = list(dict.fromkeys(str(i) for i in (ids or []) if str(i) in known))
        conn.execute("DELETE FROM chat_order")
        conn.executemany("INSERT INTO chat_order (chat_id, pos) VALUES (?, ?)",
                         [(c, n) for n, c in enumerate(clean)])
    return clean


def delete_unpinned():
    """The sidebar's Clear: every chat that is neither pinned nor running. A running chat keeps
    its in-flight workflow's only on-screen handle. Returns the deleted ids."""
    with _conn() as conn, storage.tx(conn):
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM chats WHERE pinned = 0 AND (run_id IS NULL OR run_id = '')")]
        conn.executemany("DELETE FROM messages WHERE chat_id = ?", [(c,) for c in ids])
        conn.executemany("DELETE FROM chats WHERE id = ?", [(c,) for c in ids])
        workstreams.gc(conn)
        _gc_order(conn)
    return ids


def delete(cid):
    with _conn() as conn, storage.tx(conn):
        conn.execute("DELETE FROM messages WHERE chat_id = ?", (cid,))
        conn.execute("DELETE FROM chats WHERE id = ?", (cid,))
        workstreams.gc(conn)
        _gc_order(conn)
