# Testing Otto

## Unit + integration suite

`./.venv/bin/python run_tests.py` — everything, in parallel (about 30s), or the modules and
classes you name. It runs what `./.venv/bin/python -m unittest -v` runs, and fails if any
process ran fewer tests than were found. CI uses it.

**Use the venv interpreter, not bare `python3`.** Temporal is the only production path and its
tests need `temporalio`: without it some self-skip and the rest error on import, so the run is
red and proves nothing. `test_core.TemporalLayerPresentTests` is the one failure in that output
that names the fix.

The suite spends no tokens. Its one network call is the Temporal SDK fetching the ephemeral
test-server binary on first use; `OTTO_TEST_SERVER_DIR` points that download at a directory of
your choice, which is how `.github/workflows/test.yml` caches it across jobs instead of having
every one re-download it (that fetch was most of the "failed connecting to test server" flake
`_time_skipping_env` retries around). That cache is keyed on the `temporalio` pin **alone** — the
binary is named for the SDK version, so an unrelated pin bump in `requirements.txt` must not
evict it.

**That holds only while every model-calling step is stubbed.** A Temporal test registers real
activities, and any it doesn't stub (`distil_memory` was one) calls the operator's live model —
tokens spent, and a red/green that tracks the endpoint's latency against the test's wall-clock
waits. Stub every model-calling activity a test registers, not just the ones it asserts on
(`WorkflowFrontmanDelegationTests`); a test whose time swings between runs is the tell.

**An HTTP test is authenticated for you — through `urllib` only.** Every `/api/*` route needs
the install token (#217); `test_support.redirect_live_state` installs a process-wide `urllib`
opener carrying the temp install's `X-Otto-Token`. `http.client`, `curl` or a fresh
`build_opener()` sends none and gets a 401 — which is how `ApiTokenAuthTests` tests the refusal.

## Lint

`ruff check` (pyflakes rules only, configured in `pyproject.toml`), `shellcheck` over the four
shell scripts, and `npx eslint@9.39.0` over `web/js` (undefined names and unused locals only;
`eslint.config.mjs`). All run in CI; all are clean today.

A linter cannot tell a re-export from a dead import. `engine.py`'s facade, `test_support.py`'s
`sys.modules` imports for the store-redirect table, and the `import activities` that IS the
temporalio probe all read as dead — each carries `# noqa: F401` plus the reason it stays.
Deleting the probe strands `_HAS_TEMPORAL` on True, which is the "green suite that tested
nothing" trap from the other direction.

## Regression corpus

`regress.py`, `regress_cases.py`, `regress/fixtures/`.

Unit tests only assert a prompt *contains* a clause, never that the model still *obeys* it.
The corpus is the other half.

- `python3 regress.py --only hostile --unfenced` — replay without the shared `|||` data
  markers. A case that passes both ways is not evidence for them, and the output says when a prompt
  had none. Fences a prompt spells out itself stay.
- `python3 regress.py` — cheap tier, ~2min
- `--tier all` — real `claude -p`, ~10min
- `--only <prefix>`, `-n <N>` — narrow a run
- `--stability [-n N] [--confirmed] [--judge <label>]` — the `verify` and `supervise` judges'
  flip rate per known-good/known-bad/borderline fixture (`regress_cases.STABILITY`, 10 raw
  samples by default). **Run it before and after changing either judge's prompt** and compare
  the per-fixture flip, not one verdict (issue #125). A local judge at `temperature: 0` never flips:
  pin a Claude one with `--judge`.

**Run it before and after editing any prompt.** Fixtures are committed, never sourced from
`data/`.

Corpus instability looks identical to a regression: before blaming an edit, hash the actual
prompt sent against a clean `git archive main` checkout. A case that flips is often served by
a different model than you think — read the `[GATEWAY] tier -> model` line first.

## Model benchmark

`bench.py` (+ `bench_store.py`, `bench_report.py`) — "should this new model take over the cheap
tiers?" answered from our own incidents. Cases are `regress_cases.CASES` (cheap) plus the
known-answer `STABILITY` fixtures; every cheap tier is pinned to the candidate's pool label for
the process only.

- `bench.py run --model <label> [-n N] [--only prefix] [--run ID]` — run the incumbent and the
  candidate under the SAME `--run`, then `bench.py report --run ID --vs <incumbent>`
- Results land in `bench_runs` (`otto.db`); `bench_store._DB` is captured at import, because
  `redirect_records()` would otherwise send them to a temp dir that dies with the process
- Admin → Model benchmark (`web/js/bench.js`, `srv_bench.py`) is a view over the same `bench_report.build` dict: `POST /api/bench/run` spawns `bench.py` as its own process (single-flight via `bench_status`, refused under the global pause), the page polls `GET /api/bench`
- A verdict needs a net of 2 cases (`bench_report.MIN_NET`); an area under 8 cases is flagged
- A LOCAL candidate runs with `OTTO_LOCAL_FALLBACK=0`, and a case where Claude still answered (the exempt `verify` tier) scores 0 and prints `⚠ served by` — it measured nothing of the candidate. Local models run at temperature 0, so `-n` adds nothing there

## Planner harness

`plan_eval.py` — plan-then-execute (`config.PLAN_MODE`) without the orchestration around it.
It calls the strong planner on one request and prints the atomic-step plan, so decomposition
quality is readable without a routing gate, an approval preview or a workflow.

- `./.venv/bin/python plan_eval.py "<request>"` — plan only; needs `claude` on `PATH`
- `--cap <name>` pins the executor capability, skipping Router #1
- `--samples` plans a few built-in multi-step requests
- `--run` also EXECUTES the plan on the configured execution model — point that at a local
  model (Admin → Execution) to test the other half: can the weak model eat the steps?

It reads the LIVE `data/` — `--run` spends real money and really runs the steps.

## Writing a guard test

A green suite is not evidence a guard works. Before committing one, **prove it fails without
the fix** — stash the source change, re-run the test, confirm it goes red. A test that passes
either way documents an intention, not an invariant.

Probe behaviour empirically where the seam is a real system (Temporal, `claude -p`, a local
endpoint): a mocked seam proves the plumbing you wrote, not the plumbing that ships.

## Documentation ceilings

`test_core.ClaudeMdBudgetTests` enforces three ratchets — resident `CLAUDE.md` bytes, total
`.claude/rules/` bytes, and over-cap lines across both. See `docs/maintaining-docs.md`.
