#!/usr/bin/env python3
"""Local web ingress for Otto.

Serves the chat UI and drives every run through the Temporal workflow:

    GET  /                 -> the UI
    GET  /api/capabilities -> the discovered agents/skills (+ risk)
    POST /api/submit       -> {request,...}        -> starts an OttoWorkflow, returns its id
    POST /api/continue     -> {session_id,...}     -> resumes a bound session (new workflow)

The human-in-the-loop (clarify answers, plan approval, write gate) lives INSIDE the
workflow — the browser only watches state and sends signals. Temporal is required
(issue #278); main() refuses to start without it.

    ./run.sh               # temporal + worker + this server; open http://localhost:8765
"""
import asyncio
import datetime
import gzip
import json
import os
import re
import shutil
import socketserver
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, quote, unquote, urlparse

import api_auth
import attachments
import board
import chats
import claude_cli
import config
import conventions
import delivery
import digest
import doctor
import audit          # stage_timings/run_times/STAGE_ORDER — off the facade (engine's re-export ratchet)
import engine
import estop
import events
import factory
import gateway
import datahealth
import insights
import knowledge
import ledger
import mcp_client
import memory_gc
import onboarding
import policy
import pr_review
import registry
import repos
import runbooks
import runstory
import scheduler
import slack
import slack_socket
import slack_triggers
import sweep
import sweep_sources
import snapshot
import storage
import supervisor
import updater
import workspace
import workstreams

# `python server.py` runs this file as __main__, and the route mixins reach it as `server`
# (facade.srv): without the alias that import loads a SECOND copy of every global here.
sys.modules.setdefault("server", sys.modules[__name__])

from srv_admin import AdminRoutes      # noqa: E402
from srv_bench import BenchRoutes      # noqa: E402
from srv_ingress import IngressRoutes  # noqa: E402
from srv_memory import MemoryRoutes    # noqa: E402
from srv_runs import RunRoutes         # noqa: E402

# Temporal is REQUIRED to serve (main() refuses to start without it — issue #278). The import
# stays soft only so the stdlib test run can import this module; TEMPORAL_OK gates the few
# endpoints tests exercise without temporalio into honest 503s instead of tracebacks.
import temporal_client as tc

TEMPORAL_OK = tc.OK
if tc.OK:
    from workflows import OttoWorkflow

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT", "8765"))
_MAX_BODY = int(os.environ.get("OTTO_MAX_BODY_BYTES", "1000000"))   # reject oversized POSTs (DoS)
# Extra browser origins allowed to POST (comma-separated, e.g. a same-origin proxy used to drive
# the UI headlessly). Everything else cross-site is refused — see Handler._csrf_ok.
_ALLOWED_ORIGINS = {o.strip().rstrip("/") for o in
                    os.environ.get("OTTO_ALLOWED_ORIGINS", "").split(",") if o.strip()}
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
_START_TIME = time.time()


class PayloadTooLarge(Exception):
    """A POST body exceeded _MAX_BODY — surfaced as HTTP 413 instead of an unbounded read."""


class UnsupportedMediaType(Exception):
    """A JSON route got a body not labelled application/json — HTTP 415."""


class BadRequest(Exception):
    """A body no handler could act on — HTTP 400 with the reason."""


# What a route's fields must arrive as: (type, required). The required ones replace a whole
# store, so without them an incomplete request would save "nothing" over what is there.
_BODY_FIELDS = {
    "/api/policy": {"capabilities": (dict, True), "mcps": (dict, True)},
    "/api/event-rules": {"rules": (list, True)},
    "/api/slack-triggers": {"rules": (list, True)},
    "/api/models": {"pool": (list, False), "assign": (dict, False), "endpoints": (list, False)},
    **{f"/api/{r}": {"config": (dict, False)}
       for r in ("board-config", "slack-config", "pr-review-config", "sweep")},
}


def _check_body(path, body):
    if not isinstance(body, dict):
        raise BadRequest("the request body must be a JSON object")
    for key, (kind, required) in _BODY_FIELDS.get(path, {}).items():
        value = body.get(key)
        bad = not isinstance(value, kind) if required or key in body else False
        # Every row of a store is an object; one that is not breaks each later read of it.
        if bad or (path in ("/api/policy", "/api/models") and key != "assign" and value and not all(
                isinstance(v, dict) for v in (value.values() if kind is dict else value))):
            raise BadRequest(f"nothing was saved: '{key}' is missing or malformed")
    return body


PAUSED_MSG = "Otto is paused — release the stop to start new work"
TASK_QUEUE = tc.TASK_QUEUE
TEMPORAL_UI = os.environ.get("TEMPORAL_UI_ADDR", "http://localhost:8233")


def _temporal_connected():
    return tc.connected()


class Paused(Exception):
    """Raised by `_wf_start` when the global pause is engaged. Caught in `do_POST` -> 409."""


async def _wf_start(wid, params):
    # The pause is enforced HERE, at the one point every web route that starts a workflow
    # passes through. A path allowlist in do_POST only covered submit/continue, so
    # /api/needs-you/retry launched a run under the stop — pre-authorized, since a retry
    # that reached RUN forces approval:"auto" (#31). Raising before the start also leaves
    # the needs-you card in place rather than dismissing a retry that never happened.
    if estop.blocked("web"):
        raise Paused()
    c = await tc.client()
    await c.start_workflow(OttoWorkflow.run, params, id=wid, task_queue=TASK_QUEUE)


async def _wf_state(wid):
    try:
        # `tc.client()` belongs INSIDE the try, not above it: with Temporal unreachable it is
        # the connect that raises, so /api/wf?id=... — polled by every open chat — died with a
        # traceback instead of returning the "unreachable" state this function exists to return.
        c = await tc.client()
        h = c.get_workflow_handle(wid)
        desc = await h.describe()
    except Exception as e:  # noqa: BLE001
        # Two very different failures arrive here. A NOT_FOUND is authoritative — the id is gone
        # (in-memory dev server wiped on restart, history aged out) — so report a terminal state
        # and let a reattaching UI stop polling. ANYTHING else is the transport, not the run: a
        # deadline exceeded, a server restart mid-poll, a dev server too busy to answer. Those
        # must NOT be reported as terminal: the workflow is still executing, and calling it
        # failed paints a dead pipeline over a live run and stops the watch loop for good.
        if not tc.workflow_gone(e):
            return {"state": "unreachable", "result": str(e)[:200] or "Temporal unreachable"}
        return {"state": "failed", "result": "workflow no longer available"}
    name = desc.status.name if desc.status else "RUNNING"
    if name == "COMPLETED":
        res = await h.result()
        if isinstance(res, dict):
            nh = res.get("needs_human")
            return {"state": "done", "result": res.get("result"),
                    "session_id": res.get("session_id"), "cap": res.get("cap"),
                    "swarm": bool(res.get("swarm")),
                    "repo": res.get("repo"), "git_run_id": res.get("git_run_id"),
                    "git_branch": res.get("git_branch"), "cost": res.get("cost", 0),
                    "times": res.get("times") or {},
                    # Surfaced so the chat can visibly flag an unverified / needs-human outcome
                    # instead of rendering it identically to a clean, verified success.
                    "verified": res.get("verified"),
                    "discussion": bool(res.get("discussion")),
                    "needs_human": (nh or {}).get("reason") if nh else None}
        return {"state": "done", "result": res}
    if name in ("FAILED", "TERMINATED", "TIMED_OUT", "CANCELED"):
        # `terminal_status` lets the pipeline diagram tell an audited failure (FAILED — caught by
        # OttoWorkflow's own except-and-finalize; TERMINATED — audited by _wf_terminate above)
        # from one that genuinely has no audit row yet (TIMED_OUT, CANCELED, a dead worker) —
        # without it the client can't honestly render the AUDIT stage either way.
        return {"state": "failed", "result": f"workflow {name.lower()}", "terminal_status": name}
    try:
        st = await h.query(OttoWorkflow.status)
    except Exception:  # noqa: BLE001
        st = {}
    if st.get("awaiting_clarification"):
        return {"state": "awaiting_clarification", "question": st.get("question"), "cap": st.get("cap"),
                "times": st.get("times") or {}}
    if st.get("awaiting_approval"):
        return _gate_state(st)
    # A Slack frontman parks on its delegated child, and THAT child holds the gate — but the
    # conversation's chat thread is bound to the parent, so reopening it showed a run "running"
    # with no plan to read, approve or revise. Surface the child's gate as this run's, naming
    # `gate_wid` so every decision is signalled to the run that holds it.
    for ch in st.get("children") or []:
        if isinstance(ch, dict) and ch.get("delegated") and not ch.get("done") and ch.get("id"):
            cst = await _delegate_gate(c, ch["id"])
            if cst:
                # The diagram is the PARENT's, but the gate stages it never enters are the child's.
                times = {**(st.get("times") or {}),
                         **{k: v for k, v in cst["times"].items() if k in ("PLAN", "GATE")}}
                return {**cst, "times": times}
    return {"state": "running", "cap": st.get("cap"),
            "swarm": st.get("swarm", False), "children": st.get("children") or [],
            # A follow-up this run re-read as a QUESTION: no gate, no plan preview, read tools
            # only. Named here (same whitelist rule as the gate block above) so the composer can
            # say why the chat is answering straight away instead of showing an approval card —
            # otherwise a user who expected the gate reads its absence as the gate having broken.
            "discussion": bool(st.get("discussion")),
            "times": st.get("times") or {}, "attempt": st.get("attempt")}


def _web_fronted(cap_name):
    """Is a web chat on this cap fronted (`web_frontman`)? Read per request: a runtime knob."""
    return bool(config.setting("web_frontman")) and cap_name == config.WEB_FRONTMAN_CAP


def _front_web_chat(params, resubmit=False):
    """Hand an UNPINNED plain web submit to the frontman. A pin, a repo or plan mode asked for
    the full pipeline by name, so those keep it — except a fronted chat's own re-submit (a model
    rebind), which pins the frontman. "Fronted" rides on the session's cap ref (`fronted`), so a
    deliberate `/assistant` chat is never fronted on its follow-ups."""
    pin = (params.get("cap") or {}).get("name")
    if ((pin and not (resubmit and pin == config.WEB_FRONTMAN_CAP)) or params.get("repo")
            or params.get("plan_mode") or not _web_fronted(config.WEB_FRONTMAN_CAP)):
        return
    cap = next((c for c in CAPS if c.name == config.WEB_FRONTMAN_CAP), None)
    if cap is None:
        return
    params["cap"], params["frontman"] = {**cap.ref(), "fronted": True}, True
    # The fast lane is judged on the asker's OWN words, never on the frontman's task text.
    if params.get("trusted_asker"):
        params["asker_text"] = params["request"]


def _gate_state(st):
    """`OttoWorkflow.status` at a gate, in the shape the chat's gate card reads."""
    # NOTE: this is a WHITELIST, not a passthrough — a field added to OttoWorkflow.status is
    # invisible to the gate until it is named here too. plan_concerns was silently dropped
    # exactly this way on its first live run: the critic ran, the workflow held the findings,
    # and the browser got a gate with no warning block. Guarded by
    # test_core.GateStateForwardingTests.
    return {"state": "awaiting_approval", "cap": st.get("cap"), "plan": st.get("plan"),
            "plan_concerns": st.get("plan_concerns") or [],
            # WHICH model wrote this plan. Approving one without being told who authored it
            # is how a silent downgrade to the cheapest Claude tier went unnoticed.
            "plan_model": st.get("plan_model"),
            "plan_revisions": st.get("plan_revisions") or 0,
            "replanning": bool(st.get("replanning")),
            "max_plan_revisions": st.get("max_plan_revisions") or 0,
            "repo": st.get("repo"), "risk_reason": st.get("risk_reason"),
            "times": st.get("times") or {}}


async def _delegate_gate(c, cid):
    """A RUNNING delegate's gate as `_gate_state` plus `gate_wid`, else None. This rides every chat
    poll, so it is one describe + one query, never a finished child's history. Never raises: a
    child we cannot read leaves the parent's own state standing."""
    try:
        h = c.get_workflow_handle(cid)

        async def read():
            desc = await h.describe()
            if desc.status and desc.status.name != "RUNNING":
                return None
            return await h.query(OttoWorkflow.status)
        # ONE bound over both calls: a stuck child must not stall the parent's own poll behind it.
        st = await asyncio.wait_for(read(), 5)
        if st is None:
            return None
    except Exception:  # noqa: BLE001
        return None
    return {**_gate_state(st), "gate_wid": cid} if st.get("awaiting_approval") else None


async def _wf_origin_chat_key(wid):
    """The chat_key the ORIGINAL run was writing to, recovered straight from its own Temporal
    result/status the same way `_board()` enriches a Swarm row (workflows.py's terminal dict and
    live status both carry `chat_key`; the audit trail never does). Retry used to only try
    `chats.find_reattach`'s text-similarity match, which fails silently (pre-rename `role="mosaic"`
    rows, an edited schedule request, a non-pending stop state) and forks a brand-new chat thread
    — the board's "Chat" link then points at the fresh fork while the Chats tab still shows the
    old, now-stale thread. None here just means "history gone or never had one"; caller falls back
    to find_reattach."""
    try:
        c = await tc.client()
        h = c.get_workflow_handle(wid)
        desc = await h.describe()
        if desc.status and desc.status.name == "COMPLETED":
            res = await h.result()
            return res.get("chat_key") if isinstance(res, dict) else None
        q = await h.query(OttoWorkflow.status)
        return (q or {}).get("chat_key")
    except Exception:  # noqa: BLE001 - workflow id unknown / history aged out of retention
        return None


# What a post-PR round's transcript is, in the reader's words — "<wid>-revfix1" is Otto's
# vocabulary, not a phrase the chat can show.
_PROGRESS_PARTS = {"rev": "review round", "revfix": "review fix", "qa": "QA round",
                   "qafix": "QA fix", "fix": "QA fix"}
# The approval preview's own transcript ("<wid>-plan.jsonl") is a part too — a full agentic pass
# on the preview tier with a 900s budget, during which the chat had nothing at all to show. The
# client renders this LABEL, so it must not need to infer the phase from a state the workflow
# reports as plain "running".
_PROGRESS_PART_PLAN = "Planning"


