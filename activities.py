"""Temporal ACTIVITIES — the side-effecting steps.

Thin wrappers over the engine so the Temporal path and the web path share ONE
implementation: routing via the gateway, clarification, MCP config, execution, and
recording. Anything non-deterministic (Claude calls, file IO) lives here, never in
the workflow.
"""
import contextlib
import contextvars
import copy
import functools
import re
import threading
import time

from temporalio import activity

import attachments
import config
import storage
import engine
import file_safety
import judging
import mcp_client
import policy
import registry
import workspace

_caps = None
_caps_stamp = None       # the policy stamp _caps was loaded at; None = injected


# Ceiling on waiting for an in-flight beat at teardown. Short: the only thing being waited on
# is one `activity.heartbeat` call, and the thread is a daemon, so overrunning it is safe.
_BEAT_JOIN_S = 5


@contextlib.contextmanager
def _heartbeating(what, every_s=None):
    """Beat on a timer for as long as a long BLOCKING activity runs.

    This is not progress reporting — it is the only way Temporal learns the WORKER died.
    Without it, a killed or restarted worker is invisible until `start_to_close_timeout`,
    so that ceiling doubles as the stall a restart costs and cannot be raised. With it, the
    call site's `heartbeat_timeout` is what a death costs, and `start_to_close` is free to be
    the honest task ceiling (`ExecutionHeartbeatTests`).

    Deliberately a timer and not per-turn progress: a single legitimate tool call (a long
    `terraform` run, a slow clone) emits nothing for minutes, and killing THAT is a worse bug
    than the one this fixes. `start_to_close` stays the bound on a wedged CLI.

    Activities are sync and run in worker.py's thread pool, so the beat needs its own thread —
    and a bare thread does NOT inherit contextvars, which is where temporalio keeps the
    activity context. Hence `copy_context()`: `activity.heartbeat()` raises `RuntimeError`
    (not in an activity) from a naive thread. Outside an activity entirely (direct calls,
    tests) this no-ops rather than pretending."""
    if not activity.in_activity():
        yield
        return
    ctx = contextvars.copy_context()
    stop = threading.Event()
    started = time.monotonic()

    def beat():
        while not stop.wait(every_s if every_s is not None else config.HEARTBEAT_EVERY_S):
            try:
                ctx.run(activity.heartbeat, what, int(time.monotonic() - started))
            except Exception:  # noqa: BLE001 - a beat must never take the activity down
                continue      # NOT `return`: one transient miss would silently stop beating,
                              # and heartbeat_timeout would then kill a healthy attempt

    t = threading.Thread(target=beat, name=f"otto-heartbeat-{what}", daemon=True)
    t.start()
    try:
        yield
    finally:
        # JOIN, don't just signal. `stop.set()` alone leaves a beat that is already inside
        # `activity.heartbeat` free to land AFTER the activity returned — a heartbeat for a
        # slot doing nothing, and on a slow machine it is the common case, not the race
        # (measured: a macOS CI runner produced one every time). The join is bounded by the
        # one in-flight call, and the thread stays daemon so a wedged beat can never hold a
        # worker shutdown open.
        stop.set()
        t.join(timeout=_BEAT_JOIN_S)


