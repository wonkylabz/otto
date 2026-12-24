"""The Temporal WORKFLOW — the durable orchestrator.

Mirrors the web flow exactly, but durable and replayable, with the two human moments
as real Temporal SIGNALS:
  route -> clarify (maybe wait for an answer signal) -> approve writes (wait for a
  decision signal) -> run -> record.

Workflow code must be deterministic, so all real work is delegated to activities.
"""
import asyncio
from datetime import timedelta

from temporalio import exceptions, workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    import config
    import delivery
    # Pure string/enum module — no I/O, no clock — so calling it from workflow code is
    # deterministic and keeps the auth-wall wording in ONE place (engine uses the same function).
    import error_classifier
    # The ladder's control flow, shared with engine._ladder_core. Pure (dataclasses + arithmetic,
    # no I/O, no clock, no settings read), which is what lets deterministic workflow code consume
    # the SAME decisions the sync path makes instead of re-deriving them.
    import ladder
    # Pure prompt-text module — no I/O, no clock. Only BRAINSTORM_AUDIENCE is read here; the
    # contract text itself is interpolated activity-side (engine._output_contract).
    import contracts
    from activities import (clarify_request, classify_fast_lane, classify_followup, classify_request,
                            cleanup_workspace, deliver_result, detect_repo_changes,
                            estop_check, execute_plan, factory_after_sprint, factory_gate,
                            factory_playtest,
                            finalize_terminal, finalize_workspace,
                            resolve_pinned_cap,
                            notify_human, plan_capability, plan_swarm, open_chat,
                            plan_task_steps, poll_board, poll_pr_reviews, poll_slack,
                            provision_workspace, check_grounding,
                            interim_notice, reap_stuck, flush_digest, run_sweep,
                            run_memory_gc,
                            distil_memory, record_attempt, record_chat, record_skip,
                            route_request,
                            run_capability, snapshot_repos, snapshot_settings, suggest_repo,
                            verify_capability)
    # The pipeline's own call options and terminal copy, and the three mixins OttoWorkflow is
    # composed from. All deterministic workflow code, so they are passed through rather than
    # re-imported into the sandbox behind the class that inherits them (issue #58). The
    # underscored names are re-bound here because `workflows._EXEC_CEILING` is what the guard
    # tests and the rest of this module address them by.
    from wf_runtime import (_EXEC_CEILING, _HEARTBEAT, _JUDGE_CEILING, _NEEDS_HUMAN_BANNER,
                            _PLAN_CEILING, _RETRY, _RETRY_EXEC, _failure_detail)
    from wf_postpr import PostPrMixin
    from wf_repo import RETRY_NOTE, RepoFlowMixin, strip_retry_note
    from wf_frontman import FrontmanMixin
    from wf_swarm import SwarmMixin


def _audience_of(params, reply_to):
    """WHO reads this run's result — the delivery target normally, the MODE when there is one.

    Brainstorm overrides whatever the target implies. A web chat has no `reply_to` at all, so
    `delivery.audience_for` never runs and `_output_contract(None)` falls back to the operator
    REPORT — which is what forced a "**TLDR** — " line onto every turn of a conversation the user
    was still thinking their way through. The capability is the signal here, not the target: the
    mode is a property of what was asked for, not of where the answer lands. Applies to a pinned
    /brainstorm from any ingress, and is re-derived on the resume path (`params["cap"]` is the
    bound cap there) so turn 2 doesn't revert to report prose.

    PURE — dict lookups only, safe on the replayed workflow path."""
    if _is_brainstorm(params.get("cap")):
        return contracts.BRAINSTORM_AUDIENCE
    return delivery.audience_for(reply_to) if reply_to else None


def _repo_of(params):
    """The repo this run targets in an ISOLATED CLONE, or None.

    Brainstorm never engages repo-mode. Repo-mode means "clone it, edit it, open a draft PR", and
    an explicit repo pick forces `cap.risk` to write in `_route_or_resume` — so on a capability
    whose whole contract is "this turn changes nothing" it buys a plan preview, an approval card,
    a clone and an empty PR. Measured: a pinned brainstorm with a repo picked reached
    PLAN_PREVIEW and never ran the turn at all. Reading a repo needs none of that — the cap's
    read tools already reach every registered checkout. Auto-engage is already write-only, so the
    explicit pick is the one path that needed closing. The composer disables the picker under
    Brainstorm; this is the stale-tab backstop.

    PURE — dict lookups only, safe on the replayed workflow path."""
    return None if _is_brainstorm(params.get("cap")) else params.get("repo")


def _may_plan_steps(authored, plan_mode, repo, subtask, cap, fast_lane=None, fronted=False):
    """May this run ask the planner to decompose the request into atomic steps?

    A runbook brings its OWN graph (`authored`) so it never re-plans; repo-mode and swarm
    sub-tasks always take the single-cap ladder.

    Brainstorm is the fourth exclusion and the one that bit: plan-then-execute WINS over the
    ladder outright (`if plan_list:` in `_run_impl`), so with both toggles on the brainstorm turn
    never ran at all — measured, the whole mode was silently replaced by a decomposition of the
    musing into atomic steps, each with its own verify ladder. The composer makes the two
    mutually exclusive; this is the backstop, and it resolves toward the narrower, read-only,
    cheaper of the two modes.

    A fast-lane run (issue #193) is the sixth: its grant is a handful of safe tools, chosen for
    the request whole, and a decomposition would only hand each step the same few.

    PURE — safe on the replayed workflow path (the caller reads the setting from its snapshot)."""
    return (not authored and plan_mode != "off" and not repo and not subtask
            and not _is_brainstorm(cap) and fast_lane is None and not fronted)


def _verified_of(verdict):
    """The run's `verified` field. None — not False — when nothing judged it (a brainstorm turn),
    matching what the resume path already returns; the UI renders the three states distinctly."""
    return verdict["passed"] if verdict else None


def _handoff_out(wid, request):
    """The fronted turn its write-intent guard handed off: `wf_frontman` delegates `handoff`."""
    return {"workflow": wid, "result": "", "handoff": request, "session_id": None, "cost": 0,
            "tokens": None, "model": None, "attempt": 1}


def _abandon(handle):
    """Drop an overlapped activity's result. Never `cancel()`: a cancel racing the activity's
    own completion fails the workflow activation (ACTIVITY_UNKNOWN) and wedges the run. Its
    outcome is retrieved so a failure is not reported as never-awaited."""
    if handle is not None:
        handle.add_done_callback(lambda t: t.cancelled() or t.exception())
    return None


def _is_brainstorm(cap):
    """True for a run pinned to the built-in brainstorm capability — the read-only conversational
    MODE (config.BRAINSTORM_CAP). PURE dict lookup, so it is safe on the replayed workflow path.

    It is reached ONLY by an explicit opt-in: routing._shortlist drops `route_hidden` caps, so
    Router #1 cannot land here. Three things hang off it, all in `_run_impl`/`_route_or_resume`:
    the output contract (contracts._THINKING_PARTNER_FORMAT), skipping the verify ladder, and
    skipping the clarify + write-intent calls."""
    return bool(cap) and cap.get("name") == config.BRAINSTORM_CAP


