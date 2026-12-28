"""Otto config."""
import os
import re
import shlex
import subprocess

_HERE = os.path.dirname(os.path.abspath(__file__))

# Otto's version, read from the ONE place it is written: pyproject.toml's [project].version.
# Otto is cloned and run, never pip-installed, so importlib.metadata has nothing to read — and
# a second literal in Python is how a service ends up reporting a version it is not running
# (test_core.VersioningTests). Parsed once at import; a checkout with an unreadable pyproject
# reports the sentinel rather than refusing to boot, since nothing here is load-bearing.
def _pyproject_version():
    try:
        import tomllib
        with open(os.path.join(_HERE, "pyproject.toml"), "rb") as f:
            return tomllib.load(f)["project"]["version"]
    except Exception:
        return "0.0.0+unknown"


VERSION = _pyproject_version()

_REVISION = None            # sentinel: None = not looked up yet, "" = looked up and unavailable


def revision():
    """Short commit sha of the running checkout ("" outside git, or with no git binary).

    A release tag and every commit after it share one VERSION, and Otto is normally run from a
    working checkout — so the sha is the half of "what is actually running" that a version
    number cannot answer. Lazy and cached: it shells out, and no import-time caller needs it."""
    global _REVISION
    if _REVISION is None:
        try:
            _REVISION = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=_HERE,
                                       capture_output=True, text=True, timeout=5).stdout.strip()
        except Exception:
            _REVISION = ""
    return _REVISION


def version_string():
    """`0.1.0+8c7c7f3` — semver build metadata, the form for logs and the UI's title text."""
    rev = revision()
    return f"{VERSION}+{rev}" if rev else VERSION


# Model used for routing (Router #1's decision, on the cloud tier).
ROUTER_MODEL = os.environ.get("OTTO_ROUTER_MODEL", "claude-sonnet-4-6")

# The operator Otto runs on behalf of — used in Slack framing/prompts that need to name them
# to a third party (e.g. "Sam isn't available, I'm their assistant"). Set OTTO_OWNER_NAME to
# your own name; the generic default reads correctly but says nothing useful to a colleague.
OWNER_NAME = os.environ.get("OTTO_OWNER_NAME", "the operator")

# Per-risk tool allowlists handed to `claude -p --allowedTools`.
# This is the concrete guardrail: a read capability literally cannot Edit/Write.
#   NOTE: Bash is broad here for the prototype - it's the leaky boundary. Real
#   Otto would scope it (Bash(gh:*), Bash(kubectl:*) ...) per capability.
READ_TOOLS = ["Bash", "Read", "Grep", "Glob", "WebFetch", "WebSearch"]
WRITE_TOOLS = READ_TOOLS + ["Edit", "Write"]

# Tools for the pre-approval PLAN pass (engine.plan_preview). Strictly read-only
# INTROSPECTION — no unscoped Bash, Edit, or Write — so producing the "here's what I'll
# do" preview can never mutate state before the human has approved. (Broad Bash is excluded
# even though it's in READ_TOOLS: a plan that runs `git push`/`gh pr create` would defeat
# the gate.) The scoped gh reads are the exception: a ticket-driven task can't be planned
# without reading the ticket (the planner otherwise emits "I could not read issue #N" +
# guesswork), and `gh issue/pr view|diff` cannot mutate anything.
#   The preview MUST run under `--permission-mode plan` (engine.plan_preview) for these to
#   work: a SCOPED Bash allow trips Claude Code's command classifier, which flags NETWORK
#   commands (gh hits GitHub) as needing interactive approval a headless `claude -p` can't give
#   ("This command requires approval") — flaky, and the cause of the "can't read tickets" bug.
#   Plan mode consistently permits read-only network commands and forbids all mutations.
#   ExitPlanMode is how `--permission-mode plan` is MEANT to end, and leaving it out does not
#   keep the pass read-only (that is plan mode's job) — it just denies the model the exit. Measured
#   across this box's plan transcripts: 3 of 8 recent previews spent turns hunting for it via
#   ToolSearch, and the one that gave up ended on "ExitPlanMode isn't available as a tool in this
#   session" — which, being the last turn, became the plan (plans._recovered_plan is the backstop
#   for when it still happens). It mutates nothing; it only terminates the turn.
PLAN_TOOLS = ["Read", "Grep", "Glob", "ExitPlanMode",
              "Bash(gh issue view:*)", "Bash(gh pr view:*)", "Bash(gh pr diff:*)"]

# A scoped Bash rule -- `Bash(gh pr view:*)` -- is Claude Code's spelling, and `claude -p`
# enforces it for us. The LOCAL backend drives its own tool loop, so it has to parse the same
# rules and enforce them itself (`local_runtime.bash_refusal`), or the plan preview is either
# blind (no Bash at all: it cannot read the ticket it is planning from) or unguarded (an
# UNSCOPED shell running before the human has approved anything). Neither is acceptable on the
# one pass whose whole job is to be read-only.
#   This is an ALLOWLIST, and that is why it is tractable where `_deny_guard`'s Bash coverage is
#   not: that one has to find a write hiding anywhere inside an arbitrary shell command
#   (`tee`, `sed -i`, `python -c`) -- unbounded. This one refuses everything that is not an
#   exact argv prefix match, so anything it fails to understand is denied rather than allowed.
_BASH_RULE = re.compile(r"^Bash\((?P<cmd>.+?)(?P<wild>:\*)?\)$")


# The read-only command set the local PLAN pass falls back to when the kernel sandbox is not
# available (`local_runtime.sandbox_available`). It is deliberately WIDER than the three
# `Bash(gh … view:*)` rules in PLAN_TOOLS, because on the Claude backend those rules are close to
# advisory: `--permission-mode plan` runs its own read-only classifier, and measured across this
# box's plan transcripts the planner used `git log`, `ls`, `sed -n`, `find`, `cat` and `gh api`
# freely — 84% of its Bash calls would have been refused by the PLAN_TOOLS rules alone. Enforcing
# the literal allowlist locally did not reproduce plan mode, it reproduced a much poorer thing.
#   Each entry is prefix -> flags that make that command WRITE. Flag denial is per-command on
#   purpose: a global `-i` deny would break `grep -i`, and `sed -i` is only reachable because
#   `sed` is granted as `sed -n` and nothing else. Verbs whose own language can write (awk, perl,
#   python, xargs) are simply absent — that is the line between a bounded list and theatre.
#   `gh api` was granted with a denied-flag list and is now ABSENT for that same reason: its
#   language is HTTP and the method is just a flag, so keeping it read-only means enumerating
#   every spelling of every write flag (`-X POST`, `--method=POST`, `-XPOST`, `-fa=b`) against a
#   CLI nobody here controls — all four of which it shipped allowing. Every read it served has a
#   safe sibling above (`gh pr view --json comments`, `gh pr diff`, `gh repo view`). A denied
#   flag now also survives its spellings (`local_runtime._flag_forms`), but that is defence in
#   depth for the rules that remain, not a licence to add another verb of this shape.
PLAN_BASH_FALLBACK = {
    "gh issue view": (), "gh issue list": (), "gh pr view": (), "gh pr diff": (),
    "gh pr list": (), "gh pr checks": (), "gh repo view": (), "gh search": (),
    "git log": (), "git show": (), "git diff": (), "git status": (), "git rev-parse": (),
    "git ls-files": (), "git blame": (), "git describe": (), "git cat-file": (),
    "ls": (), "cat": (), "head": (), "tail": (), "wc": (), "file": (), "stat": (),
    "grep": (), "rg": (), "jq": (), "tree": (), "basename": (), "dirname": (),
    "realpath": (), "pwd": (), "date": (), "which": (), "du": (), "sed -n": (),
    "find": ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprintf", "-fls", "-fprint"),
}


def plan_bash_rules(extra=()):
    """The fallback ruleset as `bash_refusal` wants it: [(prefix_tokens, denied_flags)].

    `extra` folds in whatever scoped rules the caller's own allowlist carried, so a future
    `Bash(...)` grant is never silently narrower than what its allowlist asked for."""
    rules = [(tuple(k.split()), tuple(v)) for k, v in PLAN_BASH_FALLBACK.items()]
    have = {r[0] for r in rules}
    return rules + [(tuple(t), ()) for t in extra if tuple(t) not in have]


def scoped_bash_rules(allowed_tools):
    """Split an allowlist into (bare_bash, rules).

    `bare_bash` is True when plain "Bash" is granted -- an unrestricted shell, today's execution
    behaviour, and the rules are then irrelevant. `rules` is the list of argv prefixes parsed out
    of the scoped entries, each already tokenized: "Bash(gh pr view:*)" -> ["gh", "pr", "view"].

    Returns ([], ...) rather than None when there are no scoped entries, so a caller can tell
    "no restriction asked for" (bare_bash) from "restricted to nothing" (no rules) -- the second
    must refuse every command, not fall open."""
    bare, rules = False, []
    for entry in allowed_tools or []:
        if entry == "Bash":
            bare = True
            continue
        m = _BASH_RULE.match(str(entry).strip())
        if m:
            toks = m.group("cmd").split()
            if toks:
                rules.append(toks)
    return bare, rules

# Every built-in Claude Code tool Otto may ever need. `--allowedTools` grants PERMISSION but
# unloads nothing — the full built-in set plus every skill/agent listing sits in the system
# prompt of every turn, re-read on each one. `--disallowedTools` on the complement of this
# set is what actually removes them (measured: 45.4k -> 37.2k tokens per turn).
#   Task/Skill dispatch agent- and skill-kind caps; ToolSearch is how DEFERRED MCP tool
#   schemas get loaded, so dropping it silently severs every MCP server. The plan-mode pair
#   is kept because `--permission-mode plan` needs it.
KEEP_TOOLS = sorted(set(WRITE_TOOLS) | {"Task", "Skill", "ToolSearch",
                                        "EnterPlanMode", "ExitPlanMode"})

