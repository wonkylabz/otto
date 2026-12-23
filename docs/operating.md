# Operating Otto

Running the service, not editing it. `CLAUDE.md` is the editing guide; this file is what an
operator or a first-time setup needs, and is deliberately outside `.claude/rules/` so no
session and no convention judge pays for it.

## Setup

- **Fresh setup**: `./install.sh` (idempotent) — venv, Temporal CLI, `.env`, tests,
  systemd/launchd `--user` service. Hard-fails if `claude` isn't on `PATH`. `--guided` adds
  `setup_wizard.py`, which offers a fix per `doctor.py` gap.
- **A new `doctor.py` gap that a human could fix wants a `setup_wizard.STEPS` entry** — the
  doctor only names gaps. A wizard step must no-op without a TTY (install.sh is the unattended
  path) and never overwrite a set value (`test_core.SetupWizardTests`).
- **After any rename or directory move, re-run `systemd/install.sh` (or `launchd/install.sh`)**
  — `config.DATA_DIR` freezes to the import-time cwd, so a stale service silently reads a
  phantom empty `data/` at the old path. Diagnose by comparing
  `curl -H "X-Otto-Token: $(cat data/.api/token)" localhost:$PORT/api/chats`
  against `./.venv/bin/python -m sqlite3 data/otto.db "SELECT COUNT(*) FROM chats"`.

- **Adding a hosted/OpenAI endpoint**: see **`docs/openai-models.md`** — which models can be an
  EXECUTION model and which cannot (the newest OpenAI generation refuses function tools on
  `/chat/completions` outright), and `probe_endpoint.py` to check any endpoint yourself.

## Running

- **Default**: `./run.sh` — Temporal dev server + `worker.py` + `server.py`. Temporal is
  REQUIRED (#278; the direct path and `otto.py` are gone).
- **`run.sh` supervises all three children**: any child death exits 1, a signal stop exits 0 —
  launchd must not read an operator stop as a crash. No `wait -n`; macOS bash is 3.2. Pin the
  port via `PORT=` in `.env`.
- **Background service** (`systemd/`, `launchd/`): per-**user** unit, never root — `claude -p`
  runs as the user. Their PATH excludes `~/.local/bin` where `claude` lives, so the unit must
  set `PATH`; Linux needs `loginctl enable-linger`, macOS a login session.
- **Log in**: every `/api/*` route needs the install token (`data/.api/token`, #217). A browser
  runs `./run.sh login` once and opens the link, or pastes the token into the login screen;
  scripts send `X-Otto-Token`. Delete the token to rotate it, which logs out every browser.
- **Temporal**: `server.py` is just a client; `worker.py` must run or workflows don't progress.
- **Workflow retention is 24h out of the box, and it is what the Swarm board's Finished column
  is made of.** `temporal server start-dev` registers the `default` namespace with a 24-hour
  `WorkflowExecutionRetentionTtl`; past it Temporal DELETES the closed execution, `list_workflows`
  stops returning it, and a finished card would simply vanish (issue #13). `run.sh` raises the
  TTL to `OTTO_TEMPORAL_RETENTION` (168h) on every start — idempotent, and applied even when the
  server was already up. Otto also keeps its OWN durable copy of every finished card
  (`board_cards` in `data/otto.db`), so the board survives a shorter TTL, a wiped
  `data/temporal.db`, or a Temporal that never got the update; what a card loses when Temporal
  has forgotten it is only its "Temporal ↗" history link, and it says so with an `archived` chip.
  The window the board actually shows is `board_retention_h` (Admin → Runtime settings, 7 days).
  Check the live value with
  `~/.temporalio/bin/temporal operator namespace describe -n default | grep Retention`.

## Restarting safely

- **Restart the worker after changing any module it imports**, or the edit has no effect and
  the fix looks failed. `OttoWorkflow.run` takes a dict param — restart after changing it too.
- **Restarting mid-activity costs that run its attempt, within `_HEARTBEAT`** (3min) — the
  execution activities beat (`activities._heartbeats`), so a killed worker surfaces there
  rather than at the 40min `_EXEC_CEILING`. It is still a lost attempt, so restart when
  `temporal workflow list --query "ExecutionStatus='Running'"` is empty.

## Updating from the UI

The header **Update** button (`updater.py`) fast-forwards to `origin/main` and restarts the
service — the systemd user unit on Linux, the `com.otto` LaunchAgent on macOS. A manual
`./run.sh` has no manager to restart it, so the modal says so. Nothing polls git: a click fetches
`origin/main` (`POST /api/update/check`), and the label shows **Update · N** once a check found commits.

- **It refuses rather than guesses**: not on `main`, a dirty tree, no fast-forward, an
  `install.sh` change, a run in flight, or a gate-parked run when workflow code changed (it
  would replay new code).
- **The work runs as its own service-manager job** — a `systemd-run --user` unit, or a one-shot
  LaunchAgent (`com.otto.update.<ts>`, no KeepAlive, log in `data/logs/updater.log`) — so it
  survives the restart it triggers. It pauses Otto meanwhile and confirms the new revision on
  `/api/health`; if that never comes back it resets to the old sha and restarts again.
- **macOS detection needs the job's pid among our ancestors** — `XPC_SERVICE_NAME` alone is
  also set in a Terminal shell, which would make a manual `./run.sh` look like the service.
  Newer macOS sets it to `0` inside a LaunchAgent too, so the fallback matches `launchctl list`
  pids against our ancestors, accepting only `com.otto` (a Terminal app or web terminal is an
  ancestor of a manual `./run.sh`, and restarting that would kill the wrong job).
- **A failed update leaves Otto PAUSED** with the reason in the header. State and the step log
  are in `data/update-state.json`.

## Stopping work

- **Global pause**: `data/ESTOP` (`estop.py`, `POST /api/estop`) stops every ingress starting
  new work, never kills in-flight — nothing re-checks it mid-activity, and the lever stopping
  the service can't be. Anything at that path pauses, however malformed. The control is in the
  page HEADER, not Admin (`.claude/rules/ui.md`).

## Archiving frozen legacy state

An install that predates the SQLite store kept its history in JSON/JSONL files under `data/`.
Those stores are now tables in `data/otto.db`, and the files they were migrated from are read
by nothing — they are forensic copies, left on disk rather than deleted. On a current install
they are simply stale bytes (`knowledge.json` alone is a few MB), safe to move somewhere else
once `data/otto.db` is the live store:

- `audit.log`, `audit-content.log` (+ `.1`/`.2`/`.3` rotations) → `audit`, `audit_content`
- `chats.json` → `chats`, `messages`
- `memory.json` and `memory/<ns>.json` → `memory` (the `namespace` column)
- `solutions.json`, `behaviors.json`, `knowledge.json` → their same-named tables
- `otto.db.pre-*` — a timestamped DB backup taken by a one-off backfill before it rewrote rows

Confirm the table is populated before moving the file it came from
(`./.venv/bin/python -m sqlite3 data/otto.db "SELECT COUNT(*) FROM chats"`), and keep the
archive: the audit trail is immutable by design and these files are the only copy of anything the migration dropped.

**`data/schedules.json` is the exception — it is still read.** `scheduler.migrate_legacy()`
imports it into the runbook store on every startup (idempotent, skipping ids already there), so
it can only be archived once its rows exist as runbooks. Removing it first loses those
schedules; `data/runbooks.json` is the source of truth after that.

The scripts that performed those two migrations are gone: every published version of Otto has
been SQLite-backed and has recorded canonical model ids, so there is no install left for them
to run against. Recover them from history (`git log -- migrate_to_sqlite.py`) if one turns up.