@workflow.defn
class OttoWorkflow(RepoFlowMixin, PostPrMixin, SwarmMixin, FrontmanMixin):
    """The one workflow every ingress normalizes into.

    Three seams live in mixins rather than here, and are documented where they live: the repo-mode
    workspace tail (`wf_repo`), the post-PR review/QA fix loops (`wf_postpr`) and swarm fan-out
    (`wf_swarm`). They are ordinary methods on this class at runtime — the split is about which
    file a bug in them gets fixed in, not about the run's shape."""

    def __init__(self):
        self._cap = None
        self._question = None
        self._clarification = None     # set by provide_clarification() signal
        self._decision = None          # set by decide() (or the legacy approve() signal)
        self._plan_feedback = None     # set by revise_plan() signal — free-text change request
        self._plan_revisions = 0       # revision rounds spent so far at the current gate
        self._replanning = False       # True only while a revision round's re-preview is in flight
        self._awaiting_clarification = False
        self._awaiting_approval = False
        self._gate_told_asker = False
        self._risk_reason = None       # WHY the approval gate fired — shown on the gate card
        # True when a write-bound session's follow-up was re-read as a DISCUSSION turn (a
        # question / brainstorm that mutates nothing), so this turn drops to read tools and
        # skips the plan preview + gate entirely. Per-turn only — the chat's cap is re-resolved
        # from the registry on the next follow-up, so nothing about the session is de-escalated.
        self._discussion = False
        # The FAST LANE (issue #193): None, or the whole tool grant of a write run that skipped
        # the plan preview and the gate because it needs only operator-tagged safe MCP tools.
        self._fast_lane = None
        self._attempt = 0          # current verify->retry attempt (0 until execution starts)
        self._verified = None      # last verify verdict (None until first attempt judged)
        self._swarm = False        # True once this run fans out into a parallel sub-task swarm
        self._frontman = False     # a Slack frontman turn (wf_frontman): may delegate
        self._fronted = False      # an INTERACTIVE frontman turn (web chat): one unjudged attempt
        self._front_handoff = False  # its write-intent guard said WRITE: delegate, never run it
        self._children = []        # [{id, cap, request, risk}] of the swarm's child workflows
        self._repo = None          # repo this run targets in an isolated workspace (issue #57/#59)
        self._git_run_id = None    # ORIGINAL run whose workspace path/branch a resume re-provisions
        self._plan = None          # pre-approval plan preview (concrete operations) for the gate
        self._pr_target = {}       # {number,url,branch} when the request works ON an open PR
        self._grounding = []       # request claims the provisioned tree contradicts (advisory)
        self._plan_concerns = []   # what the plan critic found wrong with it (advisory, gate-only)
        self._plan_model = None    # which model WROTE that plan — shown on the gate card
        self._qa = None            # post-PR QA loop state {state, round} once it starts
        self._review = None        # post-PR code-review loop state {state, round} once it starts
        self._chat_key = None      # Chat sidebar thread id for unattended runs (board/schedule/event)
        self._audience = None      # "slack" when the result is posted verbatim to a person
        self._request = None       # the run's request text (for the terminal finalizer)
        self._terminal = None      # set when the run ended needing a human {reason} (status query)
        self._needs_human = None   # {reason} when delivered-unverified / QA-fail / budget stop
        # True when the ladder ran out of HARNESS retries without a judge ever reading an
        # attempt — the run failed on timeouts/crashes, not on the capability's work.
        self._harness_stop = False
        self._published_stop = False
        self._spent = {"output": 0, "cost": 0.0}   # running token/cost total for the budget (Tier 1)
        self._learned = 0                          # background LearnWorkflow children started
        # Per-run snapshot of the UI-editable runtime settings, taken once via the
        # snapshot_settings activity (see _run_impl). Deterministic code reads THIS, never
        # config.setting() — a live store read would let an Admin edit change a branch mid-run and
        # diverge on replay. Defaults keep the workflow usable if an older worker lacks the activity.
        self._settings = dict(config.SETTINGS_FALLBACK)
        # Effort level for this run (composer pick > Admin default). Bound for real from the
        # snapshot in _run_impl; initialized here so nothing can reach it before that.
        self._effort = config.SETTINGS_FALLBACK["effort"]
        # Chat attachments (#161), resolved to trusted metas by the server; [] for every ingress
        # but the web chat. Bound in _bind_composer.
        self._attachments = []
        self._prior_attachments = []
        # The asker's OWN message (Slack sets it for a trusted asker; a delegated child inherits
        # it) — the only text a DELEGATED run may close an issue on. Bound in _bind_composer.
        self._asker_text = None
        # Ingress-quoted external data (a Slack trigger's post, #223) — kept out of the connector
        # guard, which must read only what the operator asked. Bound in _bind_composer.
        self._external_text = None
        # Per-stage wall-clock timing {label: {"start": epoch_ms, "dur": epoch_ms|None}}, keyed on
        # the pipe labels the UI renders (DECOMPOSE/ROUTER/CLARIFY/PLAN/GATE/RUN). Surfaced via
        # status() so a
        # client that left and reattached (chat switch, page reload) can restore each stage's timer
        # from real elapsed time instead of resetting it to the moment of reattach (issue #117).
        self._times = {}

    def _setting(self, name):
        """Read ONE runtime setting from this run's snapshot. ALWAYS go through here — never
        `self._settings[name]`. The snapshot is the snapshot_settings ACTIVITY's recorded result,
        replayed verbatim from history, so a run already in flight when a new key shipped has a
        snapshot missing that key entirely: bare indexing then KeyErrors on every replay forever
        and no worker restart can fix an already-poisoned history (observed live: web-95917757
        crash-looped on exactly this). config.SETTINGS_FALLBACK is an import-time constant, so
        the fallback read stays deterministic. Guarded by test_core.SettingsSnapshotAccessTests."""
        return self._settings.get(name, config.SETTINGS_FALLBACK[name])

    def _bind_composer(self, params):
        """Bind the per-chat composer picks: memory on/off, the model override, the effort level.

        Called AFTER the settings snapshot, because effort falls back to the Admin default and
        that default may only be read from the snapshot — `config.setting()` reads a mutable
        store, so a mid-run edit would send a replay down a different branch than history
        recorded. Precedence lives in `config.resolve_effort`; `_setting` (never a bare index)
        keeps a run that was already in flight when this key shipped from KeyErroring on every
        replay forever. The other two are explicit run inputs and need no snapshot at all."""
        self._memory_enabled = params.get("memory_enabled", True)
        self._model_override = params.get("model_override")
        self._effort = config.resolve_effort(params.get("effort"), self._setting("effort"))
        self._attachments = params.get("attachments") or []
        self._prior_attachments = params.get("prior_attachments") or []
        self._asker_text = params.get("asker_text") or None
        self._external_text = params.get("external_text") or None

    async def _gate_wait(self, cond):
        """Wait at the approval gate for `cond`, bounded by the `gate_timeout_h` setting.
        Returns True when the human answered, False when the window closed.

        An unbounded wait here is only safe when whoever asked can SEE the approval card. Slack
        can't: a write-intent DM parks a workflow whose only gate UI is the web app, so the run
        neither answers nor refuses — it just stops existing as far as the asker is concerned.
        Timing out is not an approval; the caller declines the run and surfaces it. 0 restores
        the old unbounded wait for anyone who wants it."""
        hours = self._setting("gate_timeout_h")
        if not hours or hours <= 0:
            await workflow.wait_condition(cond)
            return True
        try:
            await workflow.wait_condition(cond, timeout=timedelta(hours=hours))
        except asyncio.TimeoutError:
            return False
        return True

    def _now_ms(self):
        return int(workflow.now().timestamp() * 1000)

    def _enter(self, label):
        self._times[label] = {"start": self._now_ms(), "dur": None}

    def _leave(self, label):
        t = self._times.get(label)
        if t is not None and t.get("dur") is None:
            t["dur"] = self._now_ms() - t["start"]

    async def _repo_candidate(self, params, request, cap, unattended):
        """The repo a fresh write auto-engages repo-mode on, or None. A project cap's `home` is
        certain, so it wins attended or not; guessing from the request stays interactive."""
        if cap.get("home") and workflow.patched("project-cap-home-repo"):
            return cap["home"]
        if unattended and not params.get("delegated"):
            return None
        sug = await workflow.execute_activity(
            suggest_repo, {"request": request, "name": cap["name"]},
            start_to_close_timeout=timedelta(seconds=90), retry_policy=_RETRY)
        return sug.get("repo")

    async def _plan_repo(self, params, request, cap, unattended, resume, subtask):
        """The repo the APPROVED plan edits, for a write the request never tied to one — so the
        approved edits land in a clone + draft PR, not on the live checkout's write deny."""
        if (resume or subtask or cap["risk"] != "write" or not self._plan
                or (unattended and not params.get("delegated"))
                or not workflow.patched("plan-engages-repo")):
            return None
        try:
            sug = await workflow.execute_activity(
                suggest_repo, {"request": request, "name": cap["name"], "plan": self._plan},
                start_to_close_timeout=timedelta(seconds=120), retry_policy=_RETRY)
        except exceptions.ActivityError:
            return None   # a dead classifier must not cost a run the human already approved
        repo = sug.get("repo")
        if repo:
            self._repo = repo
            workflow.logger.info(f"approved plan engages repo-mode -> {repo}")
        return repo

    def _early_snapshot(self, params, resume, repo, unattended):
        """Start the in-place-edit baseline WHILE routing runs — its repo refresh is network
        time. None where no baseline is taken, or on a run recorded before the overlap."""
        if (resume or repo or params.get("subtask") or unattended
                or not workflow.patched("snapshot-alongside-routing")):
            return None
        return workflow.start_activity(snapshot_repos, {},
                                       start_to_close_timeout=timedelta(seconds=300),
                                       retry_policy=_RETRY)

    async def _baseline_snapshot(self, early):
        """The baseline the run is diffed against. A human wait (gate, clarification) makes an
        early one stale — edits made meanwhile would read as the run's — so it is retaken."""
        if early is not None and self._decision is None and self._clarification is None:
            return await early
        _abandon(early)
        return await workflow.execute_activity(
            snapshot_repos, {}, start_to_close_timeout=timedelta(seconds=300), retry_policy=_RETRY)

    async def _settle_snapshot(self, early):
        """Repo-mode needs no baseline, but the early one's refresh resets the managed clone
        provisioning copies, so it must finish first."""
        if early is None:
            return
        try:
            await early
        except exceptions.ActivityError:
            pass

    async def _audit_attempt(self, payload, learn=False):
        """Audit one attempt, then — separately — learn from it.

        The two used to be ONE activity via `record_attempt`'s `remember` flag, which put two
        tier calls of up to 180s each (`_extract_facts`, `_extract_solution`) AFTER a plain audit
        INSERT with no uniqueness, inside a 120s activity Temporal retries. A stalled memory call
        timed the activity out once the row was committed, and the retry wrote a SECOND row for
        the same (wid, attempt) into a trail that is supposed to be immutable — which `scorecard`
        then counts twice. Split, the audit write is short and alone.

        Learning is best-effort in both directions: it gets its own generous budget, its failure
        is swallowed here AND in the activity (nothing a run delivers depends on what it learns),
        and a `_RETRY` repeat is harmless because `_remember` dedupes facts.

        Every attempt row carries the run's per-stage timings (issue #129): this is the ONE place
        every attempt audit passes through, and the only write that EVERY run makes — a clean run
        writes no terminal row at all. It is a run-level map on an attempt row by design, since
        the trail has no run-level row to hang it on and appending one would be a new activity
        command at the end of the workflow, which is a replay break for anything in flight
        (`WorkflowReplayCompatibilityTests`). The cost is that RUN and DELIVER are still OPEN
        here — they close after the ladder — so consumers merge across a run's rows and a needs-
        human run's terminal row, written from DELIVER, is the one that closes them."""
        if self._fast_lane is not None:
            payload = {**payload, "fast_lane": self._fast_lane}   # every row says no gate ran
        await workflow.execute_activity(
            record_attempt, {**payload, "remember": False, "times": dict(self._times)},
            start_to_close_timeout=timedelta(seconds=120), retry_policy=_RETRY)
        if not learn:
            return
        lesson = {k: payload.get(k) for k in ("request", "name", "result", "verdict", "repo")}
        try:
            # An ABANDONED child, not an awaited activity: two tier calls sat between the reply
            # and the reader on every turn, and nothing the run delivers depends on them.
            if workflow.patched("learn-in-background"):
                self._learned += 1
                await workflow.start_child_workflow(
                    LearnWorkflow.run, lesson,
                    id=f"{workflow.info().workflow_id}-learn{self._learned}",
                    parent_close_policy=workflow.ParentClosePolicy.ABANDON,
                    execution_timeout=timedelta(minutes=30))
            else:
                await workflow.execute_activity(
                    distil_memory, lesson,
                    start_to_close_timeout=timedelta(seconds=420), retry_policy=_RETRY)
        except Exception:  # noqa: BLE001 - learning must never fail a delivered run
            pass

    @workflow.run
    async def run(self, params) -> dict:
        """Thin wrapper: run the real body, but if it raises (an activity that FAILED after its
        retries, or a child-workflow failure that propagates), record a durable terminal audit row
        and move the board card to Blocked BEFORE re-raising — so the run surfaces on the Needs-you
        dashboard instead of vanishing. This covers the caught-exception case; a genuinely dead
        worker (which can't run this except block) is backstopped by the external ReaperWorkflow."""
        if isinstance(params, str):
            params = {"request": params}
        self._request = params.get("request", "")
        try:
            out = await self._run_impl(params)
            # A run may declare the line its report must lead with. Applied HERE because this is
            # the one funnel every success path returns through — `_run_impl` has a dozen of
            # them — and because the Board card and "Read full result" render this value, not
            # the chat's copy. Pure string work, so replay-safe.
            prefix = params.get("report_prefix")
            if prefix and isinstance(out, dict) and out.get("result"):
                out["result"] = contracts.lead_with(out["result"], prefix)
            return out
        except Exception as e:  # noqa: BLE001 - NOT bare: CancelledError (BaseException) still propagates
            # A Claude wall can surface here rather than in the ladder — a tier call (the review
            # judge) raising on a spent limit. Booked as `workflow_error` it read as an Otto bug
            # and invited a Retry that hit the same limit, and the factory never paused for it.
            detail = _failure_detail(e)
            wall = error_classifier.claude_wall(detail)
            reason = error_classifier.claude_wall_reason(wall) if wall else "workflow_error"
            self._terminal = {"reason": reason}
            try:
                await workflow.execute_activity(
                    finalize_terminal,
                    {"wid": workflow.info().workflow_id, "request": self._request,
                     "cap": self._cap, "reason": reason,
                     "detail": detail,
                     "reply_to": params.get("reply_to"), "repo": self._repo,
                     "times": self._times},
                    start_to_close_timeout=timedelta(seconds=60), retry_policy=_RETRY)
            except Exception:  # noqa: BLE001 - finalizer is best-effort; never mask the original error
                pass
            # TELL THE ASKER. `finalize_terminal` above writes the durable row and pushes ntfy to
            # the OWNER, and its only `reply_to` branch is `github_issue` — a Slack/webhook/PR
            # target is read for context lines and then dropped. So every other ingress died in
            # total silence: the asker got the ack reaction and then nothing, ever (measured on
            # `slack-b-D0BVD1F856Y-1789286622-973489`, a DM question whose run died pre-routing).
            # This is the same omission the gate-decline branch already fixed on its own side of
            # the gate, with the same three symptoms — and because DELIVERY is what calls
            # `record_conversation_session`, skipping it also leaves the Slack conversation's
            # in-flight flag set until `is_busy`'s derived backstop notices the run is gone.
            #
            # The wording has to stand on its own: this can fire BEFORE routing, so `self._cap`
            # is None and `self._audience` may never have been resolved. It therefore says only
            # that the request did not run and that the owner has been told — never
            # `_NEEDS_HUMAN_BANNER`'s text and never `_failure_detail(e)`, which is Otto's own
            # vocabulary and can carry internals (memory-privacy.md: a run note never rides out
            # to a conversation). Its own try/except, so a failing delivery cannot mask the
            # original exception (issue #98).
            if delivery.has_asker(params.get("reply_to")):   # never to a one-way post
                try:
                    await workflow.execute_activity(
                        deliver_result,
                        # `blocked`: finalize_terminal just moved the card to Blocked, and a
                        # delivery without it moved the card on to Review — out of the column the
                        # factory's wall resume re-readies from (`gh-issue-99-…-r1`).
                        {"reply_to": {**params["reply_to"], "blocked": True},
                         "result": (f"Sorry — something went wrong on my side and I couldn't "
                                    f"run that. Nothing was done. {config.OWNER_NAME} has been "
                                    f"told and can pick it up."),
                         "cap": self._cap,
                         "run_id": workflow.info().workflow_id, "session_id": None},
                        start_to_close_timeout=timedelta(seconds=60), retry_policy=_RETRY)
                except Exception:  # noqa: BLE001 - best-effort; never mask the original error
                    pass
            # Finalize the Chat thread on the failure path too (issue #79): _open_chat wrote a
            # pending "working…" placeholder at the start of an unattended run; without this a
            # mid-run failure never reaches the success-path _record_chat and orphans that
            # placeholder as a perpetual spinner. Rewrite it into an error marker instead.
            try:
                await self._record_chat(
                    params, self._request,
                    f"❌ **This run failed** — {_failure_detail(e)}", None, self._cap)
            except Exception:  # noqa: BLE001 - best-effort; never mask the original error
                pass
            # FAIL THE RUN, never the task. Temporal fails the WORKFLOW only on a FailureError
            # (an activity/child failure); anything else raised from workflow code — a TypeError
            # from a stale passed-through module, a KeyError — fails the workflow TASK, which is
            # retried forever. Everything above has already declared the run dead, so a retry has
            # nothing left to recover: it sat Running for days, invisible to the Reaper (it has
            # its needs-human row) and holding its schedule's SKIP overlap
            # (`sched-rb-8707935b-2026-10-11T22:00:00Z`, 323 identical task failures).
            if isinstance(e, (exceptions.FailureError, asyncio.TimeoutError)):  # already fail the run
                raise
            raise exceptions.ApplicationError(
                f"{type(e).__name__}: {e}", type=type(e).__name__, non_retryable=True) from e

    async def _take_fast_lane(self, params, request, cap, approval, unattended, resume, subtask,
                              repo):
        """The fast lane (issue #193): True when this write run skips the plan preview and the
        gate, having set `self._fast_lane` to its WHOLE grant — exactly the safe-tagged tools.

        `trusted_asker` is set by an ingress, never by a client: the web composer (the operator at
        their own keyboard) and Slack's owner or `bot_approvers`. The classifier only picks the
        lane; what stands behind a wrong pick is the grant (engine.run_attempt). The general worker
        and doer only — any other cap is a prompt (or a subagent) the grant was not chosen for. Never a
        resume, a sub-task or repo-mode. Only where a gate would otherwise RUN — interactive, or
        unattended "ask": "auto" already skips it with the FULL toolset the human pre-authorized,
        and unattended "skip" means writes never run here at all. Never with attachments: the grant
        holds no Read to open them. Behind `patched` like every new command."""
        if not (params.get("trusted_asker") and not resume and not subtask and not repo
                and cap["risk"] == "write"
                and cap["name"] in (config.WORKER_CAP, config.DOER_CAP)
                and (approval == "ask" if unattended else approval != "auto")
                and not self._attachments and workflow.patched("fast-lane")):
            return False
        try:
            # The asker's own words when an ingress kept them (Slack; a delegated child) — a task
            # text written by a model is not what the trusted person asked for.
            lane = await workflow.execute_activity(
                classify_fast_lane, {"request": params.get("asker_text") or request,
                                     "name": cap["name"],
                                     "model_override": self._model_override},
                start_to_close_timeout=timedelta(seconds=60), retry_policy=_RETRY)
        except exceptions.ActivityError:
            return False            # a check that never answered is the gated path, not a failure
        if lane.get("fast"):
            self._fast_lane = list(lane.get("tools") or [])
        return self._fast_lane is not None

    async def _plan_and_gate(self, params, request, cap, approval, unattended, reply_to,
                             repo, git_run_id, resume, resume_ws, authored_doc):
        """The write path: plan preview, `critique_plan`, and the approval gate (including
        `revise_plan` re-previews). Returns `(done, request)` — `done` is a terminal result
        dict when the gate DECLINED or expired and the run must stop, else None; `request`
        carries any folded-in revision feedback.

        A pure extraction from `_run_impl`: locals are passed rather than read off `self`
        because `repo` is reassigned by repo-mode auto-engage AFTER `self._repo` is set."""
        if cap["risk"] == "write":
            if not self._risk_reason:
                self._risk_reason = f"'{cap['name']}' is a write-classified capability"
            if approval == "auto":
                # Pre-authorized, whoever pressed start. This deliberately does NOT also require
                # `unattended`: "auto" is only ever set by a path that opted in (a runbook's
                # auto_approve, an events.py rule, a board run, a retry re-authorizing a write
                # that already reached RUN, or the composer's "Auto approve" toggle, which is
                # the human at the keyboard pre-authorizing their own chat and is the ONE thing
                # a browser can set — as a boolean, never as this string). Requiring both
                # meant the UI's "Run now" ran
                # the SAME auto-approve runbook as its cron fire but gated it, because run_now
                # defaults to unattended=False; the operator's pre-authorization was carried into
                # the workflow and then ignored, after a full read-only preview pass had been
                # spent. `unattended` keeps its own meaning — nobody is watching — which is what
                # delivery, clarify and verify's dead-end rule read it for.
                pass                                    # pre-authorized — run it
            elif unattended and approval == "skip":
                await workflow.execute_activity(
                    record_skip, {"request": request, "name": cap["name"],
                                  "wid": workflow.info().workflow_id},
                    start_to_close_timeout=timedelta(seconds=30), retry_policy=_RETRY)
                skipped = f"skipped — {cap['name']} is a write (approval off)"
                # Tell the ASKER, exactly as the decline branch below does. This returned in
                # silence: a webhook rule with `approval: skip` and a `reply_to` never heard
                # back, and for Slack it is the documented deaf-DM case — `pending_at` clears
                # only on DELIVERY, so skipping it leaves that conversation answering nothing
                # for the whole stale window. A conversation audience never saw an approval
                # card, so it must not be told about one (`_shape_result`).
                said = skipped
                if self._audience == contracts.CONVERSATION_AUDIENCE:
                    said = (f"That needs {config.OWNER_NAME}'s approval and approvals are off "
                            f"for this, so I haven't done anything.")
                if delivery.has_asker(reply_to):
                    await workflow.execute_activity(
                        deliver_result,
                        {"reply_to": reply_to, "result": said, "cap": cap,
                         "run_id": workflow.info().workflow_id, "session_id": None},
                        start_to_close_timeout=timedelta(seconds=60), retry_policy=_RETRY)
                await self._record_chat(params, request, skipped, None, cap)
                return {"result": skipped, "session_id": None, "cap": cap,
                        "outcome": "skipped", "times": self._times}, request
            else:
                # Interactive gate, OR unattended approval == "ask" — wait for a human decision.
                # When unattended, the pending workflow shows up under "Waiting on you" on the
                # Board, where the operator approves/denies (same `approve` signal as the web gate).
                # Plan-first: run a STRICTLY read-only preview pass and surface the concrete
                # operations in the gate, so the human approves what will actually happen — not
                # just the capability name (the gate otherwise fires before any operation is known).
                # For a FRESH repo-mode run the preview reads the live checkout (read-only) and the
                # real run provisions its isolated clone only AFTER approval below; a RESUME instead
                # previews inside the clone re-provisioned above, which is where its session lives.
                # This is its own timed stage, distinct from GATE (the human's approval wait) and
                # from the early DECOMPOSE check (the swarm fan-out planner) — it's a full agentic
                # `claude -p` pass and can run for minutes, so folding it into either of those
                # made the pipeline diagram misrepresent when the real planning work happens.
                #
                # The gate isn't just approve/decline: the human can also send free-text feedback
                # (revise_plan signal) instead of a decision — "only touch dev, not prod" — which
                # gets folded into the request and re-previewed, so the gate shows a NEW plan +
                # critique reflecting the change rather than asking the human to approve/decline
                # blind or restart the whole run over a one-line correction. Bounded by
                # max_plan_revisions (0 disables the affordance): once spent, further feedback
                # signals are dropped and only a decision moves the loop forward.
                max_revisions = max(0, self._setting("max_plan_revisions"))
                gate_expired = False
                # The plan a revision round EDITS, and the one correction it applies. A round used
                # to amend the request and re-preview from zero, so the planner never saw what it
                # had just written and re-rolled every decision against the ticket: on
                # `web-027671e7` the critic's concerns went 5 -> 3 -> 1 -> 3, round 4 breaking two
                # things round 3 had right. A rewrite that can undo itself does not converge.
                #   The feedback still folds into `request` as well, and that is not redundant:
                # `request` is what binds EXECUTION and the judge, so a correction living only in
                # a plan the reviser might drop would be lost the moment it did
                # (`PlanRevisionGateTests…folds_into_a_new_plan_and_the_final_request`).
                revise_base = revise_feedback = None
                while True:
                    self._enter("PLAN")
                    if authored_doc:
                        # A runbook's own prose IS the plan — a human wrote it, so generating one
                        # with a multi-minute preview pass would be spending money to paraphrase
                        # the thing we were handed. Shown at the gate verbatim; consumed here, so
                        # a "request changes" round falls through to the real previewer below with
                        # the feedback folded in (the author's text no longer describes the run).
                        self._plan, self._plan_concerns = authored_doc, []
                        authored_doc = None
                    else:
                        preview = await workflow.execute_activity(
                            plan_capability,
                            {"request": request, "name": cap["name"], "repo": repo, "resume": resume,
                             "cwd": resume_ws["path"] if resume_ws else None,
                             "wid": workflow.info().workflow_id,
                             # The preview's cwd is the DEFAULT branch; this tells it where the
                             # code actually is and to read it with `gh pr diff`.
                             "pr": self._pr_target, "effort": self._effort,
                             "attachments": self._attachments,
                             "prior_attachments": self._prior_attachments,
                             "prior_plan": revise_base, "feedback": revise_feedback},
                            # Must stay above the preview's OWN timeout, and above a local
                            # wall's Claude re-preview after it, or the activity kills the pass
                            # before it can return "" cleanly. _RETRY_EXEC, not _RETRY: this is
                            # a full agentic pass with real spend, and a Temporal-level replay
                            # re-ran it up to 3x — rewriting the transcript the board reads the
                            # model off and appending three `plan_preview` audit rows.
                            start_to_close_timeout=_PLAN_CEILING,
                            heartbeat_timeout=_HEARTBEAT, retry_policy=_RETRY_EXEC)
                        self._plan = preview.get("plan") or None
                        self._plan_concerns = preview.get("concerns") or []
                        self._plan_model = preview.get("model")
                        # The preview is a full agentic pass with real spend — count it toward the
                        # run's budget like any attempt, so a hard-budget-exceeding preview stops the
                        # run at the ladder's first check instead of running for free outside the
                        # accounting.
                        self._account(preview)
                    self._leave("PLAN")
                    # The re-preview has landed, so `self._plan` is the plan this round asks about.
                    # Until this point plan_revisions was already bumped while _plan still held the
                    # PREVIOUS round's text — a client treating the counter as "a new plan is up"
                    # repaints the stale one ~1s after signalling and reads as "nothing happened".
                    self._replanning = False
                    # GATE starts HERE, not before the loop — it marks the human's wait, which
                    # only begins once there's something to look at. Entering it earlier made the
                    # preview's own multi-minute generation time read as "waiting for approval",
                    # which is exactly the double-counting the PLAN/GATE split was meant to fix.
                    self._enter("GATE")
                    self._awaiting_approval = True
                    await self._notify(f"Approval needed: {cap['name']}",
                                       cap=cap, repo=repo, reply_to=reply_to,
                                       unattended=unattended,
                                       note=(f"{len(self._plan_concerns)} plan concern(s)"
                                             if self._plan_concerns else None),
                                       detail=request,
                                       tags=["warning"],
                                       priority="max", kind="approval",   # a run is parked
                                       wid=workflow.info().workflow_id,
                                       # The push's buttons decide THIS round's plan, never a
                                       # later one (`decide`'s validator reads it back).
                                       revision=self._plan_revisions)
                    # The ntfy push above goes to the OWNER. Nobody has told the person who
                    # ASKED — and from their side the conversation simply stopped: an ack, then
                    # silence, for as long as the gate stands (measured: 67 minutes on a Slack DM
                    # that eventually ran). `_gate_wait`'s own docstring predicted this and
                    # bounded the wait instead of closing it; the bound only speaks after 24h.
                    #
                    # Conversation audiences only (delivery.interim), and once per run however
                    # many revision rounds the gate goes through — the asker is not the one
                    # revising, so a notice per round is noise from their side.
                    notice_to = reply_to or params.get("notice_to")
                    if notice_to and not self._gate_told_asker:
                        self._gate_told_asker = True
                        try:
                            await workflow.execute_activity(
                                interim_notice,
                                {"reply_to": notice_to,
                                 "text": (f"That needs {config.OWNER_NAME}'s approval before I "
                                          f"can do it — I've put it in front of them. I'll reply "
                                          f"here as soon as it's cleared."),
                                 # Arms the conversation so a reply CAN clear it. Who may
                                 # actually do so is decided at the other end, against
                                 # `bot_approvers` — this only says which run a decision
                                 # would belong to.
                                 "awaiting_wid": workflow.info().workflow_id},
                                start_to_close_timeout=timedelta(seconds=60), retry_policy=_RETRY)
                        except Exception as e:  # noqa: BLE001 - a courtesy note, never the run
                            # A progress note is worth strictly less than the run it describes:
                            # this one arrives AFTER a plan preview has already been paid for
                            # (measured at $0.82), so letting a failed post discard an approved
                            # write would be the expensive half failing for the cheap half.
                            #
                            # LOGGED, not silent. Swallowing it is right for the run and wrong for
                            # diagnosis: a NameError in the activity shipped precisely because the
                            # only symptom was a gate that said nothing, and nothing here said why.
                            workflow.logger.warning(
                                f"gate notice to the asker failed: {_failure_detail(e)}")
                    if not await self._gate_wait(
                            lambda: self._decision is not None
                            or self._plan_feedback is not None):
                        gate_expired = True
                        break
                    if self._decision is not None:
                        break
                    # A revise_plan signal fired. Over budget: drop it silently and keep waiting —
                    # the human can still approve/decline the plan already on screen.
                    if self._plan_revisions >= max_revisions:
                        self._plan_feedback = None
                        if not await self._gate_wait(lambda: self._decision is not None):
                            gate_expired = True
                        break
                    self._plan_revisions += 1
                    self._replanning = True
                    # The base is the plan ON SCREEN — the one the human just read and commented
                    # on — never an earlier round's. Empty (a timed-out or walled preview) means
                    # there is nothing to diff against, and the round falls back to re-planning
                    # from the amended request below.
                    revise_base, revise_feedback = self._plan, self._plan_feedback
                    request = (f"{request}\n\n(the human reviewing your plan asked for this "
                              f"change before approving — revise the plan accordingly) "
                              f"{self._plan_feedback}")
                    self._plan_feedback = None
                    # Close out THIS round's gate-wait before looping back to re-plan, so a
                    # revision's re-preview time attributes to PLAN, not to the gate wait either.
                    self._leave("GATE")
                    # loop: re-preview + re-critique against the amended request, re-show the gate
                self._awaiting_approval = False
                self._leave("GATE")
                if not self._decision:
                    # Two ways to get here, and they are NOT the same event. A human declined —
                    # audit a plain denial, nothing needs anyone. Or nobody ever answered: that
                    # one needs a human by definition, so it takes the terminal path instead
                    # (needs-human row + owner push + board card to Blocked) and, unlike a
                    # decline, tells the reply target — the Slack thread that asked is where the
                    # silence was actually felt.
                    if not gate_expired:
                        await workflow.execute_activity(
                            record_skip, {"request": request, "name": cap["name"],
                                          "wid": workflow.info().workflow_id},
                            start_to_close_timeout=timedelta(seconds=30), retry_policy=_RETRY)
                    # A denied RESUME provisioned its clone before the gate (above) — tear it down,
                    # or a declined follow-up leaks a checkout that only the TTL sweep would collect.
                    if resume_ws:
                        await workflow.execute_activity(
                            cleanup_workspace, {"run_id": git_run_id},
                            start_to_close_timeout=timedelta(seconds=60), retry_policy=_RETRY)
                    msg = "Declined — nothing was run."
                    # What the ASKER is told. A conversation audience never saw the approval card,
                    # so neither wording may mention one (see `_shape_result`).
                    said = msg
                    if self._audience == contracts.CONVERSATION_AUDIENCE:
                        said = (f"{config.OWNER_NAME} didn't approve that, so I haven't done "
                                f"anything. Let me know if you'd like me to try something else.")
                    if gate_expired:
                        self._terminal = {"reason": "gate_timeout"}
                        msg = _NEEDS_HUMAN_BANNER["gate_timeout"]
                        said = msg
                        if self._audience == contracts.CONVERSATION_AUDIENCE:
                            said = (f"Sorry — I couldn't get this cleared in time, so I "
                                    f"haven't done anything. {config.OWNER_NAME} will need "
                                    f"to pick it up.")
                        await workflow.execute_activity(
                            finalize_terminal,
                            {"wid": workflow.info().workflow_id, "request": request, "cap": cap,
                             "reason": "gate_timeout", "reply_to": reply_to, "repo": repo,
                             "unattended": unattended, "times": self._times},
                            start_to_close_timeout=timedelta(seconds=60), retry_policy=_RETRY)
                    # BOTH endings deliver, not just the expiry. A plain decline used to return
                    # here in silence: the asker got an ack, then nothing, ever — the same gap the
                    # gate notice closed, on the other side of the gate. And because delivery is
                    # what calls `record_conversation_session`, skipping it also left the Slack
                    # conversation's in-flight flag set, so that DM answered NOTHING for the full
                    # PENDING_STALE_S (30min) afterwards, and would leave the gate-armed marker
                    # standing for 25h. One missing delivery, three symptoms.
                    if delivery.has_asker(reply_to):
                        await workflow.execute_activity(
                            deliver_result,
                            {"reply_to": reply_to, "result": said, "cap": cap,
                             "run_id": workflow.info().workflow_id, "session_id": None},
                            start_to_close_timeout=timedelta(seconds=60), retry_policy=_RETRY)
                    await self._record_chat(params, request, msg, resume, cap)
                    return ({"result": msg, "session_id": resume, "cap": cap,
                             "outcome": "gate_timeout" if gate_expired else "declined",
                             "needs_human": self._terminal, "times": self._times}, request)
        return None, request

    async def _route_or_resume(self, params, request, resume, unattended, approval,
                               reply_to, repo, repo_hint):
        """Decide WHAT runs: a resume reuses the bound capability, a fresh request goes
        through decompose (swarm) -> route -> clarify -> the write-intent guard.

        Returns `(done, cap, request, subtask)` — `done` is a terminal result dict when the
        request fanned out into a swarm and this workflow is finished, else None."""
        # `subtask` marks a child workflow spawned by a swarm: it must NOT decompose again
        # (that would recurse) and skips clarification (the planner already scoped it). Bound
        # ABOVE the resume/fresh split: inline, the resume path left it unbound and simply
        # never read it (it returns first), but this method's return tuple always reads it.
        subtask = params.get("subtask", False)
        # A person is reading this turn live and can push back in one line, as in brainstorm;
        # delegated work still takes the full routed, gated, judged path in its child.
        self._fronted = bool(params.get("frontman")) and not unattended
        if resume:
            # Continuation — skip routing/clarification, reuse the bound capability + session.
            cap = params["cap"]
            self._cap = cap
            # A resumed session is bound to one cap's risk for life, but the TURN in front of us
            # is its own thing — so re-assess JUST the follow-up and let it move the risk in
            # EITHER direction. Routing and clarification stay skipped.
            #
            # Up (read -> write): an emergent write ("now publish those comments") must hit the
            # approval gate below instead of riding in auto-approved. Runs for UNATTENDED resumes
            # too (a Slack thread follow-up is the least-trusted input Otto takes — someone
            # else's words, with nobody watching), where a WRITE verdict + approval "ask" parks
            # it on the Needs-you board for the owner.
            #
            # Down (write -> read) is the DISCUSSION TURN. A repo-mode chat binds a write cap for
            # the life of the conversation, so every follow-up in it used to pay the full write
            # path: a 15-minute read-only plan preview and an approval card — for "why did you use
            # a mutex there?". The gate is there to guard a mutation; a turn that asks for none
            # has nothing to guard, and the wait was the whole reason a ticket conversation
            # stopped feeling like a conversation. Unattended it was worse than slow: an
            # `approval == "skip"` Slack follow-up to a write session was DISCARDED unanswered
            # ("skipped — … is a write").
            #
            # Downgrading is not just "don't gate": the risk drops for real, so `run_capability`
            # hands this turn config.READ_TOOLS. That ordering is deliberate — the classifier is
            # a haiku call and can be wrong, so what stands behind it is the toolset, not the
            # verdict. A misread "add a test for that" costs one turn that answers instead of
            # editing (and says so, see contracts._DISCUSSION_TURN_NOTE), never an ungated write.
            # Skipped under approval == "auto": the human already pre-authorized this chat's
            # writes, and stripping their tools would break the toggle they set.
            downgradeable = cap["risk"] == "write" and approval != "auto"
            # Brainstorm never re-classifies. The whole mode is "this turn changes nothing", and
            # the up-classify has no redirect on a bound session — a write-shaped musing on turn 4
            # ("so we'd just delete the QA loop then?") would bump the session to write and park
            # the conversation behind an approval card for work nobody asked to start. Asking for
            # the work itself is a NEW request in a normal chat, not a follow-up in this one.
            # A FRONTED web turn keeps the guard: a person is present, and WRITE hands it off.
            frontman = bool(params.get("frontman") and not self._fronted
                            and workflow.patched("frontman-no-followup-classify"))
            if (not _is_brainstorm(cap) and not frontman
                    and (cap["risk"] == "read" or downgradeable)):
                emergent = await workflow.execute_activity(
                    classify_followup,
                    {"message": request, "name": cap["name"], "repo": repo},
                    start_to_close_timeout=timedelta(seconds=60), retry_policy=_RETRY)
                if emergent.get("write") and self._fronted:
                    self._front_handoff = True
                elif emergent.get("write") and cap["risk"] == "read":
                    cap = {**cap, "risk": "write"}
                    self._cap = cap
                    self._risk_reason = (f"this follow-up asks for a write action, so the "
                                         f"read session ('{cap['name']}') is gated for approval")
                elif not emergent.get("write") and downgradeable:
                    cap = {**cap, "risk": "read"}
                    self._cap = cap
                    self._discussion = True
        else:
            pinned = params.get("cap")
            if not pinned and params.get("cap_name"):
                # A runbook/schedule pins by NAME (its args are frozen at schedule-creation
                # time, so a risk resolved there is a risk from whenever the operator last
                # saved it). Resolve against the live registry + policy instead.
                pinned = (await workflow.execute_activity(
                    resolve_pinned_cap, {"name": params["cap_name"]},
                    start_to_close_timeout=timedelta(seconds=60),
                    retry_policy=_RETRY)).get("cap")

            # Swarm planning: a fresh, un-pinned request that isn't already a sub-task may
            # decompose into several INDEPENDENT capability runs that execute in parallel as
            # child workflows. A single cohesive task returns no fan-out and falls through to
            # the normal single-capability path below (no regression). Repo-mode (or a repo
            # candidate that may auto-engage it) is a focused single-cap task on one repo, so it
            # skips fan-out — parallel children would collide in the same clone anyway.
            # A pinned capability (e.g. an event rule routing an alert straight to `incident`)
            # skips Router #1; otherwise route normally. Pass the repo context (explicit or
            # candidate) so repo-scoped project caps of that repo stay eligible (engine._repo_eligible).
            route_args = {"request": request, "repo": repo or repo_hint}
            routing = None
            self._enter("DECOMPOSE")
            if not pinned and not subtask and not repo and not repo_hint:
                # Router #1 runs ALONGSIDE the decomposer, not after it: the two are independent
                # and almost every request is one task, so serially the router's wait was pure
                # latency. A fan-out discards the pick.
                if workflow.patched("route-alongside-swarm"):
                    self._enter("ROUTER")
                    routing = workflow.start_activity(
                        route_request, route_args,
                        start_to_close_timeout=timedelta(seconds=180), retry_policy=_RETRY)
                plan = await workflow.execute_activity(
                    plan_swarm, request, start_to_close_timeout=timedelta(seconds=180),
                    retry_policy=_RETRY)
                subtasks = plan.get("subtasks") or []
                if len(subtasks) >= 2:
                    self._leave("DECOMPOSE")
                    self._leave("ROUTER")    # an open span is the board's stage chip
                    _abandon(routing)
                    swarm = await self._run_swarm(params, request, subtasks,
                                                  unattended, approval)
                    return swarm, None, request, None
            self._leave("DECOMPOSE")

            if routing is not None:
                cap = await routing
            else:
                self._enter("ROUTER")
                cap = pinned or await workflow.execute_activity(
                    route_request, route_args,
                    start_to_close_timeout=timedelta(seconds=180), retry_policy=_RETRY)
            self._cap = cap
            # Modifying a repo is inherently a write — force the gate even if the chosen cap
            # reads as read (the fresh-route write-intent guard below is then redundant for repo).
            if repo:
                cap = {**cap, "risk": "write"}
                self._cap = cap
                self._risk_reason = f"targets repo '{repo}' — repo edits always need approval"
            self._leave("ROUTER")
            # Clarification — when a human is present (interactive), OR for an unattended run that
            # opted in via `clarify` (the GitHub board: a human-in-the-loop work queue, where a
            # missing detail should PAUSE the ticket for input, not silently barrel ahead and then
            # mark it Done). A sub-task never clarifies (the planner already scoped it). When it
            # pauses, the run sits in awaiting_clarification — so the board card stays "In Progress"
            # (delivery only fires on completion) and the Otto Board surfaces it under "Waiting on
            # you". The answer arrives via the same provide_clarification signal (the board card's
            # "Open conversation" reattaches the chat to this live workflow).
            # Brainstorm asks its own questions, in-band and in the reply the user is already
            # reading (contracts._THINKING_PARTNER_FORMAT: "ending on a question is a complete
            # answer"). A separate clarify call ahead of it is a second LLM round-trip that
            # blocks the very first turn on a modal prompt — the opposite of what the mode is for.
            # A fronted turn KEEPS clarify: it runs alongside the write-intent guard that turn pays
            # anyway, so it costs nothing, and without it an ambiguous ask ("what is this alert?")
            # sent the frontman tool-hunting for 20s instead of asking (web-db296f66).
            classify_due = (cap["risk"] == "read" and (not unattended or params.get("delegated"))
                            and not _is_brainstorm(cap))
            # A Slack trigger a PERSON fires is a stranger's text: a read cap still holds Bash.
            classify_due = classify_due or (cap["risk"] == "read" and bool(params.get("untrusted_author"))
                                            and not _is_brainstorm(cap))
            clarify_due = (not subtask and not _is_brainstorm(cap)
                           and (not self._fronted or workflow.patched("fronted-clarify"))
                           and (not unattended or params.get("clarify")))
            # The write-intent guard reads only the request, so it runs WHILE clarify does; a
            # clarification changes the request, and then it is asked again.
            early_intent, asked = None, request
            if classify_due and clarify_due and workflow.patched("classify-alongside-clarify"):
                early_intent = workflow.start_activity(
                    classify_request, {"request": request, "name": cap["name"]},
                    start_to_close_timeout=timedelta(seconds=180), retry_policy=_RETRY)
            if clarify_due:
                self._enter("CLARIFY")
                clar = await workflow.execute_activity(
                    clarify_request, {"request": request, "name": cap["name"],
                                      "attachments": self._attachments},
                    start_to_close_timeout=timedelta(seconds=180), retry_policy=_RETRY)
                if clar.get("question"):
                    self._question = clar["question"]
                    self._awaiting_clarification = True
                    # The QUESTION is content too — it's Otto-written but routinely quotes the
                    # request back ("which of the two prod-a endpoints did you mean?"), so it
                    # rides on `detail` with the request, not in the always-sent lines.
                    await self._notify("Otto needs an answer",
                                       cap=cap, repo=repo, reply_to=reply_to,
                                       unattended=unattended,
                                       note="waiting on a clarification",
                                       detail=f"{clar['question']}\n\nTask: {request}",
                                       tags=["question"],
                                       priority="max", kind="clarify",   # unbounded wait
                                       wid=workflow.info().workflow_id)
                    await workflow.wait_condition(lambda: self._clarification is not None)
                    self._awaiting_clarification = False
                    request = f"{request}\n\n(clarification) {self._question} -> {self._clarification}"
                self._leave("CLARIFY")

            # Router #1 can misroute a write-intent request to a read-classified capability,
            # which would then auto-run ungated (and still mutate state via Bash). Re-assess the
            # request itself (the fresh-route analogue of the resumed-session guard above) so an
            # emergent write hits the approval gate below instead of riding in auto-approved.
            # Brainstorm is exempt: the guard exists because Router #1 can misroute write intent
            # onto a read cap, and routing cannot reach brainstorm at all (route_hidden). Left in,
            # it actively breaks the mode — `intent["redirect"]` is skipped for a PINNED cap, so a
            # write-shaped musing ("should we just delete the QA loop?") would fall through to the
            # risk bump and park a conversation behind an approval card. The toolset is still the
            # real guard: cap.risk stays "read", so this turn holds no Edit/Write either way.
            if early_intent is not None and request != asked:
                early_intent = _abandon(early_intent)
            if classify_due:
                intent = (await early_intent if early_intent is not None
                          else await workflow.execute_activity(
                              classify_request, {"request": request, "name": cap["name"]},
                              # 180s like route_request: an assistant redirect adds a router call
                              # to the write-intent one (a timeout is not replayed — no patch needed).
                              start_to_close_timeout=timedelta(seconds=180), retry_policy=_RETRY))
                if intent.get("write") and self._fronted:
                    # Never run the frontman on it: the routed, gated child gets the request.
                    self._front_handoff = True
                elif intent.get("write"):
                    if intent.get("redirect") and not pinned:
                        # The general assistant only ANSWERS (its prompt forbids acting), so a
                        # risk bump alone would gate a run that then refuses the task — swap in
                        # the general worker instead. A pinned /assistant is respected as-is.
                        cap = intent["redirect"]
                        self._cap = cap
                        self._risk_reason = ("the request asks for a write action — the "
                                             "write-intent guard redirected it from the "
                                             f"read-only assistant to '{cap['name']}'")
                    else:
                        cap = {**cap, "risk": "write"}
                        self._cap = cap
                        self._risk_reason = (f"the request itself asks for a write action — "
                                             f"'{cap['name']}' is read-classified, but the "
                                             "write-intent guard gates the request")
        return None, cap, request, subtask

    async def _run_impl(self, params) -> dict:
        # Back-compat: a bare string means a fresh request.
        if isinstance(params, str):
            params = {"request": params}
        request = params["request"]
        self._frontman = bool(params.get("frontman"))
        # Global pause (estop.py), checked BEFORE the first side effect — no chat thread, no
        # workspace clone, no settings snapshot. Every in-process ingress already refuses while
        # paused; this catches the one that can't be, a Temporal Schedule firing from the server.
        # A paused run exits as an ordinary finished run and deliberately sets no `_terminal`:
        # an operator who pressed pause doesn't want the Needs-you dashboard filling with rows
        # about their own pause.
        try:
            est = await workflow.execute_activity(
                estop_check, {},
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=1))
        except exceptions.ActivityError:
            est = {}
        if est.get("engaged"):
            reason = (est.get("reason") or "").strip()
            msg = "Paused — Otto is stopped for new work" + (f" ({reason})" if reason else "")
            return {"result": msg, "session_id": None, "cap": None,
                    "paused": True, "times": self._times}
        resume = params.get("resume")
        # Unattended = no human at trigger time (Temporal Schedule or an event/webhook). Older
        # callers pass `scheduled`; keep it as an alias.
        unattended = params.get("unattended", params.get("scheduled", False))
        # Write-approval mode for unattended runs: "auto" (pre-authorized) | "ask" (defer to a
        # human, surfaced on the Board) | "skip" (default). `auto_approve=True` maps to "auto".
        approval = params.get("approval") or ("auto" if params.get("auto_approve") else "skip")
        reply_to = params.get("reply_to")               # where to deliver the result (unattended)
        # WHO reads the result. It picks the run's output contract and the judge's rules
        # (engine._output_contract / engine.verify), so a result delivered to a person in a live
        # exchange is written as a reply rather than as Otto's internal report about them.
        # See `_audience_of` for how the target and the MODE combine; pure, so it is safe here.
        self._audience = _audience_of(params, reply_to)
        # Runbook: a HUMAN-authored plan handed in whole, already parameter-substituted by
        # runbooks.render(). `steps` is the dependency graph engine.run_plan executes (no
        # plan_task_steps call, no LLM tail re-plan — see run_plan's `replan` flag); `doc` is the
        # author's prose, which stands in for the plan preview at the gate AND rides into
        # execution + the verify judge as `approved_plan`, exactly like an approved preview would.
        authored_steps = params.get("steps") or []
        authored_doc = (params.get("doc") or "").strip() or None
        # Bind it as the approved plan NOW, not only inside the gate branch: an auto-approved
        # runbook (every cron fire) never reaches the gate, and the doc must still reach execution
        # and the judge — otherwise the one path where nobody is watching is the one path that
        # runs without the author's instructions.
        self._plan = authored_doc
        # Snapshot the UI-editable settings ONCE, before any branch reads them (see
        # activities.snapshot_settings for why this is an activity and not a live config read).
        # Tolerates an older worker without the activity registered: the code defaults stand in.
        try:
            self._settings = await workflow.execute_activity(
                snapshot_settings, {},
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=1))
        except exceptions.ActivityError:
            pass
        self._bind_composer(params)
        # Persist this run into a Chat sidebar thread (scheduled/event runs have no browser to
        # record their own turns). `chat_key` is a stable id (e.g. the schedule id) so the first
        # run creates the chat and later runs append; `chat_labels` tag its provenance.
        chat_key = self._chat_key = self._bind_chat_key(params)
        # Open the Chat thread NOW (before routing/execution) so an unattended run is visible and
        # accessible the moment Otto starts the ticket, not only when it finishes. _record_chat
        # finalizes it later. An UNATTENDED resume (a Slack thread follow-up) appends its turn to
        # the existing thread the same way — chats.start_run appends when the chat exists — so the
        # sidebar shows the question, not just the answer. Interactive resumes carry no chat_key
        # (the browser records their turns), so they're unaffected.
        if chat_key:
            await self._open_chat(params, request)
        # Repo workspace (issue #57): when set (and allowlisted at ingress), a fresh run executes
        # in an ISOLATED clone of that repo and finishes by pushing a branch + opening a draft PR.
        # Modifying code is inherently a write, so it always hits the approval gate. Auto-engage
        # (repo_hint, below) is fresh-only, but an explicit `repo` also flows through a RESUME: a
        # follow-up to a repo-mode chat re-provisions the SAME workspace (see the resume branch)
        # instead of trying to reuse the clone already torn down after the original run.
        repo = _repo_of(params)
        self._repo = repo
        # The workflow id this run's git identity (workspace path + branch name) is keyed on —
        # the run that ORIGINALLY provisioned the clone, stable across follow-ups so a resume
        # reuses the same branch/path instead of minting a new one under this workflow's own id.
        git_run_id = params.get("git_run_id")
        self._git_run_id = git_run_id
        # The actual branch that carries the run's work — usually `otto/<git_run_id>`, but a
        # capability that drove its own git (e.g. sre-minion) may have opened its PR on a branch
        # of its own choosing instead (see `workspace._agent_pr`). Threaded from the ORIGINAL
        # run's result so a resume re-provisions the branch that actually has the PR, not a
        # guessed default that was never pushed.
        git_branch = params.get("git_branch")
        # A repo CANDIDATE (e.g. a board ticket tied to a registered repo) that did NOT explicitly
        # request repo-mode. If the run turns out to be a WRITE, we auto-engage repo-mode against
        # it below — so a write agent edits an ISOLATED clone (+ draft PR) instead of mutating the
        # live local checkout, even without an explicit repo-edit label / repo pick. A read run is
        # left untouched (no needless clone). Allowlisting is enforced upstream (poll_board).
        repo_hint = params.get("repo_hint") if not resume else None

        early_snap = self._early_snapshot(params, resume, repo, unattended)
        done, cap, request, subtask = await self._route_or_resume(
            params, request, resume, unattended, approval, reply_to, repo, repo_hint)
        if done is not None:
            return done

        # Interactive auto-detect: the web composer has no structured repo signal (unlike the
        # board), so the repo picker was a confusing upfront choice. Instead, for a fresh
        # INTERACTIVE write with no repo picked, detect whether the request unambiguously names a
        # registered repo AND actually edits its code (suggest_repo: pure name-match → cheap
        # edit-intent LLM) and, if so, set repo_hint so we auto-engage below — transparently (the
        # gate shows the clone target). The picker stays as an explicit OVERRIDE. Skipped on resume
        # (repo-mode is fresh-only) and for sub-tasks; the board path already carries repo_hint.
        if not repo and not repo_hint and not resume and not subtask and cap["risk"] == "write":
            repo_hint = await self._repo_candidate(params, request, cap, unattended)

        # Auto-engage repo-mode: a fresh WRITE run tied to a registered repo candidate runs in an
        # ISOLATED clone (+ draft PR) instead of mutating the live local checkout — even without an
        # explicit repo-edit label / repo pick. Decided AFTER routing + write-intent so a read run
        # never needlessly clones. (The `if repo:` force-write above already covers explicit repo.)
        if repo_hint and not repo and not subtask and cap["risk"] == "write":
            repo = repo_hint
            self._repo = repo
            workflow.logger.info(f"auto-engaging repo-mode for write run -> {repo}")

        # A repo-mode chat's clone is torn down after every run, so a follow-up has to get it back
        # before anything else touches it — the plan preview below `claude -p --resume`s the session,
        # and that lookup is keyed on the cwd the session was created in. Done HERE, ahead of the
        # gate, rather than in the resume branch after it: with the preview running from the LIVE
        # checkout instead, it found no session history, returned nothing at all (0 tokens, 0 cost —
        # `web-642786ff`, 2026-08-04) and the gate rendered with no plan on it, which reads exactly
        # like a preview that decided there was nothing to do. Cost of the reordering is a clone
        # provisioned before the human answers; the deny path below tears it back down.
        resume_ws = None
        if resume and repo and git_run_id:
            resume_ws = await self._resume_workspace(repo, git_run_id, git_branch,
                                                     request=request)
            if resume_ws is None:
                # Not continuable. Say so WITHOUT gating first: asking someone to approve a
                # follow-up that cannot run is a worse dead end than the dead end itself.
                result = ("⚠️ Can't continue this conversation — the isolated workspace for "
                          "this task's branch no longer exists (it may have been merged or "
                          "deleted). Start a new task instead.")
                await self._record_chat(params, request, result, resume, cap)
                return {"result": result, "session_id": resume, "cap": cap, "attempts": 1,
                        "verified": None, "chat_key": chat_key, "repo": repo,
                        "git_run_id": git_run_id, "git_branch": git_branch, "times": self._times}

        # WHICH BRANCH this run is really about, resolved BEFORE the plan preview rather than at
        # provision time. Two things depend on it and the preview is the earlier one: it runs from
        # the repo's live checkout (the default branch), so without this it plans against a tree
        # that does not contain the code — `web-a6122d6c` spent the full 909s ceiling doing
        # exactly that. No clone (`gh` plus a cheap-tier intent check) and cached on self, so
        # provisioning below reuses it instead of asking again.
        if repo and not resume and not subtask:
            request = strip_retry_note(request)
            self._pr_target = await self._resolve_pr_target(
                {"repo": repo, "request": request, "fresh": params.get("fresh_branch"),
                 "issue": params.get("reply_to"), "update": approval != "ask"})
            if self._pr_target.get("retry"):
                request += RETRY_NOTE.format(number=self._pr_target.get("number"))

        # Approval for writes. Unless the fast lane (issue #193) already decided it needs none.
        if not await self._take_fast_lane(params, request, cap, approval, unattended, resume,
                                          subtask, repo):
            done, request = await self._plan_and_gate(
                params, request, cap, approval, unattended, reply_to,
                repo, git_run_id, resume, resume_ws, authored_doc)
            if done is not None:
                return done
            if not repo:
                repo = await self._plan_repo(params, request, cap, unattended, resume, subtask)

        # A resumed session is a raw follow-up in an ongoing conversation, not a fresh
        # task to judge — run it once, no verification. Bracketed as its own RUN span (mirroring
        # the fresh path below) so the client's totalDurMs() has a `times` entry to measure —
        # without it, every follow-up in a session showed a session id but no elapsed time.
        if resume:
            self._enter("RUN")
            # The clone was re-provisioned before the gate (see `_resume_workspace`) — the
            # not-continuable case already returned there, so reaching here with a repo means `ws`
            # is real. Don't fall back to running a repo-scoped capability with no cwd: it would
            # `claude -p --resume` from the wrong directory, find no session history, return
            # "(no output)", and (session_id then empty) wedge the chat into repeating the same
            # doomed attempt on every future message.
            ws = resume_ws
            out = await self._resume_attempt(request, cap, resume, ws, repo)
            result = out["result"]
            if ws:
                pr = await workflow.execute_activity(
                    finalize_workspace,
                    {"run_id": git_run_id, "title": request[:120], "head": ws["head"],
                     "existing_pr": True, "branch": ws["branch"],
                     # A follow-up's words ("yes, go ahead") say nothing about the diff; the
                     # turn's result drafts its commit message.
                     "summary": (result or "")[:8000],
                     "summary_is_error": bool(out.get("is_error"))},
                    start_to_close_timeout=timedelta(minutes=15), heartbeat_timeout=_HEARTBEAT,
                    retry_policy=_RETRY)
                await workflow.execute_activity(
                    cleanup_workspace, {"run_id": git_run_id},
                    start_to_close_timeout=timedelta(seconds=60), retry_policy=_RETRY)
                if pr.get("pushed") and pr.get("pr_url"):
                    result += f"\n\n**Updated PR** on `{pr['branch']}`: {pr['pr_url']}"
                elif pr.get("pushed"):
                    result += f"\n\nPushed follow-up changes to the existing PR on `{pr['branch']}`."
            self._leave("RUN")
            await self._audit_attempt(
                {"wid": out["workflow"], "request": request, "name": cap["name"],
                 "result": result, "cost": out.get("cost", 0), "attempt": 1,
                 "tokens": out.get("tokens"), "model": out.get("model"),
                 "verdict": None, "repo": repo}, learn=True)
            relayed = await self._frontman_turn(params, out, 1)
            if relayed is not out:
                out, result = relayed, relayed["result"]
            # An UNATTENDED resume has no on-screen audience either (a Slack thread follow-up):
            # deliver it and finalize its Chat turn, exactly as the fresh path below does. Without
            # this the answer to a follow-up reached only the audit log.
            if reply_to:
                delivered = await workflow.execute_activity(
                    deliver_result, {"reply_to": reply_to, "result": result, "cap": cap,
                                     "run_id": workflow.info().workflow_id,
                                     "session_id": out.get("session_id")},
                    start_to_close_timeout=timedelta(seconds=60), retry_policy=_RETRY)
                if delivered and delivered.get("failed"):
                    # The row alone was not enough: with neither field set the board read the
                    # run as a clean success while Needs-you showed a row for it.
                    self._needs_human = {"reason": "delivery_failed",
                                         "detail": delivered.get("status", "")}
                    self._terminal = dict(self._needs_human)
                    await workflow.execute_activity(
                        finalize_terminal,
                        {"wid": out["workflow"], "request": request, "cap": cap,
                         "reason": "delivery_failed", "detail": delivered.get("status", ""),
                         "reply_to": None, "repo": repo, "times": self._times},
                        start_to_close_timeout=timedelta(seconds=60), retry_policy=_RETRY)
            await self._record_chat(params, request, result, out.get("session_id"), cap)
            return {"result": result, "session_id": out.get("session_id"),
                    "cap": cap, "attempts": 1, "verified": None, "chat_key": chat_key,
                    # None on the normal path; set when delivery failed above, so the board and
                    # Needs-you agree about how this turn ended.
                    "needs_human": self._terminal,
                    # Carried into the RESULT, not just the live status query: a turn this short
                    # can finish before the browser polls once, and a reload after it lands reads
                    # only this dict — where a downgraded turn would otherwise render as
                    # "read-only · auto-approved", crediting a toggle the user never set.
                    "discussion": self._discussion,
                    "repo": repo, "git_run_id": git_run_id if repo else None,
                    "git_branch": ws["branch"] if ws else git_branch,
                    "cost": out.get("cost", 0), "times": self._times}

        # Repo-mode: provision an isolated clone (approved above) and run the capability inside
        # it. Provisioned AFTER the gate, so a denied/skipped write never clones anything.
        ws, cwd, pre_snap = None, None, None
        if repo:
            await self._settle_snapshot(early_snap)
            # WHICH BRANCH the clone starts from. Normally a fresh one off the default, but a
            # request naming an OPEN pull request in this repo is asking for work on THAT PR's
            # code, which only exists on its head branch (`workspace.pr_target`). Without this
            # the run gets a default-branch tree that does not contain what it was asked to
            # change, and — measured on `web-d2438694` — either burns the attempt looking for a
            # sanctioned way to reach it or silently edits the default branch's unrelated
            # version and opens a SECOND PR against the wrong base. Already resolved above the
            # gate (the preview needs it too); this just reads the cached answer.
            target = self._pr_target.get("branch")
            ws = await workflow.execute_activity(
                provision_workspace,
                {"repo": repo, "run_id": workflow.info().workflow_id,
                 "from_branch": bool(target), "branch": target},
                start_to_close_timeout=timedelta(minutes=15), heartbeat_timeout=_HEARTBEAT,
                retry_policy=_RETRY)
            cwd = ws["path"]
            # Does the tree actually contain what the request is about? Deterministic, advisory,
            # and cheap — it is the only part of the pipeline that asks the question at all, and
            # it asks BEFORE the money is spent. Threaded into execution and the judge below.
            got = await workflow.execute_activity(
                check_grounding, {"path": cwd, "request": request},
                start_to_close_timeout=timedelta(seconds=60), retry_policy=_RETRY)
            self._grounding = got.get("notes") or []
        elif not subtask and not unattended:
            # NOT repo-mode, human present: snapshot registered repos so an in-place edit to a
            # live checkout (via Bash) is flagged afterwards instead of happening silently — the
            # "forgot to pick a repo" case (issue #59). Unattended automation is deliberately
            # configured, so it's left unsnapshotted (a noted limitation).
            pre_snap = (await self._baseline_snapshot(early_snap)).get("snap") or None

        # Run under the REAL Temporal workflow id (not an engine-minted counter id), so the
        # audit trail, transcripts, and board cards all correlate on the same identifier.
        wid, out, verdict, attempt = workflow.info().workflow_id, None, None, 1
        # Plan-then-execute (design doc 2026-07-16): a strong model (Claude) decomposes the task
        # into atomic steps a LOCAL executor runs one at a time. Engaged only for a fresh, non-repo,
        # single-cap run when plan mode is active — the plan_task_steps activity makes that decision
        # (keeping the model/config lookup out of the deterministic workflow) and returns [] to fall
        # through to the normal verify ladder (no regression). v1 SKIPS repo-mode: an isolated-clone
        # + step loop is a noted follow-up, so repo runs always take the single-cap ladder below.
        # A runbook supplies its OWN graph, so it skips the planner entirely — and stays engaged
        # regardless of plan_mode/repo, because those gate whether Otto should *invent* a plan,
        # which has no bearing on whether it should run one a human already wrote.
        plan_list, authored = authored_steps, bool(authored_steps)
        if _may_plan_steps(authored, self._setting("plan_mode"), repo, subtask, cap, self._fast_lane,
                           self._fronted):
            sres = await workflow.execute_activity(
                plan_task_steps,
                {"request": request, "name": cap["name"], "requested": params.get("plan_mode", False),
                 "factory": params.get("factory")},
                start_to_close_timeout=timedelta(seconds=180), retry_policy=_RETRY)
            plan_list = sres.get("steps") or []

        self._enter("RUN")
        if plan_list:
            out, verdict, attempt = await self._execute_plan_run(
                request, cap, plan_list, authored, repo, wid)
        else:
            out, verdict, attempt, wid = await self._verify_ladder(
                request, cap, cwd, repo, recall=not subtask, unattended=unattended)
        self._leave("RUN")
        out = await self._frontman_turn(params, out, attempt)

        result = out["result"]
        # Notes ABOUT THE RUN, in Otto's own vocabulary — for the operator's record only, see
        # `_shape_result`. Anything the READER needs (a PR url) goes in `result`, not here.
        notes = []
        # Whether automated verification passed. The verify_exhausted needs-human decision is
        # DEFERRED to after the repo finalize below: a repo-mode run's deliverable is a DRAFT PR
        # that by design awaits human review on GitHub, so a failed verify there is advisory (the
        # PR is the human gate) — only a run with nothing downstream to catch a bad result blocks.
        passed = bool(verdict and verdict.get("passed"))
        pr = None
        # Repo-mode: push the branch + open a draft PR, then tear down the workspace (always —
        # even on a poor result — so clones don't leak; a stale-sweep backstops a hard failure).
        if ws:
            pr, result = await self._finalize_pr(ws, request, result, cap, repo,
                                                 is_error=bool(out.get("is_error")),
                                                 issue=params.get("reply_to"))

        # Post-PR code-review loop: get a strict Claude PR review, fold must/should-fix findings
        # into a fix on the SAME branch, re-review — bounded rounds (sre-minion's Phase 5-7,
        # platform-owned). DEFAULT-ON for EVERY repo-mode PR now, not just the general worker:
        # a PR is a PR whoever wrote it, and the caps most likely to be trusted without the box
        # ticked are the heavyweight agents whose diffs are largest. Measured (web-5f9319cd): a
        # 428-line sre-minion PR that contradicted its own approved plan and carried an
        # apply-breaking chart-selector bug shipped with NO independent diff review, because
        # review was opt-in for anything but the worker and the composer box was unticked.
        # The web path only ever sends review:true or omits the key (server.py never writes False),
        # so this flips the ABSENT case; an ingress passing review:False explicitly still opts out.
        # Pre-authorized (the reviewer is read-only; the fix runs use the already-approved write
        # cap). Only when a PR was actually opened. Runs BEFORE QA so code-review findings are
        # fixed before empirical validation.
        review = None
        if pr and pr.get("pr_url") and params.get("review", True):
            self._enter("REVIEW")
            review = await self._run_review_loop(request, cap, repo, pr["pr_url"])
            notes.append(self._loop_summary("review", review))
            self._leave("REVIEW")
            # A review that didn't come back clean needs a human (PR stays draft).
            if review.get("state") in ("fail", "inconclusive"):
                self._needs_human = self._loop_blocked("review", review)

        # Post-PR QA loop (opt-in): empirically validate the PR with the QA capability and, on a
        # FAIL, fold its findings into a fix on the SAME branch and re-QA — bounded rounds. The
        # whole loop is pre-authorized (enabling QA is the grant). Only when a PR was actually
        # opened (nothing to validate otherwise), and not when the review already flagged it.
        qa = None
        if params.get("qa") and pr and pr.get("pr_url") and not self._needs_human:
            self._enter("QA")
            qa = await self._run_qa_loop(request, cap, repo, pr["pr_url"])
            notes.append(self._loop_summary("qa", qa))
            self._leave("QA")
            # QA that didn't cleanly pass needs a human (PR stays draft) — same Blocked routing.
            if qa.get("state") in ("fail", "inconclusive"):
                self._needs_human = self._loop_blocked("qa", qa)

        # Factory mode: a PR that passed review AND QA merges itself (wf_postpr._auto_merge).
        merged = await self._auto_merge(params, pr, review, qa, notes,
                                        request=request, cap=cap, repo=repo)

        # Everything left is bookkeeping and delivery, but it is not instant — a Slack post that
        # retries, a needs-human finalize and an in-place-edit scan all happen here, and with no
        # span open the board card showed no stage at all for it (the same "stalled run" read the
        # stage chip exists to prevent).
        self._enter("DELIVER")

        # Deferred verify_exhausted decision (see `passed` above). A failed automated verify only
        # BLOCKS (needs-human → Blocked column, banner, Needs-you) when there's nothing downstream
        # to catch a bad result. When a repo-mode DRAFT PR opened, the PR itself is the human
        # review gate: the run COMPLETES (card → Review) and the failed verify is surfaced as an
        # advisory note on the result, not a hold. (budget_exceeded / qa_* already set above win.)
        pr_opened = bool(pr and pr.get("pr_url"))
        # No verdict = no judge ever ran (brainstorm), so there is no failed verify to defer —
        # unguarded, the mode's first reply lands in needs-human and the chat renders Blocked.
        if verdict is not None and not passed and not self._needs_human:
            if pr_opened:
                notes.append("\n\n_⚠️ Automated verification didn't pass — the draft PR is open for "
                             "your review; check it carefully before merging._")
            else:
                self._needs_human = {"reason": (ladder.PUBLISHED_UNVERIFIED
                                                if self._published_stop
                                                else "harness_exhausted" if self._harness_stop
                                                else "verify_exhausted")}

        # NOT repo-mode: flag any in-place edits the run made to a registered live checkout, so
        # they're visible (and audited) rather than silent (issue #59).
        in_place = None
        if pre_snap:
            det = await workflow.execute_activity(
                detect_repo_changes,
                {"before": pre_snap, "wid": wid, "request": request},
                start_to_close_timeout=timedelta(seconds=60), retry_policy=_RETRY)
            in_place = det.get("changed") or None
            if in_place:
                names = ", ".join(c["name"] for c in in_place)
                notes.append(f"\n\n⚠️ _Edited live checkout(s) outside an isolated workspace: "
                             f"**{names}**. Pick the repo in the composer to run in a clone + PR instead._")

        # A WORKER run without repo-mode cannot deliver: the worker never runs git itself
        # (repo-mode owns commit/branch/PR), so its edits are stranded UNCOMMITTED in whatever
        # cwd it ran in and "the change is ready" reads as success. Say so explicitly and name
        # the fix — auto-engage can only match repos REGISTERED on this machine.
        if cap["name"] == config.WORKER_CAP and not ws:
            notes.append("\n\n⚠️ _No isolated workspace was engaged, so nothing was committed and "
                         "no PR could be opened (the worker never runs git itself). Register the "
                         "target repo under Admin → Project repos — auto-detect only matches "
                         "registered repos — or pick it in the composer, then retry._")

        # A needs-human run finalizes exactly like every other terminal state (the banner itself
        # is `_shape_result`'s). This path used to only push a notification, so verify_exhausted /
        # qa_* / review_* / budget_exceeded left NO durable audit row — /api/needs-you saw them
        # solely through live Temporal visibility, and the trail showed nothing but failed
        # attempts once history aged out. ONE notifier per terminal state (the finalizer's).
        if self._needs_human:
            self._terminal = dict(self._needs_human)
            await workflow.execute_activity(
                finalize_terminal,
                {"wid": wid, "request": request, "cap": cap,
                 "reason": self._needs_human["reason"], "detail": self._needs_human.get("detail", ""),
                 "reply_to": reply_to, "repo": repo,
                 "unattended": unattended, "times": self._times},
                start_to_close_timeout=timedelta(seconds=60), retry_policy=_RETRY)

        reply, result = self._shape_result(result, notes)
        # Deliver the result to its reply target (unattended runs have no on-screen audience).
        if reply_to:
            # Card destination: Blocked when it needs a human; else Review when a draft PR is
            # awaiting (keyed on whether a PR ACTUALLY opened — so an auto-engaged repo-mode run
            # still routes to Review, and a label'd ticket that produced no PR doesn't); else Done.
            if isinstance(reply_to, dict) and reply_to.get("kind") == "github_issue":
                reply_to = {**reply_to, "repo_edit": bool(pr and pr.get("pr_url")),
                            "blocked": bool(self._needs_human),
                            "merged": merged}
            delivered = await workflow.execute_activity(
                deliver_result, {"reply_to": reply_to, "result": reply, "cap": cap,
                                 "run_id": workflow.info().workflow_id,
                                 # Lets a conversational sink (a Slack thread) record what a
                                 # follow-up needs to CONTINUE this run instead of starting cold.
                                 "session_id": out.get("session_id")},
                start_to_close_timeout=timedelta(seconds=60), retry_policy=_RETRY)
            # A failed/partial delivery would otherwise lose the result silently — record a durable
            # terminal row so it surfaces on the Needs-you dashboard.
            if delivered and delivered.get("failed"):
                # Same pair as every other terminal state. The banner is not re-applied here —
                # `_shape_result` has already run and the result is already out (or not) — but
                # the board and the run's own result must agree that this needed a human.
                self._needs_human = {"reason": "delivery_failed",
                                     "detail": delivered.get("status", "")}
                self._terminal = dict(self._needs_human)
                await workflow.execute_activity(
                    finalize_terminal,
                    {"wid": wid, "request": request, "cap": cap, "reason": "delivery_failed",
                     "detail": delivered.get("status", ""), "reply_to": None, "repo": repo,
                     "times": self._times},
                    start_to_close_timeout=timedelta(seconds=60), retry_policy=_RETRY)
        await self._record_chat(params, request, result, out.get("session_id"), cap)
        self._leave("DELIVER")

        # Opt-in clean-finish push (OTTO_NTFY_ON_COMPLETE; the activity drops it when off), and
        # UNATTENDED ONLY — see run-pipeline.md. Needs-human runs already pushed above; swarm
        # children stay quiet (one ping per task, not per sub-task).
        if not self._needs_human and not subtask and unattended and not params.get("quiet_done"):
            await self._notify(f"Otto finished: {cap['name']}",
                               cap=cap, repo=repo, reply_to=reply_to, unattended=unattended,
                               note=(f"PR: {pr['pr_url']}" if pr and pr.get("pr_url") else None),
                               detail=request,
                               tags=["white_check_mark"], kind="complete", priority="low",
                               wid=workflow.info().workflow_id)

        return {"result": result, "session_id": out.get("session_id"), "cap": cap,
                "needs_human": self._needs_human, "attempts": attempt,
                "verified": _verified_of(verdict), "pr": pr,
                "repo": repo, "git_run_id": workflow.info().workflow_id if repo else None,
                "git_branch": (pr.get("branch") if pr else None) if repo else None,
                "in_place": in_place, "qa": qa, "review": review, "chat_key": chat_key,
                "cost": self._spent["cost"], "times": self._times}

    def _shape_result(self, result, notes):
        """Split what the READER gets from what the RECORD keeps: `(reply, record)`.

        A CONVERSATION audience (a person in a Slack exchange) gets the answer alone. Everything
        else here is written in Otto's own vocabulary — workspaces, verify rounds, Admin screens,
        `_NEEDS_HUMAN_BANNER` — and a colleague can act on none of it; the human who CAN act reads
        the record, on the chat thread and Needs-you. Measured (slack-D06G601G0R1-1788479715): a
        "Register the target repo under Admin → Project repos" footer posted under a reply to a
        third party, on a request that was never about a repo. The notes are appended AFTER the
        model wrote the reply, so the output contract (`_DIRECT_REPLY_FORMAT`) can't police them."""
        record = result
        if self._needs_human:
            record = _NEEDS_HUMAN_BANNER.get(
                self._needs_human["reason"], "⚠️ **Needs human review.**") + "\n\n" + record
        record += "".join(str(n) for n in notes if n)
        if self._audience == contracts.CONVERSATION_AUDIENCE:
            return result, record
        # A NOTICE run that chose silence stays silent: a note glued on stops it being the
        # sentinel, and delivery then posts "NO_REPLY + footer" to the target every fire. Only
        # where silence is honoured: a report saying NO_REPLY is broken and keeps its notes.
        if (self._audience == contracts.NOTICE_AUDIENCE and config.is_no_reply(result)
                and not self._needs_human):
            return result, record
        return record, record

    def _account(self, out):
        """Add one activity's output-token + USD spend to the run's budget accumulator."""
        self._spent["output"] += (out.get("tokens") or {}).get("output", 0) or 0
        self._spent["cost"] += out.get("cost", 0) or 0

    async def _resume_attempt(self, request, cap, resume, ws, repo):
        """The resumed turn's one attempt, or the hand-off its write-intent guard decided."""
        if self._front_handoff:
            # The raw follow-up ("yes, go ahead") is no task; the session knows what it means.
            # `fast_lane: []` is a grant of NO tools (engine keeps such a turn off Codex's shell).
            out = await workflow.execute_activity(
                run_capability,
                {"request": request + contracts.HANDOFF_ASK, "name": cap["name"],
                 "resume": resume, "wid": workflow.info().workflow_id,
                 "audience": self._audience, "risk": "read", "effort": self._effort,
                 "fast_lane": [], "frontman": self._frontman, "approved_plan": self._plan},
                start_to_close_timeout=_EXEC_CEILING, heartbeat_timeout=_HEARTBEAT,
                retry_policy=_RETRY_EXEC)
            # An errored turn keeps its error: "please restate" would hide a wall the person
            # would only hit again.
            task = None if out.get("is_error") else self._handoff_task(out.get("result"))
            if not out.get("is_error") and not task:
                out = {**out, "result": contracts.HANDOFF_UNRESOLVED}
            # The fast lane is judged on the asker's words, and "yes, go ahead" says nothing
            # about the task this turn wrote: that child is always gated.
            return {**out, "force_gate": True, **({"handoff": task} if task else {})}
        return await workflow.execute_activity(
            run_capability, {"request": request, "name": cap["name"], "resume": resume,
                             "wid": workflow.info().workflow_id,
                             "cwd": ws["path"] if ws else None, "repo": repo,
                             "audience": self._audience, "approved_plan": self._plan,
                             # Where the restored tree still contradicts this follow-up
                             # (_resume_workspace's repair tier could not fix it). A resume
                             # sends the raw message, so the session's history holds the
                             # ORIGINAL system prompt — the worker contract's "if the code
                             # isn't here, say so and stop" clause is not in scope for this
                             # turn, and this note is what carries that instruction in-band.
                             "grounding": self._grounding,
                             # This TURN's risk, which is not always the registry's: a
                             # discussion follow-up in a write-bound session runs read-only
                             # (see the classify block above). The activity re-resolves the
                             # cap by name, so without this the downgrade would skip the gate
                             # and still hand out Edit/Write — the one combination that must
                             # never happen.
                             # Effort rides a resume too: it is a per-TURN flag, not a
                             # session binding the way the model is.
                             "risk": cap["risk"], "effort": self._effort,
                             "attachments": self._attachments,
                             "prior_attachments": self._prior_attachments,
                             "frontman": self._frontman},
            start_to_close_timeout=_EXEC_CEILING, heartbeat_timeout=_HEARTBEAT,
            retry_policy=_RETRY_EXEC)

    async def _brainstorm_turn(self, request, cap, cwd, repo):
        """ONE unjudged attempt, for the brainstorm mode. The sibling of `_verify_ladder` with the
        ladder removed — same activity, same budget accounting, same audit row; no judge, no
        retry, no escalation. Returns `(out, attempt)`; the caller supplies `verdict = None`.

        The supervisor is disarmed too: `supervise_enforce` is documented as armed only while a
        rung remains for its critique to steer, and here there is none — a kill would discard the
        only attempt and leave the user's message unanswered."""
        wid, attempt = workflow.info().workflow_id, 1
        if self._front_handoff:
            return _handoff_out(wid, request), attempt
        while True:
            out = await self._unjudged_attempt(request, cap, cwd, repo, wid, attempt)
            # A fronted turn replaced the ladder, so it keeps the one-rung backstop the post-PR
            # loops use: a dead local/Codex attempt re-runs once on Claude, never one that published.
            if not (self._fronted and attempt == 1
                    and ladder.fix_backstop(out, self._setting("local_fallback"))):
                return out, attempt
            attempt += 1

    async def _unjudged_attempt(self, request, cap, cwd, repo, wid, attempt):
        """One `_brainstorm_turn` attempt: run, account, audit. A retry runs off local."""
        self._attempt = attempt
        try:
            out = await workflow.execute_activity(
                run_capability,
                {"request": request, "name": cap["name"], "attempt": attempt,
                 "critique": None, "escalate": False, "downshift": False,
                 "wid": wid, "cwd": cwd, "repo": repo,
                 "recall": True, "audience": self._audience,
                 "approved_plan": None, "grounding": self._grounding,
                 "memory_enabled": self._memory_enabled,
                 "model_override": self._model_override, "effort": self._effort,
                 "attachments": self._attachments,
                 "local_disabled": attempt > 1,
                 "supervise_enforce": False, "frontman": self._frontman},
                start_to_close_timeout=_EXEC_CEILING, heartbeat_timeout=_HEARTBEAT,
                retry_policy=_RETRY_EXEC)
        except exceptions.ActivityError:
            out = {"workflow": wid, "attempt": attempt, "is_error": True,
                   "result": "(execution activity failed — worker died or attempt timed out)",
                   "cost": 0, "tokens": None, "model": None}
        self._account(out)
        self._verified = None
        # `remember=True`: a brainstorm is where decisions get made, which is exactly what
        # engine._is_durable_fact is biased to keep. Nothing else records this turn — there is
        # no judged attempt row behind it.
        await self._audit_attempt(
            {"wid": out["workflow"], "request": request, "name": cap["name"],
             "result": out["result"], "cost": out.get("cost", 0), "attempt": attempt,
             "tokens": out.get("tokens"), "model": out.get("model"), "verdict": None,
             "duration_s": out.get("duration_s"), "backend": out.get("backend"),
             "repo": repo}, learn=True)
        return out

    async def _execute_plan_run(self, request, cap, plan_list, authored, repo, wid):
        """Run a dependency-ordered PLAN (plan-then-execute, or a runbook's authored graph) in
        one activity, and turn its outcome into the same `(out, verdict, attempt)` triple the
        verify ladder returns. A pure extraction from `_run_impl` — same commands, same order.
        Sets `_verified`, `_needs_human` and `_harness_stop` on the way through."""
        # Execute the whole plan in ONE activity (engine.run_plan: per-step verify ladder +
        # bounded re-plan + synthesis). Coarser durability than the per-attempt ladder — a
        # worker crash re-runs the plan — but each step is audited as it goes and plan
        # execution is local/cheap (acceptable v1 cut; _RETRY_EXEC surfaces a lost activity
        # rather than silently re-running mid-plan, issue #91).
        self._attempt = 1
        try:
            pout = await workflow.execute_activity(
                execute_plan,
                {"request": request, "name": cap["name"], "steps": plan_list, "wid": wid,
                 "model_override": self._model_override, "authored": authored,
                 "repo": repo,
                 # The run's settings snapshot, so the plan's between-wave budget check and
                 # the workflow's own use the same ceiling for the life of the run.
                 "settings": self._settings},
                start_to_close_timeout=timedelta(minutes=90),
                heartbeat_timeout=_HEARTBEAT, retry_policy=_RETRY_EXEC)
        except exceptions.ActivityError:
            # A dead worker or a blown activity ceiling. NOT a judgement — no judge ever
            # read this — so it is filed `harness_exhausted`, never `verify_exhausted`.
            pout = {"result": "(plan execution failed — the worker died or the run timed out)",
                    "passed": False, "cost": 0, "tokens": None, "steps_run": 0,
                    "budget_stop": False, "harness_stop": True}
        self._account(pout)
        out = {"result": pout["result"], "session_id": None, "workflow": wid}
        # `source` says WHO decided, the same way the verify ladder's verdicts do: without
        # it `scorecard` counts a harness death as a judge's FAIL, and the run is filed
        # under the wrong ending.
        harness_died = bool(pout.get("harness_stop")) and not pout.get("passed")
        self._harness_stop |= harness_died
        self._published_stop |= bool(pout.get("published_stop")) and not pout.get("passed")
        verdict = {"passed": bool(pout.get("passed")),
                   **({"source": "harness"} if harness_died else {})}
        attempt = pout.get("steps_run") or 1
        self._verified = verdict["passed"]
        if pout.get("budget_stop"):
            self._needs_human = {"reason": "budget_exceeded"}
        elif pout.get("auth_stop"):
            self._needs_human = {
                "reason": error_classifier.claude_wall_reason(pout.get("auth_wall"))}
        elif pout.get("strict_stop"):
            self._needs_human = {"reason": config.STRICT_STOP_REASON}
        # Record a top-level attempt row under the bare wid (steps audited under wid-sN),
        # so the run-detail view, needs-you retry, and memory extraction all find the run.
        await self._audit_attempt(
            {"wid": wid, "request": request, "name": cap["name"], "result": pout["result"],
             "cost": pout.get("cost", 0), "attempt": attempt, "tokens": pout.get("tokens"),
             "model": None, "verdict": verdict, "repo": repo}, learn=verdict["passed"])
        return out, verdict, attempt

    async def _verify_ladder(self, request, cap, cwd, repo, recall, unattended=False):
        """verify -> retry -> escalate for ONE task. Lives in the workflow (deterministic); every
        LLM call / file write is delegated to an activity. Accumulates spend into self._spent,
        honours the hard/soft budget (setting self._needs_human on a hard stop), and latches
        local_disabled so the rest of the ladder runs on Claude when EITHER an attempt proves the
        local backend can't serve the cap (the vLLM server rejects tool calls) OR a WRITE cap
        failed verify on the local backend (issue #172 — escalate off local rather than dead-end
        or ship a shallow PR). Returns (out, verdict, attempt, wid). Extracted so plan-then-execute
        can be a clean sibling.

        Brainstorm short-circuits here rather than at the call site: this method IS the "run the
        task, come back with (out, verdict, attempt, wid)" seam, and `_run_impl` is deterministic
        replay code held to a branch ratchet that a fourth dispatch arm would break."""
        if _is_brainstorm(cap) or self._fronted:
            # ONE attempt, no judge. The ladder scores an attempt against the request's implied
            # acceptance criteria — a brainstorm has none, and the two verdicts it would invent
            # are both wrong here: a reply that ends on a question trips the unattended dead-end
            # rule, and a reply offering options instead of a conclusion reads as an unfinished
            # task. Retrying either folds the critique in and produces exactly the report the mode
            # exists to avoid, then re-judges THAT, at 2-3x the cost and latency of the turn the
            # user actually wanted. The user is sitting right there and can push back in one
            # line, which is both a better verifier and the whole premise of the mode.
            out, attempt = await self._brainstorm_turn(request, cap, cwd, repo)
            return out, None, attempt, out["workflow"]
        # Every counter and every rung rule lives in `ladder` — the harness-vs-judged accounting,
        # the final-rung escalation, the kill budget and the local-write latch. Read the settings
        # ONCE, here, through the workflow's recorded snapshot: a replay must not re-read the
        # mutable store, and `ladder` never reads it at all.
        limits = ladder.Limits.of(self._setting("max_attempts"),
                                  self._setting("max_harness_retries"),
                                  self._setting("max_supervisor_kills"),
                                  self._setting("local_fallback"),
                                  config.WRITE_LOCAL_ESCALATE_REASON)
        state = ladder.start(limits)
        wid, out, verdict = workflow.info().workflow_id, None, None
        # Bound before the loop although `while True` always enters it: this is the value the
        # method RETURNS, and a name bound only inside a loop is the hazard
        # `WorkflowComplexityTests` exists to catch. It is the PHYSICAL attempt index — a budget
        # stop breaks before the attempt is recorded, and that intended attempt still counts here.
        attempt = 0
        while True:
            nxt = ladder.plan_attempt(state, limits)
            attempt, final = nxt.attempt, nxt.final
            self._attempt = attempt
            # Hard cost ceiling: stop BEFORE launching another attempt and route to needs-human.
            # (Never fires on attempt 1 — spend starts at 0 and a 0 budget knob is disabled.)
            if config.budget_exceeded(self._spent["output"], self._spent["cost"], hard=True,
                                      snapshot=self._settings):
                self._needs_human = {"reason": "budget_exceeded"}
                break
            # Soft threshold: finish remaining attempts on a cheaper tier (unless this is the final
            # escalation attempt, which takes precedence — hard-stop > escalate > downshift).
            downshift = (not final and
                         config.budget_exceeded(self._spent["output"], self._spent["cost"],
                                                hard=False, snapshot=self._settings))
            try:
                out = await workflow.execute_activity(
                    run_capability,
                    {"request": request, "name": cap["name"], "attempt": attempt,
                     "critique": state.critique, "escalate": final, "downshift": downshift,
                     "wid": wid, "cwd": cwd, "repo": repo,
                     "local_disabled": state.local_disabled,
                     "local_disabled_reason": state.local_disabled_reason,
                     # Recall past solved-task approaches on a fresh top-level run; a swarm sub-task
                     # (subtask=True) skips it so it doesn't pull in the parent task's methods (issue #66).
                     "recall": recall, "audience": self._audience,
                     # The plan the human approved at the gate — carried into EXECUTION, not just
                     # shown on the card. None when no gate fired (unattended auto-approve, reads).
                     "approved_plan": self._plan,
                     # Where the tree disagrees with the request (a named file that isn't there,
                     # a line number it is far too short to have). Handed over so the attempt
                     # REPORTS the mismatch instead of quietly editing the nearest thing it finds.
                     "grounding": self._grounding,
                     # Per-chat composer overrides (memory checkbox + model picker).
                     "memory_enabled": self._memory_enabled, "model_override": self._model_override,
                     "effort": self._effort, "attachments": self._attachments,
                     # The fast lane's WHOLE grant (None = the normal risk toolset).
                     "fast_lane": self._fast_lane,
                     # Arm the supervisor's kill switch only while a rung remains for its
                     # critique to steer and the run has kills left to spend (ladder.plan_attempt).
                     "supervise_enforce": nxt.supervise_enforce, "frontman": self._frontman,
                     "external_text": self._external_text},
                    start_to_close_timeout=_EXEC_CEILING, heartbeat_timeout=_HEARTBEAT,
                    retry_policy=_RETRY_EXEC)
            except exceptions.ActivityError:
                # The activity itself died (worker restarted mid-attempt, hard timeout, crash).
                # Never re-run it at the Temporal layer — count it as a FAILED attempt so the
                # bounded, audited ladder takes the next shot instead (issue #91).
                out = {"workflow": wid or workflow.info().workflow_id,
                       "result": "(execution activity failed — worker died or attempt timed out)",
                       "is_error": True, "cost": 0, "tokens": None, "model": None,
                       "attempt": attempt}
            wid = out["workflow"]
            # The grant the attempt really HELD — run_capability narrows to the live tags, and the
            # judge and the audit row must describe that, never the one decided before the run.
            if self._fast_lane is not None and out.get("fast_lane") is not None:
                self._fast_lane = list(out["fast_lane"])
            state = ladder.record_attempt(
                state, nxt, killed=bool(out.get("killed_by_supervisor")),
                local_incapable=out.get("local_incapable", False))
            self._account(out)
            if out.get("local_strict_stop"):
                # Strict mode (OTTO_LOCAL_FALLBACK=0): local couldn't run and Claude may not
                # cover. Terminal here — no verify (nothing to judge) and no further rungs (they'd
                # hit the same dead endpoint). Mirrors engine.execute. Still audited as an attempt,
                # so the run's story is complete on the board and in the Debug drawer.
                self._needs_human = {"reason": config.STRICT_STOP_REASON}
                self._verified = False
                verdict = {"passed": False, "source": "harness",
                           "critique": "stopped: " + str(out["result"])[:200]}
                await workflow.execute_activity(
                    record_attempt,
                    {"wid": wid, "request": request, "name": cap["name"],
                     "result": out["result"], "cost": out.get("cost", 0), "attempt": attempt,
                     "tokens": out.get("tokens"), "model": out.get("model"), "verdict": verdict,
                     "duration_s": out.get("duration_s"), "backend": out.get("backend"),
                     "remember": False, "repo": repo},
                    start_to_close_timeout=timedelta(seconds=120), retry_policy=_RETRY)
                break
            if out.get("auth_stop"):
                # A deterministic Claude-backend wall: a dead login, a spent usage limit, or a
                # model this subscription cannot serve. Every remaining rung reaches the same
                # refusal, so this is terminal here rather than three harness deaths deep, with
                # its own reason instead of "harness_exhausted (timeout or worker crash)", which
                # names the wrong culprit and hides a one-line fix. Mirrors engine._ladder_core.
                wall = out.get("claude_wall")
                self._needs_human = {"reason": error_classifier.claude_wall_reason(wall)}
                self._verified = False
                out["result"] = error_classifier.claude_wall_message(out.get("result", ""), wall)
                verdict = {"passed": False, "source": "harness",
                           "critique": f"stopped: Claude backend wall ({wall or 'auth'})"}
                await workflow.execute_activity(
                    record_attempt,
                    {"wid": wid, "request": request, "name": cap["name"],
                     "result": out["result"], "cost": out.get("cost", 0), "attempt": attempt,
                     "tokens": out.get("tokens"), "model": out.get("model"), "verdict": verdict,
                     "duration_s": out.get("duration_s"), "backend": out.get("backend"),
                     "remember": False, "repo": repo},
                    start_to_close_timeout=timedelta(seconds=120), retry_policy=_RETRY)
                break
            if out.get("is_error"):
                # Errored/timed-out attempt: a failed attempt, not valid output. Skip the verifier
                # (don't judge the "(timed out)" string) and let the retry/escalation ladder run.
                # A supervisor-killed attempt steers the next rung with the supervisor's own
                # critique. This was re-implemented inline, string parse and all, on the grounds
                # that workflow code is deterministic-only — but the function is PURE, and
                # `imports_passed_through` is exactly how such a module is called from here.
                verdict = ladder.error_verdict(out["result"])
            else:
                verdict = await workflow.execute_activity(
                    verify_capability,
                    {"request": request, "name": cap["name"], "result": out["result"],
                     "repo": repo, "local": out.get("local", False),
                     "unattended": unattended, "audience": self._audience,
                     "approved_plan": self._plan, "grounding": self._grounding,
                     # What the attempt actually called. Mirrors engine._ladder_core.
                     "tools_used": out.get("tools_used"),
                     "tools_failed": out.get("tools_failed"),
                     # Mid-run supervisor corrections this attempt was given: the request the
                     # judge scores against is the AMENDED one. Mirrors engine._ladder_core.
                     "steers": out.get("steers"), "attachments": self._attachments,
                     "fast_lane": self._fast_lane,
                     # Which runtime ran it: the local one has no WebSearch, so the judge's
                     # grant must not list it. Mirrors engine._ladder_core.
                     "backend": out.get("backend"),
                     # What the attempt posted, read off its own tool calls: a contract shaping
                     # the POST is judged against it, not the report. Mirrors engine._ladder_core.
                     "published_posts": out.get("published_posts"),
                     "skills_loaded": out.get("skills_loaded"),
                     "workdir": out.get("workdir")},
                    start_to_close_timeout=_JUDGE_CEILING, retry_policy=_RETRY)
            await self._audit_attempt(
                {"wid": wid, "request": request, "name": cap["name"], "result": out["result"],
                 "cost": out.get("cost", 0), "attempt": attempt,
                 "tokens": out.get("tokens"), "model": out.get("model"), "verdict": verdict,
                 "duration_s": out.get("duration_s"), "backend": out.get("backend"),
                 "fallback_from": out.get("fallback_from"),
                 "fallback_reason": out.get("fallback_reason"),
                 "fallback_detail": out.get("fallback_detail"), "repo": repo},
                learn=verdict["passed"] or final)
            self._verified = verdict["passed"]
            # The whole of what happens next — the issue-#172 local write escalation, the
            # harness-vs-judged rung accounting and both exhaustion conditions — is
            # `ladder.next_step`, the same call `engine._ladder_core` makes.
            step = ladder.next_step(state, limits, verdict,
                                    write_local=out.get("write_local", False),
                                    published=out.get("published"))
            state = step.state
            if step.stop:
                self._harness_stop = step.reason == ladder.HARNESS_EXHAUSTED
                self._published_stop = step.reason == ladder.PUBLISHED_UNVERIFIED
                break
        return out, verdict, attempt, wid

    async def _notify(self, title, *, cap=None, repo=None, reply_to=None, unattended=False,
                      note=None, detail=None, tags=None, kind=None, priority="high", wid=None,
                      revision=None):
        """Best-effort owner push (issue #92) on a human-blocking transition. Swallows every
        failure — including notify_human not being registered on an older worker — because a
        notification must never fail or stall the run it announces. `kind="complete"` pushes
        are opt-in (OTTO_NTFY_ON_COMPLETE) — the ACTIVITY drops them when the flag is off,
        so the workflow schedules it unconditionally and stays deterministic across flag flips.

        A push leaves the machine, so the two kinds of text are split at this signature and stay
        split all the way down (`privacy.context_lines` -> `delivery.notify`): `cap`/`repo`/
        `reply_to`/`note` describe the run in Otto's own vocabulary and are always sent, while
        `detail` is request/ticket/message CONTENT and is dropped unless OTTO_NTFY_DETAIL is on.
        Pass the request as `detail`, never folded into `title` or `note` — that is the whole
        control, and `test_core.NotificationContentTests` greps these call sites to enforce it.

        A push a human is BLOCKED behind is retried; a "complete" one is not. One attempt was
        right when every push was informational, but the gate push is the alert for a run that
        will sit for gate_timeout_h and then auto-decline — a single transient ntfy failure
        silently costs the whole run, and nothing anywhere records that the phone never rang.
        Duplicates from a retry are swallowed by `delivery.notify`'s dedupe window."""
        blocking = kind != "complete"
        try:
            await workflow.execute_activity(
                notify_human, {"title": title, "cap": cap, "repo": repo, "reply_to": reply_to,
                               "unattended": unattended, "note": note, "detail": detail,
                               "tags": tags, "kind": kind, "priority": priority, "wid": wid,
                               "revision": revision},
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=3 if blocking else 1))
        except Exception:  # noqa: BLE001 - strictly best-effort
            pass

    def _bind_chat_key(self, params):
        """This run's Chat thread key. A job firing gets its OWN thread: the ingress hands a
        prefix plus `chat_per_run`, and this run's id makes it unique (see scheduler._args — a
        schedule's args are frozen, so the key cannot be minted there). Popped so a retry, which
        reattaches by the recorded key, never suffixes it twice. Workflow id is replay-stable."""
        key = params.get("chat_key")
        if key and params.pop("chat_per_run", False):
            key = params["chat_key"] = f"{key}-{workflow.info().workflow_id}"
        return key

    async def _open_chat(self, params, request):
        """Create this run's Chat sidebar thread up front (request + pending placeholder) so it's
        accessible while the run is in flight. Finalized by _record_chat on completion."""
        if not params.get("chat_key"):
            return
        await workflow.execute_activity(
            open_chat,
            {"chat_key": params["chat_key"], "title": params.get("chat_title"),
             "labels": params.get("chat_labels"), "request": request,
             # The live workflow id, so reopening this chat reattaches to the still-running run
             # (and can answer a clarification / approve a write). Cleared by record_chat at the end.
             "run_id": workflow.info().workflow_id},
            start_to_close_timeout=timedelta(seconds=60), retry_policy=_RETRY)

    async def _record_chat(self, params, request, result, session_id, cap):
        """Finalize this run's Chat sidebar thread, if the trigger asked for one."""
        if not params.get("chat_key"):
            return
        # A run that chose silence still belongs in the sidebar — that's where the owner audits what
        # Otto did on their behalf — but as the decision, not as the raw sentinel. `is_no_reply` is
        # pure string work, so it's replay-safe here (unlike config.setting(), see CLAUDE.md).
        if config.is_no_reply(result):
            result = "_(nothing to reply — Otto stayed silent)_"
        else:
            # Same declared lead line as the returned result (see OttoWorkflow.run). The chat is
            # written before that return, so it needs its own call — and a turn that chose
            # silence must not get a heading bolted onto the silence.
            result = contracts.lead_with(result, params.get("report_prefix"))
        await workflow.execute_activity(
            record_chat,
            {"chat_key": params["chat_key"], "title": params.get("chat_title"),
             "labels": params.get("chat_labels"), "request": request,
             "result": result, "session_id": session_id, "cap": cap,
             # The repo-mode git identity, WITHOUT which this thread is not continuable: a
             # follow-up re-provisions the torn-down clone at `data/workspaces/<git_run_id>`, and
             # `claude -p --resume` only finds the session under the cwd that created it. A
             # browser-driven chat records these client-side; a workflow-opened chat (`chat_key` —
             # a needs-you retry, any unattended run) has no browser, so omitting them here left
             # the follow-up resuming from Otto's own directory and returning `(no output)`.
             # `git_run_id` falls back to THIS workflow (a fresh repo-mode run provisioned its
             # clone under its own id — same value the fresh return path reports); a resume keeps
             # the original it was handed. Gated on `self._repo` so a non-repo run stores neither.
             "repo": self._repo,
             "git_run_id": ((self._git_run_id or workflow.info().workflow_id)
                            if self._repo else None)},
            start_to_close_timeout=timedelta(seconds=60), retry_policy=_RETRY)

    @workflow.signal
    async def provide_clarification(self, answer: str):
        self._clarification = answer

    @workflow.signal
    async def approve(self, decision: bool):
        # Kept ONLY for runs already in flight (a signal in their history must still have a
        # handler on replay). Nothing sends it any more: every door calls `decide` (#261).
        self._decision = decision

    @workflow.update
    async def decide(self, d: dict) -> dict:
        """Approve or decline the gate THE SENDER SAW, in one step (#261). `d` is
        `{"approve": bool, "revision": int|None}` — `revision` is the `plan_revisions` the
        sender's plan was shown at; None means "whatever is on screen now" (a door that never
        showed a plan round, e.g. a Slack reply). The validator below is what makes it
        conditional; this handler only records what it already admitted."""
        self._decision = bool(d.get("approve"))
        return {"decision": "approved" if self._decision else "denied",
                "revision": self._plan_revisions}

    @decide.validator
    def _validate_decide(self, d: dict) -> None:
        """Reject a decision about a gate that is not the one standing. The `approve` signal was
        last-write-wins: a late chat Decline overturned a Slack approval, and an approve sent
        mid re-plan sat in `_decision` until the revised plan landed, which then cleared the
        gate on a plan nobody had read. A rejection writes no history and reaches the sender
        as an error, so a door can say "the gate moved" instead of reporting a decision that
        never applied. Read-only, as a validator must be.

        Two refusal TYPES, because a door must act differently on them: `gate_closed` (decided,
        or not parked — nothing left to decide) vs `gate_moved` (the gate still stands, on a plan
        the sender has not seen — a Slack conversation must stay armed for the new one)."""
        def refuse(kind, msg):
            raise exceptions.ApplicationError(msg, type=kind, non_retryable=True)
        if not isinstance(d, dict) or not isinstance(d.get("approve"), bool):
            refuse("gate_closed", "decide needs {'approve': bool}")
        if self._decision is not None:
            refuse("gate_closed", "this gate has already been decided")
        if not self._awaiting_approval:
            refuse("gate_closed", "this run is not waiting at its approval gate")
        if self._replanning or self._plan_feedback is not None:
            refuse("gate_moved", "the plan is being revised — decide on the new plan once it is up")
        rev = d.get("revision")
        if rev is not None and rev != self._plan_revisions:
            refuse("gate_moved", "the plan changed since it was shown — review the new plan")

    @workflow.signal
    async def revise_plan(self, feedback: str):
        self._plan_feedback = feedback

    @workflow.query
    def status(self) -> dict:
        return {
            "cap": self._cap,
            "question": self._question,
            "awaiting_clarification": self._awaiting_clarification,
            "awaiting_approval": self._awaiting_approval,
            "risk_reason": self._risk_reason,
            "discussion": self._discussion,
            "times": self._times,
            "attempt": self._attempt,
            "verified": self._verified,
            "swarm": self._swarm,
            "children": self._children,
            "repo": self._repo,
            "plan": self._plan,
            "plan_concerns": self._plan_concerns,
            "plan_model": self._plan_model,
            "plan_revisions": self._plan_revisions,
            "replanning": self._replanning,
            "max_plan_revisions": max(0, self._setting("max_plan_revisions")),
            "qa": self._qa,
            "review": self._review,
            "chat_key": self._chat_key,
            "needs_human": self._needs_human,
            "terminal": self._terminal,
            "spent": self._spent,
        }