# The built-in tools observed in a `claude -p` session (init event's `tools`, minus `mcp__*`).
# A name this list has never heard of is NOT trimmed — and on the tool-free tiers below, untrimmed
# means still CALLABLE, not merely unbudgeted. `ListAgents` (confirmed present in a live init
# event, 2026-08-13) was missing, so the cheap tiers' "pure text judgement, never calls a tool"
# premise was not actually enforced for it: a judge could enumerate the operator's other Claude
# sessions. Staleness costs tokens on an execution turn but correctness on a judge turn — re-read
# the init event when Claude Code updates rather than copying names from an interactive session,
# which exposes a different set.
_BUILTIN_TOOLS = [
    "Artifact", "Bash", "CronCreate", "CronDelete", "CronList", "DesignSync", "Edit",
    "EnterPlanMode", "EnterWorktree", "ExitPlanMode", "ExitWorktree", "Glob", "Grep",
    "ListAgents", "ListMcpResourcesTool", "LSP", "Monitor", "NotebookEdit", "PushNotification",
    "Read", "ReadMcpResourceDirTool", "ReadMcpResourceTool", "RemoteTrigger", "ReportFindings",
    "ScheduleWakeup", "SendMessage", "ShareOnboardingGuide", "Skill", "Task", "TaskCreate",
    "TaskGet", "TaskList", "TaskOutput", "TaskStop", "TaskUpdate", "ToolSearch", "WebFetch",
    "WebSearch", "Workflow", "Write",
]

# Handed to `--disallowedTools` on every execution turn.
DISALLOWED_TOOLS = [t for t in _BUILTIN_TOOLS if t not in KEEP_TOOLS]

# A FAST-LANE run (issue #193) holds safe-tagged MCP tools and nothing else, so every built-in
# that can act goes — the risk tools AND the two that bring a grant of their own (a subagent via
# `Task`, a skill via `Skill`). `ToolSearch` stays: deferred MCP schemas load through it.
FAST_LANE_DISALLOWED_TOOLS = sorted(set(_BUILTIN_TOOLS) - {"ToolSearch"})

# The plan preview also loses `Task`: a delegated preview runs the agent's whole workflow and a
# timeout returns nothing. `Task` is the spelling that also removes its `Agent` alias (measured).
PLAN_DISALLOWED_TOOLS = DISALLOWED_TOOLS + ["Task"]

# Handed to the cheap tiers (routing/clarify/verify/memory — `gateway._claude_complete`),
# which are pure text completions that never call a tool yet still paid the full tool+skill
# preamble on every call (`gateway._claude_complete` has the measurement).
ALL_BUILTIN_TOOLS = list(_BUILTIN_TOOLS)

# How hard the model thinks before answering. `claude -p --effort <low|medium|high|xhigh|max>`
# is a first-class CLI flag; on the LOCAL backend the analogue is the OpenAI-compatible
# `reasoning_effort` body field, which a server that does not implement it ACCEPTS AND IGNORES
# (measured against vLLM: no 400, no observable change) — so this is a real lever on Claude and
# strictly advisory on local. "default" means pass nothing and let each backend pick, which is
# why it is a sentinel rather than a level: there is no neutral level to name.
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
EFFORT = os.environ.get("OTTO_EFFORT", "default").strip().lower() or "default"
# `claude -p --thinking-display summarized` is the only way stream-json carries thinking TEXT
# (measured 2.1.285; the `showThinkingSummaries` setting still left it empty). The flag is
# hidden, so `off` is the escape hatch if a CLI release drops it (#164).
THINKING_DISPLAY = os.environ.get("OTTO_THINKING_DISPLAY", "summarized").strip().lower() or "summarized"
# Web chat fronted by the assistant (wf_frontman), one unjudged turn: only a DELEGATE pays for
# routing, the plan preview and the gate.
WEB_FRONTMAN = os.environ.get("OTTO_WEB_FRONTMAN", "0").strip().lower() not in ("0", "false", "no", "off")


def effort_level(value):
    """Normalize an effort value to a level `--effort` accepts, or None for "leave it alone".

    The ONE normalizer, called at every leaf that puts effort on a wire, because the CLI does not
    fail on a bad value — it prints `Warning: Unknown --effort value 'x' — ignoring it` to stderr
    and runs at the default. So an unvalidated string does not break a run, it silently produces a
    run at the wrong effort that reports itself as having honoured the setting."""
    v = str(value or "").strip().lower()
    return v if v in EFFORT_LEVELS else None


def resolve_effort(pick, default):
    """Precedence for one run: the per-chat pick, else the Admin default, else the sentinel.

    A module-level PURE function on purpose. It is called from workflow code, where a `x or y`
    would be one more branch in `_run_impl` — whose branch count is a DOWN-only ratchet
    (`test_pipeline.WorkflowComplexityTests`) — and where precedence spread across two ingresses
    and a snapshot read is exactly the kind of decision that should have one home."""
    return effort_level(pick) or effort_level(default) or "default"


# Verify -> retry loop: how many execution attempts before we give up. The final
# attempt escalates the execution model (gateway.escalation_model_id) one last time.
MAX_VERIFY_ATTEMPTS = int(os.environ.get("OTTO_MAX_ATTEMPTS", "3"))
# Extra attempts granted for HARNESS deaths only (timeout, worker crash, activity failure).
# These never reached a judge, so they must not spend a rung of MAX_VERIFY_ATTEMPTS — but they
# still need a ceiling, or a capability that times out every time loops forever.
MAX_HARNESS_RETRIES = int(os.environ.get("OTTO_MAX_HARNESS_RETRIES", "2"))

# Follow-up handoff: a resumed follow-up that DELEGATES a new task (accepting a task the
# capability OFFERED — "yes, work on that") is re-issued as a FRESH, normally-routed run
# instead of running inside the bound session, where the wrong cap would keep the work and
# repo-mode/verify/review never engage. Classification is biased hard toward staying in the
# session (the mid-task question->answer flow must never break on a misfire). Kill switch:
FOLLOWUP_HANDOFF = os.environ.get("OTTO_FOLLOWUP_HANDOFF", "1") != "0"

# Safe local write execution (issue #172): a WRITE-risk cap MAY run on a local backend, but
# the ladder must escalate it off local to Claude once a local attempt FAILS verify — local
# runs are otherwise local-only (escalation/downshift stay local), so a weak local model on a
# hard write would just dead-end or ship a shallow-but-plausible PR instead of escalating. This
# is safe-escalation, NOT a ban: a capable local model that PASSES verify still executes the
# write locally (the cost win is preserved). The reason string tags the resulting local->Claude
# fallback in the audit trail / UI (distinct from the tool-incapable local_disabled reason).
# A HOSTED frontier model (`gateway.model_kind` == "hosted") never trips this: the latch is
# tuned for weak models, and it would swap a stronger model for a weaker Claude tier.
WRITE_LOCAL_ESCALATE_REASON = ("write capability failed verification on the local backend — "
                               "escalating the rest of the ladder to Claude (issue #172)")

# Claude-fallback switch. ON by default = every behaviour described above and below: when a model
# assigned to a LOCAL pool entry can't do the job, Otto continues on Claude so the work still
# lands. Set OTTO_LOCAL_FALLBACK=0 to make that substitution ILLEGAL — the local failure becomes
# the run's terminal outcome, spelled out in the result/audit/board instead of being masked by a
# silent Claude run. That masking is the whole problem this flag solves: with fallback on, a dead
# local endpoint looks like a series of successful runs, and the only trace is a fallback badge
# nobody reads — so you cannot tell whether local is carrying the work (the cost north-star) or
# quietly bankrolling Claude.
#
# Strict mode covers every local-eligible tier AND both execution backends (tool-free completion +
# local_runtime), and it also keeps a verify-FAILED local run LOCAL: no escalation to Claude, so a
# weak local model retries locally and lands in needs-human rather than being rescued.
#
# EXEMPT: the `verify` tier (LOCAL_FALLBACK_EXEMPT_TIERS). The judge is what catches a bad local
# execution, so a dead local endpoint must not take IT down too — a run would then hard-stop on the
# judge instead of on the thing you actually wanted to see fail, and every verdict would be
# unavailable exactly when strict mode is most interesting.
LOCAL_FALLBACK = os.environ.get("OTTO_LOCAL_FALLBACK", "1").lower() not in ("0", "false", "no", "off")
LOCAL_FALLBACK_EXEMPT_TIERS = ("verify",)

# needs_human reason + audit tag for a strict-mode stop (mirrors "verify_exhausted"/"budget_exceeded").
STRICT_STOP_REASON = "local_fallback_disabled"
# Claude itself rejected our credentials (`claude -p` could not authenticate). Its own terminal
# reason, NOT harness_exhausted: nothing timed out and no worker crashed — the subscription
# session expired, and unlike every other needs-human state this one has a known one-command fix.
AUTH_STOP_REASON = "claude_auth_expired"


def local_fallback_allowed(task=None):
    """May a failed/unavailable LOCAL call continue on Claude? Always in the default mode; in
    strict mode only for the exempt `verify` tier. `task` is a gateway tier name, or None for an
    execution-backend call (never exempt)."""
    return setting("local_fallback") or task in LOCAL_FALLBACK_EXEMPT_TIERS


# --- "say nothing" sentinel (conversational audiences only) ----------------
# Every run must produce text, and for a conversational audience that text is POSTED. So a message
# with nothing in it to answer — an acknowledgment, a reaction, an aside — used to be replied to
# with the model's own meta-commentary about it: on 2026-07-31 a colleague got *'"Dammit" isn't a
# request — there's nothing to act on here'* and *'That message isn't a self-contained request'* as
# Slack replies. The model identifies these correctly; it just had no way to say "send nothing".
# It now answers with this exact sentinel and delivery stays silent. Lives here because engine
# (contract + judge) and delivery (the sink) both need it and neither imports the other.
NO_REPLY = "NO_REPLY"

# The wrappers a model reaches for around a bare token — fence, quotes, bold/italic, end punctuation.
_NO_REPLY_TRIM = " \t\r\n`*_\"'.!"


