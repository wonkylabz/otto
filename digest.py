"""Quiet hours + push digest: an informational push is HELD and later sent as one summary.

Only pushes nobody is blocked on are ever held (`HOLDABLE`); a gate or a question always rings,
because a live run is parked behind it. A needs-human or reaper push is about a run that is
already over: quiet hours hold it, the daily digest never does. `priority="max"` always rings.

Settings (Admin → Runtime settings), whole hours in `scheduler.local_tz_name()`, -1 = off:
  quiet_start_h / quiet_end_h — the window holdable pushes are held in (may cross midnight).
  digest_hour                 — when set, holdable pushes are ALWAYS held, flushed once a day.
  digest_summarize            — lead the push with a short brief written by the `triage` tier.

The decisions (`in_quiet`, `should_hold`, `should_flush`) are pure; the queue is
`data/digest-queue.json`, flushed by the `digest` Temporal Schedule (`DigestWorkflow`), which
ticks every `DIGEST_TICK_S` and asks `should_flush` — so a settings edit never needs a schedule
rebuilt. The queue keeps a push's title and run id only: never its lines or detail.
"""
import os
import time
from datetime import datetime, timedelta

import config
import storage
from ui import trace

QUEUE = os.path.join(config.DATA_DIR, "digest-queue.json")
SCHED_ID = "digest"     # must NOT start with "otto-": scheduler's orphan-GC owns that namespace
QUIET_ONLY = ("attention", "terminal", "reaper")   # held by quiet hours, never by the daily digest
HOLDABLE = ("complete", "info") + QUIET_ONLY
MAX_ITEMS = 200         # a queue nobody flushes must not grow without bound
_SHOWN = 12             # titles listed in the one digest push; the rest are counted
BRIEF_MIN_TITLES = 3    # fewer distinct titles than this: the list already says it all
BRIEF_CHARS = 400
BRIEF_TIMEOUT_S = 60    # well inside flush_digest's 2-min activity timeout; late = no brief


def _tz():
    import scheduler
    name = scheduler.local_tz_name()
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - unknown zone name -> server local time
        return None


def local_now(ts=None):
    return datetime.fromtimestamp(time.time() if ts is None else ts, _tz())


def _hour(v):
    return v if isinstance(v, int) and 0 <= v <= 23 else None


def knobs():
    return {k: config.setting(k) for k in ("quiet_start_h", "quiet_end_h", "digest_hour")}


def in_quiet(now, k):
    start, end = _hour(k.get("quiet_start_h")), _hour(k.get("quiet_end_h"))
    if start is None or end is None or start == end:
        return False
    h = now.hour
    return start <= h < end if start < end else (h >= start or h < end)


def should_hold(kind, priority, now, k, tick_s=None):
    """Hold this push instead of sending it? Never for a blocking kind or a max-priority push,
    and never with the flush tick off — a held push nothing will ever send is a lost push."""
    tick_s = config.DIGEST_TICK_S if tick_s is None else tick_s
    if kind not in HOLDABLE or priority >= 5 or not tick_s:
        return False
    if in_quiet(now, k):
        return True
    return kind not in QUIET_ONLY and _hour(k.get("digest_hour")) is not None


def _due_mark(now, digest_h):
    """The most recent digest_hour boundary at or before `now`."""
    mark = now.replace(hour=digest_h, minute=0, second=0, microsecond=0)
    return mark if mark <= now else mark - timedelta(days=1)


def is_due(now, k, last_flush_ts):
    """Is a flush slot open? Never inside quiet hours. With no digest_hour, any tick outside the
    window (that is all quiet hours held). With one, once per day, at or after that hour —
    deferred past a quiet window it falls inside."""
    if in_quiet(now, k):
        return False
    digest_h = _hour(k.get("digest_hour"))
    if digest_h is None:
        return True
    return (last_flush_ts or 0) < _due_mark(now, digest_h).timestamp()


