"""The memory garbage collector's system job: when it runs, and what it does with what it finds.

The scan itself is `memory.gc_preview`, the delete is `memory.gc_evict`. This module decides:
  memory_gc_every_h — hours between clean-ups (default 12, twice a day); 0 = off.
  memory_gc_mode    — evict (default: delete what the scan flags) or review (park it for a human).

Fired by the `memory-gc` Temporal Schedule, a hidden system schedule like the reaper, never a
runbook. It ticks every `MEMORY_GC_TICK_S` and asks `is_due`, so a settings edit never needs the
schedule rebuilt. Admin's "run now" starts the same workflow with `force`, which skips the question.
The worker runs the scan and the server shows it, so state lives in `data/memory-gc.json`.
"""
import asyncio
import os
import threading
import time
from datetime import timedelta

import config
import estop
import memory
import storage

STATE = os.path.join(config.DATA_DIR, "memory-gc.json")
SCHED_ID = "memory-gc"     # must NOT start with "otto-": scheduler's orphan-GC owns that namespace
RUN_NOW_ID = "memory-gc-now"    # one fixed id, so Temporal itself refuses a second click mid-scan

# Every scan runs in the worker process, so one lock there keeps a tick and "run now" apart.
_SCANNING = threading.Lock()


def is_due(now, every_h, last_run, tick_s):
    """Half a tick of slack: the tick lands a few seconds short of the interval, and waiting for
    the next one would make 12h into 13h."""
    if not every_h or every_h <= 0:
        return False
    return not last_run or now - last_run >= every_h * 3600 - tick_s / 2


def run(now=None, force=False):
    """One tick: scan if due, then evict or park. A failed scan does not spend the slot, so the
    next tick tries again. `force` is "run now": it scans even when nothing is due or automatic
    clean-ups are off, and the next automatic one is counted from it. The pause holds both."""
    if not _SCANNING.acquire(blocking=False):
        return {"busy": True}
    try:
        return _run(time.time() if now is None else now, force)
    finally:
        _SCANNING.release()


def _run(now, force):
    if estop.blocked("memory-gc"):
        return {"paused": True}
    st = storage.read_json(STATE, {}) or {}
    every_h = config.setting("memory_gc_every_h")
    if not force and not is_due(now, every_h, st.get("last_run"), config.MEMORY_GC_TICK_S):
        return {"due": False}
    out = memory.gc_preview(st.get("checked"))
    # A scan takes minutes: paused or turned off meanwhile means do not delete. A forced one that
    # started with automatic clean-ups already off was not turned off meanwhile.
    if estop.blocked("memory-gc") or (every_h > 0 and not config.setting("memory_gc_every_h") > 0):
        return {"stopped": True}
    kept = set((storage.read_json(STATE, {}) or {}).get("kept") or [])
    found = [c for c in out["candidates"] if memory.gc_key(c) not in kept]
    failed = out["scanned"] and out["unclassified"] == out["scanned"]
    last = {"at": now, "scanned": out["scanned"], "verify_skipped": out["verify_skipped"],
            "unclassified": out["unclassified"], "evicted": 0}
    pending = []
    if failed:
        last["error"] = "the memory GC model did not answer"
    elif config.setting("memory_gc_mode") == "evict":
        last["evicted"] = memory.gc_evict(found)
    else:   # review, or an unusable env value: never delete on a typo
        # Keys only: a parked copy of the text would outlive the item being forgotten by hand.
        pending = [{"key": memory.gc_key(c), "reason": c["reason"]} for c in found]
    live = {memory.gc_key(i) for i in memory.gc_items()}

    def _save(cur):
        cur["last"] = last
        cur["kept"] = [k for k in cur.get("kept") or [] if k in live]
        if not failed:
            cur.update(last_run=now, checked=out["checked"], pending=pending)
        return cur
    storage.mutate_json(STATE, _save, {})
    return {**last, "pending": len(pending)}


