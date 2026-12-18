---
paths:
  - "server.py"
  - "srv_*.py"
  - "scheduler.py"
  - "runbooks.py"
  - "events.py"
  - "board.py"
  - "factory.py"
  - "pr_review.py"
  - "slack.py"
  - "slack_state.py"
  - "slack_socket.py"
  - "slack_triggers.py"
  - "attachments.py"
  - "estop.py"
  - "api_auth.py"
  - "ingress.py"
  - "integrations/**"
  - "test_ingress.py"
  - "test_attachments.py"
  - "wf_frontman.py"
  - "activities.py"
---
# Ingress — Slack, GitHub board, schedules, webhooks

Five adapters normalizing into one `OttoWorkflow`: web chat (`web/index.html`+`server.py`), Temporal Schedules (`scheduler.py`), webhooks (`events.py`), GitHub board (`board.py`), Slack (`slack.py`).

Split: **interactive** (clarify, wait for approval) vs **unattended** (deliver to `reply_to`).

## Slack

`slack.py` — answers DMs/mentions via user-token polling, not a bot; allowlisted users/channels only. Replies always post as the token owner. State in `data/slack-state.json`.

- **Cursor/conversation/poll decisions live in `slack_state.py`, pure** — no I/O, clock, or env; `slack.py` is the shell passing tunables at call time. Invariants guarded by `SlackStateMachineTests`.
- **A cursor must be a Slack ts** (10 digits + exactly 6 decimals, `slack._slack_ts`) — a 7-decimal cursor makes `conversations.history` return 0 messages with `ok:True` forever.
- **Downtime guard** (`DOWNTIME_S`=300, `RESUME_GRACE_S`=120) — a poll gap, or an identity switched back on, FLOORS every cursor to `now - RESUME_GRACE_S`; reads are bounded, so marking only what one poll fetched replays the rest (`SlackTests`).
- **First sight of a channel isn't its first message** — seed the cursor at `now - RESUME_GRACE_S`, and don't `continue` after seeding.
- **An ack is a REACTION, not a post** (`slack.ACK_REACTION`, `activities.poll_slack`) — a posted ack promises a reply before there is one, so a `NO_REPLY` turn read as a dead run. Exception: USER first contact, whose ack introduces Otto (`SlackListenerActivityTests`).
- **A reply to Otto's OWN question is never silence** (`contracts._DIRECT_REPLY_FORMAT`) — it reads as an acknowledgement, and the decision Otto asked for is left outstanding with nobody told (`SlackDirectReplyContractTests`).
- **A pleasantry never starts a run** (`slack.is_pleasantry`) — narrow predicate, any `?`/digit/URL/mention bails out.
- **A thread Otto replied in is watched** (`slack._poll_threads`) — `history` omits thread replies. `conversations.replies` includes the parent and treats `oldest` as inclusive, so filter `ts > cursor` yourself. One turn at a time via a pending flag (`PENDING_STALE_S`=1800).
- **Continuity is per-conversation** (`slack.conversation_key`) — a DM keys on the channel, a channel thread on `channel|thread_ts`. Keying a DM on the thread breaks continuity.
- **One-turn-at-a-time is DERIVED, never a stored flag** (`slack.is_busy` → `run_alive`) — `pending_at` is cleared only on DELIVERY, so any terminal path that skips it (a decline shipped this) leaves a DM deaf for 30min. Unknown = still running (`SlackConversationBusyTests`).
- **The assistant FRONTS every Slack turn and delegates by DECLARING it** (`wf_frontman`) — classifiers turned chat into write tasks. A `DELEGATE:` last line starts a gated `-d1` child with no reply_to; the parent relays EVERY ending (`WorkflowFrontmanDelegationTests`).
- **A new task in an old conversation is handed off, not resumed** (`engine.followup_handoff`, `frontman: ""` only) — resume binds the session's cap for life and skips repo-mode/verify/review.
- **Every context line is DATED** (`slack.stamp`) — the spine is the last N messages whenever they were sent, and undated they read as now: "summarise what you've seen today" retold a days-old incident as today's news (`SlackTests`).
- `channel_context`/`thread_context` are the cold-start fallback only, not the continuity mechanism.
- `allow_self` is scoped to the owner's own self-DM (`slack._self_test`) — raw, it also answers the owner inside a third party's DM.
- Allowlist entries may be labelled (`U01ABCDE2FG  #alex`); strip via `slack.entry_id`/`allow_ids`, never compare raw.

## Slack bot user (the second identity)

`OTTO_SLACK_BOT_TOKEN` (`xoxb-…`) runs Otto as a bot user ALONGSIDE the user token, not instead of it: separately switchable (`bot_enabled`), separately allowlisted, one shared poll.

