# Contributing to Otto

Issues and PRs are welcome. Otto is a personal project, so review may be slow — for anything
substantial, open an issue first so we don't both build it.

## Setup

```bash
./install.sh --no-service     # venv + deps + Temporal CLI + smoke tests, no background service
./run.sh                      # Temporal dev server + worker + web UI on http://localhost:8765
```

You need the [`claude` CLI](https://claude.com/claude-code) installed and logged in. Otto runs
on a Claude **subscription** via `claude -p` — no API key required. Linux and macOS only.

## Tests

```bash
./.venv/bin/python run_tests.py      # everything, in parallel; or `-m unittest`, one at a time
```

**Use the venv interpreter, never bare `python3`.** Temporal is the only production run path
and its tests need `temporalio`: without it some self-skip and the rest error on import, and
`TemporalLayerPresentTests` fails naming this command. This trips everybody once.

No test spends a token, and the only network call in the suite is the Temporal SDK fetching its
ephemeral test-server binary the first time you run it (~84MB, then cached in your temp dir).
`OTTO_TEST_SERVER_DIR` moves that download somewhere you choose — that is how CI caches it.

```bash
pip install ruff==0.16.8 && ruff check      # pyflakes only; CI runs the same command
shellcheck install.sh run.sh systemd/install.sh launchd/install.sh
```

Lint is `F` and nothing else: dead imports, shadowed names, assignments that go nowhere. It has
one trap — a re-export and a side-effecting import read as dead to it, and deleting one is
invisible until something far away breaks (`test_support.py`'s imports ARE the redirect table's
`sys.modules` entries; the `import activities` in every suite's `try:` block IS the temporalio
probe). Those carry `# noqa: F401` and the reason. Add the same when you add one.

Two more things that will surprise you:

- **`test_core.ClaudeMdBudgetTests` is a byte ratchet** on `CLAUDE.md` and `.claude/rules/`.
  It carries no headroom, so adding a line of documentation fails the suite until you delete
  or merge another one. That is the point — see `docs/maintaining-docs.md`. Raising a ceiling
  is an explicit constant edit that shows up in the diff.
- **`test_core.OpenSourceHygieneTests`** fails if a tracked file names a real person, company
  or internal hostname. The comments here cite the real incident behind each guard, which is
  exactly why the examples must stay fictional (`acme-corp`, `example.com`). Keep the
  reasoning, rewrite the name.

## Editing prompts

Otto is mostly prompts. Unit tests can only assert that a prompt *contains* a clause — never
that a model still *obeys* it. The other half is the regression corpus:

```bash
python3 regress.py            # cheap tier, ~2 min
python3 regress.py --tier all # real `claude -p`, ~10 min, spends tokens
```

**Run it before and after any prompt change**, and read `docs/testing.md` first — a case that
flips is often served by a different model than you assume.

## Writing a guard test

A green suite is not evidence a guard works. Before committing one, **prove it fails without
the fix**: revert the source change, re-run, confirm it goes red. A test that passes either
way documents an intention, not an invariant.

## Where things live

`CLAUDE.md` is the working guide for editing this codebase — architecture, the layer table,
and the conventions that bind any change. Each layer's invariants live in
`.claude/rules/<layer>.md`; read the one for the layer you're touching before you edit it.
Operator documentation is in `docs/`.

Those files are written for Claude Code as much as for you: Otto is developed with it, and the
rules files are digested into its own convention judges. Follow the same tiering when you add
a rule — `docs/maintaining-docs.md` explains which tier it belongs in.

## Versioning

Otto's version lives in exactly one place — `pyproject.toml`'s `[project].version` — and
everything else (`config.VERSION`, `/api/health`, the UI, the git tag) reads it from there;
`test_core.VersioningTests` fails if a second literal appears. Put anything an operator would
notice under `## [Unreleased]` in `CHANGELOG.md`, in *their* vocabulary: what changes for them
and what they must do about it. `docs/releasing.md` explains what a MAJOR/MINOR/PATCH bump
means for a service, and `python3 release.py patch|minor|major` cuts one.

## Style

Match the surrounding code. In particular: comments here explain **why** a guard exists,
usually citing the failure that caused it, because that is the thing a future reader cannot
recover from the code. Short comments, load-bearing ones, no narration of what the line does.

## Security

Please don't open a public issue for anything exploitable — see [SECURITY.md](SECURITY.md).