def is_no_reply(text):
    """Whether a conversational result means "post nothing". The WHOLE output must reduce to the
    sentinel — a mention of it inside a real reply is just prose. PURE.

    Strict on purpose, and note the direction: a false positive silently swallows an answer someone
    is waiting for, while a miss merely posts a reply we would rather have skipped. So this tolerates
    the wrappers above and nothing else — no "NO_REPLY (nothing to add)", no leading prose."""
    s = (text or "").strip()
    if s.startswith("```") and s.endswith("```"):
        s = s[3:-3]
    return s.strip(_NO_REPLY_TRIM).upper() == NO_REPLY


def strict_stop_message(model, what, task=None, entry=None):
    """The user-facing body for a strict-mode stop. Deliberately loud and self-explaining: this
    string IS the delivered result, so it has to answer "why did nothing happen?" on its own —
    what failed, that no Claude run silently substituted, and the three ways out.

    `entry` is the pool entry when the caller has it: the copy then names the ENDPOINT and its
    kind (local vs hosted), because "fix the local endpoint" sends the operator to restart a
    server that is OpenAI's."""
    where = f"{task} tier" if task else "execution"
    kind = "hosted" if (entry or {}).get("kind") == "hosted" else "local"
    ep = (entry or {}).get("endpoint") or (entry or {}).get("base_url") or ""
    ep_line = f" · endpoint `{ep}`" if ep else ""
    fix = (f"check the endpoint `{ep}` — key, quota, model id (Admin health pills / `python3 "
           "doctor.py`)" if kind == "hosted" else
           "bring the endpoint back (Admin health pills / `python3 doctor.py`)")
    return (f"⛔ **STOPPED — the {kind} model failed and Claude fallback is disabled** "
            "(`OTTO_LOCAL_FALLBACK=0`)\n\n"
            f"- **stage:** {where}\n"
            f"- **model:** {model} ({kind}{ep_line})\n"
            f"- **failure:** {what}\n"
            f"- **nothing ran on Claude** — this is the {kind} model's own failure, not a degraded "
            "substitute, and no tokens were spent covering for it.\n\n"
            f"Fix: {fix}, "
            "reassign this tier or capability to a Claude model in Admin, or turn the fallback back "
            "on (Admin → Runtime settings, or `OTTO_LOCAL_FALLBACK=1`).")

# Post-PR QA loop (opt-in, repo-mode only). After a draft PR is opened, run the QA
# capability against it; on a FAIL, fold its findings back into a fix on the SAME branch
# and re-QA. MAX_QA_ROUNDS bounds the FIX rounds (so the QA cap runs at most
# MAX_QA_ROUNDS + 1 times). A still-FAIL after the budget — or any INCONCLUSIVE — stops
# and surfaces for a human (PR left draft). Enabling the loop IS the authorization for the
# (write-capable, dev/staging-only) QA cap to run unattended through the loop.
MAX_QA_ROUNDS = int(os.environ.get("OTTO_MAX_QA_ROUNDS", "2"))
# Defaults to the stock `qa-tester` cap bundled in `capabilities/` so the loop is self-contained
# (no dependency on a user ~/.claude/agents/sre-qa.md). Being a stock cap, it runs on the gateway
# exec tier — set a Claude `cap_exec` for qa-tester if the exec phase is a local model.
QA_CAP = os.environ.get("OTTO_QA_CAP", "qa-tester")

# Post-PR code-review loop. After a draft PR is opened, run the review capability
# (the stock code-reviewer) against it as a strict reviewer; on actionable must-fix/should-fix
# findings, fold them into a fix on the SAME branch and re-review. MAX_REVIEW_ROUNDS bounds
# the FIX rounds (the reviewer runs at most MAX_REVIEW_ROUNDS + 1 times). A still-CHANGES
# after the budget — or an INCONCLUSIVE review — stops for a human (PR left draft). This is
# the platform equivalent of sre-minion's Phase 5-7 review→fix→recheck loop. DEFAULT-ON for
# the general worker (config.WORKER_CAP); opt-in (params["review"]) for other caps. Reads the
# PR via `gh` (read-only reviewer); enabling it authorizes the same-branch fix runs.
MAX_REVIEW_ROUNDS = int(os.environ.get("OTTO_MAX_REVIEW_ROUNDS", "3"))
# Default is the BUNDLED stock cap so a fresh install's review loop is self-contained
# (github-pr-review was a user ~/.claude skill — unresolvable on any other machine).
REVIEW_CAP = os.environ.get("OTTO_REVIEW_CAP", "code-reviewer")

# Memory garbage collection (memory_gc.py), a system job run every MEMORY_GC_EVERY_H (0 = off):
# a cheap classifier pass batches stored facts/solutions/rules and flags each KEEP/STALE/VERIFY;
# MEMORY_GC_BATCH_SIZE bounds how many items go in one classifier call. Items flagged VERIFY assert
# a CURRENT-STATE claim the classifier can't judge from text alone, so each gets a real `claude -p`
# tool-verification turn — MEMORY_GC_MAX_VERIFY caps how many of those run per pass (each is an
# actual billed turn, so this is a cost ceiling, not a coverage guarantee: excess VERIFY items are
# skipped this round, reported as `verify_skipped`, and picked up on the next run).
MEMORY_GC_BATCH_SIZE = int(os.environ.get("OTTO_MEMORY_GC_BATCH_SIZE", "25"))
MEMORY_GC_MAX_VERIFY = int(os.environ.get("OTTO_MEMORY_GC_MAX_VERIFY", "15"))
MEMORY_GC_EVERY_H = float(os.environ.get("OTTO_MEMORY_GC_EVERY_H", "12"))
# evict: delete what the scan flags. review: park it on the Memory tab for a human to confirm.
MEMORY_GC_MODE = os.environ.get("OTTO_MEMORY_GC_MODE", "evict")
# How often the schedule checks whether a clean-up is due. 0 removes the schedule.
MEMORY_GC_TICK_S = int(os.environ.get("OTTO_MEMORY_GC_TICK_S", "3600"))

# Plan-preview revision rounds at the approval gate (OttoWorkflow.revise_plan signal): instead of
# only approve/decline, the human can send free-text feedback ("only touch dev, not prod") that
# gets folded into the request and re-previewed — a fresh plan + critique, re-shown at the same
# gate. MAX_PLAN_REVISIONS bounds how many times this can happen before the gate only accepts a
# decision (further feedback signals are dropped). 0 disables the affordance entirely.
MAX_PLAN_REVISIONS = int(os.environ.get("OTTO_MAX_PLAN_REVISIONS", "3"))

# How long the approval gate waits for a human before giving up, in hours. The gate used to wait
# forever, which is only safe when the approval card and the requester are the same screen. They
# are not: an ingress with no gate UI of its own (Slack, chiefly) trips the write gate, pushes one
# notification, and then parks a workflow nobody can see — 7 of 52 Slack runs died exactly that
# way, the person who asked getting silence rather than an answer or a refusal. On expiry the run
# is NOT approved (that would make a timeout a privilege escalation): it declines itself, writes
# its terminal row and says so at the reply target. 0 restores the unbounded wait.
GATE_TIMEOUT_H = float(os.environ.get("OTTO_GATE_TIMEOUT_H", "24"))

# Whether the approved plan is posted onto the run's draft PR as a comment (`workspace.post_plan`).
# It is a courtesy to the human reviewer — the diff says what changed, the comment says what was
# approved to produce it — but it is also one more long comment in a repo somebody else reviews,
# so it is a knob rather than a law. Off posts nothing; nothing else about the gate changes.
PLAN_COMMENT = os.environ.get("OTTO_PLAN_COMMENT", "1") not in ("0", "false", "no", "off")

# How many times an ADVERSE judge verdict (verify FAIL, supervisor RETRY) must reproduce before it
# is acted on. `claude -p` exposes no temperature/top-p/seed — 65 flags, none for sampling — so a
# judge on the Claude backend is sampled and cannot be pinned the way the OpenAI-compatible path
# is (`temperature: 0`). Measured on one fixed, complete, CORRECT output: 12 PASS / 8 FAIL over 20
# judgements, while a clearly-bad output failed 0/5 — the instability sits on good results, which
# is where a wrong verdict is expensive. Measured A/B at 3: false FAIL 5/10 → 2/10 on that input,
# for 2.20 judge calls per verdict instead of 1.00. A PASS still returns on the first sample, so a
# run the judge likes costs one call. 1 restores the old single-sample behaviour.
JUDGE_CONFIRMATIONS = int(os.environ.get("OTTO_JUDGE_CONFIRMATIONS", "3"))
# The verify judge of a READ run may check the output's factual claims with these tools
# (judging.verify). Tool-free, it wrote a Grep call instead of a verdict and parsed as FAIL.
JUDGE_TOOLS_MODE = os.environ.get("OTTO_JUDGE_TOOLS", "on").strip().lower()
JUDGE_TOOLS = ["Read", "Grep", "Glob"]
# Per judge call, per backend: 3 samples x (local + Claude fallback) must fit _JUDGE_CEILING.
JUDGE_TOOL_TIMEOUT_S = float(os.environ.get("OTTO_JUDGE_TOOL_TIMEOUT_S", "90"))
# Router #1 samples for a WRITE pick (1 = off). A write route arms the approval gate and the
# Opus plan preview, so an unstable sample there costs money and a human decision; a read pick
# is ungated and stays at one call. See routing._confirm_route.
ROUTE_CONFIRMATIONS = int(os.environ.get("OTTO_ROUTE_CONFIRMATIONS", "3"))

# The built-in general worker capability (registry._general_worker). Named here so the
# workflow can default the review loop on for it without importing registry.
WORKER_CAP = "worker"

# The built-in general doer (registry._general_doer), the worker's non-code sibling. Named here
# for the same reason: the workflow's fast-lane check must recognize it without importing registry.
DOER_CAP = "doer"

# The built-in brainstorm capability (registry._brainstorm). Named here for the same reason as
# WORKER_CAP: workflow code must recognize the mode — to pick its output contract and to skip the
# verify ladder — and workflows.py cannot import registry (filesystem I/O on a replayed path).
BRAINSTORM_CAP = "brainstorm"
WEB_FRONTMAN_CAP = "assistant"     # who fronts the web chat under `web_frontman`

