---
paths:
  - "workflows.py"
  - "wf_*.py"
  - "worker.py"
  - "activities.py"
  - "judging.py"
  - "plans.py"
  - "conventions.py"
  - "supervisor.py"
  - "ladder.py"
  - "test_pipeline.py"
---
# Run pipeline — plan gate, ladder, verify, supervisor

`workflows.py`+`worker.py` (Temporal, the only path — #278). `OttoWorkflow` = `workflows.py` + the `wf_repo`/`wf_postpr`/`wf_swarm` mixins over `wf_runtime`, imported under `imports_passed_through`.

- **Never bare-index `self._settings`** — read every setting through `self._setting(name)`, which falls back to `config.SETTINGS_FALLBACK`. Same for `config.budget_exceeded(snapshot=)` (`test_core.SettingsSnapshotAccessTests`).
- **Every in-test Temporal `Worker` must register `snapshot_settings`** — or the workflow silently falls back to import-time defaults instead of the store (`ResidentRuleGuardTests`).
- **A test reads the pipeline through `test_support.workflow_src()`, never `workflows.py`** — the class is four files, so a guard pointed at one silently stops covering whatever moved into a mixin, and still passes (`PipelineSourceReaderTests`).
- **The ORDER of a run's activity commands is its replay contract** — reordering, adding or dropping one NondeterminismErrors every run in flight, and no restart fixes it. A recorded history in `regress/fixtures/` guards it (`WorkflowReplayCompatibilityTests`).
- **A snapshot missing a key poisons the run forever** — `self._settings` is a recorded activity result replayed verbatim, so a run in flight when a key was added KeyErrors on every replay. Only `temporal workflow terminate` + resubmit clears it.

- **Learning never holds the reply** — `distil_memory` runs in an ABANDONED `LearnWorkflow` child (`BrainstormRunTests`).
- **Independent pre-run calls OVERLAP** (router∥decomposer, write-intent∥clarify, repo baseline∥routing) — a clarification re-asks the guard, a human wait retakes the baseline (`PreRunOverlapTests`).

## Plan-first approval preview

A read-only plan (`--permission-mode plan`, scoped tools) before running. Skipped whenever `approval:"auto"`, and on a discussion turn (routing-capabilities.md).

- **Pre-authorization does not also require `unattended`** — "auto" is only ever set by a trusted opt-in path, so gating it anyway made "Run now" gate the same runbook its cron fire runs (`PreAuthorizedGateTests`).
- **A plan is enumerated in edit order but must be approved in deploy order.** `_PLAN_INSTRUCTION` wants: load-bearing unknown first, a precondition on any step changing existing callers, blast radius by name, mirrored config re-read, every AC, a closing "Risks & assumptions".
- **A guard's plan lists every door it must close before the first edit** — the three backends, five ingresses, both Slack identities, resume and retry; a guard landed one door per review round otherwise.
- **The plan preview runs from the LIVE checkout, before provisioning** — for an open-PR request it reads the DEFAULT branch. `plans._pr_branch_note` names it and points at `gh pr diff` (already in `PLAN_TOOLS`); the target resolves above the gate (`PlanBranchNoteTests`).
- **The preview writes its own transcript** (`claude_cli.plan_transcript_path`) — with nothing on disk the board's model chip (it resolves the model BY reading one) stayed blank (`PlanVisibilityTests`).
- **`engine.critique_plan`** judges the plan for what a competent plan *hides* (enforcement ahead of its precondition, collateral damage, no-op step, uncovered AC, no rollback). Advisory — every failure path returns `[]`. Told the planner had no live-system access.
- `server._wf_state`'s gate fields are a whitelist — a new `OttoWorkflow.status` field is invisible to the UI until named there (`GateStateForwardingTests`).
- **The approved plan is carried into execution and the judge** (`self._plan`→`_approved_plan_note`, `verify(approved_plan=)`) — else execution re-derives its approach and verify judges the raw request, so an approved ordering passes (`ApprovedPlanBindingTests`).
- No plan is bound for an unattended `auto` run or a resume, and a run departing from one must say so (`ApprovedPlanBindingTests`).
- A plan can prescribe work the executor cannot do (no `kubectl`/`aws-vault` in the worker env) — `_approved_plan_note` requires such a step be reported unverified, never claimed done. Count `tool_use` blocks; never trust the report.
- The plan must be the **last** thing said, by the planner ITSELF — an agent cap is inlined, never spawned (`_plan_invocation`, `PlanPreviewPermissionTests`).
- Preview timeout is 900s; `plan_capability`'s activity timeout stays well above it (17min).
- A failed pass yields no plan text, never its error sentinel; an empty plan at the gate shows an explicit note, not a bare card.
- **A parked gate TELLS THE ASKER** (`delivery.interim`, once per run) — the ntfy push goes to the OWNER, so the asker gets an ack then silence. Conversations only, and wrapped: a note must not kill a paid-for plan (`GateNoticeToTheAskerTests`).
- **The gate wait is BOUNDED** (`_gate_wait`, `gate_timeout_h`=24h, 0=off) — an ingress whose asker can't see the card parks forever. Expiry DECLINES: `gate_timeout` needs-human + a word to `reply_to`, never an approval (`GateDeadlineAndDenialIdentityTests`).
- **A decline is audited under the run's OWN wid** — `record_skip` minting a fresh one orphans the row from the preview the human declined, the chat and the board card.
- **"Request changes" (`revise_plan`)** folds free-text feedback into the request and re-previews, bounded by `max_plan_revisions` (3).
- **Only `replanning` says a revised plan is UP** — `plan_revisions` bumps before the re-preview runs, so a client polling it repaints the OLD plan and clears its note, making a re-plan read as dropped feedback (`PlanRevisionFeedbackTests`).

## Swarm / fan-out

`engine.decompose`+`plan_swarm` (`MAX_SWARM=5`): ≥2 `{cap,request}` fan out, each gating its writes. **Many repos: one part each, merge-ordered, from the LINKED issue** — one clone per run (`MultiRepoDecomposeTests`).
- **A sequential/conditional request never fans out** — `_sequential_request` beats the plan call, reads the asker's own words (never Slack's framing or a linked issue), and yields only to a LINKED per-repo split (`SequentialRequestGuardTests`).