def _run_progress(wid):
    """Live execution progress for one run, read from its streaming transcript (issue #97,
    first cut — #89 flushes per line, so tailing the file is safe while it's being written).
    Returns the NEWEST attempt's last activity line, event count, and how stale the file is
    — or, before any attempt exists, the approval preview's (issue #127) —
    so the chat can show WHAT a run is doing and whether it looks stuck. File reads only —
    no Temporal, no worker, no LLM — and the wid is pattern-validated because it lands in a
    filesystem path."""
    if not wid or not re.fullmatch(r"[A-Za-z0-9._:@-]+", wid):
        return {"found": False}
    try:
        names = os.listdir(claude_cli.TRANSCRIPTS)
    except OSError:
        return {"found": False}
    # The run's OWN transcripts: the execution attempts, plus every post-PR round (review, QA and
    # their fix runs, "<wid>-rev2-a1"). Those rounds are where a repo-mode run spends its last
    # 20 minutes — reading only "<wid>-aN" there tails a file nothing has written since RUN ended
    # and reports a working run as stuck. A swarm child ("<wid>-sN-aM") stays excluded: it is its
    # own run with its own card. A frontman's delegate ("<wid>-d1-aN") is not: it does the
    # conversation's work, and the chat watching the parent would otherwise call it stuck.
    best, best_attempt, best_part, best_key = None, 0, None, ()
    plan_name = os.path.basename(claude_cli.plan_transcript_path(wid))
    for name in names:
        m = re.fullmatch(re.escape(wid) + r"(?:-d\d+)?(?:-(revfix|rev|qafix|qa|fix)(\d+))?-a(\d+)\.jsonl", name)
        is_plan = not m and name == plan_name
        if not m and not is_plan:
            continue
        kind, rnd, attempt = (m.group(1), m.group(2), int(m.group(3))) if m else (None, None, 0)
        path = os.path.join(claude_cli.TRANSCRIPTS, name)
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            continue
        # The preview RANKS BELOW every attempt rather than competing on mtime: it is the phase
        # before execution, so once any `-aN` exists the preview is over and tailing it would
        # report the run as idle for however long the attempt has been running.
        key = (0 if is_plan else 1, mtime, int(rnd) if rnd else -1, attempt)
        if key > best_key:
            best, best_attempt, best_key = path, attempt, key
            best_part = (_PROGRESS_PART_PLAN if is_plan
                         else (f"{_PROGRESS_PARTS[kind]} {int(rnd) + 1}" if kind else None))
    if not best:
        return {"found": False}
    try:
        stat = os.stat(best)
        with open(best, "rb") as f:
            events_n = sum(chunk.count(b"\n") for chunk in iter(lambda: f.read(1 << 20), b""))
            f.seek(0)
            meta_line = f.readline()
            f.seek(max(0, stat.st_size - 16384))
            tail = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return {"found": False}
    supervised = False
    try:
        supervised = bool(json.loads(meta_line).get("supervised"))
    except ValueError:
        pass
    last = ""
    for line in reversed(tail):
        try:
            compacted = supervisor.compact_event(json.loads(line))
        except ValueError:
            continue
        if compacted:
            last = compacted.splitlines()[-1][:200]
            break
    # The AI supervisor (issue #143) appends its own "otto-supervisor" checkpoint lines to
    # this same transcript live, mid-attempt (supervisor._append_marker) — surface the newest
    # one so the chat can show "supervisor checked Ns ago" while the run is still going,
    # rather than only after the fact via the audit row.
    supervisor_last = None
    for line in reversed(tail):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "otto-supervisor":
            supervisor_last = {"at_s": event.get("at_s"), "verdict": event.get("verdict"),
                               "critique": event.get("critique"),
                               "acted": bool(event.get("acted"))}
            break
    # The reply streaming into its draft file writes no transcript line, so the draft's mtime
    # counts as activity too, or a long answer reads as a stalled run.
    # Only the run's OWN attempt drafts the reply the reader gets; a preview, a post-PR round or
    # a delegate's report is not what lands in the chat.
    partial, mtime = None, stat.st_mtime
    try:
        if os.path.basename(best) != f"{wid}-a{best_attempt}.jsonl":
            raise OSError
        with open(claude_cli.partial_path(best)) as f:
            partial = f.read()[-_PARTIAL_CHARS:]
        mtime = max(mtime, os.stat(claude_cli.partial_path(best)).st_mtime)
    except (OSError, TypeError):
        pass
    return {"found": True, "attempt": best_attempt, "events": events_n, "part": best_part,
            "idle_s": max(0.0, round(time.time() - mtime, 1)), "last": last,
            "supervised": supervised, "supervisor_last": supervisor_last,
            "partial": partial or None}


_PARTIAL_CHARS = 40000


_TERMINAL_OUTCOMES = ("needs_human", "workflow_error", "delivery_failed")


_LIVE_EVENTS_CAP = 2000


def _transcript_events(wid, attempt, cap=250, since=0):
    """One attempt's execution transcript compacted to readable lines (tool calls + results +
    assistant text + thinking), in order — reusing supervisor.compact_event (which also redacts
    secrets). Returns (lines[since:], truncated, total, hidden) where `hidden` counts thinking
    blocks the CLI sent EMPTY (pre-`--thinking-display` runs), so the drawer can say why none show.
    Missing file (swept transcript) -> []."""
    path = _attempt_path(wid, attempt)
    lines, hidden = [], 0
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for raw in f:
                try:
                    ev = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(ev, dict) and ev.get("type") == "assistant":
                    hidden += sum(1 for b in (ev.get("message") or {}).get("content") or []
                                  if isinstance(b, dict) and b.get("type") == "thinking"
                                  and not str(b.get("thinking") or "").strip())
                compacted = supervisor.compact_event(ev, thinking=True)
                if compacted:
                    lines.extend(compacted.splitlines())
    except OSError:
        return [], False, 0, 0
    total = min(len(lines), cap)
    truncated = len(lines) > cap
    out = lines[since:cap]
    if truncated:
        out.append(f"… ({len(lines) - cap} more events truncated)")
    return out, truncated, total, hidden


# The plan preview rides the drawer as attempt 0 — no execution attempt ever writes `-a0`.
PLAN_ATTEMPT = 0
# Every backend's end-of-turn marker: Claude/local `result`, Codex `turn.completed`, the watchdog's.
_TURN_END = ("result", "turn.completed", "otto-timeout")


def _attempt_path(wid, attempt):
    if attempt == PLAN_ATTEMPT:
        return claude_cli.plan_transcript_path(wid)
    return os.path.join(claude_cli.TRANSCRIPTS, f"{wid}-a{attempt}.jsonl")


def _plan_live(wid, meta_rows):
    """The preview is over once it wrote its `result`, an attempt started, or the run ended —
    a finished preview sitting at the gate must not read as live."""
    if meta_rows or _transcript_attempts(wid):
        return False
    try:
        with open(claude_cli.plan_transcript_path(wid), encoding="utf-8", errors="replace") as f:
            for raw in f:
                try:
                    if json.loads(raw).get("type") in _TURN_END:
                        return False
                except (ValueError, AttributeError):
                    continue
    except OSError:
        return False
    return True


def _plan_model(wid):
    try:
        with open(claude_cli.plan_transcript_path(wid), encoding="utf-8") as f:
            return json.loads(f.readline() or "{}").get("model")
    except (OSError, ValueError, AttributeError):
        return None


def _transcript_attempts(wid):
    """Attempt numbers with an execution transcript on disk — the only trace of an attempt still
    in flight, whose audit row is written after it returns."""
    prefix, found = f"{wid}-a", set()
    try:
        names = os.listdir(claude_cli.TRANSCRIPTS)
    except OSError:
        return found
    for name in names:
        if name.startswith(prefix) and name.endswith(".jsonl"):
            try:
                found.add(int(name[len(prefix):-len(".jsonl")]))
            except ValueError:
                continue
    return found


def _is_live(attempt, meta_rows):
    """No audit row of its own is not enough: a terminated run, or a round audited under another
    attempt number, leaves a finished transcript unaudited (7 of 46 on disk when measured)."""
    for e in meta_rows:
        a = e.get("attempt")
        if e.get("outcome") in _TERMINAL_OUTCOMES or (a is not None and a >= attempt):
            return False
    return True


def _run_events(wid, attempt, since):
    """The drawer's incremental poll (#164): the compacted lines of ONE attempt past `since`, and
    whether it is still live. `newer` flags a later attempt having started."""
    if not wid or not re.fullmatch(r"[A-Za-z0-9._:@-]+", wid):
        return {"found": False}
    meta_rows = engine.audit_entries_for(wid)
    events, truncated, total, hidden = _transcript_events(wid, attempt, cap=_LIVE_EVENTS_CAP,
                                                          since=max(0, since))
    live = (_plan_live(wid, meta_rows) if attempt == PLAN_ATTEMPT
            else _is_live(attempt, meta_rows))
    return {"found": True, "events": events, "next": total, "truncated": truncated,
            "thinking_hidden": hidden, "live": live,
            "newer": any(a > attempt for a in _transcript_attempts(wid))}


def _run_detail(wid):
    """Everything about ONE run for the debug drawer (#96): per-attempt metadata (model,
    backend/fallback, cost, tokens, duration, verify pass/fail + critique), the execution
    transcript compacted to readable tool lines, and the terminal/needs-human reason — assembled
    from the audit + content logs + transcript files. No Temporal/worker/LLM, so it works even
    after the workflow itself is gone (the audit trail outlives it). wid is pattern-validated
    because it lands in a filesystem path."""
    if not wid or not re.fullmatch(r"[A-Za-z0-9._:@-]+", wid):
        return {"found": False}
    meta_rows = engine.audit_entries_for(wid)
    content_rows = engine.content_entries_for(wid)
    on_disk = _transcript_attempts(wid)
    has_plan = os.path.exists(claude_cli.plan_transcript_path(wid))
    if not meta_rows and not content_rows and not on_disk and not has_plan:
        return {"found": False}
    # Content (request/result/critique) keyed by attempt; the run's request is the first seen.
    request, content_by_attempt = None, {}
    for c in content_rows:
        if c.get("request") and not request:
            request = c["request"]
        if c.get("attempt") is not None:
            content_by_attempt[c["attempt"]] = c
    cap = risk = repo = None
    needs_human, terminal = None, None
    for e in meta_rows:
        cap = e.get("capability") or cap
        risk = e.get("risk") or risk
        repo = e.get("repo") or repo
        if e.get("needs_human"):
            needs_human = e.get("reason") or "needs_human"
        if e.get("outcome") in _TERMINAL_OUTCOMES:
            # The terminal row's detail lives in the content log (correlated by at).
            det = next((c.get("detail") or c.get("result")
                        for c in content_rows if c.get("at") == e.get("at")), None)
            terminal = {"reason": e.get("reason") or e.get("outcome"), "detail": det}
    # One row per attempt, and the execution row wins: the supervisor's row for the same attempt
    # is written first and carries no verdict or cost, so first-seen read it as "no verify".
    by_attempt = {}
    for e in meta_rows:
        a = e.get("attempt")
        if a is not None and (a not in by_attempt
                              or str(by_attempt[a].get("outcome", "")).startswith("supervisor_")):
            by_attempt[a] = e
    attempts, seen = [], set(by_attempt)
    for a, e in by_attempt.items():
        c = content_by_attempt.get(a, {})
        events, truncated, _, hidden = _transcript_events(wid, a)
        attempts.append({
            "attempt": a, "at": e.get("at"), "model": e.get("model"),
            "backend": e.get("backend"), "fallback_from": e.get("fallback_from"),
            "fallback_reason": e.get("fallback_reason"),
            "fallback_detail": e.get("fallback_detail"), "cost_usd": e.get("cost_usd"),
            "tokens": e.get("tokens"), "duration_s": e.get("duration_s"),
            "verified": e.get("verified"), "critique": c.get("critique"),
            "result": c.get("result"), "events": events, "events_truncated": truncated,
            "events_next": len(events), "thinking_hidden": hidden, "live": False})
    # An attempt still running has a transcript but no audit row yet (#164).
    for a in sorted(on_disk - seen):
        events, truncated, total, hidden = _transcript_events(wid, a, cap=_LIVE_EVENTS_CAP)
        attempts.append({"attempt": a, "events": events, "events_truncated": truncated,
                         "events_next": total, "thinking_hidden": hidden,
                         "live": _is_live(a, meta_rows)})
    if has_plan:
        events, truncated, total, hidden = _transcript_events(wid, PLAN_ATTEMPT,
                                                              cap=_LIVE_EVENTS_CAP)
        attempts.append({"attempt": PLAN_ATTEMPT, "plan": True, "model": _plan_model(wid),
                         "events": events, "events_truncated": truncated,
                         "events_next": total, "thinking_hidden": hidden,
                         "live": _plan_live(wid, meta_rows)})
    attempts.sort(key=lambda x: x["attempt"])
    # Where the run actually spent itself, stage by stage (issue #129). Merged across the run's
    # rows because `_times` only grows and each row is a snapshot of it at that write — see
    # engine.run_times. Empty for any run recorded before this shipped.
    times = audit.run_times(meta_rows)
    final = next((a["result"] for a in reversed(attempts) if a.get("result")), None)
    if not final:
        final = next((c.get("result") for c in reversed(content_rows) if c.get("result")), None)
    return {"found": True, "wid": wid, "request": request, "cap": cap, "risk": risk,
            "repo": repo, "needs_human": needs_human, "terminal": terminal,
            "attempts": attempts, "result": final, "times": times,
            "story": runstory.story(wid),
            "stage_order": list(audit.STAGE_ORDER)}


def _run_model(wid):
    """(model, kind, fallback_from, fallback_reason) of a run's NEWEST execution attempt, from
    its transcript's meta line — written at attempt start, so it's available while the attempt
    is still in flight (the workflow status only learns the model after an attempt returns).
    `kind` is the model CLASS (`local` | `hosted`) and NOT which runtime dispatched it: Otto's
    local runtime serves a laptop vLLM and a vendor API alike, and the chip must not call the
    second one "local". None means Claude (which runs `claude -p` and takes no chip prefix).
    Transcripts written before the meta line carried `kind` fall back to the old
    `runtime == "local"` boolean, so a historical run keeps the label it had. The fallback
    fields are stamped by engine.run_attempt when the CHOSEN model couldn't run and Claude
    substituted. Best-effort file read for the board's model chip;
    (None, None, None, None) when there's no transcript."""
    if not wid or not re.fullmatch(r"[A-Za-z0-9._:@-]+", wid):
        return None, None, None, None
    prefix, best, best_attempt = f"{wid}-a", None, 0
    try:
        for name in os.listdir(claude_cli.TRANSCRIPTS):
            if name.startswith(prefix) and name.endswith(".jsonl"):
                try:
                    attempt = int(name[len(prefix):-len(".jsonl")])
                except ValueError:
                    continue
                if attempt > best_attempt:
                    best_attempt, best = attempt, os.path.join(claude_cli.TRANSCRIPTS, name)
        if not best:
            # No execution attempt yet — fall back to the PLAN preview's own transcript, so the
            # board's model chip is populated DURING the plan phase instead of staying blank
            # until the first attempt starts. The preview can run for up to 15 minutes, and an
            # empty chip there reads as "nothing is running".
            plan = claude_cli.plan_transcript_path(wid)
            best = plan if os.path.exists(plan) else None
        if not best:
            return None, None, None, None
        with open(best) as f:
            meta = json.loads(f.readline() or "{}")
        # A pre-`kind` transcript (and the plan preview, which writes `runtime: local` without a
        # kind) reads as "local" — the only non-Claude backend that existed when it was written,
        # so the fallback can only be wrong for runs that predate hosted models entirely.
        kind = meta.get("kind") or ("local" if meta.get("runtime") == "local" else None)
        return (meta.get("model"), kind,
                meta.get("fallback_from"), meta.get("fallback_reason"))
    except (OSError, ValueError):
        return None, None, None, None


_SIGNALS = frozenset({"approve", "revise_plan", "clarify"})


class GateMoved(Exception):
    """The workflow REFUSED a decision: its gate is no longer the one the sender saw (decided
    elsewhere, re-planning, a newer plan round, or not parked at all). Final — retrying the same
    decision gets the same answer."""


# How long a decision may wait on the worker. An Update needs a live worker to run its
# validator, so during a restart it would otherwise hang the request; past this the outcome is
# UNKNOWN, never "moved" (the workflow may still apply it once a worker picks it up — and its
# validator re-checks the gate then, so a late landing is still a decision about the same gate).
_DECIDE_TIMEOUT_S = 15


async def _wf_decide(wid, approve, revision=None, update_id=None):
    """Approve/decline `wid`'s gate through `OttoWorkflow.decide` (#261) — the one call every
    door uses, so a decision is conditional on the gate the sender saw. Raises `GateMoved` when
    the workflow refuses it, `TimeoutError` when no worker answered in time.

    `update_id` makes a RETRY of the same decision idempotent: an unanswered call may still have
    been admitted and applied, and a fresh id would then be refused as "already decided" — a
    decision that landed reported as one that did not. Temporal returns the first outcome."""
    from temporalio.client import WorkflowUpdateFailedError
    c = await tc.client()
    h = c.get_workflow_handle(wid)
    try:
        return await asyncio.wait_for(
            h.execute_update(OttoWorkflow.decide,
                             {"approve": bool(approve),
                              "revision": revision if isinstance(revision, int) else None},
                             **({"id": update_id} if update_id else {})),
            _DECIDE_TIMEOUT_S)
    except WorkflowUpdateFailedError as e:
        raise GateMoved(str(getattr(e.cause, "message", None) or e.cause or e)) from e