# --- Plan-then-execute mode (local-executor decomposition) ---------------------------------
# A strong model (Claude) decomposes a big task into an ordered list of ATOMIC steps a weak
# LOCAL model can run one at a time (engine.plan_steps); the executor threads outputs forward
# by declared dependency, not a growing context blob. The verify ladder runs PER STEP (stays
# local); a step that exhausts it triggers a Claude RE-PLAN of the remaining tail (preserving
# completed work), bounded by PLAN_MAX_REPLANS; only then needs-human. Kept ALONGSIDE the swarm
# decompose and the single-turn path — gated by PLAN_MODE so nothing else changes.
#   off        - disabled (single-turn/swarm as today)
#   opt-in     - only when the run explicitly requests it (params["plan_mode"] / a /plan pin)
#   auto-local - also auto-engage when the resolved executor is a LOCAL model AND the planner
#                returns >=2 steps (invisible on a Claude executor or a small task)
PLAN_MODE = os.environ.get("OTTO_PLAN_MODE", "off")
# Granularity ceiling: cap plan length so a runaway planner can't emit an unbounded chain.
PLAN_MAX_STEPS = int(os.environ.get("OTTO_PLAN_MAX_STEPS", "12"))
# Plan-level re-plans (each is one strong Claude call) before we give up to needs-human.
PLAN_MAX_REPLANS = int(os.environ.get("OTTO_PLAN_MAX_REPLANS", "2"))
# Per-injected-artifact truncation: a prior step's output is truncated to this many chars when
# threaded into a step that declares it in `needs` (weak models have small windows — relevance
# beats completeness, so we inject only the needed outputs, each bounded).
# 1500 was under one realistic artifact: the inventory steps that plan-mode exists to fan out
# produce tables of 20+ rows, so the ONE output a later step was told to "use this" arrived cut
# mid-row. Relevance still beats completeness — that is what `needs` is for — but the bound has
# to clear a normal step's actual deliverable, and a cut is now marked (plans._clipped_input).
PLAN_ARTIFACT_CHARS = int(os.environ.get("OTTO_PLAN_ARTIFACT_CHARS", "6000"))
# Max plan steps run CONCURRENTLY. run_plan walks the toposort in dependency WAVES: every step
# whose `needs` are already satisfied runs together, up to this many at once. 1 = fully sequential
# (the old behaviour / escape hatch). Steps run in an activity thread pool, so this is IO-bound
# concurrency over blocking `claude -p`/local-runtime turns — no workflow determinism impact.
PLAN_MAX_PARALLEL = int(os.environ.get("OTTO_PLAN_MAX_PARALLEL", "3"))

# Reaper: a board card stuck in In-Progress whose workflow is RUNNING but older than this many
# hours is treated as stuck and moved to Blocked (needs-human). Backstops a run that hangs without
# ever failing. Dead workflows (FAILED/TERMINATED/…) are reaped immediately regardless.
STUCK_TTL_H = float(os.environ.get("OTTO_STUCK_TTL_H", "6"))
# How often the reaper sweep runs (Temporal Schedule interval, seconds).
REAPER_SECONDS = int(os.environ.get("OTTO_REAPER_SECONDS", "300"))
# Every polling Schedule runs ScheduleOverlapPolicy.SKIP, so a single execution that never ends
# makes the schedule skip every later fire — for as long as it stays RUNNING. A workflow task
# failing on a bad import (a module rewritten under a live worker) does exactly that: it retries
# forever, the workflow never closes, and the ingress goes silently deaf. A finite
# execution_timeout caps that at one expiry. Multiplied by the schedule's OWN interval and kept
# generous, so it never fires for a merely slow poll.
POLL_TIMEOUT_FACTOR = int(os.environ.get("OTTO_POLL_TIMEOUT_FACTOR", "10"))
# How far back the reaper's GENERAL sweep (non-board workflows) looks. Bounds the first sweep
# after a deploy: without it, every TERMINATED/TIMED_OUT run from months past would flood
# needs-you at once (their in-workflow finalizer never wrote a terminal row).
REAP_WINDOW_H = float(os.environ.get("OTTO_REAP_WINDOW_H", "168"))

# How long a FINISHED run keeps its card on the Swarm board (issue #13). The board's live source
# is Temporal visibility, which DELETES closed executions at the namespace retention TTL — 24h on
# `temporal server start-dev` — so past that point `list_workflows` simply stops returning them and
# no amount of paging brings a finished card back. Everything beyond the live window is served from
# the durable card archive in otto.db (`audit.archive_board_cards`); run.sh raises the namespace
# TTL to match so the archive is a backstop rather than the only copy. 0 = keep finished cards for
# as long as the archive holds them.
BOARD_RETENTION_H = float(os.environ.get("OTTO_BOARD_RETENTION_H", "168"))
# How many FINISHED cards the board may carry. Its own budget, never shared with the running ones:
# one `ORDER BY StartTime DESC` window across both meant ~40 newly started runs silently evicted
# every completed card, which is the bug. Bounds the payload and the Finished column's length.
BOARD_CLOSED_LIMIT = int(os.environ.get("OTTO_BOARD_CLOSED_LIMIT", "200"))

# Per-run cost/token budget (0 = disabled). Output tokens are the primary meter (the scarce
# subscription resource); USD is a secondary notional meter. At the SOFT threshold the run
# downshifts the execution model tier; at the HARD ceiling it stops and surfaces for a human.
BUDGET_SOFT_TOKENS = int(os.environ.get("OTTO_BUDGET_SOFT_TOKENS", "0"))
BUDGET_HARD_TOKENS = int(os.environ.get("OTTO_BUDGET_HARD_TOKENS", "0"))
BUDGET_SOFT_USD = float(os.environ.get("OTTO_BUDGET_SOFT_USD", "0"))
BUDGET_HARD_USD = float(os.environ.get("OTTO_BUDGET_HARD_USD", "0"))

def budget_exceeded(output_tokens, cost_usd, hard=True, snapshot=None):
    """True if a run's accumulated spend has crossed its budget. `hard`=True checks the stop
    ceiling; False checks the soft (downshift) threshold. A 0 knob means that meter is disabled.

    Pure given its inputs. Deterministic workflow code MUST pass `snapshot` (the per-run settings
    snapshot) rather than letting this read the live store — see the settings section below."""
    # `.get` with the code default, never `snapshot[k]`: an in-flight run's snapshot predates any
    # key added since it started, and a KeyError here poisons its history permanently.
    get = (lambda k: snapshot.get(k, SETTINGS_FALLBACK[k])) if snapshot else setting
    tok = get("budget_hard_tokens" if hard else "budget_soft_tokens")
    usd = get("budget_hard_usd" if hard else "budget_soft_usd")
    if tok and output_tokens >= tok:
        return True
    if usd and cost_usd >= usd:
        return True
    return False


# --- UI-editable runtime settings (Admin tab) -----------------------------------
#
# The knobs below are the "run an experiment today" ones, so they're editable from Admin without
# restarting server.py + worker.py. Everything else stays env-only: timeouts and retry backoffs are
# machine tuning, and secrets (OTTO_SLACK_USER_TOKEN, OTTO_EVENT_SECRET) must never live in a
# UI-writable file under data/ — the web UI has no auth (issue #123).
#
# Precedence is **env > store > code default**. Env winning is deliberate: `.env`/systemd stays the
# escape hatch, a headless deployment can pin behaviour the UI can't override, and an env-pinned
# knob shows as locked in Admin instead of silently ignoring your click.
#
# Read through `setting(name)` — NEVER cache the value in a module constant, because the whole
# point is that the OTHER process picks up an edit. The legacy constants below are retained as the
# code defaults (and as the seam every existing test monkeypatches).
#
# DETERMINISM: workflow code must never call setting() — a value that changes mid-run sends a
# replay down a different branch than history recorded. OttoWorkflow takes ONE snapshot through
# the snapshot_settings activity (recorded in history, so replay-safe) and reads that dict instead.
#   Resolved lazily: DATA_DIR is defined further down this file, and tests point this at a temp
#   path (like gateway._STATS_PATH) so the suite never reads the developer's real store.
_SETTINGS_PATH = None


def _settings_path():
    return _SETTINGS_PATH or os.path.join(DATA_DIR, "settings.json")

# name -> (env var, kind, code-default constant name). `kind` drives coercion + the Admin control.
# How much of a repo's conventions digest fits ONE judging prompt. Measured on this repo at
# the old 2_000: 20 of 224 rules reached the judge, and it failed a compliant result 4 times
# in 5 citing whatever ranked top instead of the violation actually present; at 20_000 the
# whole corpus fits and the judge was right 10 times out of 10 (`ConventionsDigestBudgetTests`).
# Sized for the corpus, NOT for the model: the judge tier here serves a 1M-token window, so
# this is well under a percent of it. Lower it for a genuinely small-context local judge —
# `select_rules` still ranks, so a smaller budget loses the least relevant rules first.
CONVENTIONS_DIGEST_CHARS = 24_000

# Characters of imported Knowledge one fresh run is handed (`knowledge.context_block`). A matched
# doc that fits goes in whole, else its matching passages — so this is "the largest doc a run can
# read end to end". 1500 (the old literal) cut a 20k-char list to two fragments.
KNOWLEDGE_INJECT_CHARS = 24_000