## Plan-then-execute

`config.PLAN_MODE`, default off — dependency-ordered steps run by wave (`PLAN_MAX_PARALLEL=3`). One failed step replans the tail (`PLAN_MAX_REPLANS=2`); several → needs-human.

## Verify → retry → escalate

Attempt → judge (pass/fail + critique) → retry folding the critique in, up to `MAX_VERIFY_ATTEMPTS` (3); the final attempt escalates model. Resumed sessions skip verify.

- **Repo-conventions injection** (`conventions.py`) — the judge is a bare `gateway.complete` with no cwd, so it gets a digest of the target repo's CLAUDE.md; the executor gets it via `claude -p`'s cwd. Cached in `data/conventions.json`, keyed on mtime+size.
  - Conventions override the request: a faithfully-implemented rule violation is a FAIL.
  - **Ranked against the request, never truncated in document order** — first-that-fit makes the enforced subset a function of section order, so reordering CLAUDE.md swaps what the judge enforces (`ConventionsBudgetTests`).
  - `select_rules` states how many rules it dropped; a silent trim reads as "those were all the rules". The cache holds the FULL extraction, and `_CACHE_V` forces re-derivation.
  - **An operator instruction is not a convention rule** (`conventions._judgeable`) — the judge reads only the finished output, so "restart the worker" is satisfiable by no diff; held, it fails compliant work and steers the retry at nothing (`ConventionsNoiseTests`).
  - **`conventions._SOURCES` is the whole input set.** A rule in a file it doesn't list is invisible to every judge — extend it when adding a rules file, or enforcement silently drops.
- **A judge shown only `name (description[:160])` invents defects** — "no tool access", or a cap-mandated limit read as invented, whose critique widens the blast radius. `verify` adds the grant, `cap_contract_block` the rules (`JudgeCapContractTests`).
- **A cap over `_CAP_CONTRACT_CHARS` is RANKED per request, never truncated** — an over-budget cap silently makes the judge enforce a different subset of the contract on every run, so the stock reviewer is kept whole and trimmed to fit (`StockReviewCapContractTests`).
- **A post-shaped contract rule is judged against what was POSTED** (`verify(published_posts=)`), never the report, and is told the skills loaded (`skills_loaded=`): a skill posts through a plain tool, which reads as hand-written (`PublishedContentJudgeTests`).
- **A tool is in the grant only once it RETURNS** (`_grant_list`/`_refused_note`) — `READ_TOOLS` omits a cap's own `tools:` and inherited connectors, so a judge reading it as closed fails real connector work as fabricated (`JudgeToolGrantTests`).
- **A mere attempt is not a grant** — an ungranted connector refuses every call, so crediting the attempt turns a truthful "source blocked" into an invented excuse (`JudgeToolGrantTests`).
- **A LOCAL run's grant is what the local runtime implements** (`_grant_list(backend=)`) — the `claude -p` floor lists `WebSearch`, so a truthful "no web search" was FAILed as a lie and every retry hit the same wall (`JudgeToolGrantTests`).
- **An adverse judge verdict must REPRODUCE before it is acted on** (`judging.confirm_adverse`) — `claude -p` has no seed, so one sample is a coin flip; a PASS never re-samples (`JudgeConfirmationTests`).
  - **All FOUR judges route through it**, `judge_review`/`judge_qa` included — both were bare `gateway.complete`, and one FAILed a PR then PASSed the identical commit 21min later (`web-2bd1a194`). Non-pass is adverse: INCONCLUSIVE dead-ends a clean PR.
