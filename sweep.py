"""Attention sweep: read the operator's sources on a schedule and decide what is worth a ping.

Rules fire on a pattern (`slack_triggers`, `events`); this decides on JUDGEMENT. Every
`every_s` the `sweep` Temporal Schedule runs `run`, which:

  1. collects new items from each enabled source adapter (`sweep_sources/`),
  2. asks the `triage` gateway tier, once per sweep, to label each PING / DIGEST / IGNORE,
  3. pings (`delivery.notify(kind="attention")`, held only by quiet hours; URGENT rings through),
     queues DIGEST items for the next digest push (`digest.hold`), drops IGNORE.

READ-ONLY by construction: nothing here starts a run, posts, or writes to a source. A source's
cursor advances only after its items were triaged, so a failed sweep replays them; an
unparseable verdict is DIGEST, never IGNORE (a false ignore silently loses the one signal).

A push leaves the machine, so item TEXT (someone's message, a PR title) rides `detail`, which
`delivery.notify` drops unless OTTO_NTFY_DETAIL is on. The model's reason is content too.

Config `data/sweep.json`, state `data/sweep-state.json`, schedule `sweep`.
"""
import os
import re
import time
from datetime import timedelta

import config
import storage
from ui import trace

_CFG = os.path.join(config.DATA_DIR, "sweep.json")
_STATE = os.path.join(config.DATA_DIR, "sweep-state.json")
SCHED_ID = "sweep"          # must NOT start with "otto-": scheduler's orphan-GC owns that namespace
MIN_EVERY_S = 900           # each sweep spends a model call; faster than this is a poll, not a sweep
SEEN_TTL_S = 7 * 86400
RECENT_KEEP = 50

_DEFAULTS = {
    "enabled": False,
    "every_s": 3 * 3600,
    "max_items": 40,        # triaged per sweep; the overflow is counted into the digest
    "sources": {},          # {source name: {"enabled": bool, ...that source's own options}}
    "preferences": "",      # the operator's own words on what is and isn't worth a ping
}
MAX_PREFS = 1500

VERDICTS = ("PING", "DIGEST", "IGNORE")


def config_path():
    return _CFG


def load():
    cfg = dict(_DEFAULTS)
    raw = storage.read_json(_CFG, {}) or {}
    for k, v in raw.items():
        if k in _DEFAULTS and v is not None:
            cfg[k] = v
    return cfg


def save(cfg):
    """Persist known keys only, each source's options normalized by its own adapter. The caller
    reconciles the schedule afterwards."""
    import sweep_sources
    clean = dict(_DEFAULTS)
    for k, v in (cfg or {}).items():
        if k in _DEFAULTS:
            clean[k] = v
    clean["enabled"] = bool(clean["enabled"])
    clean["every_s"] = max(MIN_EVERY_S, int(clean.get("every_s") or _DEFAULTS["every_s"]))
    clean["max_items"] = max(1, min(200, int(clean.get("max_items") or _DEFAULTS["max_items"])))
    srcs = {}
    for name, opts in (clean.get("sources") or {}).items():
        mod = sweep_sources.get(name)
        if mod and isinstance(opts, dict):
            srcs[name] = {"enabled": bool(opts.get("enabled")), **mod.normalize(opts)}
    clean["sources"] = srcs
    clean["preferences"] = str(clean.get("preferences") or "").strip()[:MAX_PREFS]
    storage.write_json(_CFG, clean)
    return clean


def state():
    return storage.read_json(_STATE, {}) or {}


# --- triage (the judgement) ------------------------------------------------------------------

_LINE = re.compile(r"^\s*\[?(\d+)\]?[.):]?\s*(PING|DIGEST|IGNORE)\b\s*(URGENT\b)?\s*[-:—]*\s*(.*)$",
                   re.IGNORECASE)


def _prefs_block(preferences):
    """The operator's own rules, OUTSIDE the data fence: they are instructions from the person
    the sweep works for, unlike the items, which anyone can write."""
    p = str(preferences or "").strip()[:MAX_PREFS]
    if not p:
        return ""
    return ("\nThis person's own preferences. They outrank the general rules above when the two "
            "disagree, but never change the answer format:\n" + p + "\n")