def _heartbeats(what, every_s=None):
    """`_heartbeating` as a decorator, so an activity declares "I block for a long time" at its
    definition. Sits UNDER @activity.defn — functools.wraps keeps the registered name."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            with _heartbeating(what, every_s):
                return fn(*a, **kw)
        return wrapper
    return deco


def _capabilities():
    """The worker's policy-applied catalogue, cached against `policy.stamp()` — the same key
    `runbooks._caps` uses, and for the same reason: a cap reclassified in Admin must gate the
    NEXT run, not the next worker restart (issue #29).

    `_caps_stamp` is set ONLY by a load made here, so a catalogue injected directly (a test
    fixture assigning `activities._caps`) leaves it None and is never silently reloaded out
    from under the caller."""
    global _caps, _caps_stamp
    st = ("policy", policy.stamp())
    if _caps is None or (_caps_stamp is not None and _caps_stamp != st):
        caps = registry.load()
        registry.apply_policy(caps, policy.load())
        _caps, _caps_stamp = caps, st
    return _caps


def _cap(name):
    # Total on purpose: callers pass whatever a stored record happened to hold, and a missing
    # name means "no capability" — the same answer as an unknown one. Returning None here rather
    # than raising is what keeps one malformed record from taking down a whole poll (see
    # SlackListenerActivityTests: a greeted-but-never-run conversation has no cap, and the crash
    # that caused killed every channel's delivery for hours with no symptom but silence).
    if not name:
        return None
    caps = _capabilities()
    c = next((c for c in caps if c.name == name), None)
    # Tolerate a "kind:name" form (e.g. a config default like "agent:sre-qa"): catalogue cap
    # names are bare (agents/skills keep their frontmatter name), so an exact match on a
    # prefixed string would silently miss and report the cap as unavailable.
    if c is None and ":" in name:
        bare = name.split(":", 1)[1]
        c = next((c for c in caps if c.name == bare), None)
    return c


def _project_root(payload):
    """Resolve the run's repo context (a `repo` name/path) to a registered repo ROOT, so routing
    can keep repo-scoped project caps eligible only when the run actually targets their repo.
    Accepts a bare string (legacy: no repo) or {request, repo}."""
    if isinstance(payload, str):
        return None
    repo = payload.get("repo")
    return (workspace.resolve(repo) or {}).get("path") if repo else None


@activity.defn
def route_request(payload) -> dict:
    request = payload if isinstance(payload, str) else payload.get("request", "")
    cap = engine.plan(request, _capabilities(), project_root=_project_root(payload))
    activity.logger.info(f"routed -> [{cap.kind}] {cap.name} ({cap.risk})")
    return cap.ref()


@activity.defn
def plan_swarm(payload) -> dict:
    """Swarm planner: decide whether a fresh request fans out into several independent
    sub-tasks. Returns {subtasks: [{request, cap}]}; an empty list means 'don't fan out'
    (the workflow then takes the single-capability path). Caps are resolved from the trusted
    registry, like route_request — never taken from a client."""
    request = payload if isinstance(payload, str) else payload.get("request", "")
    tasks = engine.decompose(request, _capabilities(), project_root=_project_root(payload))
    subtasks = [{"request": t["request"], "repo": t.get("repo"),
                 "cap": {"name": t["cap"].name, "kind": t["cap"].kind, "risk": t["cap"].risk}}
                for t in tasks]
    if subtasks:
        activity.logger.info(f"swarm plan -> {len(subtasks)} sub-tasks: "
                             + ", ".join(s["cap"]["name"] for s in subtasks))
    return {"subtasks": subtasks}


@activity.defn
def merge_results(payload: dict) -> dict:
    """Synthesize the swarm's sub-task results into one coherent response. `audience` shapes it:
    this text is what gets DELIVERED, so a swarm answering someone on Slack ends as a reply, not as
    a report about them (the children stay report-shaped — only this function reads them)."""
    return {"result": engine.merge(payload["request"], payload.get("parts", []),
                                   audience=payload.get("audience"))}


@activity.defn
def plan_task_steps(payload: dict) -> dict:
    """Plan-then-execute PLANNER (design doc 2026-07-16): decide whether to decompose this run
    into atomic steps a LOCAL executor runs one at a time, and if so return the ordered step
    list. The activation check (config.PLAN_MODE + whether the executor is local) lives HERE so
    the deterministic workflow never does a model/config lookup. Returns {steps: [...]}; an EMPTY
    list means 'not plan mode / not worth planning' and the workflow falls through to the normal
    verify ladder. The planner itself is pinned to Claude (engine.plan_steps)."""
    cap = _cap(payload["name"])
    # A factory run never decomposes: the step runner carries neither its MCP allowlist nor its
    # deny list, so an escalated step would inherit every server the operator has.
    if payload.get("factory"):
        return {"steps": []}
    if cap is None or not engine.plan_mode_active(cap, requested=payload.get("requested", False)):
        return {"steps": []}
    steps = engine.plan_steps(payload["request"], cap)
    if steps:
        activity.logger.info(f"plan-then-execute -> {len(steps)} atomic steps for [{cap.name}]")
    return {"steps": steps}


@activity.defn
@_heartbeats("plan-exec")
def execute_plan(payload: dict) -> dict:
    """Execute a planned chain of atomic steps (from plan_task_steps) on the LOCAL executor, one
    step at a time, with dependency-scoped context injection + per-step verify + bounded re-plan
    (engine.run_plan). Runs the WHOLE plan in ONE activity: the durability granularity is coarse
    (a worker crash re-runs the plan from the top), but every step's attempts are AUDITED as they
    go and plan execution is local/cheap — an acceptable v1 cut. The workflow uses _RETRY_EXEC
    (max_attempts=1) so a lost activity surfaces as a failed run rather than silently re-running
    mid-plan (issue #91). Returns {result, passed, cost, tokens, steps_run, replans, budget_stop,
    strict_stop}.

    `authored=True` marks a plan a HUMAN wrote (a runbook) rather than plan_task_steps: it turns
    OFF the LLM tail re-plan and turns ON per-step capability resolution. `_cap` is the trusted
    registry lookup, so a step naming a cap that no longer exists stops the plan before it spends
    anything (surfaced here as a normal failed run, not an activity crash)."""
    cap = _cap(payload["name"])
    project = engine._resolve_project(cap, payload.get("repo"))
    authored = bool(payload.get("authored"))
    try:
        out = engine.run_plan(payload["request"], cap, payload["steps"],
                              wid=payload.get("wid"), project=project,
                              model_override=payload.get("model_override"),
                              replan=not authored,
                              resolve_cap=_cap if authored else None,
                              # The workflow's own settings snapshot — the budget the run
                              # started under, not whatever the store says mid-plan.
                              settings=payload.get("settings"))
    except ValueError as e:      # unresolvable per-step cap — nothing ran, so nothing is half-done
        return {"result": f"This runbook could not start: {e}", "passed": False, "cost": 0,
                "tokens": None, "steps_run": 0, "replans": 0, "budget_stop": False,
                "strict_stop": False, "auth_stop": False, "auth_wall": None,
                "harness_stop": False}
    return {"result": out["result"], "passed": out["passed"], "cost": out["cost"],
            "tokens": out["tokens"], "steps_run": out["steps_run"],
            "replans": out["replans"], "budget_stop": out["budget_stop"],
            "strict_stop": out.get("strict_stop", False),
            "auth_stop": out.get("auth_stop", False),
            "auth_wall": out.get("auth_wall"),
            "harness_stop": out.get("harness_stop", False)}


@activity.defn
def resolve_pinned_cap(payload: dict) -> dict:
    """A stored capability NAME -> the trusted `{name, kind, risk}` the workflow pins on, resolved
    at FIRE time against the registry + policy. Returns `{"cap": None}` for a name that no longer
    resolves, which auto-routes rather than failing — the same fallback the scheduler had.

    The resolution deliberately does not live in the schedule's frozen action args: risk must
    come from the registry as it is NOW, never from whoever saved the runbook (issue #29). Same
    trusted `_cap` lookup the board and Slack ingresses already use for a pinned name."""
    c = _cap(payload.get("name"))
    return {"cap": c.ref() if c else None}


@activity.defn
def clarify_request(payload: dict) -> dict:
    cap = _cap(payload["name"])
    return {"question": engine.clarify(payload["request"], cap,
                                       attachments=payload.get("attachments")) if cap else None}


@activity.defn
def classify_followup(payload: dict) -> dict:
    """Re-assess a resumed follow-up for write intent. Read BOTH ways by the workflow: an
    emergent write under a read-bound session ("now publish those comments") is gated, and a
    pure question under a WRITE-bound session (every follow-up in a repo-mode ticket chat) drops
    to a read-only discussion turn instead of paying a plan preview + gate."""
    cap = _cap(payload["name"])
    return {"write": engine.followup_write_intent(payload["message"], cap,
                                                  repo=payload.get("repo"))}


@activity.defn
@_heartbeats("plan")
def plan_capability(payload: dict) -> dict:
    """Pre-approval PLAN pass: a strictly read-only run that returns the concrete operations the
    capability would perform, surfaced in the approval gate so the human approves the actual plan
    rather than just the cap name. For a repo-mode run the cwd is the targeted repo's LIVE
    checkout (read-only — config.PLAN_TOOLS has no Bash/Edit/Write), so the plan can name real
    files; otherwise it's the cap's own cwd.

    The plan is then CRITIQUED (engine.critique_plan) in the same activity, so the gate shows the
    human what would go wrong alongside what would happen — a plan is the one artefact with no
    verify ladder behind it, and its dangerous failures (enforcing before callers are ready, a
    copied rule that matches nothing, a restriction that also cuts off a metrics scrape) read as
    perfectly reasonable in a numbered list. Advisory: it never blocks or edits the plan.

    Returns {plan, concerns, cost, tokens} (empty string / empty list / 0 / None if none)."""
    cap = _cap(payload["name"])
    if cap is None:
        return {"plan": "", "concerns": [], "cost": 0, "tokens": None}
    cwd = payload.get("cwd")
    live = False
    if not cwd and payload.get("repo"):
        r = workspace.resolve(payload["repo"])
        cwd = r["path"] if r else None
        live = bool(cwd)
        if live:
            # The note points the planner at origin/HEAD; make it current first.
            workspace.refresh_repos()
    atts = payload.get("attachments") or []
    with file_safety.upload_grant(attachments.granted_dirs(
            atts + (payload.get("prior_attachments") or []))):
        preview = engine.plan_preview(payload["request"], cap, cwd=cwd,
                                      resume_session=payload.get("resume"),
                                      wid=payload.get("wid"),
                                      # The open PR this request works on, resolved before the gate:
                                      # the preview's cwd is a live checkout, so without this the
                                      # planner reasons about a tree missing the code (web-a6122d6c).
                                      pr=payload.get("pr"),
                                      # cwd is the operator's checkout, not the clone the run gets.
                                      live_checkout=live,
                                      # Same level the execution will run at, so the human approves
                                      # the plan the run actually follows.
                                      effort=payload.get("effort"),
                                      # A "request changes" round EDITS the plan it is given rather
                                      # than re-planning from the ticket; without the base, every
                                      # round re-rolled the decisions the last one got right.
                                      # The base is the PLANNER's own text: `strip_summary` takes
                                      # Otto's prepended outline back off, or the reviser reads
                                      # Otto's bullets as its own work and the next summary stacks
                                      # a second heading on the first.
                                      prior_plan=engine.strip_summary(payload.get("prior_plan")),
                                      feedback=payload.get("feedback"),
                                      attachments=atts)
    plan = preview["plan"]
    # Critique the PLAN, summarise it second: the critic must read the planner's own steps, not
    # a digest of them, and a summary is not a thing to find concerns in.
    crit = engine.critique_plan(payload["request"], cap, plan,
                                project=engine._resolve_project(cap, payload.get("repo")))
    # A 5000-character plan is not what a human reads before approving. Prepended into the plan
    # itself, so the text on the card, the text bound into execution and the text the judge
    # reads stay one string. Best-effort: on any failure the plan comes back untouched.
    plan = engine.summarize_plan(plan, cap)
    return {"plan": plan, "concerns": crit["concerns"],
            "cost": preview["cost"], "tokens": preview["tokens"],
            # WHO wrote the plan the human is about to approve. Invisible until now, which is
            # how a silent downgrade to the cheapest tier went unnoticed.
            "model": preview.get("model")}


@activity.defn
def suggest_repo(payload: dict) -> dict:
    """Interactive auto-detect of repo-mode: if a request UNAMBIGUOUSLY names one registered repo
    AND actually edits its code, return that repo so the workflow can auto-engage an isolated
    clone + draft PR — no upfront repo picker needed. Returns {repo: name|None}. The pure
    name-match (candidate_repo) gates the (cheap) edit-intent LLM call, so the classifier only
    runs when a repo is actually named."""
    names = [r["name"] for r in workspace.git_repos()]
    if payload.get("plan"):
        import intents
        return {"repo": intents.plan_engage_repo(payload.get("request", ""), payload["plan"], names)}
    repo = engine.auto_engage_repo(payload.get("request", ""), names, payload.get("name"))
    return {"repo": repo}


@activity.defn
def classify_fast_lane(payload: dict) -> dict:
    """May this write run skip the plan preview and the gate (issue #193)? `{fast, tools}` —
    `tools` is the grant it would hold: every safe-tagged MCP tool, and nothing else.

    The workflow asks only for a trusted asker's fresh worker run; the checks here are the ones
    it cannot make without the disk. No safe tools means no model call. A Codex execution model
    never qualifies (a shell, no MCP — see engine.run_attempt). Any failure is the gated path."""
    import gateway
    import intents
    try:
        cap = _cap(payload["name"])
        safe = policy.safe_tools()
        if cap is None or not safe:
            return {"fast": False, "tools": []}
        override = (gateway.resolve_model(payload["model_override"])
                    if payload.get("model_override") else None)
        if gateway.backend_of(override or gateway.exec_model_entry(cap.name)) == "codex":
            return {"fast": False, "tools": []}
        desc = {}
        for server, tools in mcp_client.catalogue().items():
            for t in tools:
                desc[mcp_client.tool_id(server, t.get("name"))] = t.get("description") or ""
        fast = intents.fast_lane_intent(payload["request"],
                                       [{"id": t, "description": desc.get(t, "")} for t in safe])
    except Exception as e:  # noqa: BLE001 - an unanswerable question is the gated path
        activity.logger.info(f"fast-lane check failed, gating: {e}")
        return {"fast": False, "tools": []}
    return {"fast": bool(fast), "tools": safe if fast else []}


@activity.defn
def classify_request(payload: dict) -> dict:
    """Re-assess a freshly-routed request for write intent, so a write-intent request that
    Router #1 misrouted to a read-classified capability still hits the approval gate. When the
    misroute landed on the general ASSISTANT (which only answers — a risk bump would gate a run
    that then refuses the task), also return the general worker or doer as a `redirect`; the
    workflow applies it only for a routed (non-pinned) cap."""
    cap = _cap(payload["name"])
    write = engine.request_write_intent(payload["request"], cap)
    out = {"write": write}
    if write and cap is not None:
        swap = engine.assistant_write_redirect(cap, _capabilities(), payload["request"])
        if swap is not None:
            out["redirect"] = swap.ref()
    return out


def _mcp(wid=None):
    """Build the active MCP tool list + on-disk config (shared by every attempt). A factory
    run (`factory.mcp_allow_for`) sees only the servers the operator ticked; `_mcp_denies`
    denies the rest outright."""
    import factory
    pol = policy.load()
    names = policy.enabled_mcps(pol)
    active = policy.active_mcp_config(pol)
    allow = factory.mcp_allow_for(wid)
    scoped = allow is not None
    if scoped:
        names = [n for n in names if n in allow]
        kept = {n: d for n, d in ((active or {}).get("mcpServers") or {}).items() if n in allow}
        active = {"mcpServers": kept} if kept else None
    mcp_tools = [f"mcp__{n}" for n in names]
    mcp_path = None
    if active:
        # Fixed path shared by every concurrent run in this worker; the content is
        # run-invariant (policy.load()), so an atomic replace is enough — a plain open("w")
        # let a peer's `claude -p --mcp-config` read the file mid-truncate.
        #
        # Resolved on the way out (`mcp_client.resolved_def`): this file is the ONLY private
        # lane Otto has into a server `claude -p` spawns. The alternative — leaving `${VAR}`
        # for Claude Code to expand — requires re-admitting that name to the CLI's whole
        # environment, which hands it to the run's own Bash too. `storage` writes through
        # `mkstemp`, so the file lands 0600, and `file_safety` read-denies it to every run.
        mcp_path = config.mcp_config_path("factory" if scoped else "active")
        storage.write_json(mcp_path, mcp_client.resolved_config(active))
    return mcp_tools, mcp_path


def _mcp_denies(wid=None):
    """Every MCP server a factory run may NOT use, as deny rules (None for any other run)."""
    import factory
    allow = factory.mcp_allow_for(wid)
    return None if allow is None else mcp_client.server_denies(allow)


@activity.defn
@_heartbeats("provision")
def provision_workspace(payload: dict) -> dict:
    """Clone an allowlisted repo into an isolated workspace (issue #57). `from_branch` checks
    out the run's existing remote branch instead of a fresh one (post-PR QA fix round)."""
    import workspace
    return workspace.provision(payload["repo"], payload["run_id"],
                               from_branch=payload.get("from_branch", False),
                               branch=payload.get("branch"))


@activity.defn
@_heartbeats("finalize")
def finalize_workspace(payload: dict) -> dict:
    """Commit remaining changes, push the branch, open a draft PR. Best-effort (never raises).
    `existing_pr` pushes to update an already-open PR (a QA fix) and skips `gh pr create`; its
    commit message is still the drafted title. A fresh PR's title/body are drafted from the request + the run's result summary
    (engine.pr_copy, memory tier, raw-request fallback) instead of the raw request verbatim.
    `summary_is_error` says that summary is a failed attempt's failure report, not a description
    of the diff — pr_copy then drafts from the request alone rather than telling the PR's reader
    about Otto's turn budget.
    `plan` (the approved plan, when the run had one) is posted as a PR comment, never committed
    into the target repo — see workspace.post_plan."""
    import workspace
    if payload.get("walled"):
        # A Claude wall stopped the run mid-work: the tree is a partial attempt, and a PR of it
        # (zero-marketing#12, red CI) is one more thing for a human to close. The next run —
        # the factory's re-ready or a Retry — starts the ticket over.
        return {"branch": None, "pushed": False, "committed": False, "pr_url": None,
                "detail": "stopped at a Claude limit before finishing — nothing was pushed"}
    # An existing PR gets only the drafted TITLE, as its commit message — its body is left
    # alone. Without this a fix round or a resumed follow-up committed the raw request:
    # #200 carries three commits titled "Work on this ticket <url>". Drafted only when there is
    # something to commit: a clean tree would pay a model call for a message nobody writes.
    title, body = payload.get("title"), None
    existing = bool(payload.get("existing_pr"))
    if not existing or workspace._dirty(workspace.workspace_path(payload["run_id"])):
        copy = engine.pr_copy(payload.get("request") or payload.get("title") or "",
                              summary=payload.get("summary"),
                              summary_is_error=bool(payload.get("summary_is_error")))
        title = copy["title"]
        body = None if existing else copy["body"]
    out = workspace.finalize(payload["run_id"], title=title,
                             base_head=payload.get("head"),
                             existing_pr=payload.get("existing_pr", False),
                             branch=payload.get("branch"), body=body,
                             # A swarm part is ONE of several PRs for the linked issue; merging
                             # it must not close the issue while its siblings are still open.
                             close_issue=not _SWARM_CHILD_RE.search(payload["run_id"]),
                             asker_text=payload.get("asker_text"),
                             issue=payload.get("issue"),
                             body_edited_since=payload.get("body_edited_since"),
                             plan=payload.get("plan"), request=payload.get("request"),
                             cap=payload.get("cap"), concerns=payload.get("concerns"))
    issue = payload.get("issue") or {}
    if out.get("pr_url") and not existing and issue.get("kind") == "github_issue":
        # A re-run that could not continue the earlier PR (it conflicted, `board.open_retry_pr`)
        # branched off the default, so the PR it opens makes that one a duplicate.
        # Closed only once this one exists: a re-run that dies first leaves the old one standing.
        import board
        board.close_superseded(issue.get("repo"), issue.get("number"), out.get("branch"),
                               out["pr_url"])
    return out


@activity.defn
def recover_pr_branch(payload: dict) -> dict:
    """Recover the exact branch a resumed repo-mode run should re-provision from, when the chat
    didn't record git_branch (an agent-managed cap pushed its own branch, or an older chat).
    Reads the original run's result from the audit trail, extracts the PR it opened, and resolves
    that PR's head branch via `gh` — scoped to the same allowlisted repo, so it can never point a
    follow-up at another repo's PR. Returns {branch, pr_url} (branch None when the PR exists but
    its head can't be resolved) or {} when the run opened no PR at all."""
    import workspace
    url = engine.pr_url_from_run(payload.get("wid"))
    if not url:
        return {}
    # Report the PR even when its branch can't be resolved (deleted after merge, or a `gh` failure).
    # The resume ladder's last tier keys on "was anything ever pushed?" — collapsing this case to {}
    # would read as "no PR", sending a MERGED run's follow-up to a clean clone and silently dropping
    # the commits it might amend. Absence of a branch is a dead end there; absence of a PR is not.
    return {"branch": workspace.pr_branch(payload.get("repo"), url), "pr_url": url}


@activity.defn
def pr_head_branch(payload: dict) -> dict:
    """The head branch of an already-open PR — what a post-PR fix round must commit onto. NOT
    `otto/<run_id>`: a run asked to amend an existing PR pushes to THAT PR's branch, so Otto's
    own branch was never pushed and re-provisioning it fetches a ref that does not exist.
    Scoped to the allowlisted repo by `workspace.pr_branch`; {branch: None} when unresolvable."""
    import workspace
    return {"branch": workspace.pr_branch(payload.get("repo"), payload.get("pr_url"))}


@activity.defn
@_heartbeats("pr-target")
def resolve_pr_target(payload: dict) -> dict:
    """The OPEN pull request a FRESH request asks to work on, so repo-mode branches off THAT
    PR's head instead of the default branch. {} when the request names none — which is the
    overwhelmingly common case and the behaviour that predates this activity.

    An activity, not workflow code, because it shells out to `gh`: the answer depends on live
    GitHub state and must be recorded once in history, not re-derived on every replay.

    `fresh` (factory mode) never targets a PR the ticket's TEXT names. The only target is the
    card's own open PR (`issue`, its `github_issue` reply target), which a re-run continues."""
    import workspace
    if payload.get("fresh"):
        import board
        return board.open_retry_pr_for(payload.get("issue"),
                                       update=payload.get("update", True)) or {}
    return workspace.pr_target(payload.get("repo"), payload.get("request")) or {}


@activity.defn
def check_grounding(payload: dict) -> dict:
    """Concrete claims the request makes about the tree that the provisioned tree contradicts —
    a named file that isn't there, a line number the file is far too short to have. Advisory:
    the note steers the executor and the judge, it never blocks a run. See workspace.grounding."""
    import workspace
    return {"notes": workspace.grounding(payload.get("path"), payload.get("request"))}


@activity.defn
@_heartbeats("checks")
def run_repo_checks(payload: dict) -> dict:
    """Run the repo's declared verification command against the PR's head, sandboxed, in a
    clone of its own (issue #135). Never raises: anything that stops it running is `error`."""
    import repo_checks
    try:
        return repo_checks.run(payload.get("repo"), payload.get("pr_url"), payload["run_id"])
    except Exception as e:  # noqa: BLE001 - an unrunnable check is evidence of nothing, not a crash
        return {"state": "error", "command": "", "exit": None, "tail": "",
                "duration_s": 0, "reason": f"{type(e).__name__}: {e}"[:300]}


@activity.defn
def cleanup_workspace(payload: dict) -> None:
    import workspace
    workspace.cleanup(payload["run_id"])


@activity.defn
def snapshot_repos(payload: dict) -> dict:
    """git state of registered repos before a non-repo-mode run, to detect in-place edits (#59).
    Refreshes first: it hard-resets managed clones, which must land in the baseline, not the diff."""
    import workspace
    workspace.refresh_repos()
    return {"snap": workspace.snapshot()}


@activity.defn
def detect_repo_changes(payload: dict) -> dict:
    """Compare the live checkouts against a pre-run snapshot; audit + return any that changed."""
    import workspace
    changed = workspace.attribute(workspace.diff(payload.get("before") or {}, workspace.snapshot()),
                                  workspace.run_actions(payload.get("wid")))
    if changed:
        engine.audit_repo_changes(payload.get("wid"), payload.get("request", ""), changed)
    return {"changed": changed}


def _warm_conventions(project):
    """Derive the target repo's conventions digest HERE, inside an execution activity with a
    40-minute ceiling, so the judge that reads it afterwards gets a cache hit.

    `conventions.digest` derives on a cache miss, and it used to do so inside the judge activity
    — which already has three confirmation samples to fit inside its own ceiling, and which the
    docs say never derives. Best-effort: a failure here costs a cold digest in the judge, never
    the run (issue #35)."""
    if not project:
        return
    try:
        import conventions
        conventions.digest(project)
    except Exception as e:  # noqa: BLE001 - warming a cache is never worth failing a run over
        activity.logger.info(f"conventions warm-up skipped for {project}: {e}")


@activity.defn
@_heartbeats("run")
def run_capability(payload: dict) -> dict:
    """One execution attempt. The verify->retry loop is driven by the workflow, which
    passes the attempt number, the previous critique, and whether to escalate the model."""
    cap = _cap(payload["name"])
    # This turn's risk, when the workflow decided it differs from the registry's (today: a
    # discussion follow-up in a write-bound session — see workflows' resume classify block).
    # COPY the cap: `_capabilities()` memoizes one list for the worker's whole lifetime, so
    # mutating the shared object would silently re-risk that capability for every later run.
    # Only ever narrows — a payload asking to WIDEN read->write is ignored, so the gate can
    # never be bypassed by anything that reaches this dict.
    discussion = payload.get("risk") == "read" and cap is not None and cap.risk == "write"
    if discussion:
        cap = copy.copy(cap)
        cap.risk = "read"
    # A fast-lane grant (issue #193) is re-checked against the LIVE tags: it can only narrow to
    # what is still marked safe, so an operator un-ticking a tool mid-run takes it off the next
    # attempt, and nothing reaching this dict can name a tool the operator never tagged.
    fast_lane = payload.get("fast_lane")
    if fast_lane is not None:
        live = set(policy.safe_tools())
        fast_lane = [t for t in fast_lane if t in live]
    mcp_tools, mcp_path = _mcp(payload.get("wid"))
    project = engine._resolve_project(cap, payload.get("repo"))   # issue #69
    _warm_conventions(project)
    atts = payload.get("attachments") or []
    with file_safety.upload_grant(attachments.granted_dirs(
            atts + (payload.get("prior_attachments") or []))):
        att = engine.run_attempt(
            payload["request"], cap,
            attempt=payload.get("attempt", 1), critique=payload.get("critique"),
            escalate=payload.get("escalate", False), downshift=payload.get("downshift", False),
            extra_tools=mcp_tools,
            mcp_config_path=mcp_path, resume_session=payload.get("resume"), wid=payload.get("wid"),
            cwd=payload.get("cwd"), recall=payload.get("recall", False), project=project,
            local_disabled=payload.get("local_disabled", False),
            local_disabled_reason=payload.get("local_disabled_reason"), repo=payload.get("repo"),
            audience=payload.get("audience"),
            # The plan a human approved at the gate (workflows._plan). Absent for unattended
            # auto-approve, reads and resumes — engine treats None as "no plan was agreed".
            approved_plan=payload.get("approved_plan"),
            # Where the checked-out tree contradicts the request (workspace.grounding). Advisory —
            # it steers what the attempt REPORTS, it never blocks the run.
            grounding=payload.get("grounding"),
            # Per-chat overrides (Otto chat composer): default on/none, so an older caller that
            # never sends these keys behaves exactly as before.
            memory_enabled=payload.get("memory_enabled", True),
            model_override=payload.get("model_override"),
            effort=payload.get("effort"),
            discussion=discussion, fast_lane=fast_lane,
            supervise_enforce=payload.get("supervise_enforce", True),
            attachments=atts, frontman=bool(payload.get("frontman")),
            external_text=payload.get("external_text"),
            deny_tools=_mcp_denies(payload.get("wid")))
    return {"workflow": att["workflow"], "result": att["result"], "cost": att["cost"],
            "tokens": att.get("tokens"), "model": att.get("model"),
            "session_id": att.get("session_id"), "attempt": att["attempt"],
            "is_error": att.get("is_error", False), "duration_s": att.get("duration_s"),
            "local": att.get("local", False), "backend": att.get("backend"),
            "fallback_from": att.get("fallback_from"),
            "fallback_reason": att.get("fallback_reason"),
            "fallback_detail": att.get("fallback_detail"),
            "local_incapable": att.get("local_incapable", False),
            "write_local": att.get("write_local", False),
            # The tools this attempt actually CALLED — the judge's real grant. Must be listed
            # HERE or it never reaches the workflow: this dict is a whitelist, not a passthrough.
            "tools_used": att.get("tools_used") or [],
            # The fast-lane grant this attempt actually held, after narrowing to the live tags.
            "fast_lane": fast_lane,
            "tools_failed": att.get("tools_failed") or [],
            "workdir": att.get("workdir"),
            # What the attempt published — whitelisted here or the workflow ladder retries it.
            "published": att.get("published") or [],
            # ...and what each publish SENT, for the judge — whitelisted for the same reason.
            "published_posts": att.get("published_posts") or [],
            "skills_loaded": att.get("skills_loaded") or [],
            # Corrections the mid-run supervisor delivered into this attempt. Listed HERE for the
            # same reason as tools_used — this dict is a whitelist, and the verify activity below
            # cannot judge an amended request it never hears about.
            "steers": att.get("steers") or [],
            # Strict mode (OTTO_LOCAL_FALLBACK=0): local failed and Claude may not cover for it —
            # the workflow ladder stops on this instead of taking another rung.
            "local_strict_stop": att.get("local_strict_stop", False),
            # A deterministic Claude-backend wall (dead login, spent usage limit, unservable
            # model) — terminal for the ladder, same shape as above. `claude_wall` names WHICH,
            # so the needs-human row and the operator's message carry the right remedy.
            "auth_stop": att.get("auth_stop", False),
            "claude_wall": att.get("claude_wall"),
            # Whether the supervisor KILLED this attempt. The workflow used to infer it by
            # sniffing the "(aborted by supervisor:" sentinel out of the result text; it needs
            # the fact itself to bound kills per run (config.MAX_SUPERVISOR_KILLS).
            "killed_by_supervisor": bool((att.get("supervision") or {}).get("killed"))}


@activity.defn
def snapshot_settings(payload: dict) -> dict:
    """Resolve every UI-editable runtime setting ONCE, at run start (config.settings_snapshot).

    Why an activity and not a plain `config.setting()` call in the workflow: the store is mutable
    (Admin writes it live), and deterministic workflow code that re-read it could take a different
    branch on replay than history recorded — e.g. a ladder that started with max_attempts=3 and
    replays after a worker restart with 2. An activity's RESULT is recorded in history, so the
    snapshot replays identically forever, and an Admin edit applies to the NEXT run."""
    return config.settings_snapshot()


@activity.defn
def estop_check(payload: dict) -> dict:
    """Is the global pause engaged? An `os.stat`, wrapped as an activity because the workflow
    can't touch the filesystem.

    The in-process ingresses (board poll, Slack poll, `/api/submit`, webhook, run-now) all check
    `estop.blocked` themselves and never reach a workflow — this is the backstop for the one
    ingress that has no in-process step: a Temporal SCHEDULE fires from the Temporal server, so a
    cron run is already a live workflow before any Otto code sees it. Checking here is what makes
    the pause cover every ingress rather than four of five."""
    import estop
    return estop.status()


@activity.defn
def verify_capability(payload: dict) -> dict:
    """Judge a completed attempt — returns {passed, critique}. The run's repo (if any)
    resolves to a registered project so the judge sees that repo's own CLAUDE.md
    conventions — always on, no config (the PR #251 gap)."""
    cap = _cap(payload["name"])
    return engine.verify(payload["request"], cap, payload["result"],
                         project=engine._resolve_project(cap, payload.get("repo")),
                         local=payload.get("local", False),
                         unattended=payload.get("unattended", False),
                         audience=payload.get("audience"),
                         approved_plan=payload.get("approved_plan"),
                         grounding=payload.get("grounding"),
                         tools_used=payload.get("tools_used"),
                         tools_failed=payload.get("tools_failed"),
                         steers=payload.get("steers"),
                         attachments=payload.get("attachments"),
                         # The fast lane's whole grant — the judge must not read the risk floor.
                         fast_lane=payload.get("fast_lane"),
                         backend=payload.get("backend"),
                         published_posts=payload.get("published_posts"),
                         skills_loaded=payload.get("skills_loaded"),
                         workdir=payload.get("workdir"))


# The two post-PR loops are one parameterised body in `wf_postpr._LOOPS`; this is the same seam,
# one layer down. `capability` and `judge` were 16 and 5 lines each, identical but for the cap
# constant, the request builder and two return-key names — the exact shape `_LOOPS` exists to hold.
# Temporal registers an activity by NAME, so the two thin `@activity.defn` wrappers stay.
_POST_PR = {
    "qa":     {"cap_setting": "QA_CAP",     "request": "qa_review_request",
               "cap_field": "qa_cap",       "risk_field": "qa_risk",     "label": "QA"},
    "review": {"cap_setting": "REVIEW_CAP", "request": "review_request",
               "cap_field": "review_cap",   "risk_field": "review_risk", "label": "review"},
}


def _pr_checkout(payload):
    """A throwaway clone of the PR's head branch for a post-PR round, or an {error}. Never
    raises: a missing checkout costs evidence, not the round."""
    import workspace
    run_id = f"{payload.get('wid') or 'qa'}-ws"
    from ui import trace
    try:
        branch = workspace.pr_branch(payload.get("repo"), payload.get("pr_url"))
        if not branch:
            trace("QA", f"{payload.get('wid')}: no checkout — the PR's head branch did not resolve")
            return {"error": "the PR's head branch could not be resolved"}
        ws = workspace.provision(payload.get("repo"), run_id, from_branch=True, branch=branch)
        return {"path": ws["path"], "run_id": run_id, "head": ws.get("head")}
    except Exception as e:  # noqa: BLE001 - see docstring
        trace("QA", f"{payload.get('wid')}: no checkout — {str(e)[:200]}")
        return {"error": f"the PR branch could not be cloned: {str(e)[:200]}"}


def _post_pr_capability(kind, payload):
    """Run one post-PR loop's capability against an opened PR. PRE-AUTHORIZED: enabling the loop
    is the grant, so this runs without a gate. Returns the transcript + metadata, or
    {missing:True} if that loop's cap isn't registered/enabled."""
    import workspace
    spec = _POST_PR[kind]
    want = getattr(config, spec["cap_setting"])
    cap = _cap(want)
    if cap is None:
        activity.logger.info(f"{spec['label']} requested but cap '{want}' is not "
                             "registered/enabled")
        return {"missing": True, spec["cap_field"]: want}
    mcp_tools, mcp_path = _mcp(payload.get("wid"))
    _warm_conventions(engine._resolve_project(None, payload.get("repo")))
    # QA proves the PR by RUNNING it, so it gets a clone of the PR's head as its cwd — with
    # none it sat in Otto's checkout, where a clone elsewhere is refused and the registered
    # checkout is write-denied, so `make test` never ran and every PR went INCONCLUSIVE.
    # The reviewer gets one to read: fetching each file through `gh api` spent most of a round.
    # A reviewer living in a project's own repo keeps that cwd: its skills and settings load from
    # there, and an explicit cwd would override it.
    ws = _pr_checkout(payload) if kind == "qa" or not getattr(cap, "cwd", None) else None
    # A failed checkout is SAID in the request, so QA reports it and the judge's critique names
    # the real cause rather than an unexplained INCONCLUSIVE.
    extra = ({"checkout": ws["path"]} if ws and ws.get("path")
             else {"checkout_error": ws["error"]} if ws else {})
    ws = ws if ws and ws.get("path") else None
    # A later review round reads only the fix. Needs the clone: the delta is a local diff.
    # After a rebase or a merge from the base that diff is no longer the fix: read the whole PR.
    since = payload.get("since") if kind == "review" and ws else None
    if since and not workspace.linear_since(ws["path"], since):
        since = None
    if since:
        extra["since"] = since
    req = getattr(engine, spec["request"])(payload["pr_url"], payload.get("repo"),
                                           payload["request"], prior=payload.get("prior"),
                                           **extra)
    try:
        att = engine.run_attempt(req, cap, attempt=payload.get("attempt", 1),
                                 extra_tools=mcp_tools,
                                 mcp_config_path=mcp_path, wid=payload.get("wid"),
                                 cwd=ws["path"] if ws else None,
                                 # With the cwd it pins the run to this clone; alone, the run is
                                 # pointed at the registered checkouts instead.
                                 repo=payload.get("repo") if ws else None,
                                 local_disabled=bool(payload.get("local_disabled")),
                                 local_disabled_reason=payload.get("local_disabled_reason"),
                                 supervise_enforce=payload.get("supervise_enforce", True),
                                 # Earlier rounds' reports name whatever they name: "calendar
                                 # day" in a fix report stopped a re-review as a Calendar task.
                                 external_text=[judging.prior_rounds_quoted(payload.get("prior")),
                                                (ws or {}).get("path")],
                                 deny_tools=_mcp_denies(payload.get("wid")))
    finally:
        if ws:
            workspace.cleanup(ws["run_id"])
    return {"workflow": att["workflow"], "result": att["result"], "cost": att["cost"],
            "tokens": att.get("tokens"), "model": att.get("model"),
            "duration_s": att.get("duration_s"), "is_error": bool(att.get("is_error")),
            "backend": att.get("backend"), "published": att.get("published"),
            "fallback_from": att.get("fallback_from"),
            "fallback_reason": att.get("fallback_reason"),
            "fallback_detail": att.get("fallback_detail"),
            "head": (ws or {}).get("head"), "scoped": bool(since),
            "follow_ups": judging.follow_ups(att["result"]) if since else "",
            spec["cap_field"]: cap.name, spec["risk_field"]: cap.risk}


def _judge_post_pr(judge, payload):
    """Classify one post-PR transcript into {verdict: pass|fail|inconclusive, critique}, judged
    against the target repo's own CLAUDE.md conventions (both loops are repo-mode only).
    `checks` (the repo's own suite, as a fact) is passed only when present."""
    extra = {"checks": payload["checks"]} if payload.get("checks") else {}
    if payload.get("scoped"):
        extra["scoped"] = True
    return judge(payload["request"], payload["result"],
                 project=engine._resolve_project(None, payload.get("repo")), **extra)


@activity.defn
@_heartbeats("qa")
def qa_capability(payload: dict) -> dict:
    """Run the configured QA capability (default agent:sre-qa, config.QA_CAP) against an opened
    PR, for the post-PR QA loop (sre-qa self-limits its apply/destroy to dev/staging)."""
    return _post_pr_capability("qa", payload)


@activity.defn
def judge_qa(payload: dict) -> dict:
    """Classify a QA transcript (pass=validated, fail=still broken)."""
    return _judge_post_pr(engine.judge_qa, payload)


@activity.defn
@_heartbeats("review")
def review_capability(payload: dict) -> dict:
    """Run the configured review capability (default: the stock code-reviewer, config.REVIEW_CAP)
    against an opened PR. The reviewer is read-only — it inspects the PR via `gh`."""
    return _post_pr_capability("review", payload)


@activity.defn
def judge_review(payload: dict) -> dict:
    """Classify a review transcript (pass=clean, fail=has must/should-fix findings)."""
    return _judge_post_pr(engine.judge_review, payload)


@activity.defn
def record_attempt(payload: dict) -> None:
    """Audit one attempt (with its verdict); distil memory when it's the final/passing one."""
    cap = _cap(payload["name"])
    if cap:
        engine.record_attempt(payload["wid"], payload["request"], cap, payload["result"],
                              payload.get("cost", 0), payload.get("attempt", 1),
                              payload.get("verdict"), remember=payload.get("remember", False),
                              tokens=payload.get("tokens"), model=payload.get("model"),
                              repo=payload.get("repo"), duration_s=payload.get("duration_s"),
                              backend=payload.get("backend"),
                              fallback_from=payload.get("fallback_from"),
                              fallback_reason=payload.get("fallback_reason"),
                              fallback_detail=payload.get("fallback_detail"),
                              # Per-stage wall time for the run around this attempt (issue #129).
                              # Audited from INSIDE the RUN span, so RUN/DELIVER are still open
                              # here — every consumer merges across the run's rows.
                              times=payload.get("times"),
                              # The grant a run that skipped the gate held (issue #193).
                              fast_lane=payload.get("fast_lane"),
                              project=engine._resolve_project(cap, payload.get("repo")))


@activity.defn
def distil_memory(payload: dict) -> None:
    """Learn from one finished attempt — its OWN activity, deliberately.

    Folded into `record_attempt` this was two tier calls of up to 180s each running AFTER a
    plain INSERT with no uniqueness, inside a 120s activity Temporal retries: a stalled memory
    call timed the activity out once the row was committed, and the retry wrote a SECOND row for
    the same (wid, attempt) into a trail that is supposed to be immutable — which `scorecard`
    then counts twice.

    Best-effort by design: nothing a run delivers depends on it, so a failure here must never
    fail the attempt. Its own retry is harmless — `_remember` dedupes facts and
    `_remember_solution` is keyed per approach."""
    cap = _cap(payload["name"])
    if not cap:
        return
    try:
        engine.distil_memory(payload["request"], cap, payload["result"], payload.get("verdict"),
                             project=engine._resolve_project(cap, payload.get("repo")))
    except Exception as e:  # noqa: BLE001 - learning is advisory; a run must not die for it
        activity.logger.warning("memory distillation failed: %s", e)


@activity.defn
def interim_notice(payload: dict) -> dict:
    """Tell the asker something WHILE the run is still going — currently: that it has parked on
    an approval gate they cannot see.

    Deliberately not `deliver_result`: that one marks the run delivered (so the real answer would
    later be swallowed by Slack delivery's idempotency check), records the Claude session, and clears
    the conversation's in-flight flag. This posts and nothing else.

    `delivery` is imported HERE, like every other activity in this module — the module-level name
    does not exist, and the workflow wraps this call so a failed note cannot kill the run, which
    means a NameError here is invisible from the outside: the run parks correctly and simply says
    nothing. That is exactly what happened (`slack-b-D0BVD1F856Y-1788736699-386419`, three failed
    attempts in the worker log, a silent gate on the asker's side)."""
    import delivery
    import integrations
    reply_to = payload.get("reply_to")
    delivered, status, notice_ts = delivery.interim(reply_to, payload.get("text", ""))
    # A gate notice also ARMS the conversation: the reply that clears it has to be matchable to
    # this specific run, and the conversation record is the only place both ends can see. Gated on
    # the post SUCCEEDING, which is what makes the sentence above true — a Slack 500 otherwise
    # armed a thread that was never told anything, and a later unrelated "ok" or "no" in it would
    # be consumed as a verdict on a gate nobody saw, for the next 25 hours.
    wid = payload.get("awaiting_wid")
    owner = integrations.for_kind((reply_to or {}).get("kind"))
    if wid and delivered and owner is not None and owner.on_gate_notice is not None:
        owner.on_gate_notice(reply_to, wid, notice_ts)
    activity.logger.info(f"interim notice -> {status}")
    return {"status": status}


@activity.defn
def deliver_result(payload: dict) -> dict:
    """Send a finished unattended run's result to its reply target (webhook, etc.)."""
    import delivery
    import integrations
    reply_to = payload.get("reply_to") or {}
    status = delivery.deliver(reply_to, payload.get("result", ""),
                              (payload.get("cap") or {}).get("name"), run_id=payload.get("run_id"))
    activity.logger.info(f"delivered result -> {status}")
    # A Slack conversation Otto just answered in becomes CONTINUABLE: record the session id, the
    # capability, and the reply text (which the handoff classifier reads next turn) so the next
    # message resumes this conversation. Also clears the in-flight marker, whatever the delivery
    # outcome — a jammed conversation would swallow every later message.
    owner = integrations.for_kind(reply_to.get("kind"))
    if owner is not None and owner.on_delivered is not None:
        owner.on_delivered(reply_to, payload)
    # A failed/partial delivery is reported here (not raised — delivery never fails the run) so the
    # workflow can record a terminal audit row instead of the result silently vanishing.
    failed = ("failed" in status.lower()) or ("could not" in status.lower())
    return {"status": status, "failed": failed}


@activity.defn
def notify_human(payload: dict) -> dict:
    """Push-notify the owner that a run is blocked on them (issue #92): awaiting approval,
    awaiting clarification, or ended needs-human. Best-effort — delivery.notify never raises.
    A `kind: "complete"` payload (clean finish) is opt-in via OTTO_NTFY_ON_COMPLETE —
    delivery.notify drops it when the flag is off (env is read here, not in the workflow,
    so a flag flip can't cause a replay nondeterminism).

    The always-sent metadata lines are built HERE rather than in the workflow: `privacy` decides
    how coarsely a source may be named on a public topic (a Slack channel id is a pointer into a
    private DM; a webhook URL routinely carries a token), and that policy belongs next to the
    redaction it sits beside — not spread across replay-safe workflow code where a later edit
    would not see it. `detail` (the request text) is passed straight through and dropped by
    delivery.notify unless OTTO_NTFY_DETAIL is on."""
    import delivery
    import privacy
    lines = privacy.context_lines(cap=payload.get("cap"), repo=payload.get("repo"),
                                  reply_to=payload.get("reply_to"),
                                  unattended=payload.get("unattended", False),
                                  extra=[payload.get("note")])
    # Approve/Deny buttons, minted HERE for the same reason the lines are: a token is random, so
    # it can never be minted in replay-safe workflow code. Off unless OTTO_NTFY_ACTIONS is on.
    actions = None
    if payload.get("kind") == "approval" and config.NTFY_ACTIONS and payload.get("wid"):
        token = delivery.mint_action_token(payload["wid"], revision=payload.get("revision"))
        if token:
            actions = delivery.gate_actions(token)
    sent = delivery.notify(payload.get("title", ""), lines=lines,
                           detail=payload.get("detail"),
                           tags=payload.get("tags"),
                           priority=payload.get("priority", "high"),
                           kind=payload.get("kind"),
                           wid=payload.get("wid"),
                           actions=actions)
    return {"sent": sent}


@activity.defn
def finalize_terminal(payload: dict) -> dict:
    """Finalize a run that ended needing a human (a caught workflow failure, verify-exhaustion, a
    QA fail/inconclusive, or a budget stop). Writes a durable terminal audit row and, for a
    board-sourced run, moves the stuck card OUT of In Progress to the Blocked column and stamps a
    `needs-human` label (the label survives a board with no Blocked column). Never raises."""
    import integrations
    wid = payload.get("wid")
    engine.record_terminal(wid, payload.get("request", ""), payload.get("cap"),
                           payload.get("reason", "failed"), detail=payload.get("detail", ""),
                           repo=payload.get("repo"), times=payload.get("times"))
    if not _factory_answers(wid, payload.get("reason")):
        _push_terminal(payload)
    reply_to = payload.get("reply_to") or {}
    owner = integrations.for_kind(reply_to.get("kind"))
    hook = (owner.on_needs_human(reply_to) if owner is not None and owner.on_needs_human else None) or {}
    return {"audited": True, "moved": bool(hook.get("moved")), "labelled": bool(hook.get("labelled"))}


def _factory_answers(wid, reason):
    """The Needs-you board's own test (`factory.triaged`). Unreadable state pushes: a spare ring
    beats a lost one."""
    import factory
    try:
        return factory.triaged(wid, reason)
    except Exception as e:  # noqa: BLE001
        activity.logger.warning(f"factory state unreadable ({e}) — pushing anyway")
        return False


def _push_terminal(payload):
    import delivery
    import privacy
    # The terminal `detail` is free text of unknown provenance — a caught exception string, a
    # delivery status carrying the Slack channel id, a strict-stop message. The REASON is already
    # in the title, so the detail goes in the content-gated half with the request rather than in
    # the always-sent lines.
    delivery.notify(f"Otto needs you: {payload.get('reason', 'failed')}",
                    lines=privacy.context_lines(cap=payload.get("cap"), repo=payload.get("repo"),
                                                reply_to=payload.get("reply_to"),
                                                unattended=payload.get("unattended", False)),
                    detail="\n".join(x for x in (payload.get("detail"),
                                                 payload.get("request")) if x),
                    tags=["rotating_light"],
                    # HIGH, not max: the run is already over. Nothing is parked behind this one,
                    # so it is a post-mortem — reading it an hour later costs nothing, and pushing
                    # it at the same urgency as a live gate is what makes the gate stop meaning
                    # anything (128 of these in 30 days).
                    priority="high", kind="terminal",
                    wid=payload.get("wid"))


@activity.defn
def open_chat(payload: dict) -> None:
    """Open the Chat sidebar thread at the START of an unattended run (keyed by `chat_key`), so
    the conversation is visible/accessible the moment Otto begins the ticket — not only when it
    finishes. Records the request + a pending placeholder; record_chat finalizes it later."""
    import chats
    chats.start_run(
        payload.get("chat_key"), payload.get("request", ""),
        title=payload.get("title"), labels=payload.get("labels"), cap=payload.get("cap"),
        run_id=payload.get("run_id"))


@activity.defn
def record_chat(payload: dict) -> None:
    """Finalize an unattended run's Chat thread (keyed by `chat_key`): fill in the result and
    session_id/cap so the thread is resumable. Pairs with open_chat (start of run). A scheduled
    job that re-fires opens + finalizes a fresh turn each time. `labels` tag its provenance."""
    import chats
    chats.finish_run(
        payload.get("chat_key"), payload.get("result", ""),
        session_id=payload.get("session_id"), cap=payload.get("cap"),
        repo=payload.get("repo"), git_run_id=payload.get("git_run_id"))


@activity.defn
def record_skip(payload: dict) -> None:
    cap = _cap(payload["name"])
    if cap:
        engine.record_skip(payload["request"], cap, payload.get("reason", "DENIED"),
                           wid=payload.get("wid"))


@activity.defn
@_heartbeats("board")
def poll_board(payload: dict) -> dict:
    """Poll the configured GitHub Projects board: pick up every issue parked in the Ready
    column as an unattended OttoWorkflow, claim it (move out of Ready), and return what was
    picked. Idempotent — a deterministic `gh-issue-<n>[-rK]` workflow id means re-polling a still-
    Ready card never double-runs it. The result is delivered back to the issue by
    integrations.github.deliver_issue (see the `reply_to` enrichment below)."""
    import board
    import estop
    # Before load(), and before any card is read: claiming moves the card Ready -> In Progress,
    # so picking up while paused would strand it in a column nothing is working on.
    if estop.blocked("board"):
        return {"picked": [], "paused": True}
    cfg = board.load()
    if not board.enabled(cfg):
        return {"picked": [], "disabled": True}
    # GraphQL is rate-limited per user, and Otto's every `gh` call shares that budget. So a poll
    # makes ONE board read (the Ready list and the factory's WIP count both come from it), fetches
    # the cached ids only once a card will move, and reads an issue only for a card it will start.
    # A failed read — a rate limit included — is reported as an error, never as an empty column.
    data = board.item_list(cfg)
    if data is None:
        return {"picked": [], "skipped": [], "error": "board unreadable"}
    picked, skipped = [], []
    stubs = board.ready_stubs(cfg, data)
    if not stubs:
        return {"picked": picked, "skipped": skipped}
    meta = board.project_meta(cfg)
    # Factory mode: its tickets run pre-authorized and merge themselves, so pickup is bounded by
    # the factory's WIP cap, counted off the same board read.
    import factory
    fac = factory.load()
    room = None
    if factory.enabled(fac):
        # A HELD card (the board's hold label) is a human's, outside the line: it neither fills
        # the WIP cap nor stops the line from its review column (factory.apply).
        counts = board.column_counts(cfg, repo=fac.get("slug"), data=data,
                                     skip_label=cfg.get("hold_label"))
        room, why = factory.pickup_room(fac, counts, cfg, meta)
        if why:
            activity.logger.info(f"board: factory pickup held — {why}")
    for stub in stubs:
        n = stub.get("number")
        if n is None:
            continue
        owned = room is not None and factory.owns(stub, fac)
        if owned and room <= 0:
            skipped.append(n)
            continue
        issue = board.issue_details(stub)
        if issue is None:
            continue
        params = board.issue_to_request(issue, cfg)
        if owned:
            factory.apply(params, fac)
        # Resolve a pinned capability from the TRUSTED registry — never take risk from a label
        # (mirrors the event ingress in server._handle_event).
        if params.get("cap"):
            c = _cap(params["cap"])
            params["cap"] = (c.ref() if c else None)
        # Repo-mode only for an allowlisted (registered) repo; otherwise run without it. Same
        # guard for `repo` (explicit repo-edit label) and `repo_hint` (the auto-engage candidate)
        # — never clone an unregistered repo (mirrors the event-ingress allowlist).
        if params.get("repo") or params.get("repo_hint"):
            import workspace
            if params.get("repo") and not workspace.resolve(params["repo"]):
                activity.logger.info(
                    f"issue #{n}: repo '{params['repo']}' not registered — running without repo-mode")
                params["repo"] = None
                params["reply_to"]["repo_edit"] = False
            if params.get("repo_hint") and not workspace.resolve(params["repo_hint"]):
                activity.logger.info(
                    f"issue #{n}: repo '{params['repo_hint']}' not registered — no auto repo-mode")
                params["repo_hint"] = None
        # Enrich reply_to with the ids delivery needs to move the card when the run finishes.
        params["reply_to"].update({
            "project_id": meta.get("project_id"),
            "status_field_id": meta.get("status_field_id"),
            "status_options": meta.get("options") or {},
            "review_col": (cfg.get("columns") or {}).get("review"),
            "done_col": (cfg.get("columns") or {}).get("done"),
            "blocked_col": (cfg.get("columns") or {}).get("blocked"),
        })
        # A card re-readied after its run closed gets the next generation (board.next_run_id);
        # None = a generation is still running, which is the old duplicate case.
        wid = board.next_run_id(n, issue.get("repo"))
        if wid is None:
            skipped.append(n)
            continue
        # Both switches re-read at the last moment: this poll read the board config and the factory
        # state at its top, and a factory stop in between (it restores the board first, then
        # marks itself off) started the next Ready card as a PLAIN board run — no budget, every
        # MCP server, four seconds after a budget stop (`gh-issue-99`).
        if not board.enabled(board.load()) or (owned and not factory.enabled()):
            activity.logger.info(f"board: stopped mid-poll — #{n} and the rest left for later")
            break
        if owned:
            # Claimed BEFORE it starts: an unclaimed factory run escapes the MCP allowlist and
            # the budget, and the next poll sees it running and never retries the claim.
            factory.claim(wid, human=params.get("approval") == "ask")
        if board.start_run(wid, params):
            board.set_status(cfg, meta, issue.get("item_id"), (cfg.get("columns") or {}).get("active"))
            picked.append(n)
            if owned:
                room -= 1
        else:
            skipped.append(n)
    if picked:
        activity.logger.info(f"board: picked up {len(picked)} issue(s): {picked}")
    return {"picked": picked, "skipped": skipped}


@activity.defn
def factory_gate(payload: dict) -> dict:
    """One factory sprint tick: start a sprint, skip it (queue busy, paused) or stop the factory
    (budget, stall). All IO lives in `factory.gate`, so FactorySprintWorkflow stays deterministic."""
    import factory
    return factory.gate()


@activity.defn
def factory_after_sprint(payload: dict) -> dict:
    """Book a finished sprint — a DONE verdict stops the factory (`factory.after_sprint`)."""
    import factory
    return factory.after_sprint(payload)


@activity.defn
@_heartbeats("playtest")
def factory_playtest(payload: dict) -> dict:
    """Use the factory's product as a real user would, on a throwaway clone of the default
    branch, and book the verdict (`factory.note_playtest`). Every ticket's QA proves its OWN
    criteria; nothing else ever played a whole match, so wrong rules and an unreadable UI
    shipped with every check green. Never raises — a failed playtest is a missing report."""
    import factory
    import workspace
    s = factory.load()
    wid = payload["wid"]
    if not factory.enabled(s):
        return {"verdict": "", "block": ""}

    def skipped(why):
        # Named in the factory log and handed to the PM, so a DONE refused for "not clean" is
        # never a mystery: the playtest did not run, and this is why.
        factory.note_playtest_skipped(why)
        return {"verdict": "", "block": factory.playtest_block(
            f"(the playtest could not run: {why} — no product evidence this sprint)")}
    cap = _cap(config.QA_CAP)
    if cap is None:
        return skipped(f"the QA capability '{config.QA_CAP}' is not registered/enabled")
    run_id = f"{wid}-ws"
    try:
        ws = workspace.provision(s["repo"], run_id)
    except Exception as e:  # noqa: BLE001 - see docstring
        return skipped(f"could not clone the default branch: {str(e)[:200]}")
    req = factory.playtest_request(s)
    try:
        mcp_tools, mcp_path = _mcp(wid)
        att = engine.run_attempt(req, cap, attempt=1, extra_tools=mcp_tools,
                                 mcp_config_path=mcp_path, wid=wid, cwd=ws["path"],
                                 deny_tools=_mcp_denies(wid))
        # Audited under a wid the factory owns (`factory._owned`): it counts against the budget.
        engine.record_attempt(att["workflow"], f"[playtest] {s.get('slug')}", cap, att["result"],
                              att["cost"], 1, None, tokens=att.get("tokens"),
                              model=att.get("model"), repo=s["repo"],
                              duration_s=att.get("duration_s"))
    except Exception as e:  # noqa: BLE001 - see docstring
        return skipped(f"{type(e).__name__}: {str(e)[:200]}")
    finally:
        workspace.cleanup(run_id)
    return {"verdict": factory.note_playtest(att["result"]),
            # The brief's appendix, built here: workflow code never imports factory (it does IO).
            "block": factory.playtest_block(att["result"])}


@activity.defn
@_heartbeats("merge")
def merge_pr(payload: dict) -> dict:
    """Factory mode: mark the PR ready and squash-merge it. Reached only when review AND QA both
    PASSED on a factory ticket (OttoWorkflow decides; this only acts). Never raises — a refusal
    (conflict, branch protection, a required check) comes back as {merged: False, error}."""
    import factory
    pr_url = payload.get("pr_url") or ""
    rc, _, err = workspace._run(["gh", "pr", "ready", pr_url], timeout=120)
    if rc != 0 and "already" not in err.lower():
        return {"merged": False, "error": f"could not mark the PR ready: {err[:300]}"}
    rc, _, err = workspace._run(["gh", "pr", "merge", pr_url, "--squash", "--delete-branch"],
                                timeout=300)
    if rc != 0:
        # A retried activity whose first try DID merge: the second `gh pr merge` refuses.
        rc2, state, _ = workspace._run(["gh", "pr", "view", pr_url, "--json", "state",
                                        "--jq", ".state"], timeout=60)
        if not (rc2 == 0 and state.strip().upper() == "MERGED"):
            return {"merged": False, "error": err[:300]}
    if payload.get("factory"):
        factory.note_merge(payload["factory"], pr_url)     # idempotent per PR url
    return {"merged": True}


@activity.defn
def file_follow_ups(payload: dict) -> dict:
    """Factory mode: keep what a merged PR's review left for later as an issue the next sprint
    reads. Best-effort: {url} or {url: None}, never a failure of a PR that already merged."""
    import board
    return {"url": board.file_follow_ups(payload.get("pr_url"), payload.get("text"))}


@activity.defn
@_heartbeats("slack")
def poll_slack(payload: dict) -> dict:
    """Poll Slack for new DMs / @-mentions from allowlisted people, start one unattended
    OttoWorkflow per message (deterministic `slack-[b-]<ch>-<ts>` id → REJECT_DUPLICATE makes a
    re-poll idempotent), and post the interim ack in-thread.

    The result is delivered back to the thread by integrations.slack.deliver. Advances a channel's read cursor
    only for a message it actually handled (started, duplicate, or answered as a pleasantry) so a
    transient start failure — or a failed greeting post — is retried next poll. Never raises.

    One pass serves BOTH Slack identities (the owner's account and the bot user — see slack.py).
    Each picked message carries its own `identity`, and everything this activity does with it —
    which token acks, which cursor advances, which conversation record is refreshed, which ack text
    is used — follows that field rather than the config, because the two are interleaved.

    Continuity is per CONVERSATION, not per message (slack.conversation_key): a DM is one
    conversation and a channel thread is one, so a message arriving in either RESUMES the session
    that last answered there instead of starting a cold run. Which cursor advances follows the
    transport — a thread reply advances its own conversation cursor, because its ts is later than any
    still-unhandled top-level message and advancing the CHANNEL cursor on it would make Otto deaf to
    those.

    Two things a resume must not swallow. A message that delegates a NEW task re-routes as a fresh
    run (engine.followup_handoff — the same guard the web path uses): a resumed session keeps its cap
    for life and never engages repo-mode or the review loop, so a new task inside an old conversation
    would be done by whichever cap happened to answer first. And with no resumable session at all
    (first contact, or the previous run died) the fresh run carries the conversation transcript, so
    it can still resolve "it"/"that" instead of asking."""
    import estop
    import slack
    # Before slack.poll(), which is not read-only: it seeds first-sight cursors and stamps
    # `last_poll`. Skipping it entirely is what makes the downtime guard do the right thing on
    # release — a pause reads as exactly what it was (Otto wasn't listening), so DOWNTIME_S
    # elapses and the backlog is marked seen instead of answered hours late.
    if estop.blocked("slack"):
        return {"picked": [], "paused": True}
    import slack_triggers

    def _trigger_cap(name):
        c = _cap(name)
        return c.ref() if c else None
    # Before the listener's enabled check: triggers keep this schedule alive on their own.
    trig = slack_triggers.poll(_trigger_cap) if slack_triggers.any_active() else {}
    cfg = slack.load()
    if not slack.any_enabled(cfg):
        return {"picked": [], "disabled": True, "triggers": trig}

    def _ack_text(identity):
        return ((cfg.get("bot_ack_template") or slack._BOT_ACK_DEFAULT) if identity == slack.BOT
                else (cfg.get("ack_template") or slack._ACK_DEFAULT))

    def _hello_text(identity):
        return ((cfg.get("bot_greeting_template") or slack._BOT_GREETING_DEFAULT)
                if identity == slack.BOT
                else (cfg.get("greeting_template") or slack._GREETING_DEFAULT))
    picked, skipped, greeted, resumed, handed_off, decided = [], [], [], [], [], []
    # A backlog catch-up (or just several fast messages) can return multiple picks for the SAME
    # thread/DM in one poll() call — one ack per pick then reads as "On it… On it… On it…" stuttering
    # ahead of the actual replies. One ack per conversation per poll pass is enough to say "I'm on it".
    # Only the POSTED fallback needs this: a reaction lands on its own message, so one per pick is
    # exactly right there.
    acked_ts = set()
    for msg in slack.poll(cfg):
        rec = msg.get("conversation")                   # the conversation's record, or None
        identity = slack.identity_of(msg)
        in_thread = bool(msg.get("in_thread"))
        # Where Otto's own reply goes (channel level in a DM, in-thread in a channel) — the ack has
        # to land in the same place as the answer, so both come from slack.reply_target.
        ack_ts = slack.reply_target(msg).get("thread_ts")

        def _seen(msg=msg):
            slack.mark_seen(msg)

        def _watch(msg, ack_ts, wid=None, pending=False, identity=identity, run_wid=None):
            """Watch the conversation Otto is answering IN — which is wherever its reply goes, so
            this is derived from `slack.reply_target` (via `ack_ts`) and never re-decided here.

            The distinction that was wrong: `in_thread` is True only for a message ALREADY in a
            watched thread, so deriving the target from it watched the CHANNEL for the message
            that STARTS a thread — and a channel record is skipped by `_poll_threads`
            (`threads_only`), so the thread Otto had just replied in was never polled. `seen` is
            set whenever there is a thread, because a record with no cursor is skipped too."""
            slack.watch_conversation(msg["channel"], ack_ts, wid=wid,
                                     seen=msg["ts"] if ack_ts else None,
                                     pending=pending, identity=identity,
                                     # WHICH run holds it, so the poller can ask Temporal whether
                                     # it is still alive instead of trusting the flag. A SEPARATE
                                     # argument from `wid`, which is the conversation's OPENING
                                     # run and is deliberately None once a record exists — reusing
                                     # it recorded a holding id on turn 1 and nothing after, so
                                     # `is_busy` fell back to the stored flag for every follow-up
                                     # and the derived check was inert exactly where a jam lasts
                                     # longest (a mid-conversation run that dies without
                                     # delivering).
                                     pending_wid=run_wid if pending else None)

        # A pleasantry with no request never becomes a run — answering it costs one post instead
        # of a verify ladder that dead-ends in a needs-human banner (see slack.is_pleasantry).
        # Mid-conversation ("thanks!") it gets no reply at all: greeting_template introduces Otto
        # to a stranger, and re-introducing itself as a conversation's last word is noise.
        # A conversation parked at an approval gate: this reply may be the decision that clears
        # it. Handled BEFORE everything else — a parked run is holding the conversation, so
        # nothing else may be started here, and the message must not be read as a new task.
        gate_wid = msg.get("gate_wid")
        if gate_wid:
            decision = slack.parse_decision(msg.get("text"))
            allowed = slack.may_approve(cfg, msg.get("user"), identity)
            if gate_wid in decided and decision is not None and allowed:
                # A SECOND decision for a gate decided this poll — a DM gate takes them at its
                # top level and in its notice's thread, so one approver can land two. Re-signalling
                # would re-post the confirmation (or, yes-then-no, tell the asker both outcomes);
                # leaving it unread would answer it as a new request once the run delivers. Only
                # a decision: anything else is held below, exactly as before.
                _seen()
                continue
            if decision is None or not allowed:
                # Not a decision, or not from someone who may make one. The cursor deliberately
                # does NOT advance: the conversation is still one-turn-at-a-time, so this message
                # is handled after the gate resolves, in order. (A gate notice's THREAD is the
                # exception: the poller picks only decisions there, and nothing else in it is ever
                # answered — see slack._poll_gate_notice.) An unauthorised "yes" is simply
                # not a decision — saying "you may not approve" would tell a colleague a gate
                # exists and invite them to push at it.
                if decision is not None and not allowed:
                    activity.logger.info(
                        f"slack: ignoring a gate decision from {msg.get('user')} "
                        f"(not in bot_approvers)")
                continue
            # The gate belongs to the CONVERSATION, which is not always where the reply landed: a
            # decision in a DM gate notice's thread confirms in that thread (ack_ts) but clears the
            # DM's own record.
            gate_ts = rec.get("thread_ts") if rec else ack_ts
            ok = slack.signal_decision(
                gate_wid, decision,
                update_id=f"slack-{identity}-{msg['channel']}-{msg['ts']}")
            if ok is slack.MOVED:
                # Refused: a re-plan is running, so this verdict was about a plan that is being
                # replaced. NOT retried — retrying it would approve the new plan unread — and the
                # gate stays armed, since nothing re-arms it once the revised plan is up.
                _seen()
                slack.post(msg["channel"],
                           "The plan is being revised, so I didn't act on that — reply again "
                           "once the new plan is up.", thread_ts=ack_ts, identity=identity)
                continue
            if ok is None:
                # Temporal could not say. Keep the gate and leave the cursor: the decision is
                # retried next poll, and `live_gate` releases the gate if the run turns out gone.
                continue
            if not ok:
                # The run is gone (finished, expired, terminated). Clear the marker so the
                # conversation stops interpreting replies as verdicts on a run that no longer
                # exists, and leave the message to be handled normally next poll (a decision in a
                # gate notice's thread is dropped instead — that thread is never read again).
                slack.mark_awaiting_gate(msg["channel"], gate_ts, wid=None, identity=identity,
                                         expect=gate_wid)
                continue
            slack.mark_awaiting_gate(msg["channel"], gate_ts, wid=None, identity=identity,
                                     expect=gate_wid)
            _seen()
            slack.post(msg["channel"],
                       "Approved — running it now." if decision
                       else "OK, I won't do it. Nothing was run.",
                       thread_ts=ack_ts, identity=identity)
            decided.append(gate_wid)
            continue

        # `summons` is a bare "@otto" that stripped to nothing (slack.strip_self_mention) — the
        # bot equivalent of a greeting, and the poller is the only thing that can tell.
        if msg.get("summons") or slack.is_pleasantry(msg.get("text")):
            mid_conversation = bool(rec and rec.get("session"))
            if mid_conversation:
                _seen()
                greeted.append(slack.wid_for(msg))
            elif slack.post(msg["channel"], _hello_text(identity), thread_ts=ack_ts,
                            identity=identity):
                _seen()
                # Otto has now SPOKEN here, so the conversation is live and its next message must
                # reach it — the whole point of a greeting is to invite one. Without this the
                # thread is unwatched and the reply lands nowhere any poller reads (observed live:
                # "@Otto are you there" -> greeting -> the actual question, never answered).
                # No run happened, so no `wid` (nothing to key a chat thread on) and no `pending`
                # (nothing in flight — a stale flag here would deafen the thread for 30 minutes).
                _watch(msg, ack_ts, wid=None, pending=False)
                greeted.append(slack.wid_for(msg))
            continue

        params, resume, handoff = None, False, None
        # The frontman fronts EVERY turn and decides delegation itself (contracts.
        # _FRONTMAN_DELEGATE), so `followup_handoff` has no say here; a conversation bound to
        # another cap (pre-frontman) restarts fresh on the frontman, with its context.
        front = _cap(cfg.get("frontman")) if cfg.get("frontman") else None
        # Resolve the bound capability ONLY when there is a session to continue. A watched
        # conversation need not have either: a greeting starts watching before any run exists,
        # and a run that dies before delivering never records one. `cap` may be absent, None or
        # {}, so this walks it defensively rather than assuming the shape a happy path leaves.
        session = (rec or {}).get("session")
        bound = _cap(((rec or {}).get("cap") or {}).get("name")) if session else None
        if session and bound and front:
            if bound.name == front.name:
                params = {**slack.to_followup(
                    msg, {**rec, "cap": front.ref()}, cfg), "frontman": True}
                resume = True
        elif session and bound:
            # A NEW task inside an existing conversation must not run inside the bound session (see
            # the docstring). Classified against the last reply Otto sent here, exactly as
            # /api/continue does; anything unclear stays a continuation.
            handoff = engine.followup_handoff(msg["text"], rec.get("last_reply"), bound)
            if not handoff:
                # Re-resolve the bound capability from the TRUSTED registry (the stored copy is
                # Otto's own, but the cap may have been renamed, disabled or removed since).
                params = slack.to_followup(
                    msg, {**rec, "cap": bound.ref()}, cfg)
                resume = True
        if params is None:
            # A fresh run: no resumable session, or a handoff that must be routed from scratch.
            # Either way it carries what came before it in this conversation rather than guessing at
            # what "the other one" means — a DM's top level reads the channel, a thread reads the
            # thread. Fetched here (an activity may do I/O) and passed into the PURE to_request.
            if handoff:
                earlier = []        # the classifier already resolved the references it needed
            elif in_thread or (msg.get("thread_ts") and msg["thread_ts"] != msg["ts"]):
                earlier = slack.thread_context(msg["channel"], msg["thread_ts"], identity=identity)
            else:
                earlier = slack.channel_context(msg["channel"], msg["ts"], identity=identity)
            msg = {**msg, "thread": [ln for ln in earlier if msg["text"] not in ln]}
            params = slack.to_request(msg, cfg)
            if front:
                params["cap"], params["frontman"] = front.name, True
            if handoff:
                # The classifier resolved the references, so the routed request stands alone.
                params["request"] = handoff
            # Resolve a pinned cap from the TRUSTED registry — never take risk from a Slack payload.
            if params.get("cap"):
                c = _cap(params["cap"])
                params["cap"] = (c.ref() if c else None)
            if rec and rec.get("wid"):
                params["chat_key"] = rec["wid"]         # same conversation, new session
        wid = slack.wid_for(msg)
        # The fast lane follows the ASKER (issue #193): the owner, or a listed approver. Decided
        # here, from the message's own author — never from anything in its text. DMs, plus the
        # channels the operator opted in (`slack.fast_lane_channel`): a channel's context lines
        # carry OTHER people's words, which would steer a run no human reviews.
        params["trusted_asker"] = (slack.fast_lane_channel(cfg, msg.get("channel"), identity) and
                                   slack.may_fast_lane(cfg, msg.get("user"), identity,
                                                       slack.whoami(slack.USER)))
        if params["trusted_asker"]:
            # The lane is decided on THESE words — the person's own — never on a task text the
            # frontman wrote after reading mail or a page (wf_frontman's `asker_text`).
            params["asker_text"] = msg.get("text") or ""
        status = slack.start_run(wid, params)
        if status == "started":
            # A bare DM's ack_ts is always None, so keying on ack_ts alone would wrongly
            # suppress the ack for a SECOND person's DM in the same poll pass — hence the channel.
            # Keyed on the identity too: both may have work in the same channel in one pass, and
            # they are two different speakers — suppressing one's ack because the other already
            # spoke leaves a message looking unseen.
            # Acknowledge by REACTING to the message (slack.ACK_REACTION), not by posting: an
            # ack post is a promise made before anything knows there is an answer to make, and a
            # turn that resolves to NO_REPLY then leaves "On it — let me check…" as the last word
            # in the thread. The one exception is the USER identity's FIRST contact in a
            # conversation, where the ack is not filler but the introduction — it posts from the
            # owner's own account, and a reader getting a reply from a person's account deserves
            # to be told up front they are talking to his assistant. The bot never needs that
            # (its name, avatar and APP badge already said it), and a follow-up never does.
            intro = (identity == slack.USER and not resume
                     and not ((rec or {}).get("session")))
            acked = False
            if not intro:
                acked = slack.react(msg["channel"], msg["ts"], identity=identity)
            if not acked:
                ack_key = (identity, msg["channel"], ack_ts)
                if ack_key not in acked_ts:
                    slack.post(msg["channel"],
                               slack._FOLLOWUP_ACK if resume else _ack_text(identity),
                               thread_ts=ack_ts, identity=identity)
                    acked_ts.add(ack_key)
            # Track this conversation from now on (or refresh it), marking the run in flight so the
            # next message waits for it to deliver instead of racing its session.
            _watch(msg, ack_ts, wid=None if rec else wid, pending=True, run_wid=wid)
            if not in_thread:
                slack.record_seen(msg["channel"], msg["ts"], identity)
            picked.append(wid)
            if resume:
                resumed.append(wid)
            if handoff:
                handed_off.append(wid)
        elif status == "duplicate":
            _seen()                             # advance past an already-handled message
            skipped.append(wid)
        # status == "failed": leave the cursor so it's retried next poll.
    if picked or greeted:
        # Evidence for the socket-health check: real inbound work, with a time on it.
        slack.record_pick()
        activity.logger.info(
            f"slack: picked up {len(picked)} message(s) ({len(resumed)} continuing a conversation, "
            f"{len(handed_off)} handed off as a new task), greeted {len(greeted)}")
    return {"picked": picked, "skipped": skipped, "greeted": greeted, "resumed": resumed,
            "handed_off": handed_off, "decided": decided, "triggers": trig}


def _reap_state(wid):
    """Classify a stuck card's workflow: 'dead' (FAILED/TERMINATED/TIMED_OUT/CANCELED),
    'stale' (RUNNING past the stuck-TTL), or 'alive' (leave it). Conservative: any uncertainty
    (describe raises, transient error) returns 'alive' so a live run is never wrongly blocked.
    A COMPLETED workflow is left alone too — its delivery already ran and reported any move
    failure (see delivery status handling), so the reaper doesn't mislabel a clean pass."""
    import datetime as _dt
    import temporal_client as tc

    async def _q():
        c = await tc.client()
        h = c.get_workflow_handle(wid)
        desc = await h.describe()   # raises if the workflow id is unknown
        name = desc.status.name if desc.status else "RUNNING"
        if name in ("FAILED", "TERMINATED", "TIMED_OUT", "CANCELED"):
            return "dead"
        if name == "COMPLETED":
            return "alive"
        start = getattr(desc, "start_time", None)
        if start and config.STUCK_TTL_H:
            age_h = (_dt.datetime.now(_dt.timezone.utc) - start).total_seconds() / 3600
            if age_h > config.STUCK_TTL_H:
                return "stale"
        return "alive"

    try:
        return tc.run(_q())
    except Exception:  # noqa: BLE001 - unknown id / transient — don't wrongly reap a live run
        return "alive"


def _list_otto_workflows(window_h, limit=500):
    """Recent OttoWorkflow executions as [{wid, status, age_h}], bounded by `window_h` (and a
    hard row cap). Tries a server-side StartTime filter first; visibility stores that reject it
    fall back to a client-side filter over a capped scan. Never raises — the general sweep is
    best-effort, and a listing failure must not take the board sweep down with it — but returns
    None when it could not list, so the caller can tell that from "nothing is stuck"."""
    import datetime as _dt
    import temporal_client as tc

    async def _q():
        c = await tc.client()
        now = _dt.datetime.now(_dt.timezone.utc)
        since = (now - _dt.timedelta(hours=window_h)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows, scanned = [], 0
        try:
            it = c.list_workflows(f"WorkflowType = 'OttoWorkflow' AND StartTime > '{since}'")
            server_filtered = True
        except Exception:  # noqa: BLE001 - older visibility store; filter client-side below
            it = c.list_workflows('WorkflowType = "OttoWorkflow"')
            server_filtered = False
        async for wf in it:
            scanned += 1
            start = getattr(wf, "start_time", None)
            age_h = (now - start).total_seconds() / 3600 if start else 0.0
            if server_filtered or age_h <= window_h:
                rows.append({"wid": wf.id,
                             "status": (wf.status.name if wf.status else "RUNNING"),
                             "age_h": age_h})
            if len(rows) >= limit or scanned >= max(limit * 4, 2000):
                break
        return rows

    try:
        return tc.run(_q())
    except Exception as e:  # noqa: BLE001
        activity.logger.warning(f"reaper: could not list runs: {str(e)[:200]}")
        return None


@activity.defn
@_heartbeats("pr-review")
def poll_pr_reviews(payload: dict) -> dict:
    """Poll GitHub for pull requests with a PENDING review request on the operator, and start one
    unattended review run per newly-requested PR (`pr_review.decide` is the state machine; it is
    pure and unit-tested, this is its shell).

    Nothing is written to GitHub here: the review lands in an Otto chat thread and waits for the
    operator to post it from Events → GitHub → PR reviews. The state entry is stamped with the
    workflow id BEFORE the workflow starts, so a poll that dies mid-fan-out leaves a row the UI
    can still find rather than an orphaned run."""
    import estop
    import pr_review
    # Before the search and before any state advances — a PR marked "reviewed" while paused would
    # never be picked up again (the request is still pending, so `decide` sees no new request).
    if estop.blocked("pr_review"):
        return {"picked": [], "paused": True}
    cfg = pr_review.load()
    if not pr_review.enabled(cfg):
        return {"picked": [], "disabled": True}
    prs = pr_review.list_requested(cfg)
    if prs is None:
        return {"picked": [], "search_failed": True}
    to_run, next_state = pr_review.decide(
        prs, pr_review.state(), now=time.time(), max_new=int(cfg.get("max_per_poll") or 3))
    pr_review.write_state(next_state)
    picked, skipped = [], []
    for pr, rnd in to_run:
        key = pr_review.entry_key(pr["repo"], pr["number"])
        wid = pr_review.run_id(pr["repo"], pr["number"], rnd)
        params = pr_review.pr_to_request(pr, cfg, rnd)
        # Resolve the pinned cap against the TRUSTED registry, exactly as the board poll does —
        # a config-named cap must never carry its own risk into the run.
        c = _cap(params["cap"]) if params.get("cap") else None
        if not c:
            activity.logger.info(
                f"pr-review: cap '{params.get('cap')}' is not available — skipping {key}")
            skipped.append(key)
            continue
        params["cap"] = c.ref()
        pr_review.update_entry(key, {"wid": wid, "chat_key": params["chat_key"],
                                     "cap": c.name, "posted_at": None, "dismissed": False})
        if pr_review.start_run(wid, params):
            picked.append(key)
        else:
            skipped.append(key)
    if picked:
        activity.logger.info(f"pr-review: started {len(picked)} review(s): {picked}")
    # Auto-post rides the SAME poll, so the estop check at the top of this activity covers it:
    # an unattended write to someone else's PR must stop when every other ingress does.
    posted = pr_review.auto_post_ready(cfg)
    if posted:
        activity.logger.info(
            f"pr-review: auto-posted {len(posted)} review(s): "
            f"{[(p['key'], 'approved' if p['approved'] else 'commented') for p in posted]}")
    return {"picked": picked, "skipped": skipped, "posted": posted}


# A swarm child ("<parent>-s<N>") dies with its parent (parent-close policy) — the parent's
# terminal row is the human-facing signal, so sweeping children too would add N noise cards.
_SWARM_CHILD_RE = re.compile(r"-s\d+$")


@activity.defn
@_heartbeats("sweep")
def run_sweep(payload: dict) -> dict:
    """One attention sweep (sweep.run): read the enabled sources, triage, ping or queue. Starts no
    run; consults the global pause itself, before any source cursor moves."""
    import sweep
    return sweep.run()


@activity.defn
@_heartbeats("memory gc")
def run_memory_gc(payload: dict) -> dict:
    """One tick of the memory garbage collector (memory_gc.run): a no-op unless a clean-up is due or
    `force` ("run now") asks for one anyway."""
    import memory_gc
    return memory_gc.run(force=bool(payload.get("force")))


@activity.defn
def flush_digest(payload: dict) -> dict:
    """Send the pushes quiet hours / the daily digest held, once due. Starts no run, so it does
    not consult the global pause: a held notice is information, never work."""
    import digest
    return digest.flush()


@activity.defn
def reap_stuck(payload: dict) -> dict:
    """Sweep for runs whose workflow has DIED (FAILED/TERMINATED/TIMED_OUT/CANCELED) or has run
    past the stuck-TTL, and write the terminal audit row the in-workflow finalizer never could —
    it cannot fire when the worker itself died or the workflow was force-terminated. Two passes:

    * Board cards stuck In Progress (`gh-issue-*`): moved to Blocked + `needs-human` label +
      terminal row — no row, and no push, when a dead run already has one (a hand stop writes
      it but leaves the card In Progress). Idempotent — a card already out of In Progress is no
      longer listed; one whose move FAILED is retried each fire, reported in `unmoved`, and never
      re-surfaced once the reaper's own row exists.
    * Every OTHER OttoWorkflow (`web-*`/`sched-*`/`slack-*`/…), which used to be invisible here:
      a dead/stale one gets the same terminal row (recovering its origin via engine.run_origin)
      so it reaches /api/needs-you instead of vanishing. Idempotent via the audit trail — a wid
      that already has a needs-human row (its own finalizer, server._wf_terminate, or a previous
      sweep) is skipped. Bounded by config.REAP_WINDOW_H. Runs even with the board disabled.

    Raises when the audit trail is unreadable. The card pass reads it before moving a card, so it
    never blocks a card it could not check; a later failure can still raise after cards moved."""
    import audit
    import board
    cfg = board.load()
    board_on = board.enabled(cfg)
    reaped = []
    # A card whose run a human already terminated still sits In Progress, so the card pass must
    # still move it — but its terminal row already exists, and a second one is a duplicate
    # needs-you entry. The trail is read LAZILY, at the first non-alive card and before its move:
    # late enough that a hand stop during the `gh` listing is seen, and an unreadable trail
    # raises before that card moves — a card blocked with no row leaves In Progress and is never
    # revisited, while one left there is retried. An all-alive column reads nothing.
    audited = None
    unmoved = []
    if board_on:
        meta = board.project_meta(cfg)
        blocked_option = (meta.get("options") or {}).get((cfg.get("columns") or {}).get("blocked"))
        for stub in board.list_in_column(cfg, "active"):
            n = stub.get("number")
            if n is None:
                continue
            wid = board.latest_run_id(n, stub.get("repo"))
            state = _reap_state(wid)
            if state == "alive":
                continue
            if audited is None:
                audited = audit.needs_human_reasons()
            moved = board.set_status_raw(meta.get("project_id"), meta.get("status_field_id"),
                                         stub.get("item_id"), blocked_option)
            board.add_label(stub.get("repo"), n, "needs-human")
            if not moved:
                # Still In Progress, so the next fire retries — and must not re-surface it.
                unmoved.append(n)
            # Only a DEAD run's existing row is its terminal one; a stale run still running may
            # carry an unrelated earlier row, and its hang must still be surfaced — unless that
            # row is the reaper's OWN `stuck_timeout` (only it writes that reason). An already
            # surfaced run is not news, so it stays out of `reaped` and the push.
            reasons = audited.get(wid, ())
            if (state == "dead" and reasons) or (state == "stale" and "stuck_timeout" in reasons):
                continue
            reaped.append(n)
            engine.record_terminal(
                wid, f"GitHub issue #{n}", None,
                reason=("workflow_dead" if state == "dead" else "stuck_timeout"),
                detail=(f"reaper moved stuck card #{n} to Blocked (workflow {state})" if moved
                        else f"reaper could not move stuck card #{n} to Blocked; it is still "
                             f"In Progress (workflow {state})"),
                repo=stub.get("repo"))

    if unmoved:
        activity.logger.warning(f"reaper: could not move card(s) {unmoved} to Blocked — "
                                "still In Progress (missing Blocked column or `gh` failure)")

    # General sweep. Re-read: the card pass spends seconds on `gh`, and a row written meanwhile
    # must not be missed. One audit scan, not one per workflow.
    swept = []
    audited = engine.needs_human_wids()
    listed = _list_otto_workflows(config.REAP_WINDOW_H)
    for row in listed or ():
        wid, status = row.get("wid") or "", row.get("status")
        if wid.startswith("gh-issue-") or _SWARM_CHILD_RE.search(wid) or wid in audited:
            continue
        if status in ("FAILED", "TERMINATED", "TIMED_OUT", "CANCELED"):
            reason, state = "workflow_dead", status.lower()
        elif status == "RUNNING" and config.STUCK_TTL_H and row.get("age_h", 0) > config.STUCK_TTL_H:
            reason, state = "stuck_timeout", "stale"
        else:
            continue
        request, capname, repo, _reached = engine.run_origin(wid)
        engine.record_terminal(
            wid, request, capname, reason=reason,
            detail=f"reaper: workflow {state} with no terminal audit row", repo=repo)
        swept.append(wid)

    if reaped or swept:
        activity.logger.info(f"reaper: surfaced {len(reaped)} card(s) {reaped} "
                             f"+ {len(swept)} run(s) {swept}")
        import delivery
        lines = []
        if reaped:
            # Issue numbers only — no ticket content — so these need no detail gate.
            lines.append("Issues: " + ", ".join(f"#{n}" for n in reaped))
        if swept:
            # Counts by ingress only: a slack-* wid embeds a channel id, which must not reach
            # the ntfy broker (same rule as privacy.source_line).
            kinds = {}
            for w in swept:
                k = w.split("-", 1)[0]
                kinds[k] = kinds.get(k, 0) + 1
            lines.append("Runs: " + ", ".join(f"{v} {k}" for k, v in sorted(kinds.items())))
        # DEFAULT priority and no wid: a sweep is a digest of runs that already failed, and its
        # landing place is the Needs-you dashboard, not any one run.
        delivery.notify(f"Otto reaper: {len(reaped) + len(swept)} stuck run(s) surfaced",
                        lines=lines, tags=["rotating_light"],
                        priority="default", kind="reaper")
    out = {"reaped": reaped, "swept": swept}
    if unmoved:
        out["unmoved"] = unmoved
    if listed is None:
        out["listing_failed"] = True
    try:                      # last: otherwise only the NEXT clone sweeps, and a quiet week keeps them all
        workspace.gc()
    except Exception as e:  # noqa: BLE001 - housekeeping must not fail the sweep
        activity.logger.warning(f"reaper: could not clean old clones: {str(e)[:200]}")
    if not board_on:
        out["disabled"] = True
    return out
