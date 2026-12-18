---
paths:
  - "routing.py"
  - "registry.py"
  - "intents.py"
  - "capabilities/**"
  - "srv_runs.py"
---
# Routing & capabilities

## Router #1 — which capability

`engine.route`, keyword-shortlisted (`ROUTE_SHORTLIST`), routed on primary verb not topic. The direct path never auto-routes to project caps.

**assistant** = built-in read-only Q&A (always shortlisted); **worker** = write cap for SOFTWARE tasks with no specialized agent; **doer** = its non-code sibling. All pinnable (`/assistant`, `/worker`, `/doer`).

- **A wrong route is usually retrieval, not the model** — the shortlist is a top-N cut, and a cap the router never sees can't be chosen. Diagnose with `registry.rank()` before touching the prompt.
- **Retrieval ranks the TASK, never the conversation carried behind it** (`contracts.task_text`) — `rank` is IDF over the whole string, so a 9 kB carry chose the shortlist, the cap the task named was never listed, and the router could not pick it (`CarriedContextRoutingTests`).
- **Rank against the catalogue, never per-cap** (`registry.rank`): IDF + length normalization: a flat count can't tell a discriminating word from a ubiquitous one, and rewards long descriptions. The shortlist is always FILLED and tie-broken by name, so routing is reproducible.
- **A judgement between caps is Router #1's, never a keyword test** (`route(single=True)`) — a code-vs-not regex misses both ways; the FALLBACK clause is the one regress-tested copy (`AssistantWriteRedirectTests`).
- **A WRITE pick is re-sampled; the majority stands** (`routing._confirm_route`, `route_confirmations`=3) — one sample is a coin flip, and only a write route arms the gate and preview. A lone read sample must not win, or a real task lands on assistant (`RouteConfirmationTests`).
- **The listing is numbered from 1 and the LAST integer in the reply wins** — a reasoning preamble naming other options poisons a first-integer parse. Stock bundled caps are marked `[generic]` so a user's own cap wins ties.

## Capabilities

`registry.py` — discovers `~/.claude` agents/skills, plugin skills+agents (`<plugin>:<name>`), stock caps (`capabilities/bundled/*.md` on, `capabilities/optional/*.md` opt-in). User caps win over stock.

- **Only user-scoped plugin installs are discovered** — a `scope:"project"` plugin skill has no cwd Otto can invoke it from, so offering it guarantees `Unknown command` after burning the ladder. Project *caps* (`registry.project_skills`) are the analogue — they carry `cap.cwd`.
- **Project capabilities** — agents/skills in another repo's `.claude/`, namespaced `<repo>:<name>` but invoked bare. Registered in `data/projects.json`; each carries `cap.cwd`+`cap.mcp_config`.
- **A `route_hidden` cap is never a Router #1 candidate** (`routing._shortlist`, BOTH paths) — `brainstorm` skips the verify ladder, so a route landing there drops a real task's only quality check. Pin-only (`BrainstormModeTests`).
- **A mode cap's prose is a real question's vocabulary**, so it out-ranks `assistant` on the requests it must not take — retrieval is the guard, not router wording (`BrainstormModeTests`).
- **A MODE cap pins its risk in `_RISK`, never leaves it to `classify`** — `apply_policy` overwrites `cap.risk` on every load, so editing the description alone can flip the mode into needing an approval card (`BrainstormModeTests`).
- Adding a stock cap: `<name>.md` in `capabilities/bundled/` (on) or `optional/` (opt-in); risk in `registry._RISK`.
- **A stock cap's prose must hold on every backend and every reader** — local has no WebSearch, Codex no WebFetch, Slack renders no tables and `*x*` as italics, an unattended closing question FAILs: name a fallback, never one tool.
- **A missing tool inside an `agent` cap is a frontmatter problem, not a headless/OAuth one.** A `skill` cap runs as `/<name>` in the top-level session and sees every tool; an `agent` cap is a subagent whose `tools:` line is its *complete* grant.
- Grep a transcript for a successful `mcp__claude_ai_*` call before calling connectors broken headless.

## Risk model

Each capability is `read` or `write` (`registry._RISK` + keyword heuristic); unknown defaults to write. `config.READ_TOOLS` still includes `Bash`, so a read cap *can* mutate external state — the approval gate, not the toolset, is the real guard.

- **Fresh-route write gate** (`engine.request_write_intent`) — Router #1 can misroute write intent onto a read cap; a freshly-routed read cap with a human present re-classifies and bumps to write. Unknown output defaults to WRITE.
- **Classifier prompt-injection fence** — every classifier interpolating raw user text (`request_write_intent`, `followup_write_intent`, `repo_edit_intent`, `suggest_behavior_rule`) wraps it via `engine._fenced()`.
- The fence is ADVISORY, never the gate — the cap's static risk + fail-to-WRITE default are. Fenced and unfenced measured equal, so a green `intent-write-survives-injected-instruction` is not fence validation.
- **Assistant redirect** — when the tripped cap is the general assistant, a risk bump alone is wrong (its prompt forbids acting); swap in the general worker.
- **The fast lane's guard is the GRANT, never the verdict** — a SAFE pick runs with ONLY the safe-tagged MCP tools: no Bash/Edit/Task/Skill, never Codex. Unset tag = gated; owner and `bot_approvers` only (`FastLaneGrantTests`, `FastLaneWorkflowTests`).
- **`trusted_asker` is set by an ingress, never read from a client body** — a browser-Origin submit, or a Slack DM's or `bot_fast_lane_channels` author (`slack.may_fast_lane`). Judged on the asker's `asker_text`, not a frontman's task (`FastLaneAskerTests`).
- **Clarify parse biases toward proceeding** (`engine._parse_clarification`) — a weak local model leaks chatter instead of a literal `OK`, so the parser needs an actual `?` to pause. Opposite bias to the write-intent guards: a false "proceed" is cheap, a silent dead-end is worse.

## Slash commands & continuity

**Slash commands** — `/<cap> [args]` pins a capability, skipping Router #1, resolved from the trusted registry not the client. A bare pinned cap with no args is a valid run, synthesized as `Run the <name> <kind>.`

**Conversation continuity** — `claude -p --resume <session_id>`: raw message, no re-routing; `/api/continue` decides handoff or resume.

The write gate still applies. A resumed session is bound to one capability's risk for life, so an escalating follow-up re-classifies via `classify_followup` and can bump read→write.

- **The follow-up classifier is read BOTH ways** — WRITE gates a read session; READ makes a write-bound one a **discussion turn**: no preview, no gate, `READ_TOOLS`. A repo chat binds a write cap for life, so "why a mutex here?" paid a 15min preview + a gate.
- **A skipped gate takes the write tools with it** — one cheap call decides, so the toolset is the guard, not the verdict. `run_capability` re-resolves by name, so the turn's risk rides in the payload and only NARROWS. Never under `approval:"auto"` (`DiscussionTurnTests`).
- **Follow-up handoff** (`engine.followup_handoff`, `OTTO_FOLLOWUP_HANDOFF=0`) — resume never engages repo-mode/verify/review, so a follow-up *delegating a new task* must re-enter the fresh-run path. Unparseable output stays in-session: a false handoff breaks mid-task Q&A.
- **A brainstorm follow-up skips the handoff** (`server._post_continue`) — a blocking classifier before every turn is the latency the mode avoids (`BrainstormHandoffSkipTests`).
- **Anything re-entering `/api/submit` carries the composer** — a handoff re-submit IS a fresh submit, and a cross-backend model pick ends the session and reruns fresh, never resumes on the old model (`ComposerOverrideForwardingTests`, `ResumeModelRebindTests`).