async def _wf_signal(wid, sig, value, revision=None):
    c = await tc.client()
    h = c.get_workflow_handle(wid)
    if sig == "approve":
        await _wf_decide(wid, value, revision)
    elif sig == "revise_plan":
        await h.signal(OttoWorkflow.revise_plan, str(value))
    else:
        await h.signal(OttoWorkflow.provide_clarification, str(value))


async def _wf_terminate(wid):
    """Hard-stop a run from the board. Temporal TERMINATE (immediate, no cooperative
    cleanup) rather than cancel: OttoWorkflow has no cancellation handling, and the one
    thing a human killing a runaway/stuck task wants is for it to stop NOW. Swarm children
    die with the parent (default parent-close policy); an in-flight `claude -p` activity is
    abandoned — its workspace, if any, is backstopped by workspace.gc's TTL sweep.

    Temporal TERMINATE delivers no exception into the workflow, so `OttoWorkflow.run`'s
    top-level `except Exception` — the thing that normally writes a terminal audit row via
    `finalize_terminal` — never runs. Left alone, a killed run has NO audit trail at all, even
    one that already spent money and produced a real side effect before being killed
    (user-reported: a run that had already posted to Slack showed no audit row whatsoever, only
    its earlier plan_preview accounting). Recording it here, at the one call site that actually
    knows the kill happened, closes that gap — only reached once `.terminate()` itself succeeds,
    so a stale board click against an already-closed workflow doesn't fabricate a record."""
    c = await tc.client()
    await c.get_workflow_handle(wid).terminate(reason="terminated from the Otto board")
    request, capname, repo, _ = _run_origin(wid)
    engine.record_terminal(wid, request, capname, "terminated",
                           detail="Terminated from the Otto board.", repo=repo)


_NEEDS_BANNER_RE = re.compile(r"^⚠️\s*\*\*Needs human review\*\*[^\n]*\n\n")


def _outcome_preview(text, limit=220):
    """A short preview of a run's result for the board card. Strips the needs-human banner
    workflows.py prepends (`_NEEDS_HUMAN_BANNER`) — the card already shows that same warning via
    its own hint text, so repeating it here just pushes the run's actual content out of the
    truncated preview instead of showing something informative."""
    text = _NEEDS_BANNER_RE.sub("", text or "", count=1).strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _board_cutoff():
    """The ISO floor of the finished-card retention window (`board_retention_h`), or None when
    retention is disabled (0 = keep every archived card). Local time, to match the `start`/`end`
    stamps the cards themselves carry — comparing those as strings only sorts correctly when both
    ends of the comparison are in the same zone."""
    hours = config.setting("board_retention_h")
    if not hours or hours <= 0:
        return None
    cutoff = datetime.datetime.now().astimezone() - datetime.timedelta(hours=float(hours))
    return cutoff.isoformat(timespec="minutes")


async def _board(limit=40):
    """Surface recent OttoWorkflow executions for the swarm board — read-only. Enriches
    each with its capability/risk/outcome by querying the live status (running) or fetching
    the result (completed). Best-effort: enrichment failures leave those fields null.

    Running and FINISHED runs draw on separate budgets (issue #13). One `ORDER BY StartTime DESC`
    window across both meant every newly started run pushed the oldest card out of the window
    regardless of what it was, so ~`limit` submissions silently evicted every completed card —
    finished work "disappearing" from the board with no trace of why. Closed runs now get their
    own `BOARD_CLOSED_LIMIT` window ordered by CLOSE time (which is what the Finished column
    sorts on anyway) and are bounded by TIME, not by how busy Otto has been since.

    Temporal is only the live half of the source. Its visibility store DELETES a closed execution
    at the namespace retention TTL (24h on `temporal server start-dev`), so beyond that window a
    finished card cannot be recovered from Temporal at all — the durable copy in `board_cards`
    is what keeps it on the board for `board_retention_h`. That archive doubles as a cache: a
    closed run's result never changes, so an already-archived card is served straight from the db
    instead of re-fetching its workflow result on every 3.5s poll."""
    c = await tc.client()

    async def _collect(query, cap):
        rows = []
        async for wf in c.list_workflows(query):
            rows.append(wf)
            if len(rows) >= cap:
                break
        return rows

    closed_limit = config.BOARD_CLOSED_LIMIT
    try:
        rows = await _collect('WorkflowType = "OttoWorkflow" AND ExecutionStatus = "Running" '
                              'ORDER BY StartTime DESC', limit)
        rows += await _collect('WorkflowType = "OttoWorkflow" AND ExecutionStatus != "Running" '
                               'ORDER BY CloseTime DESC', closed_limit)
    except Exception:  # noqa: BLE001 - visibility may not support the filter/ORDER BY; sort here
        try:
            rows = await _collect('WorkflowType = "OttoWorkflow" ORDER BY StartTime DESC',
                                  limit + closed_limit)
        except Exception:  # noqa: BLE001 - nor ORDER BY; sort client-side
            rows = await _collect('WorkflowType = "OttoWorkflow"', limit + closed_limit)
            rows.sort(key=lambda w: w.start_time.timestamp() if w.start_time else 0, reverse=True)

    cutoff = _board_cutoff()
    archived = {a["id"]: a for a in engine.archived_board_cards(since=cutoff, limit=closed_limit)}
    # A card is served EXACTLY as it was archived, and the rows written before the model chip
    # switched from the `local` boolean to `kind` hold only the old field — left alone, a run
    # that had said "local ·" all its life silently loses the label the moment Temporal forgets
    # it, which is exactly when the archived copy becomes the only copy. Translated on READ, so
    # no migration has to reach into rows that already exist: the archive is a view cache
    # (`audit.prune_board_cards`), and the next poll re-derives the field either way.
    for _card in archived.values():
        if "kind" not in _card:
            _card["kind"] = "local" if _card.pop("local", None) else None
    out, fresh, stale = [], [], False
    for wf in rows:
        status = wf.status.name if wf.status else "RUNNING"
        closed_at = wf.close_time.astimezone().isoformat(timespec="minutes") if wf.close_time else None
        # A closed run older than the retention window is not shown at all — the operator asked
        # for a window, and Temporal can hold a run past it (its TTL is raised to be a backstop,
        # not the policy). Dropped BEFORE enrichment: nothing on screen, nothing paid for.
        if status != "RUNNING" and cutoff and closed_at and closed_at < cutoff:
            stale = True
            continue
        # A closed workflow's result is FINAL, so the archived card for it is still true — serve
        # it and skip the `h.result()` round trip. Keyed on run_id as well as id so a re-used
        # workflow id (a retry reusing the wid) can never be answered with the old run's card.
        cached = archived.get(wf.id)
        if status != "RUNNING" and cached and cached.get("run_id") == wf.run_id \
                and cached.get("status") == status:
            cached["archived"] = False
            out.append(cached)
            continue
        e = {"id": wf.id, "run_id": wf.run_id, "status": status,
             "scheduled": wf.id.startswith("sched-"),
             "start": wf.start_time.astimezone().isoformat(timespec="minutes") if wf.start_time else None,
             # A closed run is filed by WHEN IT FINISHED, not when it started: a long run started
             # first can close last, so ordering Finished by start time buries the newest result
             # mid-column. Null while RUNNING.
             "end": closed_at,
             "cap": None, "risk": None, "phase": None, "outcome": None, "verified": None,
             "repo": None, "in_place": False, "chat_key": None, "question": None, "pr": None,
             "needs_human": None, "qa": None, "retried_to": None, "archived": False}
        e["model"], e["kind"], e["fallback_from"], e["fallback_reason"] = _run_model(wf.id)
        h = c.get_workflow_handle(wf.id, run_id=wf.run_id)
        try:
            if status == "COMPLETED":
                res = await h.result()
                if isinstance(res, dict):
                    cap = res.get("cap") or {}
                    e["cap"], e["risk"] = cap.get("name"), cap.get("risk")
                    e["verified"] = res.get("verified")
                    e["outcome"] = _outcome_preview(res.get("result"))
                    e["repo"] = res.get("repo")
                    e["in_place"] = bool(res.get("in_place"))
                    e["chat_key"] = res.get("chat_key")
                    pr = res.get("pr") or {}
                    e["pr"] = pr.get("pr_url") if isinstance(pr, dict) else None
                    nh = res.get("needs_human")
                    e["needs_human"] = (nh or {}).get("reason") if nh else None
                    e["qa"] = (res.get("qa") or {}).get("state")
                    e["review"] = (res.get("review") or {}).get("state")
                    # A gate decline/skip and an estop pause COMPLETE with no verdict and no
                    # needs_human: kept so `_finished_clean` never reads them as done work.
                    e["run_outcome"] = res.get("outcome")
                    e["paused"] = bool(res.get("paused"))
            elif status == "RUNNING":
                q = await h.query(OttoWorkflow.status)
                cap = (q or {}).get("cap") or {}
                e["cap"], e["risk"] = cap.get("name"), cap.get("risk")
                e["repo"] = q.get("repo")
                e["chat_key"] = q.get("chat_key")
                nh = q.get("needs_human")
                e["needs_human"] = (nh or {}).get("reason") if nh else None
                if q.get("awaiting_clarification"):
                    e["phase"] = "awaiting clarification"
                    e["question"] = q.get("question")
                elif q.get("awaiting_approval"):
                    e["phase"] = "awaiting approval"
                    e["risk_reason"] = q.get("risk_reason")
                    # The board's gate card carries its OWN Approve/Deny buttons, so it must
                    # carry the plan they decide on — the same whitelist rule as _wf_state's
                    # gate block, and broken here in exactly the way that comment warns about.
                    # Measured on web-0d73ed71: an API-submitted run never gets a chat (the
                    # browser owns that), so the board was the only surface offering the
                    # decision, and it showed everything about the run except what was being
                    # proposed — a $1.07 plan approved sight-unseen.
                    e["plan"] = q.get("plan")
                    e["plan_concerns"] = q.get("plan_concerns") or []
                    e["plan_model"] = q.get("plan_model")
                    # The round this card's plan belongs to: its buttons decide THAT plan (#261).
                    # Mid re-plan the counter is already one ahead of the plan on the card, and a
                    # click right after the new plan lands would match the round it never showed.
                    rev = q.get("plan_revisions") or 0
                    e["plan_revisions"] = rev - 1 if q.get("replanning") and rev else rev
                elif q.get("attempt"):
                    e["phase"] = f"running · try {q['attempt']}"
                else:
                    e["phase"] = "running"
                # WHICH stage of the pipeline the run is in right now. `phase` above collapses
                # everything before the first attempt to a bare "running", so a card sat there
                # unchanged through routing, a 15-minute plan preview and the gate — the run
                # looked stalled when it was working. `times` records one span per stage and
                # leaves the OPEN one with dur=None, so the last such entry is where it is now.
                open_stages = [k for k, v in (q.get("times") or {}).items()
                               if isinstance(v, dict) and v.get("dur") is None]
                e["stage"] = open_stages[-1] if open_stages else None
        except Exception:  # noqa: BLE001 - enrichment is best-effort
            pass
        out.append(e)
        if status != "RUNNING":
            fresh.append(e)

    # Archive every card enriched THIS pass (the cache hits above are already stored). This is
    # what makes a finished card outlive Temporal's retention TTL — and, because it happens on
    # the same pass that already paid for the enrichment, it costs one upsert per newly closed
    # run rather than anything per poll.
    if fresh:
        engine.archive_board_cards(fresh)
    # Pruning rides a real trigger rather than the poll — a DELETE on every 3.5s tick is a write
    # transaction for nothing. `stale` is the one that matters: an out-of-window row is already
    # invisible (the read is bounded by the same cutoff), so this is hygiene, and the moment the
    # window is known to have moved past something is exactly when it is worth paying for.
    if cutoff and (fresh or stale):
        engine.prune_board_cards(cutoff)
    # Cards Temporal no longer lists at all — its visibility store has already deleted those
    # closed executions. Without this merge the board's whole history is capped at the namespace
    # TTL no matter what retention the operator asked for. Flagged `archived` so the UI doesn't
    # offer a Temporal history link that would 404.
    live = {e["id"] for e in out}
    for wid, card in archived.items():
        if wid not in live:
            card["archived"] = True
            out.append(card)

    dismissed = _dismissed_ids()
    retries = _retries()
    handled = storage.read_json(_HANDLED_PATH, {})
    for e in out:
        e["handled"] = _handled_act(e, handled)
        e["retried_to"] = retries.get(e["id"])
        e["no_retry"] = factory.is_sprint(e["id"])
        # A run with no chat_key of its own (an interactive web-* run — the browser owns the
        # conversation — or a workflow-opened chat whose terminal status fell outside the
        # COMPLETED/RUNNING branches above) can still be traced back to its chat via the sticky
        # origin_run_id backstop, so the board's Chat link isn't lost just because the run's own
        # result/status never carried one (user-reported: some finished cards had no Chat button).
        # Resolved HERE, over archived cards too, and re-resolved every pass rather than frozen
        # into the archive — a chat can be reattached to a run long after the card stopped changing.
        if not e.get("chat_key"):
            e["chat_key"] = chats.find_by_run_origin(e["id"])
    # Resolved per pass like chat_key: a chat is filed (or moved) long after its card froze.
    filed = workstreams.by_chat()
    hints = workstreams.suggest([e.get("chat_key") for e in out if e.get("chat_key") not in filed])
    refs = workstreams.refs_by_chat(e.get("chat_key") for e in out)
    slugs = registry.project_slugs()
    for e in out:
        e["workstream"] = filed.get(e.get("chat_key"))
        e["ws_suggest"] = hints.get(e.get("chat_key"))
        e["tickets"] = workstreams.card_tickets(e["id"], refs.get(e.get("chat_key")), slugs)
    replaced = _replaced_by(out)
    fac = factory.load()
    # Only a card still ASKING can carry the ticket: one the operator handled, or the factory
    # hides, is nothing a reader will act on, so suggesting "Mark as seen" off it buried the last
    # card of an unfinished ticket (review round 3).
    by_id = {e["id"]: e for e in out if e["id"] not in dismissed and not e["handled"]
             and not factory.superseded(e["id"], fac)
             and not factory.triaged(e["id"], e.get("needs_human"), fac)}
    for e in out:
        nxt = (replaced.get(e["id"]) or (None, False))[0]
        # Named only while the later card CARRIES the ticket — running, or itself needing a look —
        # since the board suggests "Mark as seen" off it. A later run that was declined or paused
        # sits in Finished, and clearing this card then loses the only sign the ticket is unfinished.
        e["replaced_by"] = nxt if nxt in by_id and _carries(by_id[nxt]) else None
    return [e for e in out if e["id"] not in dismissed
            and not factory.superseded(e["id"], fac)
            and not factory.triaged(e["id"], e.get("needs_human"), fac)
            # A later run of the same work finished clean: nothing is left to decide here. A card
            # the operator pressed a button on stays, as the record of what they decided.
            and (e["handled"] or not (replaced.get(e["id"]) or (None, False))[1])]


_GENERATION_RE = re.compile(r"^(gh-issue-\d+(?:-.+?)?)(?:-r(\d+))?$")