_SETTING_SPECS = {
    "local_fallback":     ("OTTO_LOCAL_FALLBACK", "bool", "LOCAL_FALLBACK"),
    "max_attempts":       ("OTTO_MAX_ATTEMPTS", "int", "MAX_VERIFY_ATTEMPTS"),
    "plan_mode":          ("OTTO_PLAN_MODE", "choice:off,opt-in,auto-local", "PLAN_MODE"),
    "supervise":          ("OTTO_SUPERVISE", "bool", "SUPERVISE"),
    "supervise_mode":     ("OTTO_SUPERVISE_MODE", "choice:shadow,enforce", "SUPERVISE_MODE"),
    "budget_soft_tokens": ("OTTO_BUDGET_SOFT_TOKENS", "int", "BUDGET_SOFT_TOKENS"),
    "budget_hard_tokens": ("OTTO_BUDGET_HARD_TOKENS", "int", "BUDGET_HARD_TOKENS"),
    "budget_soft_usd":    ("OTTO_BUDGET_SOFT_USD", "float", "BUDGET_SOFT_USD"),
    "budget_hard_usd":    ("OTTO_BUDGET_HARD_USD", "float", "BUDGET_HARD_USD"),
    "max_qa_rounds":      ("OTTO_MAX_QA_ROUNDS", "int", "MAX_QA_ROUNDS"),
    "max_review_rounds":  ("OTTO_MAX_REVIEW_ROUNDS", "int", "MAX_REVIEW_ROUNDS"),
    "max_plan_revisions": ("OTTO_MAX_PLAN_REVISIONS", "int", "MAX_PLAN_REVISIONS"),
    "gate_timeout_h":     ("OTTO_GATE_TIMEOUT_H", "float", "GATE_TIMEOUT_H"),
    "plan_comment":       ("OTTO_PLAN_COMMENT", "bool", "PLAN_COMMENT"),
    "board_retention_h":  ("OTTO_BOARD_RETENTION_H", "float", "BOARD_RETENTION_H"),
    "memory_gc_every_h":  ("OTTO_MEMORY_GC_EVERY_H", "float", "MEMORY_GC_EVERY_H"),
    "memory_gc_mode":     ("OTTO_MEMORY_GC_MODE", "choice:evict,review", "MEMORY_GC_MODE"),
    "memory_gc_batch_size": ("OTTO_MEMORY_GC_BATCH_SIZE", "int", "MEMORY_GC_BATCH_SIZE"),
    "memory_gc_max_verify": ("OTTO_MEMORY_GC_MAX_VERIFY", "int", "MEMORY_GC_MAX_VERIFY"),
    "judge_confirmations": ("OTTO_JUDGE_CONFIRMATIONS", "int", "JUDGE_CONFIRMATIONS"),
    "judge_tools":         ("OTTO_JUDGE_TOOLS", "choice:on,off", "JUDGE_TOOLS_MODE"),
    "route_confirmations": ("OTTO_ROUTE_CONFIRMATIONS", "int", "ROUTE_CONFIRMATIONS"),
    "max_harness_retries": ("OTTO_MAX_HARNESS_RETRIES", "int", "MAX_HARNESS_RETRIES"),
    "max_supervisor_kills": ("OTTO_MAX_SUPERVISOR_KILLS", "int", "MAX_SUPERVISOR_KILLS"),
    "supervise_steer":    ("OTTO_SUPERVISE_STEER", "choice:off,shadow,enforce", "SUPERVISE_STEER"),
    "max_supervisor_steers": ("OTTO_MAX_SUPERVISOR_STEERS", "int", "MAX_SUPERVISOR_STEERS"),
    "cap_local_latch_fails": ("OTTO_CAP_LOCAL_LATCH_FAILS", "int", "CAP_LOCAL_LATCH_FAILS"),
    "cap_local_latch_ttl_s": ("OTTO_CAP_LOCAL_LATCH_TTL_S", "float", "CAP_LOCAL_LATCH_TTL_S"),
    "effort":             ("OTTO_EFFORT", "choice:default,low,medium,high,xhigh,max", "EFFORT"),
    "thinking_display":   ("OTTO_THINKING_DISPLAY", "choice:summarized,off", "THINKING_DISPLAY"),
    "web_frontman":       ("OTTO_WEB_FRONTMAN", "bool", "WEB_FRONTMAN"),
    "conventions_digest_chars": ("OTTO_CONVENTIONS_DIGEST_CHARS", "int",
                                 "CONVENTIONS_DIGEST_CHARS"),
    "knowledge_inject_chars": ("OTTO_KNOWLEDGE_INJECT_CHARS", "int", "KNOWLEDGE_INJECT_CHARS"),
    "attachment_max_mb":  ("OTTO_ATTACHMENT_MAX_MB", "int", "ATTACHMENT_MAX_MB"),
    "attachment_max_count": ("OTTO_ATTACHMENT_MAX_COUNT", "int", "ATTACHMENT_MAX_COUNT"),
    "quiet_start_h":      ("OTTO_QUIET_START_H", "int", "QUIET_START_H"),
    "quiet_end_h":        ("OTTO_QUIET_END_H", "int", "QUIET_END_H"),
    "digest_hour":        ("OTTO_DIGEST_HOUR", "int", "DIGEST_HOUR"),
    "digest_summarize":   ("OTTO_DIGEST_SUMMARIZE", "bool", "DIGEST_SUMMARIZE"),
}

_TRUTHY_OFF = ("0", "false", "no", "off")
_store_memo = {"stamp": None, "data": {}}


def _coerce(kind, value):
    """Coerce a stored/posted value to the setting's type. Returns None when unusable, so a
    corrupt store entry degrades to the code default instead of crashing every run."""
    try:
        if kind == "bool":
            return str(value).strip().lower() not in _TRUTHY_OFF if not isinstance(value, bool) else value
        if kind == "int":
            return int(value)
        if kind == "float":
            return float(value)
        if kind.startswith("choice:"):
            v = str(value).strip().lower()
            return v if v in kind.split(":", 1)[1].split(",") else None
    except (TypeError, ValueError):
        return None
    return None


def _settings_store():
    """The raw store dict, memoized on the file's mtime+size. setting() is called per gateway call
    and per attempt, so this must not stat-and-parse JSON on every read; an mtime memo keeps a UI
    edit visible within one filesystem timestamp without the parse cost."""
    path = _settings_path()
    try:
        st = os.stat(path)
        stamp = (st.st_mtime_ns, st.st_size, path)
    except OSError:
        _store_memo.update(stamp=None, data={})
        return {}
    if _store_memo["stamp"] != stamp:
        import storage
        data = storage.read_json(path, {})
        _store_memo.update(stamp=stamp, data=data if isinstance(data, dict) else {})
    return _store_memo["data"]


def setting(name, store=None):
    """Resolve one runtime setting: env > store > code default (the legacy module constant).
    `store` resolves against a given store dict instead of the file — for a check that must run
    inside save_settings' own file lock."""
    env_var, kind, const = _SETTING_SPECS[name]
    raw = os.environ.get(env_var)
    if raw is not None and raw != "":
        val = _coerce(kind, raw)
        if val is not None:
            return val
    store = _settings_store() if store is None else store
    if name in store:
        val = _coerce(kind, store[name])
        if val is not None:
            return val
    return globals()[const]


def settings_all(store=None):
    """Every setting resolved, plus where the value came from — Admin renders an env-pinned knob as
    locked rather than offering a control whose clicks would be silently overridden. `store`: as
    for setting()."""
    st = _settings_store() if store is None else store
    out = {}
    for name, (env_var, kind, const) in _SETTING_SPECS.items():
        # Pinned only by a value setting() would actually USE: an env value that fails to coerce
        # is ignored there, so reporting it pinned would lock a knob the store still controls.
        raw = os.environ.get(env_var)
        pinned = raw not in (None, "") and _coerce(kind, raw) is not None
        out[name] = {"value": setting(name, st), "kind": kind, "env": env_var,
                     "env_pinned": pinned, "default": globals()[const],
                     "stored": name in st}
    return out


def save_settings(updates):
    """Merge UI edits into the store (validated + coerced; unknown keys and unusable values are
    dropped). A value equal to the code default is REMOVED rather than stored, so the store stays a
    diff against the defaults and a later default change isn't silently pinned. Returns the
    resolved settings_all().

    `updates` may be a callable `(store) -> {name: value}`, run INSIDE the store's file lock: a
    caller that must check the current store and write as one step (onboarding.apply) raises from
    it to abort, and no writer in any process can land between its check and its write."""
    import storage

    def _clean(updates):
        out = {}
        for name, raw in (updates or {}).items():
            if name not in _SETTING_SPECS:
                continue
            val = _coerce(_SETTING_SPECS[name][1], raw)
            if val is not None:
                out[name] = val
        return out

    def _mut(d):
        if not isinstance(d, dict):
            d = {}
        clean = _clean(updates(dict(d)) if callable(updates) else updates)
        before = dict(d)
        for name, val in clean.items():
            if val == globals()[_SETTING_SPECS[name][2]]:
                d.pop(name, None)
            else:
                d[name] = val
        return d if d != before else storage.UNCHANGED   # a no-op save rewrites nothing
    storage.mutate_json(_settings_path(), _mut, default={})
    _store_memo["stamp"] = None      # force a re-read in THIS process
    return settings_all()


def settings_snapshot():
    """One flat {name: value} snapshot of every setting — what OttoWorkflow records in history at
    run start so its deterministic code can branch on stable values."""
    return {name: setting(name) for name in _SETTING_SPECS}


# --- secret resolution (issue: vault-backed secrets) ----------------------------------
#
# Otto's secrets live in plaintext `.env` by default. A password-manager user wants them to stay
# in the manager, so `secret()` adds ONE optional layer: env (which already includes `.env`,
# exported by run.sh) -> the OTTO_SECRET_COMMAND helper -> unset. Nothing about the default path
# changes: with no helper configured, this is `os.environ.get` plus a dict lookup.
#
# The helper is env-ONLY and deliberately not in _SETTING_SPECS: the API is unauthenticated by
# design (issue #123), so a shell command settable over HTTP would leave _csrf_ok as the only
# thing between a page the user visits and arbitrary code execution as them.
#
# Resolution is MEMOIZED, including failures, so a poll loop can call this per iteration without
# re-spawning the helper. Rotating a secret therefore needs a restart — the same as today, where
# every consumer reads its env var into a module constant at import.
SECRET_COMMAND = os.environ.get("OTTO_SECRET_COMMAND", "")
# Hard ceiling on the helper. A vault whose agent is locked PROMPTS, which without a timeout hangs
# the import that resolved the secret — i.e. the whole worker, silently, at startup.
SECRET_TIMEOUT_S = float(os.environ.get("OTTO_SECRET_TIMEOUT_S", "3"))
_SECRET_MAX_BYTES = 1 << 20
# What may be handed to the helper as {name}. The `api_key_env` field accepts a literal key pasted
# where a var name belongs (gateway.api_key), and a literal must never reach the helper's argv,
# where the process table would carry it.
_SECRET_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_secret_memo = {}