@workflow.defn
class BoardPollWorkflow:
    """Tiny workflow fired by the `board-poll` Temporal Schedule: it just runs the `poll_board`
    activity, which lists the Ready column and starts one OttoWorkflow per ticket. Kept
    separate from OttoWorkflow because a poll fans out N runs rather than handling one request
    (all the IO + workflow-starting lives in the activity, so this stays deterministic)."""

    @workflow.run
    async def run(self) -> dict:
        return await workflow.execute_activity(
            poll_board, {}, start_to_close_timeout=timedelta(minutes=10),
            heartbeat_timeout=_HEARTBEAT, retry_policy=_RETRY)


@workflow.defn
class FactorySprintWorkflow:
    """Fired by the `factory-sprint` Schedule (factory.py): gate, then run ONE product-manager
    sprint as a child OttoWorkflow, then book its verdict. Every decision — budget, stall, a busy
    queue, the pause — is the `factory_gate` activity's, so this stays deterministic."""

    @workflow.run
    async def run(self) -> dict:
        gate = await workflow.execute_activity(
            factory_gate, {}, start_to_close_timeout=timedelta(minutes=5), retry_policy=_RETRY)
        if not gate.get("go"):
            return gate
        params = gate["params"]
        # A crashed playtest or PM run is still BOOKED: unbooked, it never counts idle, so a
        # sprint failing the same way every tick never trips the stall limit, and nobody hears.
        try:
            # Playtest the product before the PM plans, and hand the PM the report (factory.py).
            # Patched: a sprint recorded before this command must still replay.
            if gate.get("playtest") and workflow.patched("factory-playtest"):
                play = await workflow.execute_activity(
                    factory_playtest, {"wid": f"{gate['wid']}-play"},
                    start_to_close_timeout=_EXEC_CEILING, heartbeat_timeout=_HEARTBEAT,
                    retry_policy=_RETRY_EXEC)
                if play.get("block"):
                    params = {**params, "doc": params["doc"] + play["block"]}
            out = await workflow.execute_child_workflow(
                OttoWorkflow.run, params, id=gate["wid"],
                task_queue=workflow.info().task_queue)
        except Exception as e:  # noqa: BLE001 - ActivityError / ChildWorkflowError; cancel is BaseException
            cause = getattr(e, "cause", None) or e
            out = {"result": "", "needs_human": {"reason": "sprint_error",
                                                 "detail": f"{type(cause).__name__}: {cause}"[:300]}}
        return await workflow.execute_activity(
            factory_after_sprint,
            {"wid": gate["wid"], "result": (out or {}).get("result") or "",
             "needs_human": (out or {}).get("needs_human")},
            start_to_close_timeout=timedelta(minutes=5), retry_policy=_RETRY)