def _carries(e):
    """The card is on the board still owning its ticket's outcome: running, or in Needs a look.
    Never a run the operator STOPPED — its own card suggests Mark as seen, so leaning on it would hand
    the same advice to the card before it, and both go."""
    if e.get("status") == "TERMINATED" or e.get("needs_human") == "terminated":
        return False
    if e.get("status") == "RUNNING" or e.get("needs_human"):
        return True
    if e.get("status") != "COMPLETED":
        return True                                     # failed / terminated: Needs a look
    return e.get("verified") is False and not e.get("pr")


def _finished_clean(e):
    """The later run DID the work: a judged pass or an opened PR. Never a run that completed
    without running — declined or expired at the gate, skipped, paused by the global stop —
    whose earlier card would otherwise vanish with the ticket unfinished."""
    if e.get("status") != "COMPLETED" or e.get("needs_human") or e.get("paused"):
        return False
    if e.get("run_outcome") in ("declined", "gate_timeout", "skipped"):
        return False
    return e.get("verified") is True or bool(e.get("pr"))


def _replaced_by(out):
    """{id: (later_id, clean)} for every card a LATER run of the same work stands in for: the
    next generation of a board card (`-r1`, `-r2`…), or the run a Retry started. `clean` when that
    later run finished without needing anyone — then the old card is noise and is hidden. Read
    off the cards already on the board, never off GitHub: `_board` sits behind the panel's
    spinner, and a `gh` call per card is the latency ui.md forbids there."""
    by_id = {e["id"]: e for e in out}
    gens = {}
    for e in out:
        m = _GENERATION_RE.match(e["id"])
        if m:
            gens.setdefault(m.group(1), []).append((int(m.group(2) or 0), e["id"]))
    later = {}
    for runs in gens.values():
        runs.sort()
        for i, (_n, wid) in enumerate(runs[:-1]):
            later[wid] = runs[-1][1]        # the NEWEST generation is the one that speaks for it
    for e in out:
        if e.get("retried_to") and e["id"] not in later:
            later[e["id"]] = e["retried_to"]
    return {wid: (nxt, bool(by_id.get(nxt) and _finished_clean(by_id[nxt])))
            for wid, nxt in later.items()}


def _run_result(wid):
    """The last result text a run recorded — what the human actually read on the card before
    accepting it. Content rows are yielded oldest-first, so the last one wins (the terminal row
    for a needs-human run, else the final attempt)."""
    result = ""
    for e in engine.content_entries_for(wid):
        if e.get("result"):
            result = e["result"]
    return result


async def _board_full_result(wid):
    """The untruncated result text for one board card's detail modal, fetched only on demand
    (not part of the polled /api/board list, which stays truncated so its payload stays light
    regardless of how large any individual run's result is).

    Falls back to the AUDIT TRAIL when Temporal no longer holds the run: a card can outlive its
    workflow by design now (issue #13), and "Read full result" on such a card otherwise answered
    with a workflow-not-found error on the one screen the operator went to for the result."""
    c = await tc.client()
    h = c.get_workflow_handle(wid)
    try:
        desc = await h.describe()
    except Exception:  # noqa: BLE001 - aged out of Temporal visibility
        text = _run_result(wid)
        if not text:
            raise
        return {"status": "ARCHIVED",
                "result": _NEEDS_BANNER_RE.sub("", text, count=1).strip()}
    status = desc.status.name if desc.status else "RUNNING"
    if status == "COMPLETED":
        res = await h.result()
        text = (res.get("result") if isinstance(res, dict) else res) or ""
        return {"status": status, "result": _NEEDS_BANNER_RE.sub("", text, count=1).strip()}
    if status == "RUNNING":
        return {"status": status, "result": None}
    return {"status": status, "result": f"workflow {status.lower()}"}


# Phones reach Otto over a VPN or tunnel; below a packet or so, compressing gains nothing.
_GZIP_MIN = 1400
_GZIP_TYPES = ("text/", "application/json", "application/manifest+json", "image/svg+xml")

# Derived from config.DATA_DIR like every other store, not from HERE — the DATA_DIR spelling is
# what the test suite's redirect table and the .gitignore scan both key on (issue #41).
_DISMISSED_PATH = os.path.join(config.DATA_DIR, "dismissed.json")
_RETRIES_PATH = os.path.join(config.DATA_DIR, "retries.json")
_HANDLED_PATH = os.path.join(config.DATA_DIR, "handled.json")


def _retries():
    """Needs-you run id -> the new run id started by clicking Retry on it. Clicking Retry starts
    a brand-new, unrelated workflow with no visible link back to the card it came from — without
    this, the original card just sits there and a human has no way to tell whether Retry did
    anything at all. Surfaced on the card as "retried as <new id>"."""
    return storage.read_json(_RETRIES_PATH, {})


def _record_retry(wid, new_id):
    def _set(cur):
        cur = dict(cur or {})
        cur[wid] = new_id
        return cur
    storage.mutate_json(_RETRIES_PATH, _set, {})


def _dismissed_ids():
    """Workflow ids hidden from /api/board: a run whose chat was deleted, and every card a button
    hid before the buttons filed cards under Finished instead (`_handle`)."""
    return set(storage.read_json(_DISMISSED_PATH, []))


def _dismiss(wid):
    def _add(cur):
        cur = cur or []
        return cur if wid in cur else cur + [wid]
    storage.mutate_json(_DISMISSED_PATH, _add, [])


def _handle(wid, act):
    """Record what a human decided on a card: `accepted`, `seen`, `retried` or `stopped`. The card
    stays on the board, filed under Finished with that decision on it — a card that vanished on a
    click left no sign of which button was pressed. UI state only, never an audit mutation."""
    at = datetime.datetime.now().astimezone().isoformat(timespec="seconds")

    def _set(cur):
        return {**(cur or {}), wid: {"act": act, "at": at}}
    storage.mutate_json(_HANDLED_PATH, _set, {})


def _handled_act(card, handled):
    """The decision on this card, or None. A decision made before this run STARTED was about an
    earlier run under the same id, and must not file the new one away unread."""
    h = handled.get(card["id"])
    if not h:
        return None
    try:
        if datetime.datetime.fromisoformat(card["start"]) > datetime.datetime.fromisoformat(h["at"]):
            return None
    except (KeyError, TypeError, ValueError):
        pass
    return h.get("act")


def _slack_reply_target(wid):
    """Last-resort reply target for a Slack-originated run whose Temporal history is gone."""
    if re.search(r"-d\d+$", wid or ""):
        return None         # a frontman's delegated child: its parent relays, it never posts
    try:
        import slack
        return slack.reply_target_from_wid(wid)
    except Exception:  # noqa: BLE001 - never block a retry on this
        return None


def _run_origin(wid):
    """Delegates to engine.run_origin — the one implementation, shared with the reaper."""
    return engine.run_origin(wid)


def _audit_content(wid, at="", attempt=None):
    """On-demand fetch of one audit row's full request/result text — kept OUT of /api/audit's
    payload so that endpoint stays pure operational metadata. Mirrors the /api/board/full
    lazy-load pattern: the Audit tab calls this only when a row is expanded."""
    for e in engine.content_entries_for(wid):
        if at and e.get("at") != at:
            continue
        if attempt is not None and e.get("attempt") != attempt:
            continue
        return {"request": e.get("request"), "result": e.get("result"), "detail": e.get("detail")}
    return {"request": None, "result": None}


def _classify(row):
    """Bucket a board row for the Needs-you dashboard. Returns a bucket key or None (nothing to
    surface). Priority: explicit needs-human > awaiting a human > failed > in-flight."""
    status, phase = row.get("status"), row.get("phase")
    if row.get("handled") and status != "RUNNING":
        return None                 # a human already decided this one (`_handle`)
    if row.get("needs_human"):
        return "needs_human"
    if row.get("status") == "COMPLETED" and row.get("verified") is False and not row.get("pr"):
        return "needs_human"        # delivered-unverified is a needs-human state, UNLESS a PR
                                     # opened — the PR is the deliverable and awaits human review
                                     # on GitHub anyway (mirrors the Board tab's needsYou())
    if phase == "awaiting clarification":
        return "awaiting_clarification"
    if phase == "awaiting approval":
        return "awaiting_approval"
    if status not in ("COMPLETED", "RUNNING"):
        return "failed"             # FAILED / TERMINATED / TIMED_OUT / CANCELED
    if status == "RUNNING":
        return "in_flight"
    return None


def _update_status():
    """The update modal's view: what's pending and why it can't run yet. Shells out to git and
    reads Temporal, so only the modal asks for it, never a panel load."""
    try:
        runs = tc.run(_needs_you()).get("buckets", {}) if TEMPORAL_OK else {}
    except Exception:  # noqa: BLE001
        runs = {}
    d = updater._read()
    # Guarded by the checkout's HEAD on disk, not summary()'s running revision: that is what an
    # update fast-forwards. A count cached against any other head (a failed fetch, a manual pull,
    # GET/POST /api/update with no fetch of their own) says nothing about this one.
    disk = updater._git("rev-parse", "HEAD")[1]
    behind = updater._behind(d, disk)
    return {**updater.summary(), "behind": behind,
            "commits": d.get("commits", []) if behind else [],
            "fetched_at": d.get("fetched_at"),
            "fetch_error": d.get("fetch_error", ""), "last": d.get("job") or {},
            "revision": config.revision(), "blockers": updater.blockers(runs)}


async def _needs_you(limit=40):
    """One aggregated view for hands-off operation: what needs a human, what's stuck/failed, and
    what's in flight — plus a health strip (Temporal, board poll, reaper). Read-only, best-effort."""
    buckets = {"needs_human": [], "awaiting_clarification": [], "awaiting_approval": [],
               "failed": [], "in_flight": []}
    error = None
    try:
        rows = await _board(limit=limit)
    except Exception as e:  # noqa: BLE001 - Temporal visibility unavailable
        rows, error = [], str(e)[:200] or type(e).__name__
    for r in rows:
        b = _classify(r)
        if b:
            buckets[b].append(r)
    # This coroutine RUNS ON tc's background loop (the handler calls it via tc.run), so it must
    # await board's async status helpers directly — the sync wrappers (board.poll_status,
    # board.reaper_status, tc.connected) each re-enter tc.run, which blocks the loop thread on
    # work only that loop can run: the first /api/needs-you hit would deadlock the whole server.
    async def _safe(coro):
        try:
            return await coro
        except Exception:  # noqa: BLE001 - Temporal unreachable / schedule absent
            return {"exists": False}
    poll = await _safe(board._poll_status())
    reaper = await _safe(board._reaper_status())
    try:
        connected = TEMPORAL_OK and bool(await tc.client())
    except Exception:  # noqa: BLE001 - Temporal unreachable
        connected = False
    # "worker_stale": the poll schedule exists but hasn't fired recently — a hint the worker is down.
    health = {"temporal": TEMPORAL_OK, "connected": connected,
              "board_poll": poll, "reaper": reaper,
              "board_enabled": board.enabled()}
    counts = {k: len(v) for k, v in buckets.items()}
    return {"health": health, "buckets": buckets, "counts": counts, "ui": TEMPORAL_UI,
            **({"error": error} if error else {})}


def _board_health():
    """CHEAP health strip for the Board tab — schedule describes + a cost read only, NO per-workflow
    enrichment (that's what /api/board already does). Kept separate so the dashboard's auto-refresh
    doesn't run the expensive _board() pass twice per tick."""
    health = {"temporal": TEMPORAL_OK, "connected": tc.connected() if TEMPORAL_OK else False,
              "board_enabled": board.enabled() if TEMPORAL_OK else False,
              "board_poll": board.poll_status() if TEMPORAL_OK else {"exists": False},
              "reaper": board.reaper_status() if TEMPORAL_OK else {"exists": False}}
    return {"health": health, "costs": _costs()}


def _costs(days=30):
    """Aggregate audit spend by day / capability / model for the cost dashboard. Pure file
    read (no Temporal), across all rotated segments. Best-effort — zeros if the log is absent."""
    by_day, by_cap, by_model = {}, {}, {}
    total = 0.0
    tokens_out = 0
    for e in engine.iter_audit_entries():
        cost = e.get("cost_usd", 0) or 0
        total += cost
        out_tok = (e.get("tokens") or {}).get("output", 0) or 0
        tokens_out += out_tok
        day = (e.get("at") or "")[:10]
        if day:
            by_day[day] = round(by_day.get(day, 0) + cost, 4)
        cap = e.get("capability")
        if cap:
            by_cap[cap] = round(by_cap.get(cap, 0) + cost, 4)
        model = e.get("model")
        if model:
            by_model[model] = round(by_model.get(model, 0) + cost, 4)
    recent = dict(sorted(by_day.items())[-days:])
    top_caps = dict(sorted(by_cap.items(), key=lambda kv: kv[1], reverse=True)[:15])
    checks = ledger.spent_by_day()
    return {"total_usd": round(total, 4), "output_tokens": tokens_out,
            "checks": {"total_usd": round(sum(checks.values()), 4), "by_day": checks,
                       "keep_days": round(config.TIER_LEDGER_TTL_H / 24)},
            "by_day": recent, "by_capability": top_caps, "by_model": by_model,
            "budget": {"soft_tokens": config.setting("budget_soft_tokens"),
                       "hard_tokens": config.setting("budget_hard_tokens"),
                       "soft_usd": config.setting("budget_soft_usd"),
                       "hard_usd": config.setting("budget_hard_usd")}}

def _stats():
    """Per-capability scorecard for the Admin tab (issue #102): reliability + cost aggregates
    from the audit trail (rotation-aware, no Temporal) joined with the gateway's per-tier
    call/fallback counters. Feeds the table beside each cap's exec-model dropdown so a
    downgrade-to-local decision has evidence, not gut feel."""
    # ONE scan of the trail feeding both aggregates — it is read off disk and rotation-aware,
    # so a second pass for the stage medians would double the cost of every Admin load.
    entries = list(engine.iter_audit_entries())
    return {"caps": engine.scorecard(entries), "gateway": gateway.stats(),
            # Median/p90 wall time per pipeline stage (issue #129) — the "where does Otto's time
            # go" number, and what makes #126's pre-attempt work measurable.
            "stages": audit.stage_timings(entries)}


def _insights(days):
    """`insights.report` plus the live health it cannot derive from the trail: which pool models
    last failed, which are marked down, and whether the global pause is engaged."""
    calls, oldest = insights.ledger_rows(days)
    r = insights.report(engine.iter_audit_entries(), calls, days=days, ledger_oldest=oldest)
    try:
        unhealthy = gateway.unhealthy_models()
    except Exception:  # noqa: BLE001 - a broken models.json must not blank the whole report
        unhealthy = []
    r["health"] = {"unhealthy_models": unhealthy, "down": gateway.stats().get("down") or {},
                   "estop": estop.status()}
    r["data_health"] = datahealth.report()
    return r