- **All Slack state is namespaced by identity** (`slack_state.ns` — cursors, records, `wid_for`'s `slack-b-…`) — both watch the same channels, so a shared key marks read what nobody answered and a shared wid REJECT_DUPLICATEs the second run (`SlackBotIdentityTests`).
- **`user` is the UNNAMESPACED namespace** — its keys stay byte-identical to the pre-bot shape, or an installed listener loses every cursor on upgrade and reads as gone deaf (`SlackBotIdentityTests`).
- **WHO posts travels with WHERE** (`reply_target`'s `identity`, recovered from the wid once history ages out) — `integrations.slack.deliver` has nothing else to go on, and the bot's answer on the user token is words in a real person's mouth (`SlackBotIdentityTests`).
- **The bot's framing PROHIBITS the stand-in claim, never just omits it** (`slack._BOT_FRAMING`) — given the user one it calls itself "the operator's assistant … in his place" 4/4, under a name the reader sees is a bot (`SlackBotIdentityTests`, `slack-bot-speaks-for-itself`).
- **Separate allowlists** (`bot_allow_*`) — inviting the bot somewhere must not widen what the owner's own account answers there. A bot CHANNEL must be listed to be read at all: that list is what bounds the per-poll history sweep (`SlackBotIdentityTests`).
- **Bot mentions come from membership, not search** (`_poll_bot_mentions`) — `search:read` is user-token-only. A bare `@otto` stripping to nothing is flagged `summons`, never left to `is_pleasantry`, which refuses `@`/`<>` and empty text by design (`SlackBotIdentityTests`).
- **Socket Mode is a WAKE-UP, not an ingress** (`slack_socket`, bot only) — it starts `SlackPollWorkflow` and reads nothing. Events are never replayed after a disconnect, so the cursor stays authoritative and a lost one costs latency, not a message (`SlackSocketModeTests`).
- **What Otto WATCHES is where its reply GOES** (`activities._watch` ← `reply_target`) — `in_thread` is False for the message STARTING a thread, so deriving it there watched the channel, which `_poll_threads` skips: threads died after one turn (`SlackListenerActivityTests`).
- **One schedule and one downtime clock serve both** (`any_enabled`) — else switching the owner's listener off silently stops the bot. A conversation whose identity is switched off is abandoned, never handed to the other one (`SlackBotIdentityTests`).

- **Approving from Slack is a SEPARATE grant** (`bot_approvers`, empty=nobody) — `bot_allow_users` means "may ask"; reusing it lets a request approve its own write. Bot only: the user token posts AS the owner, whose messages `_clean` drops (`SlackGateApprovalTests`).
- **A gate reply must be the WHOLE message** (`parse_decision`, biased to None) — opposite bias to `_parse_clarification`: a false proceed there costs a question, here it runs an unread write. "I'd approve this once the leak is fixed" decides nothing (`SlackGateApprovalTests`).
- **A gate-armed conversation stays READABLE while pending** (`_poll_threads`) — else `pending` hides the decision for 30min and the feature is inert. Only a decision is exempt from one-turn-at-a-time; anything else waits, cursor unmoved (`SlackGateApprovalTests`).

## GitHub board

`board.py` — Projects v2 as an async queue. Ready→In Progress on pickup, result comment + move to Review/Done. **Moving to Ready is approval** (`hold` flips to `ask`). Config `data/board.json`.

- **A re-readied card runs again as the next GENERATION** (`board.next_run_id`: `-r1`, `-r2`…) — a fixed id left it in Ready forever; a running one is never doubled (`FactoryModeTests`).

## GitHub PR reviews

`pr_review.py` — the GitHub ingress's PULL half. Polls `gh search prs --review-requested=@me`,
runs the stock read-only reviewer per PR, and parks the result in a chat thread
(`gh-pr-<owner>-<repo>-<n>`) — where a human posts it, or `auto_post` does on the next poll. Config
`data/pr-review.json`, state `data/pr-review-state.json`, schedule `pr-review-poll`.

- **A pending review request is a STATE, not an event** — the search lists only PRs still awaiting you, so in/out transitions are the whole machine; a failed search returns None, never `[]`, or one bad poll re-reviews the queue (`PrReviewStateMachineTests`).
- **The review is submitted as a REVIEW, never an issue comment** (`pr_review.post_review`) — submitting is what clears the pending request, the loop's only reset; a comment leaves it pending forever and no re-request is ever seen (`PrReviewPostingTests`).
- **Nothing published ever comes from the client** — `/api/pr-review/post` accepts a KEY and nothing else; a body or an approve flag off the request would let any caller write to a colleague's PR as the operator (`PrReviewWiringTests`).
- **An approval is decided from the cap's verdict LINE, and fails closed** (`verdict_of`) — it is published in the operator's name and unblocks a merge, so a substring match approves on "I would approve this once the leak is fixed" (`PrReviewPostingTests`).
- **The click and the unattended sweep share `publish`** — a manual post that comments while `auto_post` approves is a divergence nobody notices until it has approved something (`PrReviewPublishTests`).
- **A report's lead line is DECLARED, never asked for** (`report_prefix` → `contracts.lead_with`) — a prompt asking for a heading is a request a local model drops, and the chat copy and the returned result are written from DIFFERENT places (`PrReviewWiringTests`).
- **Scope is a MODE, never a tick count** (`pf2-scope-any`/`-only`) — an empty allowlist means EVERY repo, which unticked boxes read as "none"; saving "only these" with nothing picked is refused rather than stored (`PrReviewWiringTests`).
- **Nit-level findings are stripped from the PUBLISHED body, never from the chat** (`strip_nitpicks`, `post_nitpicks`) — it parses model markdown, so it fails safe: a trim that loses the verdict or empties the review returns the original (`PrReviewPublishTests`).
- **`auto_post` publishes only a reply that ENDS on a verdict** (`has_verdict`) — `ready` just means the run wrote something, and a crash writes something too; the human pressing the button has read it, the unattended paths have not (`PrReviewPublishTests`).
- **A finished run delivers its OWN review** (`reply_to: github_pr`, set only when `auto_post` is on) — the poll sweep is the backstop for a failed post or a downtime gap, and riding it alone cost up to a full interval (`PrReviewPublishTests`).

## Factory mode

`factory.py` — one repo + the board as a self-driving loop: a PM sprint readies tickets, the worker builds them, a PR passing review AND QA merges itself. State `data/factory.json`, schedule `factory-sprint`.

- **Only the board poll ACTIVITY stamps `auto_merge`, and only on the factory repo's tickets** (`factory.apply`) — it merges unread code, so nothing else may set it (`FactoryModeTests`).
- **A re-run continues the card's open PR; only a conflict rebuilds** (`board.open_retry_pr`) — a rebuild threw away paid rounds (`FactoryModeTests`).
- **Done means merged** (`board.unshipped_done`) — closing an issue moves its card to Done; only `not planned` stays (`FactoryModeTests`).
- **A skipped or inconclusive loop is never a pass** (`wf_postpr._auto_merge`) — merging needs review AND QA PASS; a refused merge is `merge_failed`, Blocked (`WorkflowAutoMergeTests`).
- **Unmeasurable spend or an unreadable board starts nothing** (`factory.spent` → None, `board.column_counts` → None) — an empty-looking queue would start a sprint past a limit (`FactoryModeTests`).
- **DONE needs the CURRENT tree playtested clean** (`factory.playtest_clean`) — per-ticket QA shipped wrong rules and an unreadable UI; only a run that USED it can say done (`FactoryModeTests`).
- **A factory run gets only the MCP servers the operator TICKED; the rest are DENIED** (`factory.mcp_allow_for`, keyed on the wid it owns) — an unattended run held the operator's mail and chat (`FactoryModeTests`).
- **A Claude wall PAUSES the line, never stalls it** (`factory.pause`/`resume`) — walled sprints counted idle and stopped the factory before the reset; a cheap probe resumes it and re-readies them (`FactoryModeTests`).
- **A repo with code is ASSESSED, never scaffolded** (`factory._has_code` → `goals_text`) — a foundation ticket lays a Makefile over a working toolchain; an unreadable tree refuses (`FactoryModeTests`).
- **Disable restores the board config enable changed, and every stop notifies** — a quiet loop reads as broken (`FactoryModeTests`).

## Runbooks / scheduler

`runbooks.py` owns the definition (`data/runbooks.json`), `scheduler.py` the Temporal-schedule layer. A runbook is a superset of a schedule: `steps:[]` = a saved request, `+doc` = the same with prose, `steps:[…]` = a human-authored dependency graph.

Legacy `data/schedules.json` migrates under its ORIGINAL id (`scheduler.migrate_legacy`) — re-keying orphans every live `sched-<id>`.

- **A human-authored graph is never re-planned** (`engine.run_plan(replan=False)`) — rewriting a person's plan delivers something they never approved. With no tail repair, `write_escalate` flips ON: escalating the model is the only recovery.
- **Per-step caps resolve up front or the plan never starts** (`engine._plan_step_caps`) — failing at step 7 has already spent the money.
- **A runbook's `doc` IS its approved plan** — bound to `self._plan` *before* the gate, so it rides into execution and the judge and replaces the plan-preview pass.
- **A cron and a required param with no default are mutually exclusive** (`runbooks.normalize`) — an empty substitution turns "decommission {{env}}" into an unscoped instruction. Same reason an unknown placeholder is left verbatim.
- **The store keeps a cap NAME, never its risk** — resolved via `runbooks.resolve_cap` at fire time, so a reclassified cap gates next run instead of firing forever under a stale `read`.
- **A runbook's Slack post is the BOT's when switched on, decided at delivery** (`slack.post_identity`) — falls back to the owner only on `not_in_channel` with the owner on; a timeout may have landed, so re-posting doubles it (`RunbookSlackDeliveryTests`).
- **"Run now" starts a workflow directly, not `ScheduleHandle.trigger()`** — a schedule's action args are frozen at creation, so triggering runs the defaults while the operator watches the form they just filled in.
- Starting directly loses `ScheduleOverlapPolicy.SKIP`, so `scheduler._in_flight` re-enforces no-stacking. An on-demand runbook has no Schedule object and stays editable with Temporal down.

- **A runbook cron bounds its catch-up** (`scheduler.CATCHUP_WINDOW`) — unset, Temporal's default is a year, so every schedule started its weeks-old fire after downtime and ran a stale report as current (`CronTests`).

**Temporal Schedules** are durable and out-of-process; they fire whenever Temporal server + worker are up. Crons use server timezone (`OTTO_SCHEDULE_TZ`).

`data/runbooks.json` is source-of-truth; `scheduler.reconcile()` rebuilds at startup and GCs any schedule whose runbook lost its cron. `scheduler` shadows `list()` — use `[*x]`.

## Webhooks

- **The webhook timestamp is INSIDE the MAC** (`events.signing_payload`) — MACing the body alone leaves the header editable, so an unsigned `X-Otto-Timestamp` bought nothing and a capture replayed forever. Both headers required; absent or stale is a 401 (`EventIngressTests`).
- **A signature is CLAIMED, not burned** (`events.claim_signature`/`release_signature`, released on any path committing no run) — recorded before the request could still fail (bad JSON, unknown cap, a raising `_wf_start`), a sender's retry was a 409 (`HttpApiTests`).
- **The seen-signature ring is on disk** (`events._SEEN_FILE`) — in memory, a restart forgot every signature and handed back a free replay of whatever was captured before it (`EventIngressTests`).

## Cross-ingress

- **Every `/api/*` route needs the install token** (`api_auth`: header, or a SESSION cookie) — a run's shell omits or FORGES `Origin`, so `_csrf_ok` alone let it release the pause. Only `/api/events/` and `/api/gate/` carry their own credential (`ApiTokenAuthTests`).
- Mutating POSTs are also origin-checked (`_csrf_ok`), behind the SameSite cookie; absent `Origin` = allowed.
- **`server.Handler`'s POST routes live in `srv_*.py` mixins, which read a server global as `_srv().X`** — tests replace `server._wf_start`, and `python server.py` is `__main__`, so a bound name or an unaliased import reads a second copy (`ServerSourceReaderTests`).
- **A web route that starts a run is gated in `_wf_start`, not by path** (`server.Paused` -> 409) — the dispatcher's allowlist named submit/continue only, so `/api/needs-you/retry` started a run under the stop, pre-authorized, and dismissed its own card (`EstopWebStartTests`).
- **An identity lookup caches only a RESOLVED answer and rate-limits the failure** (`slack.whoami`, `pr_review.viewer`) — caching the miss goes deaf until a restart, retrying it costs 15-30s a panel load, and the window stays under the poll interval (`PrReviewViewerCacheTests`).
- **A SKIP schedule bounds its execution** (`config.POLL_TIMEOUT_FACTOR`) — a workflow task failing forever never closes the run, so `ScheduleOverlapPolicy.SKIP` skips every later fire and the ingress goes deaf until a hand terminate (`PollScheduleExecutionTimeoutTests`).

## Web chat attachments

`attachments.py` — raw-body upload to `data/uploads/<id>/`, TTL-swept; a submit names ids.

- **A submit names attachment IDS, never paths** (`server._attachments_param`) — the client never names a path, or a caller could hand a run any file; a retry re-resolves ids too (`AttachmentHttpTests`).
- **Only a raster image is served inline** (`server._get_attachment`) — SVG/HTML run script on the API's own origin, so anything else downloads as `octet-stream` (`AttachmentHttpTests`).

## Adding an ingress

A reply-target kind is DECLARED in `integrations/`, else it defaults to `report` (`IntegrationRegistryTests`).

- **A new ingress must consult `estop.blocked` before it reads state, not just before it starts the workflow** — the pause has to land before a card moves Ready→In Progress or a cursor advances (`EstopCoverageTests`).
- **A Schedule fires from the Temporal server, so it has no in-process step to check** — `activities.estop_check` at the top of `_run_impl` is the pause's backstop for cron. A paused run returns finished, never needs-human.
- **A paused Slack poll must skip `slack.poll` entirely** — not stamping `last_poll` makes `DOWNTIME_S` treat the pause as what it was, so release drops backlog instead of answering it hours late.
