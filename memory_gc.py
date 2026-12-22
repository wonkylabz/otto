"""The memory garbage collector's system job: when it runs, and what it does with what it finds.

The scan itself is `memory.gc_preview`, the delete is `memory.gc_evict`. This module decides:
  memory_gc_every_h — hours between clean-ups (default 12, twice a day); 0 = off.
  memory_gc_mode    — evict (default: delete what the scan flags) or review (park it for a human).

Fired by the `memory-gc` Temporal Schedule, a hidden system schedule like the reaper, never a
runbook. It ticks every `MEMORY_GC_TICK_S` and asks `is_due`, so a settings edit never needs the
schedule rebuilt. The worker runs the scan and the server shows it, so state lives in
`data/memory-gc.json`.
"""
import os
import time
from datetime import timedelta

import config
import estop
import memory
import storage

STATE = os.path.join(config.DATA_DIR, "memory-gc.json")
SCHED_ID = "memory-gc"     # must NOT start with "otto-": scheduler's orphan-GC owns that namespace


def is_due(now, every_h, last_run, tick_s):
    """Half a tick of slack: the tick lands a few seconds short of the interval, and waiting for
    the next one would make 12h into 13h."""
    if not every_h or every_h <= 0:
        return False
    return not last_run or now - last_run >= every_h * 3600 - tick_s / 2


def _pick(c):
    return (c.get("store"), str(c.get("id")), c.get("text"))


def run(now=None):
    """One tick: scan if due, then evict or park. A failed scan does not spend the slot, so the
    next tick tries again."""
    now = time.time() if now is None else now
    if estop.blocked("memory-gc"):
        return {"paused": True}
    st = storage.read_json(STATE, {}) or {}
    if not is_due(now, config.setting("memory_gc_every_h"), st.get("last_run"),
                  config.MEMORY_GC_TICK_S):
        return {"due": False}
    out = memory.gc_preview(st.get("checked"))
    failed = out["scanned"] and out["unclassified"] == out["scanned"]
    last = {"at": now, "scanned": out["scanned"], "verify_skipped": out["verify_skipped"], "evicted": 0}
    pending = []
    if failed:
        last["error"] = "the memory GC model did not answer"
    elif config.setting("memory_gc_mode") == "evict":
        last["evicted"] = memory.gc_evict(out["candidates"])
    else:   # review, or an unusable env value: never delete on a typo
        pending = out["candidates"]

    def _save(cur):
        cur["last"] = last
        if not failed:
            cur.update(last_run=now, checked=out["checked"], pending=pending)
        return cur
    storage.mutate_json(STATE, _save, {})
    return {**last, "pending": len(pending)}


def evict(candidates):
    """Evict what a human picked in review mode, and drop it from the parked list."""
    n = memory.gc_evict(candidates)
    gone = {_pick(c) for c in candidates or []}

    def _drop(cur):
        cur["pending"] = [c for c in cur.get("pending") or [] if _pick(c) not in gone]
        return cur
    storage.mutate_json(STATE, _drop, {})
    return n


def status():
    """For the Memory tab. Parked candidates are hidden in evict mode, which re-scans."""
    st = storage.read_json(STATE, {}) or {}
    mode = config.setting("memory_gc_mode")
    return {"every_h": config.setting("memory_gc_every_h") if config.MEMORY_GC_TICK_S else 0,
            "mode": mode, "last": st.get("last"),
            "pending": (st.get("pending") or []) if mode != "evict" else []}


# --- Temporal schedule -----------------------------------------------------------------------

def reconcile_schedule():
    """Create/update the tick schedule. Best-effort, never stops the server starting."""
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
    from workflows import MemoryGcWorkflow
    c = await tc.client()
    h = c.get_schedule_handle(SCHED_ID)
    if not config.MEMORY_GC_TICK_S:
        try:
            await h.delete()
        except Exception:  # noqa: BLE001 - not there to begin with
            pass
        return "disabled (OTTO_MEMORY_GC_TICK_S=0)"
    every = timedelta(seconds=max(60, int(config.MEMORY_GC_TICK_S)))
    fresh = Schedule(
        action=ScheduleActionStartWorkflow(
            MemoryGcWorkflow.run, id="memory-gc-run", task_queue=tc.TASK_QUEUE,
            execution_timeout=every * config.POLL_TIMEOUT_FACTOR),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=every)]),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
    )
    try:
        await h.describe()
    except Exception:  # noqa: BLE001 - missing -> create
        await c.create_schedule(SCHED_ID, fresh)
        return f"created (checks every {int(every.total_seconds())}s)"

    def _apply(inp, fresh=fresh):
        s = inp.description.schedule
        s.spec, s.action, s.policy = fresh.spec, fresh.action, fresh.policy
        return ScheduleUpdate(schedule=s)
    await h.update(_apply)
    return f"updated (checks every {int(every.total_seconds())}s)"