def _audit_view(wid="", cap="", verified="", offset=0, limit=0):
    """The Audit tab's payload (issue #95): entries across ALL rotated segments, newest first,
    server-side filtered by workflow id / capability / verify verdict. `capabilities` lists the
    distinct cap names over the UNFILTERED trail so the filter dropdown doesn't shrink as you
    narrow. Token totals/segments reflect the filtered view.

    `offset`/`limit` page the ENTRIES only (limit 0 = all): `count`, the cost and the token
    totals stay over the whole filtered view, so the header doesn't shrink to one page's sum."""
    entries, all_caps = [], set()
    for e in engine.iter_audit_entries():
        if e.get("capability"):
            all_caps.add(e["capability"])
        if wid and (e.get("workflow") or "") != wid:
            continue
        if cap and (e.get("capability") or "") != cap:
            continue
        if verified == "true" and e.get("verified") is not True:
            continue
        if verified == "false" and e.get("verified") is not False:
            continue
        entries.append(e)
    # Token usage is the real resource on a Claude subscription; segment it by the model that
    # ran each attempt so an expensive tier (e.g. everything on Opus) stays visible. cost_usd
    # is kept but is only an API-equivalent estimate.
    by_model, total_tokens = {}, {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    for e in entries:
        tok = e.get("tokens")
        if not tok:
            continue
        agg = by_model.setdefault(
            e.get("model") or "unknown",
            {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "runs": 0})
        agg["runs"] += 1
        for k in total_tokens:
            agg[k] += tok.get(k, 0) or 0
            total_tokens[k] += tok.get(k, 0) or 0
    newest = list(reversed(entries))
    offset = max(0, offset)
    return {
        "entries": newest[offset:offset + limit] if limit > 0 else newest[offset:],
        "count": len(entries),
        "offset": offset,
        "limit": limit,
        "total_cost": round(sum(e.get("cost_usd", 0) or 0 for e in entries), 4),
        "tokens_by_model": by_model,
        "total_tokens": total_tokens,
        "capabilities": sorted(all_caps),
        "filter": {"wid": wid, "cap": cap, "verified": verified},
    }


CAPS = registry.load()
POLICY = policy.load()
registry.apply_policy(CAPS, POLICY)


def _set_policy(new):
    """Swap the live policy in ONE assignment.

    The server is threaded, so concurrent GETs iterate POLICY (`policy.all_mcps`,
    `unhealthy_count`, `mcp_client.unservable`) while a POST rewrites it. Mutating the live dict
    in place — emptying and refilling it, or assigning one key — gives a reader landing mid-write
    an empty policy or a bare `RuntimeError: dictionary changed size during iteration`. Rebinding
    the name is atomic: every reader sees either the whole old dict or the whole new one, and the
    one it is already walking stays intact underneath it. That is what the grep guard in
    `HttpApiTests` pins, so this docstring must not spell the forbidden form out.

    Readers must therefore never hold POLICY across a yield point and expect it to update — they
    don't; each reads the global once per request."""
    global POLICY
    POLICY = new
    return new


def rebuild():
    """Re-discover capabilities (after a custom one is added/removed) + re-apply policy."""
    global CAPS
    CAPS = registry.load()
    registry.apply_policy(CAPS, POLICY)


class Handler(RunRoutes, IngressRoutes, MemoryRoutes, AdminRoutes, BenchRoutes,
              BaseHTTPRequestHandler):
    def _takes_gzip(self):
        for part in (self.headers.get("Accept-Encoding") or "").lower().split(","):
            name, _, q = part.partition(";")
            if name.strip() == "gzip":
                return not re.fullmatch(r"\s*q=0(\.0*)?\s*", q)
        return False

    def _send(self, code, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else body
        packed = len(data) >= _GZIP_MIN and ctype.startswith(_GZIP_TYPES) and self._takes_gzip()
        if packed:
            data = gzip.compress(data, compresslevel=5, mtime=0)
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            if packed:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(data)))
            # Local single-user app whose state changes constantly (admin edits, runs, audit).
            # Without this the browser heuristically caches GET JSON, so a re-fetch after an
            # edit (e.g. loadAdmin() after adding a project repo) serves the stale body and the
            # change only shows on a full page reload.
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionError):
            pass  # client went away before we finished responding — nothing to do

    def _json_body(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        if n > _MAX_BODY:
            raise PayloadTooLarge()
        # A body must SAY it is JSON (#3): a text/plain one is what a cross-site "simple
        # request" sends without a preflight. An empty body has nothing to mislabel.
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if n and ctype != "application/json":
            raise UnsupportedMediaType()
        try:
            body = json.loads(self.rfile.read(n) or "{}")
        except ValueError:
            raise BadRequest("the request body is not valid JSON") from None
        return _check_body(self.path, body)

    def _csrf_ok(self):
        """Is this POST allowed to mutate state? This is the BROWSER half of the guard (the API
        token, `_authed`, is the other): without it ANY page the user visits can drive a write run,
        approve its own gate, or rewrite policy: a cross-origin `fetch` with a text/plain body is
        a "simple request", so it needs no preflight and the attacker never has to read the reply.
        The port is guessable (_bind walks PORT..PORT+40).

        Browsers always send Origin on a POST; a non-browser client (curl, tests, the webhook
        senders) sends none, so absent == allowed. Sec-Fetch-Site is the stronger signal when
        present. /api/events/ is exempt — it carries its own HMAC (see _handle_event)."""
        if self.path.startswith("/api/events/"):
            return True
        site = self.headers.get("Sec-Fetch-Site")
        if site and site not in ("same-origin", "none"):
            return False
        origin = (self.headers.get("Origin") or "").strip().rstrip("/")
        if not origin:
            return True
        if origin == "null":
            return False        # sandboxed iframe / file:// — opaque, so never trusted
        if origin in _ALLOWED_ORIGINS:
            return True
        try:
            u = urlparse(origin)
            port = u.port            # .port is what raises on a malformed one, not urlparse()
        except ValueError:
            return False
        return u.hostname in _LOCAL_HOSTS and port == self.server.server_address[1]

    def _authed(self):
        """Does this request carry the install's API token (#217)? `_csrf_ok` only stops a
        browser: a run's shell can omit or forge Origin, so every /api/* route needs this too."""
        return api_auth.authed(self.headers, self.server.server_address[1])

    def _https(self):
        """Did the browser reach us over TLS? Only via a terminating tunnel/proxy. A spoofed
        header just makes the cookie stricter, so trusting it costs nothing."""
        if (self.headers.get("X-Forwarded-Proto") or "").lower() == "https":
            return True
        u = urlparse(config.CLICK_URL)
        return u.scheme == "https" and (self.headers.get("Host") or "").lower() == u.netloc.lower()

    def _start_session(self, code, location=None):
        """Mint a browser session and answer with its cookie: a 302 home, or `{"ok": true}`."""
        port = self.server.server_address[1]
        sid = api_auth.new_session(self.headers.get("User-Agent") or "")
        self._send_cookie(code, api_auth.set_cookie_header(port, sid, self._https()), location)

    def _send_cookie(self, code, cookie, location=None):
        data = b"" if location else b'{"ok": true}'
        try:
            self.send_response(code)
            self.send_header("Set-Cookie", cookie)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionError):
            pass

    def _refuse_unauthed(self):
        self._send(401, json.dumps({"error": "not logged in — run ./run.sh login and open the "
                                             "link it prints", "login": True}))

    def _login(self):
        """GET /login?code=<single-use code> — swap a code minted by `./run.sh login` for the
        HttpOnly cookie. The token itself never rides a URL, so browser history keeps only a
        spent code."""
        code = (parse_qs(urlparse(self.path).query).get("code") or [""])[0]
        if not api_auth.redeem_login_code(code):
            return self._send(403, b"Login link expired or already used. Run ./run.sh login "
                                   b"again.", "text/plain; charset=utf-8")
        self._start_session(302, "/")

    def _post_login(self, body):
        """POST /login {"token": ...} — the login screen's paste path, for a browser that can't
        open the `./run.sh login` link (a phone over a tunnel). Same cookie, same token check."""
        if not api_auth.valid(str(body.get("token") or "").strip()):
            time.sleep(0.5)                 # a guess costs time; 256 bits make guessing moot anyway
            return self._send(401, json.dumps({"error": "that is not this install's token"}))
        self._start_session(200)

    def _post_logout(self, body):
        """POST /api/logout — end THIS browser's session (the cookie it sent)."""
        port = self.server.server_address[1]
        api_auth.revoke_session(sid=api_auth.cookie_session(self.headers, port))
        self._send_cookie(200, api_auth.clear_cookie_header(port))

    def _post_sessions_revoke(self, body):
        """POST /api/sessions/revoke {"id"} — end another browser's session (a lost phone)."""
        if not api_auth.revoke_session(public_id=str(body.get("id") or "")):
            return self._send(404, json.dumps({"error": "no such session"}))
        self._send(200, json.dumps({"ok": True}))

    def _static(self, path):
        """Serve web/css/*.css, web/js/*.js and web/icons/*.png — the UI's own assets, nothing else.

        `index.html` is the tag list; the stylesheets and the view modules it pulls live
        beside it. The allowlist is (one directory, one extension) with the basename taken
        AFTER os.path.basename, so `..%2f` and a nested path both collapse to a name that
        either exists in that one directory or 404s. Sent `no-store` like every other
        response: that is what makes a UI edit ship on a plain refresh rather than a
        cache-buster, and these are localhost bytes.
        """
        kind, _, name = path.split("?", 1)[0].lstrip("/").partition("/")
        ext, ctype = {"css": ("css", "text/css; charset=utf-8"),
                      "js": ("js", "text/javascript; charset=utf-8"),
                      "icons": ("png", "image/png")}.get(kind, (None, None))
        if not ctype or name != os.path.basename(name) or not name.endswith("." + ext):
            return self._send(404, b"not found", "text/plain")
        try:
            with open(os.path.join(HERE, "web", kind, name), "rb") as f:
                self._send(200, f.read(), ctype)
        except OSError:
            self._send(404, b"not found", "text/plain")

    def _get_attachment(self, aid):
        """Serve one upload back to the chat. Only a raster image renders inline; anything else,
        SVG and HTML included, downloads as opaque bytes — this origin is the unauthenticated
        API's, so an uploaded page rendered here could drive it."""
        meta = attachments.get(aid)
        if not meta:
            return self._send(404, b"not found", "text/plain")
        with open(meta["path"], "rb") as f:
            data = f.read()
        inline = meta["type"] in attachments.INLINE_IMAGES
        try:
            self.send_response(200)
            self.send_header("Content-Type", meta["type"] if inline else "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
            # A header is latin-1: a non-ASCII name rides RFC 5987's `filename*`, never raw.
            plain = meta["name"].encode("ascii", "replace").decode().replace("?", "_")
            self.send_header("Content-Disposition",
                             f'{"inline" if inline else "attachment"}; filename="{plain}"; '
                             f"filename*=UTF-8''{quote(meta['name'])}")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionError):
            pass

    def _post_attachment(self):
        """POST /api/attachments — one file as the RAW body, its name in `X-Filename`
        (URI-encoded). Raw, not JSON: base64 would put a screenshot past `_MAX_BODY`, and the
        limit here is the attachment setting instead. Returns the id a submit then names."""
        n = int(self.headers.get("Content-Length", 0) or 0)
        limit = int(config.setting("attachment_max_mb")) * 1024 * 1024
        if n > limit:
            # Drain before answering: a reply to an unread body resets the connection, and the
            # browser then reports "could not reach Otto" instead of the limit. Bounded, not unbounded.
            left = min(n, 4 * limit)
            while left > 0 and (chunk := self.rfile.read(min(left, 1 << 20))):
                left -= len(chunk)
            self._send(413, json.dumps(
                {"error": f"file exceeds {config.setting('attachment_max_mb')} MB"})); return
        data = self.rfile.read(n) if n else b""
        try:
            meta = attachments.store(unquote(self.headers.get("X-Filename") or ""), data)
        except ValueError as e:
            self._send(400, json.dumps({"error": str(e)})); return
        self._send(200, json.dumps(attachments.public(meta)))

    def _attachments_param(self, body):
        """Resolve a body's attachment ids to trusted metas. Returns (metas, error)."""
        ids = body.get("attachments") or []
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            return None, "'attachments' must be a list of ids"
        cap = int(config.setting("attachment_max_count"))
        if len(ids) > cap:
            return None, f"at most {cap} attachments per message"
        metas, missing = attachments.resolve(ids)
        if missing:
            return None, "attachment expired or unknown: " + ", ".join(missing)
        return metas, None

    def do_GET(self):
        """Same error envelope do_POST has had all along.

        Without it a raising GET branch produced a socketserver traceback and a closed socket,
        which the UI reads as "Couldn't load..." with no server-side detail and no status code to
        act on. Every GET here is a read, so there is nothing to release or roll back — the
        envelope only has to turn the exception into a response."""
        try:
            self._dispatch_get()
        except PayloadTooLarge:            # unreachable on a GET, kept so the two agree
            self._send(413, json.dumps({"error": "payload too large"}))
        except Exception as e:  # noqa: BLE001 - return the error to the UI
            self._send(500, json.dumps({"error": str(e)}))

    def _query(self, name):
        """One query-string value, or ""."""
        return (parse_qs(urlparse(self.path).query).get(name) or [""])[0]

    def _dispatch_get(self):
        if self.path.startswith("/api/") and not self._authed():
            return self._refuse_unauthed()
        path = self.path.split("?", 1)[0]
        handler = _GET_ROUTES.get(path) or next(
            (h for prefix, h in _GET_PREFIXES if path.startswith(prefix)), None)
        if handler is None:
            self._send(404, "not found", "text/plain")
            return
        handler(self)

    def _get_index(self):
        """GET /"""
        with open(os.path.join(HERE, "web", "index.html"), "rb") as f:
            self._send(200, f.read(), "text/html; charset=utf-8")

    def _get_static(self):
        """GET /css/*"""
        self._static(self.path)

    def _get_manifest(self):
        """GET /manifest.webmanifest"""
        # The home-screen install record: name, standalone display and the PNG icons.
        with open(os.path.join(HERE, "web", "manifest.webmanifest"), "rb") as f:
            self._send(200, f.read(), "application/manifest+json")

    def _get_attachment_file(self):
        """GET /api/attachments/*"""
        self._get_attachment(self.path[len("/api/attachments/"):].split("?", 1)[0])

    def _get_sessions(self):
        """GET /api/sessions"""
        self._send(200, json.dumps({"sessions": api_auth.list_sessions(
            api_auth.cookie_session(self.headers, self.server.server_address[1]))}))

    def _get_health(self):
        """GET /api/health"""
        # `mcp.unhealthy` and `models.broken` both read CACHED health (no slow re-poll, no
        # probe) so any tab can feed the Admin-tab warning badge cheaply on its poll.
        broken = gateway.unhealthy_models()
        self._send(200, json.dumps({"temporal": TEMPORAL_OK, "connected": _temporal_connected(),
                                    # Which Otto is actually serving this tab. The sha is the
                                    # half the version can't answer: Otto runs from a working
                                    # checkout, so a release tag and every commit after it
                                    # report the same number.
                                    "version": config.VERSION, "revision": config.revision(),
                                    "gateway": gateway.stats(),
                                    "plan_mode": config.setting("plan_mode"),
                                    "mcp": {"unhealthy": policy.unhealthy_count(POLICY)},
                                    # Did the last push a human is blocked behind actually
                                    # leave the machine? A silently-failed one is invisible
                                    # otherwise: the run parks at its gate, the phone stays
                                    # quiet, and the gate deadline declines it a day later.
                                    "ntfy": delivery.health(),
                                    "models": {"unhealthy": len(broken), "broken": broken},
                                    # Folded in rather than given its own poller: it is one
                                    # os.stat, and every tab already polls this endpoint on a
                                    # 15s badge tick AND before every turn (refreshHealth), so
                                    # the pause reaches the header with no extra request.
                                    "estop": estop.status(),
                                    # Same reasoning: one small file read, and the header's
                                    # Factory dot must be visible from every tab.
                                    "factory": {k: v for k, v in factory.load().items()
                                                if k in ("enabled", "repo", "slug", "held")},
                                    # The header's QUIET chip: held-push count +
                                    # whether quiet hours are on now. One file read.
                                    "digest": digest.status(),
                                    "update": updater.summary(),
                                    "uptime_s": int(time.time() - _START_TIME)}))

    def _get_doctor(self):
        """GET /api/doctor"""
        # Environment doctor (portability): which features are silently degraded on THIS
        # install. Live checks (gh auth, local-model probes) — slow-ish, on demand only.
        checks = doctor.run_checks(caps=CAPS)
        self._send(200, json.dumps({"checks": checks, **doctor.summary(checks)}))

    def _get_wf_state(self):
        """GET /api/wf"""
        wid = self._query("id")
        self._send(200, json.dumps(tc.run(_wf_state(wid))))

    def _get_progress(self):
        """GET /api/progress"""
        wid = self._query("id")
        self._send(200, json.dumps(_run_progress(wid)))

    def _get_run_events(self):
        """GET /api/run/events"""
        q = parse_qs(urlparse(self.path).query)
        try:
            attempt, since = int((q.get("attempt") or [""])[0]), int((q.get("since") or ["0"])[0])
        except ValueError:
            self._send(400, json.dumps({"error": "attempt and since must be integers"}))
            return
        self._send(200, json.dumps(_run_events((q.get("id") or [""])[0], attempt, since)))

    def _get_run_detail(self):
        """GET /api/run/detail"""
        wid = self._query("id")
        self._send(200, json.dumps(_run_detail(wid)))

    def _get_capabilities(self):
        """GET /api/capabilities"""
        self._send(200, json.dumps([
            {"name": c.name, "kind": c.kind, "risk": c.risk,
             "enabled": c.enabled, "description": c.description}
            for c in CAPS
        ]))

    def _get_memory(self):
        """GET /api/memory"""
        # GLOBAL facts only, newest first — same scope this endpoint always had. Per-project
        # namespaces stay unlisted here (engine.memory_events(every=True) exposes them).
        mem = engine.memory_events()
        facts_total = sum(len(e.get("facts", [])) for e in mem)
        self._send(200, json.dumps({
            "events": list(reversed(mem)),
            "count": len(mem),
            "facts_total": facts_total,
        }))

    def _get_solutions(self):
        """GET /api/solutions"""
        # Solved-task approaches (issue #66) — how a verified run accomplished its task,
        # recalled into similar future runs. A second store beside facts.
        sols = engine.solutions()
        self._send(200, json.dumps({"solutions": sols, "count": len(sols)}))

    def _get_behaviors(self):
        """GET /api/behaviors"""
        # Behaviour rules (issue #68) — how the user wants the agent to work, injected as
        # directives. A third store beside facts and solutions.
        rules = engine.behaviors()
        self._send(200, json.dumps({"behaviors": rules, "count": len(rules)}))

    def _get_memory_gc_status(self):
        """GET /api/memory/gc/status"""
        self._send(200, json.dumps(memory_gc.status()))

    def _get_memory_gc_run(self):
        """GET /api/memory/gc/run"""
        self._send(200, json.dumps(memory_gc.run_now_status()))

    def _get_knowledge(self):
        """GET /api/knowledge"""
        # Imported reference docs (issue #67) — RAG-retrieved + injected on fresh runs.
        docs = knowledge.documents()
        # only LOCAL models can embed (Claude has no embeddings API) — offer those for the picker
        embed_models = [m["name"] for m in gateway.load().get("pool", [])
                        if gateway.is_local(m)]
        self._send(200, json.dumps({"docs": docs, "count": len(docs),
                                    "settings": knowledge.settings(), "embed_models": embed_models}))

    def _get_audit_content(self):
        """GET /api/audit/content"""
        q = parse_qs(urlparse(self.path).query)
        wid = (q.get("wid") or [""])[0]
        at = (q.get("at") or [""])[0]
        attempt_raw = (q.get("attempt") or [""])[0]
        attempt = int(attempt_raw) if attempt_raw.strip().isdigit() else None
        self._send(200, json.dumps(_audit_content(wid, at, attempt)))

    def _get_audit(self):
        """GET /api/audit"""
        q = parse_qs(urlparse(self.path).query)
        num = lambda k: int(v) if (v := (q.get(k) or [""])[0]).isdecimal() else 0
        self._send(200, json.dumps(_audit_view(
            wid=(q.get("wid") or [""])[0], cap=(q.get("cap") or [""])[0],
            verified=(q.get("verified") or [""])[0],
            offset=num("offset"), limit=min(num("limit"), 1000))))

    def _get_models(self):
        """GET /api/models"""
        cfg = gateway.load()
        # The Admin view asking for the models IS the refresh trigger. Safe to keep inline
        # (unlike the MCP health check, which moved off /api/policy): only stale LOCAL entries
        # are probed and a GET /models is milliseconds — a Claude probe is a real `claude -p`
        # turn and waits for the Recheck button below.
        health = gateway.probe_models(cfg=cfg)     # needs the REAL keys — mask after
        safe = gateway.masked(cfg)
        self._send(200, json.dumps({"pool": safe["pool"], "assign": cfg["assign"],
                                    "endpoints": gateway.endpoints(safe),
                                    "cap_exec": cfg.get("cap_exec", {}),
                                    "cap_local_exec": cfg.get("cap_local_exec", {}),
                                    # Pins naming a pool label that no longer exists. They
                                    # are silently ignored at dispatch, so Admin has to say
                                    # so — otherwise the panel shows the operator's pick
                                    # while every run uses the default model.
                                    "dangling": cfg.get("dangling", {}),
                                    "kinds": list(gateway.KINDS),
                                    "hosted_hosts": list(gateway.HOSTED_HOSTS),
                                    # What a Claude fallback lands on when the pool holds no
                                    # Claude entry at all — now reachable, since Admin can
                                    # delete those rows. It is a model id, NOT a pool label,
                                    # so nothing in the table would otherwise name it.
                                    "router_model": config.ROUTER_MODEL,
                                    "health": health,
                                    "tasks": gateway.TASKS}))

    def _get_onboarding(self):
        """GET /api/onboarding"""
        st = onboarding.state()
        # Only when a wizard is about to show: it opens by itself, or Setup asked (?warm=1).
        # Every page load GETs this, and a finished install must not probe Slack/gh each time.
        if st["auto_open"] or "warm=1" in self.path:
            # An explicit ask (Setup) skips the throttle; each lookup still backs off its own
            # failures, so this cannot hammer Slack or GitHub. Nothing here spawns MCP
            # servers — that is the POST /api/onboarding/recheck, behind the origin check.
            _warm_onboarding_caches(force="warm=1" in self.path)
        self._send(200, json.dumps(st))

    def _get_settings(self):
        """GET /api/settings"""
        # UI-editable runtime knobs (config._SETTING_SPECS). Each entry carries value + kind +
        # env var + env_pinned so Admin can render an env-pinned knob as locked instead of
        # offering a control whose clicks env precedence would silently discard.
        # `secrets` rides along READ-ONLY (presence + source per secret, never a value). The
        # helper command is not in _SETTING_SPECS on purpose — see config.SECRET_COMMAND.
        self._send(200, json.dumps({"settings": config.settings_all(),
                                    "secrets": config.secret_status()}))

    def _get_runbooks(self):
        """GET /api/runbooks"""
        # One list: scheduled runbooks (cron) and on-demand ones. `/api/schedules` stays as an
        # alias so an open tab from before the rename keeps working until it reloads.
        # `order` is the operator's manual row order and rides alongside the rows rather
        # than sorting them here: the tab splits them into two sections and each has its own
        # fallback sort for a runbook the order doesn't name yet.
        self._send(200, json.dumps({"jobs": scheduler.list(), "temporal": TEMPORAL_OK,
                                    "tz": scheduler.local_tz_name() or "UTC",
                                    "order": runbooks.order(),
                                    "caps": [c.name for c in CAPS if c.enabled]}))

    def _get_runbook(self):
        """GET /api/runbook/*"""
        # ONE runbook's full definition (doc + steps), kept out of the list endpoint so the
        # tab's poll doesn't carry every runbook's prose on every refresh.
        rid = self.path.rsplit("/", 1)[-1]
        rb = runbooks.get(rid)
        if not rb:
            self._send(404, json.dumps({"error": "no such runbook"})); return
        self._send(200, json.dumps({"id": rid, "runbook": rb}))

    def _get_board(self):
        """GET /api/board"""
        if not TEMPORAL_OK:
            self._send(200, json.dumps({"temporal": False, "items": []})); return
        try:
            items = tc.run(_board())
        except Exception as e:  # noqa: BLE001
            # 502, not 200 with an empty `items`: a failed read is not an empty board, and
            # under 200 the two are the same document to every client (issue #48).
            self._send(502, json.dumps({"temporal": True, "items": [],
                                        "error": str(e)[:200], "ui": TEMPORAL_UI})); return
        self._send(200, json.dumps({"temporal": True, "items": items, "ui": TEMPORAL_UI}))

    def _get_board_full(self):
        """GET /api/board/full"""
        # The untruncated result for one card's detail modal — kept OUT of /api/board (polled
        # every few seconds) so that list stays light regardless of how large any run's result is.
        if not TEMPORAL_OK:
            self._send(503, json.dumps({"error": "Temporal not available"})); return
        wid = self._query("id").strip()
        if not wid:
            self._send(400, json.dumps({"error": "missing 'id'"})); return
        try:
            self._send(200, json.dumps(tc.run(_board_full_result(wid))))
        except Exception as e:  # noqa: BLE001
            # 502, not 200: every client list loader reads `.json()` then `d.items or []`,
            # so an error under 200 renders as an EMPTY result rather than a failed one, and
            # `util.postJSON` has to treat an `error` key as a failure to compensate.
            self._send(502, json.dumps({"error": str(e)[:200]}))

    def _get_needs_you(self):
        """GET /api/needs-you"""
        # Unified "what needs a human / what failed / what's in flight" + health strip.
        if not TEMPORAL_OK:
            self._send(200, json.dumps({"temporal": False, "buckets": {}, "counts": {},
                                        "health": {"temporal": False}})); return
        try:
            data = tc.run(_needs_you())
        except Exception as e:  # noqa: BLE001
            self._send(200, json.dumps({"temporal": True, "buckets": {}, "counts": {},
                                        "health": {"temporal": True}, "error": str(e)[:200]})); return
        self._send(200, json.dumps({"temporal": True, **data}))

    def _get_update(self):
        """GET /api/update"""
        self._send(200, json.dumps(_update_status()))

    def _get_estop(self):
        """GET /api/estop"""
        # Global pause state. Cheap (one os.stat) — safe for the header to poll.
        self._send(200, json.dumps(estop.status()))

    def _get_costs(self):
        """GET /api/costs"""
        # Spend observability, aggregated from the audit log (no Temporal needed).
        self._send(200, json.dumps(_costs()))

    def _get_stats(self):
        """GET /api/stats"""
        # Per-capability reliability scorecard (issue #102), aggregated from the audit log
        # (no Temporal needed) plus the gateway's per-tier fallback counters.
        self._send(200, json.dumps(_stats()))

    def _get_insights(self):
        """GET /api/insights"""
        # The Audit tab's health report: by cause, by judge, by tier, against the window
        # before it. One trail scan, like /api/stats.
        q = parse_qs(urlparse(self.path).query)
        raw = (q.get("days") or ["7"])[0]
        days = int(raw) if raw.isdecimal() and 0 < int(raw) <= 365 else 7
        self._send(200, json.dumps(_insights(days)))

    def _get_board_health(self):
        """GET /api/board-health"""
        # Cheap health strip for the Board tab (schedules + cost only — no per-workflow queries).
        self._send(200, json.dumps(_board_health()))

    def _get_bundle_export(self):
        """GET /api/bundle/export"""
        self._send(200, json.dumps(policy.export_bundle(), indent=2))

    def _get_profile_sections(self):
        """GET /api/profile/sections"""
        self._send(200, json.dumps({"sections": [{"id": k, "label": snapshot.LABELS.get(k, k)}
                                                 for k in snapshot.SECTIONS]}))

    def _get_profile_export(self):
        """GET /api/profile/export"""
        # The config snapshot (#166), secret-free; `?sections=a,b` exports only those.
        raw = (parse_qs(urlparse(self.path).query).get("sections") or [None])[0]
        try:
            snap = snapshot.export([x for x in raw.split(",") if x] if raw is not None else None)
        except ValueError as e:
            self._send(400, json.dumps({"error": str(e)}))
        else:
            self._send(200, json.dumps(snap, indent=2))

    def _get_event_rules(self):
        """GET /api/event-rules"""
        self._send(200, json.dumps({
            "rules": events.load_rules(),
            "enabled": events.enabled(),         # OTTO_EVENT_SECRET set?
            "caps": [c.name for c in CAPS if c.enabled],  # for the rule form's capability picker
        }))

    def _get_slack_triggers(self):
        """GET /api/slack-triggers"""
        self._send(200, json.dumps({
            "rules": slack_triggers.load_rules(),
            "caps": [c.name for c in CAPS if c.enabled],
            "tokens": {"bot": slack.token_set(slack.BOT), "user": slack.token_set(slack.USER)},
            **slack_triggers.status(),
        }))

    def _get_board_config(self):
        """GET /api/board-config"""
        # GitHub Projects board used as the async work queue (distinct from /api/board, the
        # on-screen swarm/approval Board tab).
        bcfg = board.load()
        self._send(200, json.dumps({
            "config": bcfg,
            "url": board.project_url(bcfg),      # link the operator back to the board
            "temporal": TEMPORAL_OK,             # the poller needs Temporal
            "poll": board.poll_status() if TEMPORAL_OK else {"exists": False},
            "caps": [c.name for c in CAPS if c.enabled],  # for the label->cap picker
        }))

    def _get_factory(self):
        """GET /api/factory"""
        # Factory mode (factory.py): the one switch, its knobs and where the line stands.
        st = factory.status()
        self._send(200, json.dumps({
            "state": st, "temporal": TEMPORAL_OK,
            "repos": [r["name"] for r in workspace.git_repos()],
            "board": board.project_url(board.load()),
            # The allowlist's choices: enabled servers only, from the CACHED health read.
            "mcps": [{"name": m["name"], "display": m.get("display") or m["name"],
                      "source": m["source"]}
                     for m in policy.all_mcps(policy.load()) if m["enabled"]],
        }))

    def _get_sweep(self):
        """GET /api/sweep"""
        # STATE ONLY: no source is read here, so the Events tab never waits on GitHub/Slack.
        st = sweep.state()
        self._send(200, json.dumps({
            "config": sweep.load(), "sources": sweep_sources.catalog(),
            "temporal": TEMPORAL_OK,
            "schedule": sweep.schedule_status() if TEMPORAL_OK else {"exists": False},
            "last": st.get("last"), "recent": (st.get("recent") or [])[-20:][::-1]}))

    def _get_pr_review_config(self):
        """GET /api/pr-review-config"""
        # Auto-review of PRs assigned to the operator (the GitHub ingress's pull half).
        # `pending` reads STATE ONLY — no gh call — so the Events tab's load time never
        # depends on GitHub being reachable.
        pcfg = pr_review.load()
        self._send(200, json.dumps({
            "config": pcfg,
            "temporal": TEMPORAL_OK,             # the poller needs Temporal
            "viewer": pr_review.viewer(),        # who `gh` is authenticated as
            "poll": pr_review.poll_status() if TEMPORAL_OK else {"exists": False},
            "reviews": pr_review.pending(pcfg),
            "cap": pr_review.review_cap(pcfg),
            # The registered project repos, so the config form ticks boxes instead of
            # asking the operator to retype slugs Otto already holds.
            "known_repos": pr_review.known_repos(),
            "registered_repos": registry.registered_count(),   # any forge — the guide's count
            "caps": [c.name for c in CAPS if c.enabled],
        }))

    def _get_pr_review_chat(self):
        """GET /api/pr-review/chat"""
        # Does this chat thread hold a PR review, and what would the button do? Asked by
        # the Chat view when a thread is opened — the actions live beside the review the
        # operator is reading, not in the Events tab.
        cid = self._query("key")
        row = pr_review.for_chat(cid)
        pcfg2 = pr_review.load()
        self._send(200, json.dumps({
            "review": row,
            "approve_on_pass": bool(pcfg2.get("approve_on_pass")),
            "auto_post": bool(pcfg2.get("auto_post")),
        }))

    def _get_slack_config(self):
        """GET /api/slack-config"""
        # Slack listener (a pull ingress). TWO identities share one poll schedule: the owner's
        # own account (user token) and the bot user (bot token) — each separately switchable,
        # so the UI needs a token/self pair for each.
        scfg = slack.load()
        self._send(200, json.dumps({
            "config": scfg,
            "temporal": TEMPORAL_OK,             # the poller needs Temporal
            "token_set": slack.token_set(),      # OTTO_SLACK_USER_TOKEN present?
            "self": slack.whoami() if slack.token_set() else None,
            "bot_token_set": slack.token_set(slack.BOT),   # OTTO_SLACK_BOT_TOKEN present?
            "bot_self": slack.whoami(slack.BOT) if slack.token_set(slack.BOT) else None,
            # A token missing a scope polls happily and answers nobody — the one setup
            # failure with no symptom. Cached per process (one auth.test per identity).
            "scopes": slack.scope_gaps(slack.USER, scfg),
            "bot_scopes": slack.scope_gaps(slack.BOT, scfg),
            # The scopes the setup guide tells the operator to add — served from the table
            # scope_gaps checks against, so the guide can't drift from what is enforced.
            "scope_catalog": {k: slack.scope_catalog(i, scfg) for k, i in
                              (("user", slack.USER), ("bot", slack.BOT))},
            # off|nobody|test|on per identity — the setup guide's "done", by slack's rule.
            "answering": {k: slack.answering_state(i, scfg) for k, i in
                          (("user", slack.USER), ("bot", slack.BOT))},
            "socket": slack_socket.status(),   # instant delivery for the bot, if configured
            "poll": slack.poll_status() if TEMPORAL_OK else {"exists": False},
            "caps": [c.name for c in CAPS if c.enabled],  # for the optional pinned-cap picker
        }))

    def _get_repos(self):
        """GET /api/repos"""
        # Allowlisted git repos a task can be run against in an isolated workspace (#57).
        self._send(200, json.dumps({"repos": [
            {"name": r["name"], "origin": r["origin"]} for r in workspace.git_repos()]}))

    def _get_repos_available(self):
        """GET /api/repos/available"""
        # The add-repo picker's list. Shells out to `gh`, so only the open modal awaits it.
        rows, err = repos.available()
        if rows is None:
            self._send(502, json.dumps({"error": "could not list your GitHub repos: " + err}))
        else:
            have = {s.lower() for s in registry.project_slugs()}
            for r in rows:
                r["registered"] = r["slug"].lower() in have
            self._send(200, json.dumps({"repos": rows}))

    def _get_chats(self):
        """GET /api/chats"""
        rows = chats.list_summaries(self._query("q"))
        hints = workstreams.suggest([c["id"] for c in rows if not c["workstream"]])
        for c in rows:
            c["ws_suggest"] = hints.get(c["id"])
        self._send(200, json.dumps({"chats": rows}))

    def _get_workstreams(self):
        """GET /api/workstreams"""
        self._send(200, json.dumps({"workstreams": workstreams.list_all()}))

    def _get_workstreams_get(self):
        """GET /api/workstreams/get"""
        wsid = self._query("id")
        ws = workstreams.get(wsid)
        self._send(200 if ws else 404, json.dumps(ws or {"error": "no such workstream"}))

    def _get_chats_get(self):
        """GET /api/chats/get"""
        cid = self._query("id")
        self._send(200, json.dumps(chats.get(cid) or {}))

    def _get_mcp_tools(self):
        """GET /api/mcp/tools"""
        # ONE server's tool list with each tool's safe/gated tag (issue #193). CACHE ONLY:
        # listing a server SPAWNS it, and a GET is reachable cross-site (`_csrf_ok` guards
        # POSTs), so the spawn is `POST /api/mcp/tools/list`.
        nm = self._query("name")
        self._send_mcp_tools(nm, spawn=False)

    def _get_mcp_def(self):
        """GET /api/mcp/def"""
        # ONE server, in the shape its edit form needs. Separate from /api/policy on
        # purpose: that payload is fetched on every Admin load and feeds the activation
        # gate, which shows variable NAMES only. Values (masked by key) travel just when
        # the operator opens the editor for this one server. Name comes from the query and
        # is resolved against the stored defs — nothing is echoed back that wasn't stored.
        nm = self._query("name")
        self._send(200, json.dumps(policy.mcp_editable(nm) or {}))

    def _get_policy(self):
        """GET /api/policy"""
        # `local_blockers`: MCP servers this cap declares that the LOCAL backend can't
        # serve (claude.ai connectors), so the Execution dropdown can refuse the local
        # options with a reason instead of letting the pick fail three attempts later.
        # `local_latched`: the models this cap has PROVED it cannot work on (three
        # consecutive judged failures). Same column, opposite provenance — one is declared
        # up front, the other is earned — and a latch nobody can see is a latch nobody can
        # undo, which is why it ships with its own clear button (/api/cap-latch/clear).
        latched = {}
        for (cap_name, model_name), e in gateway.cap_local_latches().items():
            if not e.get("expired"):
                latched.setdefault(cap_name, []).append(model_name)
        self._send(200, json.dumps({
            "capabilities": [
                {"name": c.name, "kind": c.kind, "risk": c.risk,
                 "enabled": c.enabled, "source": c.source, "description": c.description,
                 "prompt": c.prompt or "", "plugin": getattr(c, "plugin", None),
                 "tool_free": getattr(c, "tool_free", False),
                 # What the LOCAL backend will spawn for this cap, and what it COULD.
                 # Declared-empty is not "none": it means the servers are chosen by
                 # ranking the request, which a request that only points at a ticket
                 # cannot drive — which is the whole reason this is settable.
                 "declared_mcp": mcp_client.declared_servers(c),
                 "frontmatter_mcp": [n for n in mcp_client.declared_servers(c)
                                     if n not in (getattr(c, "declared_mcp", None) or [])],
                 "local_blockers": mcp_client.unservable(c, POLICY),
                 "local_latched": latched.get(c.name, []),
                 "tier": getattr(c, "tier", None),
                 "stock_kind": getattr(c, "stock_kind", None)}
                for c in CAPS
            ],
            # Cache only. This used to refresh, which put an ~8s `claude mcp list` (it health-
            # checks every server, with network timeouts) inside the request the Admin panel's
            # spinner waits on — once per TTL, i.e. exactly on the first open. The client now
            # renders from cache and refreshes health in the background via /api/mcp/recheck.
            "mcps": policy.all_mcps(POLICY),
            # The subset a LOCAL run can actually spawn (stdio, enabled, confirmed) —
            # the only valid picks for a per-capability declaration. Derived here, not in
            # the client: `all_mcps` also lists claude.ai connectors, which have nothing
            # to spawn and would render as choices that can never work.
            "servable_mcps": sorted(mcp_client.servable(POLICY)),
            "projects": registry.projects(),
            # per-project namespace + standing instructions (issue #69), keyed by path
            "project_meta": {p: registry.project_meta(p) for p in registry.projects()},
            "readTools": config.READ_TOOLS,
            "writeTools": config.WRITE_TOOLS,
        }))

    def _get_conventions(self):
        """GET /api/conventions"""
        # Cache-only (conventions.status never derives) — this is one of the fetches the
        # Admin spinner awaits, and deriving here would be N model calls per page load.
        self._send(200, json.dumps({
            "repos": [conventions.status(p) for p in registry.projects()]}))

    def _handle_event(self):
        """Event/webhook ingress: verify signature on the RAW body, normalize via a rule, and
        start an UNATTENDED workflow (skip clarify; writes gated on the rule's auto_approve)."""
        if not events.enabled():
            self._send(503, json.dumps({"error": "event ingress disabled — set OTTO_EVENT_SECRET"})); return
        if not TEMPORAL_OK:
            self._send(503, json.dumps({"error": "event ingress needs Temporal — run via ./run.sh"})); return
        n = int(self.headers.get("Content-Length", 0) or 0)
        if n > _MAX_BODY:
            self._send(413, json.dumps({"error": "payload too large"})); return
        raw = self.rfile.read(n) if n else b""
        sig = self.headers.get("X-Otto-Signature")
        ts = self.headers.get("X-Otto-Timestamp")
        # The timestamp is REQUIRED and is covered by the MAC, so check it first: an absent or
        # stale one means the signature could not have been minted for this moment, and saying
        # so plainly is more useful to a sender than a generic signature failure.
        if not events.timestamp_fresh(ts):
            self._send(401, json.dumps({"error": "missing or stale X-Otto-Timestamp"})); return
        if not events.verify_sig(raw, sig, ts):
            self._send(401, json.dumps({"error": "bad or missing signature"})); return
        # Paused: refuse BEFORE claiming the signature, which would make the sender's
        # retry-after-release look like a replay and drop the event for good. 503, not 409 — a
        # webhook sender should treat this as "try again later".
        if estop.blocked("events"):
            self._send(503, json.dumps({"error": "Otto is paused", "paused": True})); return
        if not events.claim_signature(sig):
            self._send(409, json.dumps({"error": "duplicate event (replay)"})); return
        # From here the signature is CLAIMED. Every path that doesn't commit a run must release
        # it, or the sender's retry with the identical body is swallowed as a duplicate for the
        # whole replay window and the alert is simply lost (issue #32). That includes a raising
        # _wf_start — a Temporal hiccup is exactly what a sender retries.
        # Released BEFORE the answer goes out: a sender retrying the moment it reads the response
        # must not find its own signature still claimed.
        committed = False
        try:
            code, body = self._start_event(raw)
            committed = code == 202
        finally:
            if not committed:
                events.release_signature(sig)
        self._send(code, json.dumps(body))

    def _start_event(self, raw):
        """`(status, body)` for one verified delivery. Only a 202 means a run started."""
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            return 400, {"error": "invalid JSON"}
        source = self.path[len("/api/events/"):].strip("/")
        norm = events.to_request(source, payload)
        if not norm:
            # No rule matched -> no-op. The claim IS released: nothing ran, and a rule the
            # operator adds a minute later must still see the sender's next delivery.
            return 200, {"ignored": True}
        cap = None
        if norm.get("cap"):
            # Resolve a pinned capability from the trusted registry (don't take risk from a rule).
            c = next((c for c in CAPS if c.name == norm["cap"]), None)
            if c is None:
                return 400, {"error": f"rule pins unknown capability '{norm['cap']}'"}
            cap = c.ref()
        wid = "evt-" + uuid.uuid4().hex
        # Each delivery opens its OWN Chat thread (keyed on its own wid): without one an
        # event run reached the audit trail and nobody's sidebar.
        tc.run(_wf_start(wid, {"request": norm["request"], "cap": cap, "unattended": True,
                               "approval": norm["approval"], "reply_to": norm.get("reply_to"),
                               "chat_key": wid, "chat_title": f"{source}: {norm['request']}"[:80],
                               "chat_labels": ["event"]}))
        return 202, {"id": wid, "request": norm["request"]}

    def do_POST(self):
        if not self._csrf_ok():
            self._send(403, json.dumps({"error": "cross-site request refused"})); return
        # The two routes with their own credential: the webhook HMAC, and the single-use
        # action token a notification button carries (it comes from a phone, with no cookie).
        # `/login` is how a logged-out browser gets in; it checks the pasted token itself.
        if not (self.path.startswith(("/api/events/", "/api/gate/")) or self.path == "/login"
                or self._authed()):
            return self._refuse_unauthed()
        try:
            if self.path.startswith("/api/events/"):
                return self._handle_event()        # reads the raw body itself (signature check)
            if self.path == "/api/attachments":
                return self._post_attachment()     # raw bytes, its own size limit
            body = self._json_body()
            if self.path == "/api/estop":
                # Engage/release the global pause. Origin-checked like every other mutating POST
                # (_csrf_ok above) — releasing the pause is exactly the kind of thing a page the
                # operator happens to visit must not be able to do on their behalf.
                if body.get("engaged"):
                    estop.engage(body.get("reason") or "")
                else:
                    estop.release()
                self._send(200, json.dumps(estop.status()))
                return
            # Early exit for the two routes that do expensive work BEFORE starting anything
            # (/api/continue runs the follow-up-handoff classifier, a model call). The
            # `Paused` handler below is the real guard and covers every other route.
            if estop.blocked("web") and self.path in ("/api/submit", "/api/continue"):
                self._send(409, json.dumps({"error": PAUSED_MSG, "paused": True})); return
            handler = _POST_ROUTES.get(self.path)
            if handler is None:
                for prefix, h in _POST_PREFIXES:
                    if self.path.startswith(prefix):
                        handler = h
                        break
            if handler is None:
                self._send(404, "not found", "text/plain")
                return
            return handler(self, body)
        except PayloadTooLarge:
            self._send(413, json.dumps({"error": "payload too large"}))
        except UnsupportedMediaType:
            self._send(415, json.dumps({"error": "Content-Type must be application/json"}))
        except BadRequest as e:
            self._send(400, json.dumps({"error": str(e)}))
        except Paused:
            self._send(409, json.dumps({"error": PAUSED_MSG, "paused": True}))
        except Exception as e:  # noqa: BLE001 - return the error to the UI
            self._send(500, json.dumps({"error": str(e)}))

    def _post_login_link(self, body):
        """POST /api/login-link — a single-use browser login link, for `./run.sh login`. A cookie
        belongs to the HOST it was set on, so a browser reaching Otto via OTTO_CLICK_URL (a tunnel)
        gets its own link; either one spends the same code."""
        code = api_auth.mint_login_code()
        urls = [f"http://localhost:{self.server.server_address[1]}/login?code={code}"]
        if os.environ.get("OTTO_CLICK_URL"):
            urls.append(f"{config.CLICK_URL.rstrip('/')}/login?code={code}")
        self._send(200, json.dumps({"url": urls[0], "urls": urls,
                                    "ttl_s": api_auth.LOGIN_CODE_TTL_S}))

    def log_message(self, *a):
        pass  # engine.trace() already prints a readable trace