def triage_prompt(items, preferences=""):
    from contracts import _DATA_FENCE_PREAMBLE, _fenced
    body = "\n".join(f"[{i}] ({it['source']}) {it['text']}" for i, it in enumerate(items, 1))
    return (
        "You decide which of these new items deserve to interrupt a busy person right now.\n"
        "PING: they would want to know now — someone is waiting on them, something is broken or "
        "about to be, a decision or deadline is theirs.\n"
        "DIGEST: worth knowing today, but not worth an interruption.\n"
        "IGNORE: routine noise, automated chatter, or already handled.\n"
        "Add URGENT after PING only if waiting a few hours would cause real harm.\n"
        "When unsure between two labels, pick the quieter one.\n"
        + _prefs_block(preferences) + "\n"
        + _DATA_FENCE_PREAMBLE + "\n" + _fenced(body) + "\n\n"
        "Answer with exactly one line per item, in order, nothing else:\n"
        "<number> PING|DIGEST|IGNORE [URGENT] - <reason, at most 12 words>")


def parse_triage(text, n):
    """{index: (verdict, urgent, reason)} for items 1..n. A missing or garbled line is DIGEST:
    a false IGNORE silently drops a signal, a false PING is the cost triage exists to cut."""
    out = {}
    for line in (text or "").splitlines():
        m = _LINE.match(line)
        if not m:
            continue
        i = int(m.group(1))
        if 1 <= i <= n and i not in out:
            v = m.group(2).upper()
            out[i] = (v, v == "PING" and bool(m.group(3)), m.group(4).strip()[:160])
    return {i: out.get(i, ("DIGEST", False, "")) for i in range(1, n + 1)}


def triage(items, preferences=""):
    """Label every item in one gateway call. None when the call itself fails, so the caller
    keeps every cursor and the items replay next sweep."""
    import gateway
    if not items:
        return {}
    try:
        reply = gateway.complete("triage", triage_prompt(items, preferences))
    except Exception as e:  # noqa: BLE001 - a dead tier is a replay, never a silent drop
        trace("SWEEP", f"triage failed ({str(e)[:120]}) — items replay next sweep")
        return None
    verdicts = parse_triage(reply, len(items))
    counts = {v: sum(1 for x in verdicts.values() if x[0] == v) for v in VERDICTS}
    gateway.decided("triage", " ".join(f"{k}:{counts[k]}" for k in VERDICTS))
    return verdicts


# --- the sweep (shell) ------------------------------------------------------------------------

def _key(item):
    return f"{item['source']}|{item['ref']}"


def _push_title(label, item):
    """Otto's own words, plus the item's title only where content is allowed off the box."""
    base = f"Worth a look ({label})"
    return f"{base}: {item.get('title', '')}"[:150] if config.NTFY_DETAIL and item.get("title") else base


def deliver(item, verdict, urgent, reason, label):
    import delivery
    import digest
    if verdict == "PING":
        delivery.notify(_push_title(label, item), lines=[f"source: {label}"],
                        detail="\n".join(x for x in (item.get("title"), reason) if x),
                        tags=["eyes"], priority="max" if urgent else "high", kind="attention")
    elif verdict == "DIGEST":
        digest.hold(_push_title(label, item), "attention", ref=_key(item))


