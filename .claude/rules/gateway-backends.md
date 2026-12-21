---
paths:
  - "gateway.py"
  - "dispatch.py"
  - "local_runtime.py"
  - "error_classifier.py"
  - "codex_cli.py"
  - "test_gateway.py"
  - "web/index.html"
  - "engine.py"
  - "plans.py"
---
# Model gateway, backends, walls

## Model gateway / Router #2

`gateway.py` — maps each task tier to a model. Claude backend runs `claude -p`; LOCAL backend runs `local_runtime.py`'s tool-calling loop. Tool-free read caps first-attempt as a local completion and escalate to Claude on verify fail.

- **A local endpoint is configured once and every model on it inherits the URL + key + extra headers** — the entry stores `endpoint`, `load()` hydrates `base_url`/`api_key_env`/`headers` and `save()` strips them, so one edit moves every model there (`ModelEndpointTests`).
- **An endpoint holds connection facts only** — `max_turns` measures the model, not the server. Legacy per-entry connections auto-adopt on load (`ModelEndpointTests`).
- **A credential is masked at the API edge; a masked value posted BACK means keep-stored** (`gateway.masked`/`unmask`) — `api_key_env` and header values hold literal keys, so a client-facing body leaks them and defeats the `models.json` read deny (`ModelSecretMaskingTests`).
- **Every local-endpoint request takes its headers from `gateway.request_headers`** — a hand-rolled dict silently drops the extra headers. Values resolve like `api_key`: env > secret helper > literal.
- **The models list is dragged into order, and order picks the winner WITHIN a tier** — `_default_claude`, escalation and downshift take the first entry whose id matches their tier, so two opus rows differ. The `<colgroup>` is the column geometry (`ModelOrderTests`).
- **A Claude row is deletable, the last pool entry is not** — an empty pool is refilled with the default tiers on the next read, so that delete reads as a no-op. Dropping the last Claude row is allowed, and warns that fallbacks move to `ROUTER_MODEL` (`DeleteClaudeRowTests`).
- **Adding a model probes it first, and a refusal is not a save** — `probe_candidate` checks a typed id before storing it: hosted/Claude/Codex rows are probed on demand only, so a typo saved with a tick and a blank pill. A second press overrides (`ProbeCandidateTests`).
- **The Claude picker says whether its list is live** (`source`) — the API needs `ANTHROPIC_API_KEY`; without it, Claude Code's cached catalog (`cli`); only with neither the built-in list (`known`) plus why (`ClaudeCatalogTests`).
- **`discover_models` groups by `root`, not one row per id** — vLLM lists a served alias and its canonical repo path as separate entries sharing a root, so a raw id list multiplies the model count.
- The short served name is the offer, the rest ride as `aliases` so an already-added model is recognized under either; the UI states how many were folded in.
- **`provider` is TRANSPORT; `gateway.model_kind` is CLASS** — `kind` is stored on the endpoint (`local`/`hosted`, guessed if unset). Latches and failure copy read the class; dispatch and `_default_claude` repoints are transport (`ModelKindTests`).
- **The approval preview has its OWN tier (`preview`), not execution's** — `exec_model_id` made it a side effect of another setting, and a LOCAL execution model fell through to `_default_claude`, the CHEAPEST tier, so a human approved a Haiku plan (`PreviewModelTierTests`).
- **`preview` dispatches on TRANSPORT** (`preview_model_entry`; `preview_model_id` is the Claude half) — Claude-only made a local pick silently run sonnet under a radio naming qwen, so `_normalize` repointed it. Otto has plan mode now: the pick stands (`PreviewModelTierTests`).
- **No fallback lands on haiku** — `_default_claude` is sonnet-first. 'First entry' meant surprise opus; 'cheapest' made haiku the silent answer wherever local can't serve, incl. the preview. `downshift_model_id` keeps cheapest: an opted-in spend lever, not a fallback.
- **Model health is real-outcome-first** (`gateway.record_health`/`unhealthy_models`, `/api/health`) — every call records ok/failed so a model nothing retries still warns; last-write-wins. Probing only runs for configured-but-idle models, Claude tiers only on `force=True`.
- Only "cannot serve any run" failures count (unreachable, mis-configured, tool-calls-rejected) — a bad-but-served answer doesn't, or the badge stops meaning anything.