@workflow.defn
class SlackPollWorkflow:
    """Fired by the `slack-poll` Temporal Schedule: runs the `poll_slack` activity, which detects
    new DMs / @-mentions from allowlisted people and starts one OttoWorkflow per message. Kept
    separate from OttoWorkflow because a poll fans out N runs (all IO in the activity, so this
    stays deterministic) — the Slack sibling of BoardPollWorkflow."""

    @workflow.run
    async def run(self) -> dict:
        return await workflow.execute_activity(
            poll_slack, {}, start_to_close_timeout=timedelta(minutes=10),
            heartbeat_timeout=_HEARTBEAT, retry_policy=_RETRY)


@workflow.defn
class PrReviewPollWorkflow:
    """Fired by the `pr-review-poll` Temporal Schedule: runs the `poll_pr_reviews` activity, which
    finds pull requests waiting on the operator's review and starts one read-only review run per
    new request. The PR-review sibling of BoardPollWorkflow — same shape, different GitHub signal
    (a pending review request rather than a card parked in Ready)."""

    @workflow.run
    async def run(self) -> dict:
        return await workflow.execute_activity(
            poll_pr_reviews, {}, start_to_close_timeout=timedelta(minutes=10),
            heartbeat_timeout=_HEARTBEAT, retry_policy=_RETRY)