def _secret_from_helper(name):
    """Run OTTO_SECRET_COMMAND for `name`; "" on any failure. Never raises, and never logs the
    helper's output or stderr — either can be the secret itself."""
    cmd = SECRET_COMMAND.strip()
    if not cmd or not _SECRET_NAME_RE.match(name or ""):
        return ""
    try:
        argv = shlex.split(cmd)
    except ValueError:
        return ""
    if not argv:
        return ""
    # `{name}` anywhere in the command is substituted; a command without it gets the name appended,
    # so `pass show otto/{name}` and `my-helper` both work.
    argv = [a.replace("{name}", name) for a in argv] if any("{name}" in a for a in argv) \
        else argv + [name]
    try:
        r = subprocess.run(argv, capture_output=True, timeout=SECRET_TIMEOUT_S)
    except Exception:  # noqa: BLE001 — ENOENT, timeout, permission: all "unset", never fatal
        return ""
    if r.returncode != 0:
        return ""
    out = (r.stdout or b"")[:_SECRET_MAX_BYTES]
    # First line only: `pass show` prints the secret on line 1 and metadata below it.
    return out.decode("utf-8", "replace").split("\n", 1)[0].strip()


def is_secret_ref(value):
    """True when `value` is an INDIRECTION (an env var name / helper key) rather than a
    credential itself. The same shape test `_secret_from_helper` gates its argv on, exposed
    because the fields accepting either — `api_key_env`, an endpoint's header values — need to
    tell a name apart from a pasted literal before putting one on a screen (gateway.mask_value)."""
    return bool(_SECRET_NAME_RE.match(value or ""))


def secret(name, default=""):
    """One secret, resolved env -> OTTO_SECRET_COMMAND -> `default`."""
    val = os.environ.get(name)
    if val:
        return val
    if name not in _secret_memo:
        _secret_memo[name] = _secret_from_helper(name)
    return _secret_memo[name] or default


def secret_reset():
    """Drop the memo and re-read OTTO_SECRET_COMMAND from the environment. For tests and for
    doctor/setup, which change the helper in-process and must not see a stale resolution."""
    global SECRET_COMMAND, SECRET_TIMEOUT_S
    SECRET_COMMAND = os.environ.get("OTTO_SECRET_COMMAND", "")
    SECRET_TIMEOUT_S = float(os.environ.get("OTTO_SECRET_TIMEOUT_S", "3"))
    _secret_memo.clear()


# Every secret Otto resolves, for doctor/setup to report on. `label` is what the gap reads as to a
# human; the module constant each one lands in is named so a reader can find the consumer.
SECRET_SPECS = {
    "OTTO_EVENT_SECRET":     "event/webhook ingress HMAC key (events.SECRET)",
    "OTTO_SLACK_USER_TOKEN": "Slack user token, xoxp-… (slack.USER_TOKEN)",
    "OTTO_SLACK_BOT_TOKEN":  "Slack bot token, xoxb-… (slack.BOT_TOKEN)",
    "OTTO_SLACK_APP_TOKEN":  "Slack app-level token, xapp-… (slack_socket.APP_TOKEN)",
    "OTTO_NTFY_TOPIC":       "ntfy push topic (config.NTFY_TOPIC)",
    "ANTHROPIC_API_KEY":     "cloud model-list discovery only (gateway._discover_claude)",
}


def secret_status():
    """Where each known secret came from — for `GET /api/doctor` and Admin. Reports PRESENCE and
    SOURCE only; a value never leaves this function.
      The command is echoed because a helper that resolves nothing is unfixable without seeing it,
    but it is scrubbed first: a `gpg --passphrase … ` or `--token …` helper puts a credential in
    the config string itself, and this lands in the Admin DOM and in doctor output."""
    import privacy
    out = {"command": privacy.redact(SECRET_COMMAND), "timeout_s": SECRET_TIMEOUT_S, "secrets": {}}
    for name, label in SECRET_SPECS.items():
        if os.environ.get(name):
            src = "env"
        elif secret(name):
            src = "command"
        else:
            src = "unset"
        out["secrets"][name] = {"label": label, "source": src, "set": src != "unset"}
    return out


DATA_DIR = os.path.join(_HERE, "data")

# Where a run with no repo of its own starts. Outside the checkout, whose files are the live service.
# Not configurable: `file_safety.scratch_dir` deletes agent config it finds there.
SCRATCH_DIR = os.path.expanduser("~/.otto/scratch")


def mcp_config_path(name):
    """A resolved `--mcp-config` payload. Under its own DIRECTORY so a kernel mask holds: a file
    mask detaches when a peer run atomically replaces the file (#225)."""
    return os.path.join(DATA_DIR, ".mcp", f"{name}.json")

# The ONE SQLite database the JSON stores are migrating into (issue #103) — audit + chats today,
# more stores per later phases. Modules keep their own module-level alias (engine._DB,
# chats._DB) defaulting from here, since that's the seam the tests monkeypatch to a temp file.
DB_PATH = os.path.join(DATA_DIR, "otto.db")

# LLM supervisor (issue #143), SHADOW mode: on a bounded cadence, a cheap "supervise"-tier
# call reads the live execution stream and records whether it WOULD have retried the attempt
# — it never touches the run. A checkpoint fires only after SUPERVISOR_EVERY_S seconds AND
# SUPERVISOR_MIN_EVENTS new activity events since the last one, so short runs never
# checkpoint at all (zero cost); MAX_CHECKS bounds a marathon attempt.
SUPERVISE = os.environ.get("OTTO_SUPERVISE", "1").lower() not in ("0", "false", "no", "off")
SUPERVISOR_EVERY_S = float(os.environ.get("OTTO_SUPERVISOR_EVERY_S", "120"))
SUPERVISOR_MIN_EVENTS = int(os.environ.get("OTTO_SUPERVISOR_MIN_EVENTS", "4"))
SUPERVISOR_MAX_CHECKS = int(os.environ.get("OTTO_SUPERVISOR_MAX_CHECKS", "10"))
SUPERVISOR_CONTEXT_CHARS = int(os.environ.get("OTTO_SUPERVISOR_CONTEXT_CHARS", "6000"))

# How many times the supervisor may kill an attempt WITHIN one run. Measured over every enforce
# kill in the trail: runs with 1 kill passed 9/17, with 2 kills 2/7, with 3 kills 0/6 — and a
# 2nd-or-later kill was followed by a pass in 2 of 13 runs. The first kill carries information
# (a critique the next rung has not seen); a second one is the supervisor disagreeing with a
# retry it already steered, and it buys a rescue rate well under the 49% a plain judge-failed
# attempt gets by being allowed to FINISH. 0 makes enforce mode observe-only.
MAX_SUPERVISOR_KILLS = int(os.environ.get("OTTO_MAX_SUPERVISOR_KILLS", "1"))

# Mid-run STEERING (supervisor.Steer): instead of killing an off-course attempt, deliver the
# supervisor's correction INTO the live session and let the agent adjust — no rung spent, no
# context lost. Three states, and the ladder up between them is deliberate:
#   off     — the supervisor is never offered the verdict, so behaviour is byte-identical to
#             before this existed. The default: a steer is the first thing in Otto that puts
#             judge-authored text into a running agent's context, and the judge in question has
#             a measured false-positive habit (see supervisor._prompt's cwd_note).
#   shadow  — STEER is offered and every verdict is recorded, but nothing is delivered. This is
#             the false-steer-rate dataset, exactly as SHADOW earned the kill switch its arming.
#   enforce — steers are delivered.
# Not derived from SUPERVISE_MODE: killing and steering are different powers with different
# blast radii, and an operator collecting steer data should not have to arm kills to do it.
SUPERVISE_STEER = os.environ.get("OTTO_SUPERVISE_STEER", "off").strip().lower()

# How many steers ONE attempt may receive. Unlike MAX_SUPERVISOR_KILLS this is per-attempt, not
# per-run: a steer does not end the attempt, so the run-level ceiling it needs is "how far may
# this judge rewrite the task", and each delivery is another sentence of supervisor-authored
# instruction sitting in the agent's context permanently. 0 withdraws the option entirely rather
# than offering it and refusing to deliver: a judge told about a verdict that cannot be acted on
# spends its one line on a no-op instead of on the CONTINUE/RETRY choice that still means
# something, so enforce-with-0 behaves exactly like `off`.
MAX_SUPERVISOR_STEERS = int(os.environ.get("OTTO_MAX_SUPERVISOR_STEERS", "2"))

# How a delivered steer is framed to the agent. Three jobs, all load-bearing: say WHO is
# interrupting (an unattributed imperative reads as the user changing their mind, and the agent
# then treats it as the task rather than a correction to it); keep the work already done, since
# preserving it is the entire reason to steer instead of kill; and require the final report to
# say it was redirected — the same honesty rule `_approved_plan_note` puts on a plan departure,
# and the only way a reader of the result ever learns a judge amended the task mid-run.
STEER_MESSAGE = (
    "[Otto run supervisor] A supervisor watching this run mid-flight thinks it is going off "
    "course, and has sent this correction: {instruction}\n"
    "Adjust from here. Keep whatever you have already done that is still valid — you are being "
    "redirected, not restarted. If this contradicts the task as you understood it, follow this "
    "correction and say so in your final report; state plainly in that report that you were "
    "redirected mid-run and what changed as a result.")

# The per-capability local latch (gateway.record_cap_local). A (capability, model) pairing that
# fails verification this many times IN A ROW stops being offered the local backend, until the
# TTL expires and hands it one probationary attempt. Both calibrated against the audit trail
# 2026-07-06..2026-08-25 rather than picked: at 3, the latch fires on every pairing that never
# recovered (sre-secretary/DeepSeek went 0-for-9) and spares the ones whose failures interleave
# with real passes (board-status, sre-pm/qwen3.6). 0 disables the latch entirely.
CAP_LOCAL_LATCH_FAILS = int(os.environ.get("OTTO_CAP_LOCAL_LATCH_FAILS", "3"))
# 24h. Long enough that a bad pairing stops costing an attempt every run, short enough that a
# swapped server or an edited capability gets re-tested without anyone remembering to clear it.
CAP_LOCAL_LATCH_TTL_S = float(os.environ.get("OTTO_CAP_LOCAL_LATCH_TTL_S", str(24 * 3600)))