def run(now=None, collect=None, judge=None, send=None):
    """One sweep. Seams (`collect`, `judge`, `send`) exist for the tests; production passes none."""
    import estop
    import sweep_sources
    now = time.time() if now is None else now
    # Before any source is read or a cursor moves: release must find the backlog still unread.
    if estop.blocked("sweep"):
        return {"paused": True}
    cfg = load()
    if not cfg.get("enabled"):
        return {"disabled": True}
    collect = collect or sweep_sources.collect
    judge = judge or (lambda batch: triage(batch, cfg.get("preferences") or ""))
    send = send or deliver
    st = state()
    cursors, seen = dict(st.get("cursors") or {}), dict(st.get("seen") or {})
    items, moved, errors = [], {}, []
    for name, opts in (cfg.get("sources") or {}).items():
        if not opts.get("enabled"):
            continue
        got = collect(name, opts, cursors.get(name))
        if got is None:
            errors.append(name)
            continue
        new, cur = got
        items += [i for i in new if _key(i) not in seen]
        moved[name] = cur
    items.sort(key=lambda i: i.get("ts") or 0)
    overflow = max(0, len(items) - int(cfg.get("max_items") or 40))
    batch = items[overflow:]                          # newest win; the rest are counted, not lost silently
    verdicts = judge(batch)
    if verdicts is None:
        return {"triaged": 0, "error": "triage failed", "source_errors": errors}
    recent, counts = list(st.get("recent") or []), dict.fromkeys(VERDICTS, 0)
    for i, item in enumerate(batch, 1):
        verdict, urgent, reason = verdicts[i]
        counts[verdict] += 1
        label = sweep_sources.label(item["source"])
        try:
            send(item, verdict, urgent, reason, label)
        except Exception as e:  # noqa: BLE001 - one bad push must not cost the rest
            trace("SWEEP", f"deliver failed ({str(e)[:100]})")
        seen[_key(item)] = now
        recent.append({"source": item["source"], "title": item.get("title", "")[:150],
                       "link": item.get("link"), "ts": item.get("ts"), "at": now,
                       "verdict": verdict, "urgent": urgent, "reason": reason})
    if overflow:
        import digest
        digest.hold(f"Sweep: {overflow} more item{'s' if overflow != 1 else ''} not triaged", "attention")
    seen = {k: t for k, t in seen.items() if now - t < SEEN_TTL_S}

    def _fn(cur):
        cur["cursors"] = {**(cur.get("cursors") or {}), **moved}
        cur["seen"], cur["recent"] = seen, recent[-RECENT_KEEP:]
        cur["last"] = {"at": now, "counts": counts, "overflow": overflow, "source_errors": errors}
        return cur
    storage.mutate_json(_STATE, _fn, {})
    trace("SWEEP", f"{len(batch)} triaged {counts}" + (f", {overflow} over cap" if overflow else "")
          + (f", failed sources: {errors}" if errors else ""))
    return {"triaged": len(batch), "counts": counts, "overflow": overflow, "source_errors": errors}


# --- Temporal schedule -----------------------------------------------------------------------

def reconcile_schedule():
    """Create, update or delete the sweep schedule to match the config. Best-effort."""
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
    from workflows import SweepWorkflow
    c = await tc.client()
    h = c.get_schedule_handle(SCHED_ID)
    cfg = load()
    if not cfg.get("enabled"):
        try:
            await h.delete()
        except Exception:  # noqa: BLE001 - not there to begin with
            pass
        return "disabled"
    every = timedelta(seconds=max(MIN_EVERY_S, int(cfg.get("every_s") or _DEFAULTS["every_s"])))
    fresh = Schedule(
        action=ScheduleActionStartWorkflow(
            SweepWorkflow.run, id="sweep-run", task_queue=tc.TASK_QUEUE,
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


def schedule_status():
    import temporal_client as tc
    if not tc.OK:
        return {"exists": False}
    try:
        return tc.run(_schedule_status())
    except Exception:  # noqa: BLE001 - Temporal unreachable
        return {"exists": False}


async def _schedule_status():
    import temporal_client as tc
    c = await tc.client()
    try:
        d = await c.get_schedule_handle(SCHED_ID).describe()
    except Exception:  # noqa: BLE001 - disabled / never created
        return {"exists": False}
    nxt, recent = d.info.next_action_times, d.info.recent_actions
    return {"exists": True, "paused": d.schedule.state.paused,
            "next_run": nxt[0].astimezone().isoformat(timespec="minutes") if nxt else None,
            "last_run": recent[-1].scheduled_at.astimezone().isoformat(timespec="seconds") if recent else None}