- **A criterion that exists only after merge is not QA's to prove** (`_TRANSCRIPT_JUDGES["qa"]`) — "passes in CI" read as unproven dead-ended a PR whose QA ran CI's own commands green; a check QA could run locally and didn't stays unproven (`QaUnobservableCriterionTests`).
- **Every model-bound excerpt is clipped WITH a marker, never a bare slice** — an unmarked cut manufactures the defect it is failed for. `_clipped` JUDGES, `_clipped_input` FEEDS work — opposite instructions (`StepInputTruncationTests`).
- **A failed run records its CAUSE, never `str(e)`** (`workflows._failure_detail`) — `str(ActivityError)` is a fixed string; the real error hangs off `.cause` (`FailureDetailTests`).
- **A bug in workflow code must FAIL the run, never the task** (`OttoWorkflow.run`) — a non-`FailureError` fails only the task, retried forever after the catch-all already declared the run dead; it sat Running holding its schedule's SKIP (`WorkflowUnattendedTests`).
- **An ABSENT verdict is not a failed one** (`workflows._verified_of`; the `verdict is not None` gate on verify_exhausted) — an unjudged turn has `passed` False, so needs-human and the `verified` badge call it a failure (`BrainstormRunTests`).
- **A completion push is UNATTENDED-only, tiered below the two that park a run** — an interactive run's answer is already on the reader's screen, so it trains the eye past the gate push (`WorkflowUnattendedTests`, `…does_not_push_on_completion`).
- **A supervisor kill and a harness death are not judgements** — both record `verified=False` so the ladder can steer; `verdict["source"]` marks who decided and `scorecard` counts judge verdicts only (`ScorecardTests`).
- **A failed attempt that already PUBLISHED is never retried** (`ladder.PUBLISHED_UNVERIFIED`) — a retry posts it twice (`PublishedAttemptTests`).
- **A harness death must not spend a ladder rung** — no judge read it, so burning one shortens the ladder and drags the escalation onto a timeout. It draws on `max_harness_retries`; a kill still spends one (`HarnessDeathLadderTests`).
- **Unattended dead-end rule** — with nobody present, a report whose bottom line is a question is a FAIL. `audience="slack"` *replaces* it (a question back is legitimate there), failing leaked scaffolding, wrong-audience replies and "check this yourself".

## LLM supervisor

`supervisor.py` — watches mid-attempt on a bounded cadence (`SUPERVISOR_EVERY_S`). SHADOW (default) or ENFORCE (kill+restart on RETRY, bounded by `MAX_VERIFY_ATTEMPTS`). Unparseable verdict → CONTINUE. Resumes are never supervised. `OTTO_SUPERVISE=0` disables.

- **The LADDER arms the kill switch** (`supervise_enforce`, `max_supervisor_kills`=1) — never on the final rung (nothing left for the critique to steer) and never past the budget; a 2nd kill rescues worse than letting the attempt finish (`SupervisorKillBudgetTests`).
- **A steer corrects a live attempt; a kill discards it** (`supervisor.Steer`, `supervise_steer`) — delivered into the running session, so no rung is spent. Not gated on `supervise_enforce`: the final rung is where it is worth most (`SteerLadderArmingTests`).
- **A steer must reach `verify(steers=)`** or the verifier fails the attempt for obeying the supervisor. The STEER verdict exists only where the prompt offered it, first line only, obeyed verbatim (`SteeredRunVerifyTests`, `SupervisorSteerTests`).
- **Streaming stdin changes `claude -p`'s exit contract** — it waits for another message after `result`, so the read loop must close stdin or a success reports `(timed out)` (`ClaudeSteerTests`).
- **The supervisor must see the verifier's critique** (`critique=` threaded through `run_attempt`→`supervisor.start`) or the two judges fight — a retry steered by "split this into a follow-up" is killed by a supervisor judging the unamended request.