# Two of `claude mcp list`'s 60s timeouts and a margin: a Re-check may queue behind another
# listing (listings are serialized) and then run its own.
_RECHECK_WAIT_S = 130
_WARM_EVERY_S = 60
_WARM = {"at": 0.0, "threads": []}
_WARM_LOCK = threading.Lock()


def _recheck_probes(mcp, only=None):
    """[(name, fn)] for a Re-check — each fn re-asks NOW and returns whether THAT lookup
    succeeded (its own outcome). `only`: a guide re-asks just what it reads."""
    probes = [("slack-scopes", lambda: all([slack.refresh_scopes(i) for i in (slack.USER, slack.BOT)
                                            if slack.token_set(i)]))]
    if shutil.which("gh"):
        # No `gh` is reported by onboarding itself ("`gh` not on PATH"); probing it would only
        # make every Re-check on a gh-less install say "the gh sign-in (failed)".
        probes.append(("gh-viewer", pr_review.refresh_viewer))
    if mcp:
        # `claude mcp list` starts every stdio server: only on the operator's explicit Re-check.
        # policy serializes listings, so two Re-checks never spawn the servers twice.
        probes.append(("mcp-list", policy.refresh_mcp_status))
    return [p for p in probes if only is None or p[0] in only]


def _recheck(mcp, only=None, wait=_RECHECK_WAIT_S):
    """Run this request's OWN probes in parallel and report {failed, incomplete}. No shared job,
    no coverage rules: every caller re-asks after its own click, so it can never read a result
    from before the fix it just made, nor wait on a probe it didn't ask for. Each lookup's own
    cache and backoff (and policy's listing lock) keep this from hammering anything."""
    probes = _recheck_probes(mcp, only)
    results = {}

    def run(name, fn):
        try:
            results[name] = bool(fn())
        except Exception:  # noqa: BLE001 — reported as failed, never raised further
            results[name] = False
    threads = [threading.Thread(target=run, args=p, daemon=True) for p in probes]
    for t in threads:
        t.start()
    deadline = time.time() + wait
    for t in threads:
        t.join(max(0.0, deadline - time.time()))
    done = dict(results)       # ONE snapshot: a late probe may still be writing
    return {"failed": sorted(n for n, ok in done.items() if not ok),
            "incomplete": sorted(n for n, _ in probes if n not in done)}


