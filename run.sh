#!/usr/bin/env bash
# Start Otto with Temporal as the default execution layer.
# Brings up (and cleans up on exit): the Temporal dev server (if not already running),
# the worker, and the web server. Open the URL the web server prints.
set -euo pipefail
cd "$(dirname "$0")"

# Bound the RAW stdio logs. `>>` (issue #128) stopped them being wiped on every restart, which
# also removed the only thing that bounded them — and under systemd this script IS the service,
# so the worker's stdout is this file rather than the journal, trace lines included. No fd can
# be rotated from the shell once the redirect is open, so the roll happens HERE, before each
# one: one generation kept, the rest is the in-process log's job (data/logs/, TTL'd).
roll_log() {
  local max="${OTTO_STDIO_LOG_MAX_BYTES:-8388608}" sz=0
  [ -f "$1" ] || return 0
  sz=$(wc -c <"$1" 2>/dev/null || echo 0)
  if [ "$sz" -ge "$max" ]; then mv -f "$1" "$1.1" || true; fi
  return 0
}

# Local config: load a gitignored .env if present (e.g. OTTO_EVENT_SECRET for the event
# ingress). `set -a` exports every assignment so the worker + server inherit them.
if [ -f .env ]; then
  echo ".env: loading local environment"
  # `.env` is gitignored and per-machine, so there is nothing for shellcheck to follow.
  set -a
  # shellcheck source=/dev/null
  . ./.env
  set +a
fi

PY="./.venv/bin/python"
TCLI="${HOME}/.temporalio/bin/temporal"

if [ ! -x "$PY" ]; then
  echo "No .venv — run: python3 -m venv .venv && ./.venv/bin/pip install -r requirements.txt" >&2
  exit 1
fi

# `./run.sh login` — print a single-use browser login link for the running Otto (#217). The API
# needs the install's token; the link swaps a one-time code for the cookie, so the token itself
# never reaches a URL or browser history.
if [ "${1:-}" = "login" ]; then
  exec "$PY" api_auth.py
fi

# `./run.sh why <ticket>` — what happened to it, across every run it spawned. Reads local state only.
if [ "${1:-}" = "why" ]; then
  shift
  exec "$PY" runstory.py "$@"
fi

pids=()
cleanup(){ for p in "${pids[@]:-}"; do kill "$p" 2>/dev/null || true; done; }
trap cleanup EXIT
# A signal stop (systemctl stop / launchctl bootout) is a CLEAN exit: launchd's
# KeepAlive SuccessfulExit=false must see 0 or it treats an operator stop as a crash.
trap 'cleanup; exit 0' INT TERM

# 1) Temporal dev server — skip if 7233 is already serving.
if "$PY" - <<'PY' 2>/dev/null
import socket, sys
s = socket.socket(); s.settimeout(1)
sys.exit(0 if s.connect_ex(("127.0.0.1", 7233)) == 0 else 1)
PY
then
  echo "temporal dev server: already running"
else
  echo "temporal dev server: starting (UI -> http://localhost:8233)…"
  # --db-filename persists schedules + workflow history to disk; without it the dev
  # server is in-memory and everything is wiped on restart.
  # journal_mode=WAL is NOT optional at this db's size: in the default rollback-journal
  # mode a single writer blocks every reader, so under normal load (a reaper sweep, two
  # pollers, a schedule describe) the history shard cannot renew its range lease. It
  # drops, every client retries harder, and the retries keep the db busy — a livelock
  # that does not recover on its own. It surfaces as `shard status unknown`: visibility
  # (workflow list, cluster health) keeps answering while EVERY history op — submit,
  # describe, schedule describe — times out, so the stack looks up while nothing runs.
  mkdir -p data
  roll_log /tmp/otto-temporal.log
  "$TCLI" server start-dev --db-filename "$(pwd)/data/temporal.db" \
    --sqlite-pragma journal_mode=WAL >>/tmp/otto-temporal.log 2>&1 &
  pids+=($!)
  sleep 3
fi

# 1b) Workflow retention. `start-dev` registers `default` with a 24h retention TTL, after which
# Temporal DELETES the closed execution — visibility stops listing it and the Swarm board's
# finished cards silently disappeared with it (issue #13). Otto keeps its own durable copy of
# every finished card in otto.db, so this is a backstop rather than the only record; matching it
# to OTTO_BOARD_RETENTION_H keeps the live source and the board's window in step, so a card
# within the window still has a working Temporal history link.
# Idempotent, and applied whether or not we started the server (an already-running one may still
# be on the 24h default). Non-fatal: a failure here costs the link, not the board.
"$TCLI" operator namespace update --namespace default \
  --retention "${OTTO_TEMPORAL_RETENTION:-168h}" >/dev/null 2>&1 \
  || echo "temporal retention: could not set (board falls back to its own archive)"

# 2) worker
# `>>`, not `>`. These three files are the RAW stdio of each process — tracebacks, third-party
# chatter, anything that never went through `ui.trace` — and `>` threw the lot away on every
# start, which the repo's own "restart the worker after changing any module it imports" makes a
# per-edit event. They stay under /tmp because they are unrotatable (the fd is fixed at launch)
# and unscrubbable from a shell; the curated, scrubbed, rotated, run-attributed trace stream is
# `data/logs/<stream>-<date>.log`, written in-process by `ui.trace` (issue #128).
roll_log /tmp/otto-worker.log
echo "worker: starting (traces -> data/logs/, raw stdio -> /tmp/otto-worker.log)…"
"$PY" worker.py >>/tmp/otto-worker.log 2>&1 &
pids+=($!)
sleep 1

# 3) web server — backgrounded (not exec'd/foregrounded) so an incoming SIGTERM is
# serviced immediately instead of waiting for this to exit first; a plain foreground
# child defers the cleanup trap until it exits on its own, so a signal to run.sh
# (e.g. from launchd) never reaches it and the whole tree hangs.
roll_log /tmp/otto-server.log
echo "web server: starting (traces -> data/logs/, raw stdio -> /tmp/otto-server.log)…"
"$PY" server.py >>/tmp/otto-server.log 2>&1 &
pids+=($!)

# Supervise: ANY child dying is fatal to the whole stack. A bare `wait` here blocked on
# ALL children, so a worker-only (or server-only) death left the survivors keeping the
# service "alive" — systemd/launchd never restarted, the UI kept accepting work, and no
# workflow progressed: a silent failure the in-worker terminal-state guarantee cannot
# cover, because it IS the worker. Exit non-zero so Restart=on-failure / KeepAlive
# SuccessfulExit=false relaunch the stack (Temporal workflows resume from history).
# No `wait -n` (macOS bash is 3.2); the sleep is backgrounded + waited so a SIGTERM is
# serviced immediately (same reason server.py is backgrounded above).
while :; do
  for p in "${pids[@]}"; do
    if ! kill -0 "$p" 2>/dev/null; then
      echo "run.sh: child $p exited — stopping the stack so the service manager restarts it" >&2
      exit 1
    fi
  done
  sleep 5 & wait $! || true
done