def resolve(candidates, keep):
    """A human went through the parked list: evict `candidates`, and never flag `keep` again
    (until its text changes)."""
    n = memory.gc_evict(candidates)
    kept = {memory.gc_key(c) for c in keep or []}
    done = kept | {memory.gc_key(c) for c in candidates or []}

    def _drop(cur):
        cur["pending"] = [p for p in cur.get("pending") or [] if p["key"] not in done]
        cur["kept"] = sorted(kept | set(cur.get("kept") or []))
        return cur
    storage.mutate_json(STATE, _drop, {})
    return n


def status():
    """For the Memory tab. Parked candidates are hidden in evict mode, which re-scans, and one
    deleted or edited since the scan drops out."""
    st = storage.read_json(STATE, {}) or {}
    mode, parked = config.setting("memory_gc_mode"), st.get("pending") or []
    pending = []
    if parked and mode != "evict":
        live = {memory.gc_key(i): i for i in memory.gc_items()}
        pending = [{**live[p["key"]], "reason": p["reason"]} for p in parked if p["key"] in live]
    every_h = config.setting("memory_gc_every_h") if config.MEMORY_GC_TICK_S else 0
    return {"every_h": every_h, "mode": mode, "last": st.get("last"), "pending": pending,
            "due": is_due(time.time(), every_h, st.get("last_run"), config.MEMORY_GC_TICK_S)}


# --- "run now" -------------------------------------------------------------------------------

def run_now():
    """Start a forced scan on the worker, or return False while an earlier one is still going.
    Starts the workflow directly: triggering the schedule would run a tick, which finds nothing due."""
    import temporal_client as tc
    return tc.run(_run_now())


async def _run_now():
    import temporal_client as tc
    from temporalio.exceptions import WorkflowAlreadyStartedError
    from workflows import MemoryGcWorkflow
    c = await tc.client()
    try:
        # Bounded like the schedule's runs: one that never closed would refuse every later click.
        await c.start_workflow(MemoryGcWorkflow.run, {"force": True}, id=RUN_NOW_ID,
                               task_queue=tc.TASK_QUEUE, execution_timeout=timedelta(hours=6))
    except WorkflowAlreadyStartedError:
        return False
    return True


def run_now_status():
    """The latest "run now": {"running": True}, or {"running": False, "result": ...} with what `run`
    returned or {"error"} when it died, and no `result` when Temporal has no such run.
    {"unknown": True} when Temporal did not answer: a scan may still be deleting, so never "not running"."""
    import temporal_client as tc
    try:
        return tc.run(asyncio.wait_for(_run_now_status(), 5))
    except Exception:  # noqa: BLE001 - unreachable or too slow; the page keeps what it showed
        return {"unknown": True}


async def _run_now_status():
    import temporal_client as tc
    from temporalio.client import WorkflowExecutionStatus, WorkflowFailureError
    from wf_runtime import _failure_detail
    c = await tc.client()
    try:
        d = await c.get_workflow_handle(RUN_NOW_ID).describe()
    except Exception as e:
        if tc.workflow_gone(e):     # never used, or aged out
            return {"running": False}
        raise
    if d.status == WorkflowExecutionStatus.RUNNING:
        return {"running": True}
    try:
        result = await c.get_workflow_handle(RUN_NOW_ID, run_id=d.run_id).result()
    except WorkflowFailureError as e:
        result = {"error": _failure_detail(e.cause)}
    return {"running": False, "result": result}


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
    from workflows import MemoryGcWorkflow
    if not config.MEMORY_GC_TICK_S:
        await tc.delete_schedule(SCHED_ID)
        return "disabled (OTTO_MEMORY_GC_TICK_S=0)"
    every = timedelta(seconds=max(60, int(config.MEMORY_GC_TICK_S)))
    verb = await tc.ensure_schedule(SCHED_ID, MemoryGcWorkflow.run, "memory-gc-run", every)
    return f"{verb} (checks every {int(every.total_seconds())}s)"