def _warm_onboarding_caches(force=False):
    """Fire-and-forget fill of the caches the wizard reads but never fills behind its spinner —
    Slack's granted scopes, the `gh` login — on the wizard's own GET (a browser is open, so the
    network is up). Fills only what is missing: each lookup's own cache and backoff decide. One
    at a time, throttled unless `force`. Never `claude mcp list` (that is Re-check's)."""
    with _WARM_LOCK:
        # `force` (Setup) always re-fills: one hung lookup must not silence the rest. Each lookup
        # guards its own races (gh's newer-answer rule, Slack's per-probe outcome).
        if not force and (any(t.is_alive() for t in _WARM["threads"])
                          or time.time() - _WARM["at"] < _WARM_EVERY_S):
            return

        def one(fn):
            try:
                fn()
            except Exception:  # noqa: BLE001 — a cold cache reads as "not checked yet"
                pass
        # One thread PER lookup: a slow Slack must not hold up the gh login, nor one identity
        # the other.
        fills = [lambda i=i: slack.granted_scopes(i) for i in (slack.USER, slack.BOT) if slack.token_set(i)]
        if shutil.which("gh"):
            fills.append(pr_review.viewer)
        threads = [threading.Thread(target=one, args=(fn,), name="onboarding-warm", daemon=True)
                   for fn in fills]
        for t in threads:
            t.start()
        _WARM["at"], _WARM["threads"] = time.time(), threads