## Backend selection

**Execution backend follows the execution model** — Claude model → `claude -p`; LOCAL model → `local_runtime.py`. Plus tool-free: a read cap with a `cap_local_exec` model tries one local completion, escalating to Claude on verify fail.

- **Which runtime serves an ATTEMPT is `dispatch.decide`, pure** — `engine._resolve_backend` only gathers its facts. A rule written inline in `run_attempt` is reachable only by faking three runtimes, so it is never tested against the others (`DispatchDecisionTests`).
- **Which runtime an entry dispatches to is `gateway.backend_of` ALONE** (`claude`|`local`|`codex`) — `provider != "claude"` meant "therefore local" in 34 sites, so a third backend falls into the local runtime with no `base_url` (`BackendDispatchTests`).
- **Codex is a THIRD runtime, never a mode of the local one** (`codex_cli.py`) — codex-cli 0.155.0 removed `wire_api="chat"`, so it speaks only the Responses API and cannot be driven through the `/chat/completions` loop `local_runtime` owns (`CodexBackendTests`).
- **On Codex the exit code is not a verdict; `turn.completed` is the only end-of-turn** — an unauthenticated run exits 0, and a killed turn has narrated, so an `agent_message` as the answer reports a timeout as success (`CodexBackendTests`).
- **`codex exec resume` rejects `-s` and `-C`** — the sandbox travels as `-c sandbox_mode=` (both paths, still enforcing) and the cwd as the SUBPROCESS cwd, or the write guard lapses on turn 2. The sandbox IS the grant; there is no `--allowedTools` (`CodexBackendTests`).
- **A Codex entry's endpoint becomes a `responses` PROVIDER, and its key rides as an env var NAME** (`gateway.codex_config`) — a literal would be argv, readable by every process on the box and copied into the transcript meta. No endpoint = `codex login` (`CodexWiringTests`).
- **Escalation and downshift stay on a Codex model** — both are Claude-TIER moves; `claude -p --model gpt-5-codex` is rejected, so the final rung would answer with the refusal. A wall re-dispatches instead, via ONE `_redispatch` (`CodexWiringTests`).
- **NEITHER subprocess backend can reach a claude.ai connector** — the OAuth lives inside Claude Code, so the guard that keeps such a cap off local covers Codex too, or three attempts answer "tool is not available in this run" (`CodexWiringTests`).
- **A Codex CLI that cannot START is a WALL in all three spellings** — `execvp` (bwrap), an `OSError` (unconfined), and a version manager's "no version set" (a shim reads the CWD, and every cap runs from one of its own). Unclassified it burned the ladder (`CodexWiringTests`).
- **The Codex backend grants NO MCP** — it works, but a def's creds live in `env`, `-c` puts that on the ARGV (measured: a real token in `ps` and past the scrubber), a child does NOT inherit codex's env, and `-p` is refused with `--ignore-user-config` (`CodexWiringTests`).
- **This is ONE Admin control, not three** — `cap_exec`/`cap_local_exec`/policy `tool_free` interact invisibly: tool-free is checked *first*, so setting both meant attempt 1 had no tools *and* every later rung was pinned local, defeating the Claude backstop.
- One `Execution` select (`web/index.html` `execSelect`), one writer (`setCapBackend`).
- **A resume follows the SESSION's backend, never the phase model** (`local_runtime.resume_entry`, one impl) — `claude -p --resume local-…` is rejected outright, so the plan preview came back is_error and the write gate rendered with NO plan on it.
- **A WALLED local preview re-previews on Claude** (`plans._local_wall_reason`) — the ladder re-dispatches and the preview did not, so an endpoint refusing tools handed the human an approval card with NO plan. Walls only, never on a resume (`PlanPreviewLocalSessionTests`).
- **A recovery must not erase what it recovered from** (`keep_walled_transcript`, ONE impl: preview AND ladder; `wall_detail`→`fallback_detail`) — both backends open the transcript `w`, and `wall_message` is one fixed string per reason (`LocalToolIncapableLadderTests`).
- **A local resume saves IN PLACE** — `claude -p`'s plan mode forks the session for free; `plan_preview` must `fork_session`/`drop_session`, or the plan instruction lands in the history the approved run resumes.
- **Claude fallback is a flag** (`config.LOCAL_FALLBACK`, default on) — a failing local model is covered by Claude; `=0` (strict) makes that illegal, stops the run, delivers `config.strict_stop_message`. Strict-stop is terminal in every ladder.
- `verify` is exempt from strict mode: the judge must catch a bad local execution, not go down with it.
- **A DETERMINISTIC local wall latches the ladder off local** — tool-calls-rejected and unreachable (`tools_unsupported`/`unavailable` → `local_wall` → `local_incapable`) fail the same every attempt, so the run re-dispatches (`…redispatches_instead_of_burning_the_ladder`).
- **A local run near its cap loses its tools, to REPORT; a circling one only its repeats** (`LocalRuntimeTests`) — a wrap-up alone is ignored; most circlers recover.
- **A turn-budget death does NOT latch** — it is the model *working and not finishing*, so a retry with the critique can do better and it stays local (`…does_NOT_latch_the_ladder`).
- **Three `claude -p` failures are WALLS, not harness deaths** (`error_classifier.claude_wall` -> `auth_stop` + a reason): dead login, spent usage limit, unservable model. Each names its own remedy — "re-authenticate" is wrong for a limit resetting in hours (`ClaudeAuthWall`).
- **Which failures are walls is `error_classifier.classify`, not an if-chain at the call site** — 401/403/402 and a 429/500 that outlives its backoff are deterministic, so they latch and re-dispatch instead of burning two more attempts on the same endpoint.
- **A cap failing on a local model is latched off it ACROSS runs** (`gateway.cap_local_latched`) — the ladder self-corrects within a run, so each new run re-paid the doomed attempt. Keyed on (cap, MODEL), 3 consecutive JUDGED fails, expiring into one probation (`CapLocalLatch`).
- **Every `/chat/completions` body comes from `gateway.chat_body`** — the parameters are the ENDPOINT's, not ours (OpenAI's newer models refuse three Otto always sent), learned from its own 400 and remembered on the entry (`OpenAiParamDialectTests`).
- **A body adaptation removes, renames or ADVANCES ONE STEP, and one nothing can fix WALLS** — `resolve_quirk` reads the BODY: two endpoints refuse `reasoning_effort`+tools with the SAME message and need opposite fixes, so drop → `'none'` → wall (`OpenAiParamDialectTests`).
- **A quirk that DOWNGRADES rather than drops must be reportable** (`gateway.effective_effort`) — `tool_reasoning_none` pins the weakest reasoning on every tool turn, the approval plan included, while the operator's pick still reads as honoured (`OpenAiParamDialectTests`).
- **A wall crosses to the engine as `wall_reason` (a plain string), never a new boolean** — `engine.run_attempt` turns it into `local_wall` via `wall_message`, which degrades on a reason it doesn't know rather than raising.
- **One wall clock for both backends** — `config.LOCAL_RUN_TIMEOUT_S`, never a literal in `run_json`; a read timeout near the deadline is that clock, not a sick endpoint (`RunDeadline`).
- **A context compaction must reach the caller or it is re-paid every turn** (`_chat_step` returns `(response, compacted)`) — pruning only the wire body rebuilt the full history, so every later turn re-hit the 400.
- **Which 400 is an overflow is `error_classifier.classify`, not `_context_fit`** — only vLLM names both numbers, so a numbers-gated prune dead-ended every other endpoint into an anonymous 400 the ladder retries with the identical over-long prompt.
- **Measure the harness before blaming the model.** A critique starting `prior attempt errored or timed out` is a HARNESS death — exclude those from any model-quality claim.