def due_items(items, now, k, last_flush_ts):
    """The held items to send now: all of them in an open slot, and the QUIET_ONLY ones as soon as
    quiet hours end — a needs-human held at 03:00 must not wait for an 18:00 digest."""
    if is_due(now, k, last_flush_ts):
        return list(items)
    if in_quiet(now, k):
        return []
    return [i for i in items if i.get("kind") in QUIET_ONLY]


def should_flush(now, k, last_flush_ts, has_items):
    return bool(has_items) and is_due(now, k, last_flush_ts)


def hold(title, kind, wid=None, now_ts=None, ref=None):
    """Queue one push. Same title+run+kind+ref already queued = one entry: a retried activity must
    not list one event twice. `ref` tells apart events that share a title and have no run (a sweep's
    items all read "Worth a look (GitHub)" when content may not leave the box)."""
    item = {"title": str(title)[:150], "kind": kind, "wid": wid, "ref": ref,
            "ts": time.time() if now_ts is None else now_ts}
    ident = (item["title"], wid, kind, ref)

    def _fn(st):
        items = [i for i in st.get("items", [])
                 if (i.get("title"), i.get("wid"), i.get("kind"), i.get("ref")) != ident]
        st["items"] = (items + [item])[-MAX_ITEMS:]
        return st
    storage.mutate_json(QUEUE, _fn, {})
    trace("NTFY", f"held for digest: {item['title'][:80]}")


def status():
    st = storage.read_json(QUEUE, {})
    k = knobs()
    return {"held": len(st.get("items", [])), "quiet": in_quiet(local_now(), k),
            "last_flush": st.get("last_flush"), **k}


def summary(items):
    """(title, lines) of the one digest push. Titles only: they are Otto's own vocabulary."""
    counts = {}
    for i in items:                       # identical titles fold into one line with a count
        t = i.get("title", "")
        counts[t] = counts.get(t, 0) + 1
    shown = list(counts.items())[-_SHOWN:]
    lines = [f"• {t}" + (f" ×{n}" if n > 1 else "") for t, n in shown]
    if len(counts) > _SHOWN:
        lines.insert(0, f"(+{sum(n for _t, n in list(counts.items())[:-_SHOWN])} earlier)")
    return f"Otto digest: {len(items)} notification{'s' if len(items) != 1 else ''}", lines


def brief_prompt(items):
    from contracts import _DATA_FENCE_PREAMBLE, _fenced
    return ("These are the notifications a busy person missed since their last digest. Write a brief "
            "of at most 3 short sentences: what most likely needs them first, then the rest grouped. "
            "Use only what the lines say; never invent detail. Plain text, no heading, no list.\n\n"
            + _DATA_FENCE_PREAMBLE + "\n" + _fenced("\n".join(summary(items)[1])))


def brief(items, complete=None):
    """A short model-written lead for the digest, or None (off, too few distinct titles, or the
    call failed): the plain list then goes out alone, never nothing. Fed the same titles the push
    lists — the queue holds nothing else — so it adds no content the push would not carry."""
    if not config.setting("digest_summarize"):
        return None
    if len({i.get("title", "") for i in items}) < BRIEF_MIN_TITLES:
        return None
    import privacy
    from concurrent.futures import ThreadPoolExecutor
    if complete is None:
        import gateway
        complete = lambda p: gateway.complete("triage", p)  # noqa: E731
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        # A slow tier must not outlive the activity: past the deadline the digest goes out plain.
        text = " ".join(str(pool.submit(complete, brief_prompt(items)).result(BRIEF_TIMEOUT_S) or "").split())
    except Exception as e:  # noqa: BLE001 - a dead or slow tier costs the brief, never the digest
        trace("NTFY", f"digest brief failed ({type(e).__name__}: {str(e)[:120]}) — sending the plain list")
        return None
    finally:
        pool.shutdown(wait=False)
    if not text:
        return None
    if len(text) > BRIEF_CHARS:
        text = text[:BRIEF_CHARS - 1].rstrip() + "…"
    return privacy.redact(text)