def _mcp_view():
    """{mcps, connectors_checked, health} from ONE cache read — two reads could straddle an
    Admin recheck and describe different listings. Named, for onboarding.preview's kwargs."""
    status = policy.mcp_status_cached()
    return {"mcps": policy.all_mcps(POLICY, status=status),
            "connectors_checked": policy.connectors_polled(status),
            "health": policy.mcp_health(status=status)}


# GET dispatch, same shape as the POST table below: exact path (query string ignored), then prefix.
_GET_ROUTES = {
    "/login": Handler._login,
    "/": Handler._get_index,
    "/index.html": Handler._get_index,
    "/manifest.webmanifest": Handler._get_manifest,
    "/api/sessions": Handler._get_sessions,
    "/api/health": Handler._get_health,
    "/api/doctor": Handler._get_doctor,
    "/api/wf": Handler._get_wf_state,
    "/api/progress": Handler._get_progress,
    "/api/run/events": Handler._get_run_events,
    "/api/run/detail": Handler._get_run_detail,
    "/api/capabilities": Handler._get_capabilities,
    "/api/memory": Handler._get_memory,
    "/api/solutions": Handler._get_solutions,
    "/api/behaviors": Handler._get_behaviors,
    "/api/memory/gc/status": Handler._get_memory_gc_status,
    "/api/memory/gc/run": Handler._get_memory_gc_run,
    "/api/knowledge": Handler._get_knowledge,
    "/api/audit/content": Handler._get_audit_content,
    "/api/audit": Handler._get_audit,
    "/api/models": Handler._get_models,
    "/api/onboarding": Handler._get_onboarding,
    "/api/settings": Handler._get_settings,
    "/api/runbooks": Handler._get_runbooks,
    "/api/schedules": Handler._get_runbooks,
    "/api/board": Handler._get_board,
    "/api/board/full": Handler._get_board_full,
    "/api/needs-you": Handler._get_needs_you,
    "/api/update": Handler._get_update,
    "/api/estop": Handler._get_estop,
    "/api/costs": Handler._get_costs,
    "/api/bench": Handler._get_bench,
    "/api/bench/report": Handler._get_bench_report,
    "/api/stats": Handler._get_stats,
    "/api/insights": Handler._get_insights,
    "/api/board-health": Handler._get_board_health,
    "/api/bundle/export": Handler._get_bundle_export,
    "/api/profile/sections": Handler._get_profile_sections,
    "/api/profile/export": Handler._get_profile_export,
    "/api/event-rules": Handler._get_event_rules,
    "/api/slack-triggers": Handler._get_slack_triggers,
    "/api/board-config": Handler._get_board_config,
    "/api/factory": Handler._get_factory,
    "/api/sweep": Handler._get_sweep,
    "/api/pr-review-config": Handler._get_pr_review_config,
    "/api/pr-review/chat": Handler._get_pr_review_chat,
    "/api/slack-config": Handler._get_slack_config,
    "/api/repos": Handler._get_repos,
    "/api/repos/available": Handler._get_repos_available,
    "/api/chats": Handler._get_chats,
    "/api/workstreams": Handler._get_workstreams,
    "/api/workstreams/get": Handler._get_workstreams_get,
    "/api/chats/get": Handler._get_chats_get,
    "/api/mcp/tools": Handler._get_mcp_tools,
    "/api/mcp/def": Handler._get_mcp_def,
    "/api/policy": Handler._get_policy,
    "/api/conventions": Handler._get_conventions,
}

_GET_PREFIXES = [
    ("/css/", Handler._get_static),
    ("/js/", Handler._get_static),
    ("/icons/", Handler._get_static),
    ("/api/attachments/", Handler._get_attachment_file),
    ("/api/runbook/", Handler._get_runbook),
]


# POST dispatch. Built from Handler's methods rather than a 52-branch `elif` chain:
# the chain was 193 branches in one function, and a route's position in it was load-
# bearing (an exact match had to precede every prefix match). Exact wins, then prefix.
_POST_ROUTES = {
    "/login": Handler._post_login,
    "/api/login-link": Handler._post_login_link,
    "/api/logout": Handler._post_logout,
    "/api/sessions/revoke": Handler._post_sessions_revoke,
    "/api/bench/delete": Handler._post_bench_delete,
    "/api/bench/price": Handler._post_bench_price,
    "/api/bench/run": Handler._post_bench_run,
    "/api/behaviors/add": Handler._post_behaviors_add,
    "/api/behaviors/delete": Handler._post_behaviors_delete,
    "/api/behaviors/suggest": Handler._post_behaviors_suggest,
    "/api/behaviors/update": Handler._post_behaviors_update,
    "/api/board-config": Handler._post_board_config,
    "/api/bundle/import": Handler._post_bundle_import,
    "/api/cap-latch/clear": Handler._post_cap_latch_clear,
    "/api/cap-mcp": Handler._post_cap_mcp,
    "/api/capability/add": Handler._post_capability_add,
    "/api/capability/edit": Handler._post_capability_edit,
    "/api/capability/remove": Handler._post_capability_remove,
    "/api/chats/clear": Handler._post_chats_clear,
    "/api/chats/delete": Handler._post_chats_delete,
    "/api/chats/pin": Handler._post_chats_pin,
    "/api/chats/reorder": Handler._post_chats_reorder,
    "/api/chats/save": Handler._post_chats_save,
    "/api/continue": Handler._post_continue,
    "/api/conventions/refresh": Handler._post_conventions_refresh,
    "/api/event-rules": Handler._post_event_rules,
    "/api/factory/disable": Handler._post_factory_disable,
    "/api/factory/enable": Handler._post_factory_enable,
    "/api/factory/hold": Handler._post_factory_hold,
    "/api/factory/start": Handler._post_factory_start,
    "/api/slack-triggers": Handler._post_slack_triggers,
    "/api/knowledge/add": Handler._post_knowledge_add,
    "/api/knowledge/clear": Handler._post_knowledge_clear,
    "/api/knowledge/delete": Handler._post_knowledge_delete,
    "/api/knowledge/preview": Handler._post_knowledge_preview,
    "/api/knowledge/reembed": Handler._post_knowledge_reembed,
    "/api/knowledge/settings": Handler._post_knowledge_settings,
    "/api/update": Handler._post_update,
    "/api/update/check": Handler._post_update_check,
    "/api/mcp/activate": Handler._post_mcp_activate,
    "/api/mcp/add": Handler._post_mcp_add,
    "/api/mcp/note": Handler._post_mcp_note,
    "/api/mcp/safe-tools": Handler._post_mcp_safe_tools,
    "/api/mcp/tools/list": Handler._post_mcp_tools_list,
    "/api/mcp/recheck": Handler._post_mcp_recheck,
    "/api/mcp/reconnect": Handler._post_mcp_reconnect,
    "/api/mcp/remove": Handler._post_mcp_remove,
    "/api/memory/clear": Handler._post_memory_clear,
    "/api/memory/delete": Handler._post_memory_delete,
    "/api/memory/gc/evict": Handler._post_memory_gc_evict,
    "/api/memory/gc/run": Handler._post_memory_gc_run,
    "/api/models": Handler._post_models,
    "/api/models/capexec": Handler._post_models_capexec,
    "/api/models/caplocal": Handler._post_models_caplocal,
    "/api/models/claude": Handler._post_models_claude,
    "/api/models/discover": Handler._post_models_discover,
    "/api/models/probe": Handler._post_models_probe,
    "/api/models/recheck": Handler._post_models_recheck,
    "/api/models/test": Handler._post_models_test,
    "/api/needs-you/accept": Handler._post_needs_you_accept,
    "/api/needs-you/dismiss": Handler._post_needs_you_dismiss,
    "/api/needs-you/retry": Handler._post_needs_you_retry,
    "/api/policy": Handler._post_policy,
    "/api/profile/import": Handler._post_profile_import,
    "/api/profile/preview": Handler._post_profile_preview,
    "/api/project/add": Handler._post_project_add,
    "/api/project/instructions": Handler._post_project_instructions,
    "/api/project/remove": Handler._post_project_remove,
    "/api/project/verify": Handler._post_project_verify,
    "/api/onboarding/apply": Handler._post_onboarding_apply,
    "/api/onboarding/draft": Handler._post_onboarding_draft,
    "/api/onboarding/preview": Handler._post_onboarding_preview,
    "/api/onboarding/recheck": Handler._post_onboarding_recheck,
    "/api/onboarding/skip": Handler._post_onboarding_skip,
    "/api/settings": Handler._post_settings,
    "/api/pr-review-config": Handler._post_pr_review_config,
    "/api/sweep": Handler._post_sweep_config,
    "/api/pr-review/dismiss": Handler._post_pr_review_dismiss,
    "/api/pr-review/post": Handler._post_pr_review_post,
    "/api/slack-config": Handler._post_slack_config,
    "/api/solutions/clear": Handler._post_solutions_clear,
    "/api/solutions/delete": Handler._post_solutions_delete,
    "/api/submit": Handler._post_submit,
    "/api/wf/signal": Handler._post_wf_signal,
    "/api/wf/terminate": Handler._post_wf_terminate,
    "/api/data-health/fix": Handler._post_data_health_fix,
    "/api/workstreams/assign": Handler._post_workstreams_assign,
    "/api/workstreams/create": Handler._post_workstreams_create,
    "/api/workstreams/delete": Handler._post_workstreams_delete,
    "/api/workstreams/rename": Handler._post_workstreams_rename,
}

_POST_PREFIXES = [
    ("/api/runbooks/", Handler._post_prefix_runbooks),
    ("/api/gate/", Handler._post_prefix_gate),
]


class _Server(socketserver.ThreadingTCPServer):
    """The stdlib default listen backlog is 5. A page load fires ~35 asset requests at once, so
    the overflow was reset and the browser — which never retries a failed <script> — booted
    half a UI (`poll is not defined`) that never finished loading."""
    allow_reuse_address = True
    request_queue_size = 128


def _bind(start):
    """Bind the first free port from `start` upward (skips ports already in use)."""
    for port in range(start, start + 40):
        try:
            return _Server(("127.0.0.1", port), Handler), port
        except OSError:
            continue
    raise SystemExit(f"No free port in {start}-{start + 39}. Set PORT to a free one.")


def main():
    # A repo registered before URLs existed carries only a path. Derive its remote once, so the
    # Admin row shows what the operator actually registered and a re-registration from another
    # machine resolves the SAME entry instead of forking one.
    #
    # In main(), NOT at import: this WRITES data/projects.json, and module import is what the
    # test suite and every tool does before `setUpModule` re-points PROJECTS_FILE at a temp dir.
    # At import scope it migrated the live store as a side effect of `import server`.
    registry.backfill_project_urls()
    workstreams.rebuild()   # a tightened ref rule also clears what the old one stored
    # Temporal is REQUIRED to serve (the direct run path was removed — issue #278). Module
    # import stays soft so the stdlib-only test run can still import handlers.
    if not TEMPORAL_OK:
        raise SystemExit(
            "Otto requires Temporal: temporalio isn't importable from this interpreter.\n"
            "Run ./install.sh once, then start via ./run.sh "
            "(or ./.venv/bin/python server.py with the worker running).")
    httpd, port = _bind(PORT)
    if port != PORT:
        print(f"port {PORT} was busy — using {port} instead")
    api_auth.token()     # exists before any run starts, so the sandboxes can mask it
    if not api_auth.record_server(port):
        print("Another Otto is already serving this install; ./run.sh login opens that one.")
    print(f"Otto web ingress  ->  http://localhost:{port}   (Ctrl-C to stop)", flush=True)
    print("Log a browser in with: ./run.sh login", flush=True)
    print(f"Discovered {len(CAPS)} capabilities "
          f"({sum(c.risk=='read' for c in CAPS)} read / {sum(c.risk=='write' for c in CAPS)} write)", flush=True)
    # Align Temporal with data/schedules.json: fix drifted timezones, GC orphaned
    # schedules that cause duplicate fires, and recreate any wiped by a restart.
    ok = scheduler.reconcile()
    print(f"Schedules: {'reconciled with Temporal' if ok else 'reconcile skipped (Temporal unreachable)'}", flush=True)
    # Board poll schedule — reconcile AFTER scheduler.reconcile (whose orphan-GC only touches
    # "otto-*" ids; board's "board-poll" id is deliberately outside that namespace).
    print(f"Board queue: {board.reconcile_schedule()}", flush=True)
    # Reaper schedule — sweeps for stuck/dead workflows across all ingresses. Same
    # out-of-"otto-*"-namespace reasoning as the board poll id.
    print(f"Reaper: {board.reconcile_reaper_schedule()}", flush=True)
    print(f"Push digest: {digest.reconcile_schedule()}", flush=True)
    print(f"Memory GC: {memory_gc.reconcile_schedule()}", flush=True)
    print(f"Attention sweep: {sweep.reconcile_schedule()}", flush=True)
    # Slack auto-answer poll schedule — same out-of-"otto-*"-namespace reasoning.
    print(f"Slack listener: {slack.reconcile_schedule()}", flush=True)
    # Socket Mode for the bot identity: a wake-up signal for that same poll, not a second
    # ingress. Lives in this process because it is a long-lived connection, which is the one
    # shape a Temporal activity cannot hold (see slack_socket).
    print(f"Slack socket: {slack_socket.reconcile()}", flush=True)
    # PR-review poll schedule — same out-of-"otto-*"-namespace reasoning.
    print(f"PR reviews: {pr_review.reconcile_schedule()}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