# Execution transcripts (issue #89): every `claude -p` execution attempt streams its full
# exchange (tool calls included) to data/transcripts/<wid>-a<attempt>.jsonl — the source for
# the run-detail view and live chat progress. Swept opportunistically after this TTL.
TRANSCRIPT_TTL_H = float(os.environ.get("OTTO_TRANSCRIPT_TTL_H", "168"))

# Chat attachments (`attachments.py`, #161): per-file size, per-message count, and how long an
# upload outlives the message that carried it.
ATTACHMENT_MAX_MB = int(os.environ.get("OTTO_ATTACHMENT_MAX_MB", "20"))
ATTACHMENT_MAX_COUNT = int(os.environ.get("OTTO_ATTACHMENT_MAX_COUNT", "10"))
ATTACHMENT_TTL_H = float(os.environ.get("OTTO_ATTACHMENT_TTL_H", "168"))

# The tier-call ledger (`ledger.py`, issue #130) is telemetry, not the trail: swept after this TTL.
# 30 days, not 7: `insights.report` compares a window with the one before it, and a 7-day TTL
# deleted the routing/judge decisions before any weekly comparison could read them. Rows are a
# decision string and a few numbers — never prompt or reply text.
TIER_LEDGER_TTL_H = float(os.environ.get("OTTO_TIER_LEDGER_TTL_H", "720"))

# The durable trace log (issue #128): `ui.trace` is the richest debug stream Otto produces —
# routing decisions, wall reasons, non-reproduced adverse verdicts, supervisor verdicts, local
# latches — and it went to stdout, which `run.sh` sent to a file it TRUNCATED on every start.
# The repo's own discipline is to restart the worker after touching any module it imports, so
# the documented workflow destroyed the evidence on every iteration. Same TTL as transcripts,
# and the same reason: it is forensic material, not a permanent record. 0 on either disables.
TRACE_LOG_TTL_H = float(os.environ.get("OTTO_TRACE_LOG_TTL_H", "168"))
# Rolled at this size as well as at the day boundary — a service that is never restarted would
# otherwise write one file forever, and the TTL sweep cannot reap the file still being appended.
TRACE_LOG_MAX_BYTES = int(os.environ.get("OTTO_TRACE_LOG_MAX_BYTES", str(8 * 1024 * 1024)))

# Push notifications (issue #92): when OTTO_NTFY_TOPIC is set, the human-blocking
# transitions (awaiting approval, awaiting clarification, terminal needs-human) push to
# ntfy.sh — or a self-hosted server via OTTO_NTFY_URL. Unset = feature off. The topic name
# is effectively a secret (anyone who knows it can read/post): pick something unguessable.
# OTTO_CLICK_URL is where tapping the notification lands (the Otto UI; a cloudflared
# tunnel URL once issue #41 is set up).
NTFY_TOPIC = secret("OTTO_NTFY_TOPIC")
NTFY_URL = os.environ.get("OTTO_NTFY_URL", "https://ntfy.sh")
# Opt-in completion pushes: also notify when a run finishes CLEANLY (lower priority). Off by
# default — the human-blocking pushes above are the load-bearing ones; a busy interactive
# session would otherwise ping on every finished turn.
NTFY_ON_COMPLETE = os.environ.get("OTTO_NTFY_ON_COMPLETE", "").lower() in ("1", "true", "yes", "on")
# Quiet hours + digest (digest.py): whole local hours, -1 = off. A push a live run
# is blocked behind (approval, question) always rings.
QUIET_START_H = int(os.environ.get("OTTO_QUIET_START_H", "-1"))
QUIET_END_H = int(os.environ.get("OTTO_QUIET_END_H", "-1"))
DIGEST_HOUR = int(os.environ.get("OTTO_DIGEST_HOUR", "-1"))
# Lead the digest push with a short model-written brief of its titles (the `triage` tier).
DIGEST_SUMMARIZE = os.environ.get("OTTO_DIGEST_SUMMARIZE", "").lower() in ("1", "true", "yes", "on")
# How often the digest schedule checks whether held pushes are due. 0 = off (nothing is held).
DIGEST_TICK_S = int(os.environ.get("OTTO_DIGEST_TICK_S", "900"))
# A push is the ONE thing Otto sends to a third party it does not control, and the topic name is
# the only thing standing between it and anyone who guesses it (ntfy caches messages server-side,
# so "nobody was subscribed at the time" is no protection either). So a push carries WHAT happened
# and WHERE to look — capability, risk, repo, source, run id — and never the request, ticket or
# message text: the run id plus a tap on OTTO_CLICK_URL gets the owner to the full content in the
# local UI, which is where private content belongs. OTTO_NTFY_DETAIL=1 adds a redacted request
# preview back for a self-hosted, access-controlled ntfy server. Credential-shaped strings are
# scrubbed (privacy.redact) either way — that is a floor, not the control.
NTFY_DETAIL = os.environ.get("OTTO_NTFY_DETAIL", "").lower() in ("1", "true", "yes", "on")
# How much of the request preview survives when OTTO_NTFY_DETAIL is on (ntfy's own body cap is
# larger; this is a privacy bound, not a transport one).
NTFY_DETAIL_CHARS = int(os.environ.get("OTTO_NTFY_DETAIL_CHARS", "300"))
# Where tapping a push lands. `delivery.notify` appends `#run=<wid>` so the tap opens the run
# it is about, not the home tab — the notification's whole job is to get the owner to the run,
# and a landing page with no run on it makes the reader hunt for it. The localhost default is a
# DEAD LINK on the phone the push went to: set OTTO_CLICK_URL to the tunnel (issue #41).
CLICK_URL = os.environ.get("OTTO_CLICK_URL",
                           f"http://localhost:{os.environ.get('PORT', '8765')}")
# Approve/Deny buttons on the approval push (ntfy `actions`). OFF by default and deliberately
# so: the button URL carries a single-use token that rides on the third-party broker, so it is
# exactly as private as the topic name — and it is useless anyway until OTTO_CLICK_URL is
# reachable from the phone. On, it turns a 24h blocking gate into one tap.
NTFY_ACTIONS = os.environ.get("OTTO_NTFY_ACTIONS", "").lower() in ("1", "true", "yes", "on")
# How long an action token stays redeemable. Defaults to the gate's own deadline — a token that
# outlives the gate it belongs to can only ever resolve to "that run is gone".
NTFY_ACTION_TTL_S = int(os.environ.get("OTTO_NTFY_ACTION_TTL_S", "86400"))
# Drop a push identical to one sent within this window. Its ONLY job is swallowing a duplicate
# from an activity retry (seconds apart), so keep it SHORT: a re-previewed plan pushes the same
# title for the same run again, minutes later, and that second push is real.
NTFY_DEDUPE_S = int(os.environ.get("OTTO_NTFY_DEDUPE_S", "120"))

# Local (OpenAI-compatible) model calls (issue #90): completion timeout — cheap-tier
# completions, not executions, so fail reasonably fast — and how long to skip a local model
# after a failure (going straight to the Claude fallback), so a dead endpoint doesn't add
# dead air to EVERY routing/clarify/verify call. The token cap must leave a REASONING model
# room to think AND still emit its answer: at the old 300-token cap, gemma-4 spent the whole
# budget in its `reasoning` field and every verify verdict came back empty (= parsed as FAIL).
LOCAL_TIMEOUT_S = float(os.environ.get("OTTO_LOCAL_TIMEOUT_S", "60"))
LOCAL_SKIP_S = float(os.environ.get("OTTO_LOCAL_SKIP_S", "120"))
LOCAL_COMPLETE_MAX_TOKENS = int(os.environ.get("OTTO_LOCAL_COMPLETE_MAX_TOKENS", "2000"))

# Supervisor mode (issue #143): "enforce" KILLS a clearly off-course attempt mid-run and folds
# the supervisor's critique into the next verify-ladder attempt (sharing MAX_VERIFY_ATTEMPTS —
# a kill can never loop beyond the ladder's own budget); "shadow" only records what it would
# have done. Enforce became the default after 31 shadow-supervised attempts produced zero
# retry votes (no false-kill appetite from the judge, whose parser defaults CONTINUE anyway).
SUPERVISE_MODE = os.environ.get("OTTO_SUPERVISE_MODE", "enforce").strip().lower()

# Cheap-tier `claude -p` calls (routing/clarify/verify/…): bounded well inside the Temporal
# activity's 180s so a stalled CLI (rate-limit wait) dies fast and the in-process fallback
# still gets a shot — instead of the whole activity timing out and re-running (3 lost minutes).
CLAUDE_TIER_TIMEOUT_S = float(os.environ.get("OTTO_CLAUDE_TIER_TIMEOUT_S", "120"))

# EXECUTION watchdog for run_attempt (both backends — LOCAL_RUN_TIMEOUT_S below defaults to
# it). Must stay under run_capability's start_to_close_timeout (workflows.py) with headroom
# for activity overhead. Raised from 1100s once the execution activities started heartbeating:
# at 1100s, seven attempts across haiku, sonnet and opus died mid-task on this watchdog with
# 63-435 turns spent, and the ladder could only retry the whole attempt from scratch.
EXEC_TIMEOUT_S = float(os.environ.get("OTTO_EXEC_TIMEOUT_S", "2300"))

# How often a long blocking activity beats (activities._heartbeating). The point is not
# progress reporting: it is how fast Temporal learns the WORKER died. Without it, a killed
# worker is only noticed at start_to_close, so the ceiling above cannot be raised without
# making every restart stall a run for that whole window. Must stay well under the
# heartbeat_timeout the call sites declare (workflows.py).
HEARTBEAT_EVERY_S = float(os.environ.get("OTTO_HEARTBEAT_EVERY_S", "30"))