@workflow.defn
class DigestWorkflow:
    """Fired by the `digest` Temporal Schedule: runs `flush_digest`, which sends the pushes quiet
    hours / the daily digest held, once they are due (digest.should_flush)."""

    @workflow.run
    async def run(self) -> dict:
        return await workflow.execute_activity(
            flush_digest, {}, start_to_close_timeout=timedelta(minutes=2), retry_policy=_RETRY)


@workflow.defn
class SweepWorkflow:
    """Fired by the `sweep` Temporal Schedule: one attention sweep (`run_sweep`)."""

    @workflow.run
    async def run(self) -> dict:
        return await workflow.execute_activity(
            run_sweep, {}, start_to_close_timeout=timedelta(minutes=10),
            heartbeat_timeout=_HEARTBEAT, retry_policy=_RETRY)


@workflow.defn
class MemoryGcWorkflow:
    """Fired by the `memory-gc` Temporal Schedule: one garbage-collector tick (`run_memory_gc`).
    Admin's "run now" starts it with `{"force": True}` (`memory_gc.run_now`).
    No retry: the next hourly tick is one, and a retry could overlap a scan still deleting."""

    @workflow.run
    async def run(self, params: dict | None = None) -> dict:
        return await workflow.execute_activity(
            run_memory_gc, params or {}, start_to_close_timeout=timedelta(hours=6),
            heartbeat_timeout=_HEARTBEAT, retry_policy=_RETRY_EXEC)


@workflow.defn
class LearnWorkflow:
    """Memory distillation for one finished attempt, started ABANDONED by `_audit_attempt` so the
    run delivers without waiting on it. Best-effort like the activity it wraps."""

    @workflow.run
    async def run(self, lesson) -> None:
        await workflow.execute_activity(
            distil_memory, lesson,
            start_to_close_timeout=timedelta(seconds=420), retry_policy=_RETRY)


@workflow.defn
class ReaperWorkflow:
    """Fired by the `reaper` Temporal Schedule: runs the `reap_stuck` activity, which finds board
    cards stuck In Progress whose workflow has died / hung and moves them to Blocked. This is the
    backstop the in-workflow finalizer can't provide (a dead worker can't run its own except
    block). Kept separate from BoardPollWorkflow — a different cadence and concern."""

    @workflow.run
    async def run(self) -> dict:
        return await workflow.execute_activity(
            reap_stuck, {}, start_to_close_timeout=timedelta(minutes=5), retry_policy=_RETRY)