def flush(now_ts=None, send=None, brief_fn=None):
    """Drain the queue into ONE push when `should_flush` says so. Claims the items first and puts
    them back if the push fails, so a dead broker keeps them for the next tick rather than
    dropping them, and two racing ticks cannot both send the same items."""
    import delivery
    send = send or (lambda title, lines: delivery.notify(
        title, lines=lines, tags=["inbox_tray"], priority="default", kind="digest"))
    now_ts = time.time() if now_ts is None else now_ts
    k, claimed = knobs(), {}
    # The brief is written BEFORE anything is claimed: a model call between claim and send is a
    # window where a timed-out activity or a restart loses the held items.
    peek = storage.read_json(QUEUE, {}) or {}
    lead = None
    ready = due_items(peek.get("items", []), local_now(now_ts), k, peek.get("last_flush"))
    if ready:
        lead = (brief_fn or brief)(ready)

    def _take(st):
        items = st.get("items", [])
        due = due_items(items, local_now(now_ts), k, st.get("last_flush"))
        slot = is_due(local_now(now_ts), k, st.get("last_flush"))
        if not due and not slot:
            return storage.UNCHANGED
        # An EMPTY due slot is spent too: else a push held later that day is flushed on the
        # next tick instead of at the next digest hour.
        claimed["items"], claimed["last"] = due, st.get("last_flush")
        st["items"] = [i for i in items if i not in due]
        if slot:                          # an early QUIET_ONLY send leaves the daily slot unspent
            st["last_flush"] = now_ts
        return st
    storage.mutate_json(QUEUE, _take, {})
    items = claimed.get("items")
    if not items:
        return {"sent": 0}
    title, lines = summary(items)
    if lead:
        lines = [lead, ""] + lines
    if send(title, lines):
        return {"sent": len(items)}

    def _restore(st):
        # The slot was not used: give it back, or a failed push waits a whole day to retry.
        st["items"] = (items + st.get("items", []))[-MAX_ITEMS:]
        st["last_flush"] = claimed["last"]
        return st
    storage.mutate_json(QUEUE, _restore, {})
    return {"sent": 0, "error": "push failed — kept for the next tick"}


# --- Temporal schedule -----------------------------------------------------------------------

def reconcile_schedule():
    """Create/update the tick schedule. Best-effort, never stops the server starting.
    OTTO_DIGEST_TICK_S=0 deletes it, and `should_hold` then holds nothing."""
    import temporal_client as tc
    if not tc.OK:
        return "skipped (no temporalio)"
    try:
        return tc.run(_reconcile_schedule())
    except Exception as e:  # noqa: BLE001 - Temporal unreachable / transient
        return f"skipped ({str(e)[:80]})"


async def _reconcile_schedule():
    import temporal_client as tc
    from temporalio.client import (
        Schedule, ScheduleActionStartWorkflow, ScheduleIntervalSpec, ScheduleOverlapPolicy,
        SchedulePolicy, ScheduleSpec, ScheduleUpdate,
    )
    from workflows import DigestWorkflow
    c = await tc.client()
    h = c.get_schedule_handle(SCHED_ID)
    if not config.DIGEST_TICK_S:
        try:
            await h.delete()
        except Exception:  # noqa: BLE001 - not there to begin with
            pass
        return "disabled (OTTO_DIGEST_TICK_S=0)"
    every = timedelta(seconds=max(60, int(config.DIGEST_TICK_S)))
    fresh = Schedule(
        action=ScheduleActionStartWorkflow(
            DigestWorkflow.run, id="digest-run", task_queue=tc.TASK_QUEUE,
            execution_timeout=every * config.POLL_TIMEOUT_FACTOR),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=every)]),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
    )
    try:
        await h.describe()
    except Exception:  # noqa: BLE001 - missing -> create
        await c.create_schedule(SCHED_ID, fresh)
        return f"created (every {int(every.total_seconds())}s)"

    def _apply(inp, fresh=fresh):
        s = inp.description.schedule
        s.spec, s.action, s.policy = fresh.spec, fresh.action, fresh.policy
        return ScheduleUpdate(schedule=s)
    await h.update(_apply)
    return f"updated (every {int(every.total_seconds())}s)"