# Local EXECUTION (issue #42 + the local runtime): a real completion, not a ≤300-token
# cheap-tier call — allow a longer generation and a slower first token (cold local models).
LOCAL_EXEC_TIMEOUT_S = float(os.environ.get("OTTO_LOCAL_EXEC_TIMEOUT_S", "300"))
# 8192 was sized for a model that answers; a REASONING model spends the budget thinking and can
# hit the ceiling with no final answer at all. `local_runtime` deliberately refuses to stitch a
# truncated reasoning stream (continuing one just accretes chain-of-thought — web-ccbb5378), so
# that attempt dies outright: measured on `web-a056884d`, deepseek-v4-flash burned 75k output
# tokens and returned "reasoning but no final answer". Raising this is self-limiting — an
# over-long prompt+budget comes back as a 400 that `run_json` prunes and then HALVES max_tokens
# for, so a tight context still converges instead of failing.
LOCAL_EXEC_MAX_TOKENS = int(os.environ.get("OTTO_LOCAL_EXEC_MAX_TOKENS", "32768"))
# Whole-RUN wall clock for local_runtime.run_json — the local mirror of EXEC_TIMEOUT_S, and
# sized to it for the same reason: both backends run inside the same 20min run_capability
# activity, so there is no reason the local one should stop 200s earlier. It used to be a bare
# `timeout=900` default that engine.run_attempt never overrode, invisible to every env knob.
LOCAL_RUN_TIMEOUT_S = float(os.environ.get("OTTO_LOCAL_RUN_TIMEOUT_S", str(EXEC_TIMEOUT_S)))
# Wall clock for ONE plan-preview pass (plans.plan_preview, both backends). Raised from 600s
# after a real ticket (ci#66) timed out at the old ceiling with nothing to show for it. Named
# here rather than left as a literal in plans.py because workflows._PLAN_CEILING has to cover
# TWO of these (a walled local preview re-previews on Claude inside the same activity) plus the
# critique call after them, and a literal at the call site is invisible to that guard.
PLAN_TIMEOUT_S = float(os.environ.get("OTTO_PLAN_TIMEOUT_S", "900"))
# Local agent runtime (local_runtime.py — full tool-driving execution on a non-Claude model,
# local vLLM or a remote OpenAI-compatible API like DeepSeek alike): per-run turn budget
# (model call + tool round = one turn) and per-tool-call timeout.
#   Sized from the retained local transcripts, not guessed: median 23 turns used, p90 30, max 30,
#   with 4 of 13 runs dying EXACTLY at the old cap of 30 — a distribution piling up against the
#   ceiling is censored, not comfortable. A smaller model does less per turn than Claude does, so
#   the one backend Otto caps at all was the one that needed the most room. `claude -p` has no
#   Otto-side turn cap for comparison; this stays bounded only to stop a model looping forever.
#   This is a global fallback, not a per-model measurement — a pool entry with its own
#   `max_turns` (data/models.json) overrides it, since "non-Claude" spans everything from a
#   small local vLLM model to a frontier remote API and one number doesn't fit both.
LOCAL_RUNTIME_MAX_TURNS = int(os.environ.get("OTTO_LOCAL_RUNTIME_MAX_TURNS", "60"))
# Share of the turn budget (or of the wall clock) after which a local run is told to stop and
# report. Hitting the cap returns an error and nothing found, so a run near it must deliver.
LOCAL_WRAP_UP_AT = float(os.environ.get("OTTO_LOCAL_WRAP_UP_AT", "0.75"))
# The wrap-up is a REQUEST, and a local model ignores it: four fix rounds kept calling tools for
# 10-16 turns after it (one `sleep 115` at a time) until the wall clock threw the work away as
# "(timed out)". So it is ENFORCED: this many turns after the wrap-up, or once the clock
# passes LOCAL_FORCE_REPORT_AT, every later turn is offered no tools and must answer.
LOCAL_WRAP_UP_GRACE_TURNS = int(os.environ.get("OTTO_LOCAL_WRAP_UP_GRACE_TURNS", "3"))
# 0.8, not 0.9: a forced answer over a context of a million tokens or more can take minutes on a
# local model, and at 0.9 a review timed out inside it with every finding lost.
LOCAL_FORCE_REPORT_AT = float(os.environ.get("OTTO_LOCAL_FORCE_REPORT_AT", "0.8"))
WRAP_UP_MESSAGE = (
    "[Otto run budget] You have used {used} of this run's budget. Stop gathering now and "
    "write your final report from what you already have. Name anything you did not get to "
    "check as an open question; do not start new lines of investigation.")
# Consecutive already-seen (tool, args, result) calls before a local run's repeats are refused; 0
# disables. Over 502 saved runs, 4 fires on 70 of 275 local ones and on none of 227 Claude ones.
LOCAL_REPEAT_LIMIT = int(os.environ.get("OTTO_LOCAL_REPEAT_LIMIT", "4"))
REPEAT_REFUSAL = (
    "Error: not run (repeat {refused}). Your last {streak} calls returned output you already had, "
    "and you have already made this exact call: its result is above and has not changed. Use it. "
    "Move on to something you have not checked yet, or write your final report. If you are waiting "
    "for something to change, put a `sleep` in the command.")
# WebFetch failures in a row before a local run may only fetch addresses it was shown; 0 disables.
# One run guessed 35 dead addresses in a row, each its own model turn, until the supervisor's
# first look at 120s.
LOCAL_FETCH_FAIL_LIMIT = int(os.environ.get("OTTO_LOCAL_FETCH_FAIL_LIMIT", "5"))
GUESS_REFUSAL = (
    "Error: not fetched (guess {refused}). Your last {streak} page fetches failed, and this address "
    "is in nothing you have been shown, so it is a guess. Fetch a link from a page you have read, or "
    "a site's front page, or use another tool. Otherwise write your final report from what you have, "
    "and say what you could not reach.")
# Seconds a local run may keep waiting on one web page that answers the same each time; 0 disables.
# A clock, not a count: a service it restarted can be polled every few seconds and still be starting.
# One run spent most of its budget on `sleep 115; curl` of a page that was blocking it.
LOCAL_PAGE_WAIT_S = float(os.environ.get("OTTO_LOCAL_PAGE_WAIT_S", "300"))
PAGE_WAIT_REFUSAL = (
    "Error: not run (wait {refused}). You have been waiting on this page for {minutes} minutes and it "
    "has answered the same every time, so waiting longer is unlikely to help: the site may be blocking "
    "automated requests. Use another source, or write your final report from what you have and say you "
    "could not open this page. If you are waiting for something you started, check on that first.")
LOCAL_TOOL_TIMEOUT_S = float(os.environ.get("OTTO_LOCAL_TOOL_TIMEOUT_S", "120"))
# TRANSIENT-availability backoff for the local runtime: a 502/503/504 or a connection-level
# error means the server is momentarily loading/restarting/overloaded ("try again later"),
# NOT a model-quality failure — retrying immediately on the verify ladder just re-hits the
# same down server and dead-ends at needs-human. So the runtime backs off IN PLACE a few
# times (honouring Retry-After when present) before giving up. Stays LOCAL by design — no
# Claude fallback; a persistently-down server fails clean with an actionable reason.
LOCAL_RETRY_ATTEMPTS = int(os.environ.get("OTTO_LOCAL_RETRY_ATTEMPTS", "3"))
LOCAL_RETRY_BACKOFF_S = float(os.environ.get("OTTO_LOCAL_RETRY_BACKOFF_S", "2"))
LOCAL_RETRY_MAX_BACKOFF_S = float(os.environ.get("OTTO_LOCAL_RETRY_MAX_BACKOFF_S", "15"))

# MCP for the LOCAL backend (mcp_client.py). Startup is generous because a `npx`/`uvx` server
# cold-starts by downloading itself; a call is a normal API round-trip. `OTTO_LOCAL_MCP=0`
# turns the client off entirely — the runtime then behaves exactly as it did before it existed
# (built-in tools only), which is the escape hatch if a server misbehaves mid-incident.
LOCAL_MCP = os.environ.get("OTTO_LOCAL_MCP", "1") != "0"
LOCAL_MCP_STARTUP_S = float(os.environ.get("OTTO_LOCAL_MCP_STARTUP_S", "45"))
LOCAL_MCP_CALL_S = float(os.environ.get("OTTO_LOCAL_MCP_CALL_S", "60"))
# Tool-schema budget. MEASURED (2026-08-04, 6 real servers): 140 tools = ~31k tokens of
# schema, re-sent on EVERY turn of the loop — more per attempt than the failure the MCP client
# exists to fix, and fatal on a small context window. grafana alone is 73 tools / ~20k. So the
# offer is ranked against the request and trimmed; 25 tools lands around ~6k tokens, against
# ~1.5k for the seven built-ins. 0 disables the budget (offer everything the servers expose).
LOCAL_MCP_MAX_TOOLS = int(os.environ.get("OTTO_LOCAL_MCP_MAX_TOOLS", "25"))
# How many servers a cap with NO frontmatter `tools:` line may draw from (the general
# worker/assistant, stock/custom caps). Each one is a subprocess to cold-start, so this bounds
# latency where the declaration would otherwise have bounded it.
LOCAL_MCP_MAX_SERVERS = int(os.environ.get("OTTO_LOCAL_MCP_MAX_SERVERS", "3"))
# How long a server that failed to START is remembered as having no tools, so one broken
# server (aws-mcp on an expired SSO token) can't keep selection permanently in its cold-cache
# fallback — but a transiently-down one isn't written off forever either.
LOCAL_MCP_PROBE_TTL_S = float(os.environ.get("OTTO_LOCAL_MCP_PROBE_TTL_S", "3600"))


# The code defaults as a flat dict. Defined at the END of this module because the constants it
# reads are declared throughout it. Safe for deterministic workflow code to read at construction
# time precisely because it's a module constant that cannot change mid-run — it's only the stand-in
# until snapshot_settings() returns the real per-run snapshot.
SETTINGS_FALLBACK = {name: globals()[const] for name, (_e, _k, const) in _SETTING_SPECS.items()}
