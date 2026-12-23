<p align="center">
  <img src="docs/otto-mark.svg" width="96" alt="Otto">
</p>

<h1 align="center">Otto</h1>

<p align="center">
  A local orchestrator for your Claude Code agents — routes, gates, runs, verifies, remembers.
</p>

<p align="center">
  <a href="https://github.com/wonkylabz/otto/actions/workflows/test.yml"><img src="https://github.com/wonkylabz/otto/actions/workflows/test.yml/badge.svg" alt="tests"></a>
  <a href="https://github.com/wonkylabz/otto/releases"><img src="https://img.shields.io/github/v/tag/wonkylabz/otto?label=release" alt="release"></a>
  <img src="https://img.shields.io/badge/python-3.12%2B-blue" alt="python 3.12+">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="MIT"></a>
  <img src="https://img.shields.io/badge/runs%20on-Claude%20subscription-orange" alt="no API key">
</p>

<p align="center">
  <img src="docs/screenshots/chat.png" width="900" alt="A plan waiting for approval in the chat, next to the workflow pipeline">
</p>

Otto turns the subagents and skills already in your `~/.claude` into something you can hand
work to from chat, Slack, a cron, a webhook or a GitHub board — and trust the result. Every
request goes through the same pipeline:

```
  you ─▶ INGRESS ─▶ ROUTER ─▶ CLARIFY ─▶ PLAN ─▶ GATE ─▶ RUN ⇄ VERIFY ─▶ AUDIT
         (5 doors)  (pick an   (ask if   (preview  (approve  (judge +   (memory +
                     agent)    unclear)  the work)  writes)   retry×N)   audit log)

  a code change goes on:  isolated clone ─▶ DRAFT PR ─▶ REVIEW ⇄ FIX ─▶ QA (optional) ─▶ you
```

A request with several independent parts is split first, and the parts run side by side.

- **Your agents, not ours.** Discovers `~/.claude/{agents,skills}`, plugins and other repos'
  `.claude/`, and picks the right one per request. `/<name>` pins one.
- **Nothing writes without a plan you approved.** Reads run on their own; writes preview a
  read-only plan and wait for a real approval signal. Expiry declines, never approves.
  You can trade that away, and each way is off until you turn it on: an **auto-approve** setting
  (on a chat, a job, a webhook rule or Slack), a tool you mark safe, and
  [Factory mode](docs/guide.md#factory-mode), which also merges its own PRs on one repo.
- **Verified, not just finished.** A judge checks each attempt, feeds the critique back into
  the retry, and escalates the model on the last rung. A stuck or exhausted run lands on the
  **Needs-you** board — nothing fails silently.
- **One story per ticket.** A ticket's reviews, QA rounds, fixes and re-runs read as one
  timeline with the cause first, in the UI or with `./run.sh why 159`.
- **Durable.** Runs are Temporal workflows: they survive restarts, and approvals and
  clarifications are signals, not polling.
- **Code changes run in an isolated clone**, push a branch, open a draft PR, and get reviewed
  (and optionally QA'd) before you see them.
- **No API key.** Runs on your Claude subscription via `claude -p`. Local OpenAI-compatible
  models and Codex are opt-in backends with Claude as the fallback.

> [!WARNING]
> **Otto runs as you.** It executes an LLM's decisions on your machine with your Claude login,
> your `~/.claude` config and your tools, and its API has one credential with no roles. Keep it
> on `localhost`, don't reverse-proxy it, don't run it on a shared box.
> [SECURITY.md](SECURITY.md) is the threat model — read it first.

## Quick start

You need **Linux or macOS**, **Claude Code** (logged in) and **Python 3.12+**. For GitHub work
(PRs, reviews, the board) add the **`gh`** CLI, logged in. On Linux, install **`bwrap`** too
(`sudo apt install bubblewrap`). Without it, and always on macOS, a Claude run can read Otto's own
API token, and so could approve its own plan; `./.venv/bin/python doctor.py` tells you whether the
protection works. The installer brings the rest —
a venv, the Temporal CLI, `.env`, smoke tests and a background service that runs as you
(systemd `--user` on Linux, launchd on macOS):

```bash
git clone https://github.com/wonkylabz/otto && cd otto
./install.sh            # add --guided to be walked through models, repos, Slack…
./run.sh login          # prints a single-use login link for http://localhost:8765
```

The background service already runs Otto. If you skipped it, start Otto with `./run.sh` and log
in from a second terminal.

Register a repo under **Admin → Project repos**, then type a request that names it, here
`shop-api`:

| Try | What you will see |
|---|---|
| *"What changed in shop-api last week?"* | a read: it runs straight away, a judge checks the answer, and it lands in the chat |
| *"Add a CONTRIBUTING.md to shop-api"* | a write: a plan to approve first, then an isolated clone and a draft PR to review |

Picking a repo in the run options always means a write, so leave it alone for questions.

Or open Claude Code in the checkout and say *"set up Otto"* — the
bundled `otto-setup` skill configures it through Otto's own API.

<details>
<summary>Manual setup without the installer</summary>

```bash
sudo apt install -y python3-venv                  # Debian/Ubuntu; macOS ships it
# Temporal CLI -> ~/.temporalio/bin (linux_amd64; other platforms: see the release checksums.txt)
curl -sSfL -o temporal.tgz \
  https://github.com/temporalio/cli/releases/download/v1.8.0/temporal_cli_1.8.0_linux_amd64.tar.gz
echo "896c6132d6d969f84c3f2382a31abd9a67a06ed3008c1a37c3573fe81d730e4a  temporal.tgz" \
  | { sha256sum -c 2>/dev/null || shasum -a 256 -c; }
mkdir -p ~/.temporalio/bin && tar -xzf temporal.tgz -C ~/.temporalio/bin temporal
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
```

Re-running `./install.sh` is always safe. `python3 doctor.py` reports what is still
unconfigured; `systemd/install.sh` / `launchd/install.sh` (re)install just the service.
</details>

## A look around

<table>
  <tr>
    <td width="50%"><img src="docs/screenshots/admin.png" alt="Admin"><br><sub><b>Admin</b> — capabilities, per-phase models, MCP servers, repos, runtime settings</sub></td>
    <td width="50%"><img src="docs/screenshots/events.png" alt="Events"><br><sub><b>Events</b> — Slack (your account and/or a bot), GitHub PR reviews, webhooks, triggers</sub></td>
  </tr>
</table>

<p align="center">
  <img src="docs/screenshots/phone.png" width="260" alt="Otto on a phone">
  <br><sub>Works on a phone over a private tunnel — see <a href="docs/guide.md#from-your-phone">the guide</a>.</sub>
</p>

| Tab | What it is |
|---|---|
| **Chat** | the front door, the Needs-you board for anything parked, and workstreams that group every chat about one ticket or PR |
| **Jobs** | runbooks — a saved request on a cron or on demand, optionally posted to Slack |
| **Events** | the unattended ingresses (webhooks, Slack, board queue, GitHub PR reviews) and the attention sweep |
| **Board** | live and recent runs with stage, model and cost; **Debug** opens the ticket's whole timeline |
| **Factory** | a self-driving build loop on one repo: setup, spend and activity |
| **Memory** / **Knowledge** | facts, approaches and rules Otto learned, cleaned up automatically twice a day; documents you add for retrieval |
| **Audit** | immutable record of every action, including declined writes, plus health trends and timings |
| **Admin** | capabilities, backends, models and a model benchmark, MCP, repos, settings |

## When a run goes wrong

```bash
./run.sh why 159          # an issue number, an issue URL or any run id
```

```
gh-issue-159-acme-web  (4 runs, $1.92)

NOW: needs a human: merge failed  [run, 2026-12-22 15:52]
     GraphQL: Pull Request has merge conflicts (mergePullRequest)

2026-12-22 15:12  ✓ run: pass  (12m40s, claude-opus-5-6)
2026-12-22 15:21  ✗ review 1: fail  (1m45s, claude-opus-5-6)
                    [blocking][bug] the new role is never bound
2026-12-22 15:38  · review fix 1: done  (9m02s, claude-opus-5-6)
2026-12-22 15:44  ✓ review 2: pass  (1m10s, claude-opus-5-6)
2026-12-22 15:52  ! run: merge_failed
```

The same timeline is behind **Debug** on a board card. For trends rather than one ticket, use
Audit → Health or `./.venv/bin/python insights.py --since 7d`.

## Notifications

Approvals, questions and stuck runs push to your phone through ntfy. All of these are optional:

- **Quiet hours and a daily digest** hold the pushes you don't need to act on and send them as one.
- **Attention sweep** reads your GitHub notifications and chosen Slack channels every few hours
  and pings only what matters to you, in your own words. It never replies or starts a run.

## Five ways in

| Ingress | |
|---|---|
| **Web chat** | the only interactive one — clarifies, waits for your approval |
| **Jobs** | Temporal Schedules; a runbook's prose *is* its approved plan |
| **Webhooks** | `POST /api/events/<cap>`, HMAC-signed over body and timestamp, replay-protected |
| **GitHub board** | Projects v2 as a queue — moving a card to **Ready** is the approval |
| **Slack** | DMs and @-mentions, as you, as a bot user, or both ([docs/slack.md](docs/slack.md)) |

All five normalize into the same workflow with the same verification and audit; only who
approves a write differs. Otto can also watch for GitHub PRs that ask for your review: it drafts
the review and leaves it for you to post.

## Backends

| | Runs | Auth | MCP |
|---|---|---|---|
| **Claude** (default) | `claude -p` | your subscription | yes, incl. claude.ai connectors |
| **Local** | OpenAI-style tool loop | your endpoint's key | stdio servers, ranked and capped |
| **Codex** | `codex exec` under `bwrap` | `codex login` or an endpoint | none |

Routing, clarification, planning, judging and memory GC each have their **own** model tier —
a cheap local model can do the plumbing while execution stays on Claude. A local or Codex
model that can't serve a run falls back to Claude unless you make that illegal
(`OTTO_LOCAL_FALLBACK=0`).

## Safety, in one list

- Writes preview a plan and require explicit approval; scheduled writes are skipped unless the
  job opts in. **What skips this, once you turn it on:** any auto-approve setting (chat, job,
  webhook rule, Slack), tools you mark safe, and Factory mode, where tickets on one repo run
  without a gate and a PR that passes review and QA merges itself.
- Path deny rules, independent of the gate: Otto's state, your credential stores and every
  registered checkout are denied — through Bash too.
- A global **Pause** stops every ingress starting new work; it never kills what's running.
- Per-run cost budgets downshift the model, then stop and ask a human.
- Everything leaving the box (Slack, ntfy, GitHub, webhooks) is scrubbed of credential-shaped
  strings. The audit log is immutable.
- Secrets resolve through one helper command (`OTTO_SECRET_COMMAND`) so they can live in your
  password manager, never in the UI.

## Going further

- [docs/guide.md](docs/guide.md) — working on repos, factory mode, phone access, configuration
  and secrets, the gotchas.
- [docs/operating.md](docs/operating.md) — the service, restart discipline, updating.
- [docs/slack.md](docs/slack.md) — both Slack identities, scope by scope.
- [docs/testing.md](docs/testing.md) — the suite, the regression corpus, guard tests.
- [SECURITY.md](SECURITY.md) — the threat model.
- `CLAUDE.md` + `.claude/rules/` — the maintainer's guide, one file per layer.

## Contributing

```bash
./.venv/bin/python run_tests.py      # never bare python3 — it has no temporalio
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the setup, the regression corpus and the two
ratchets that will fail your first PR if nobody warns you.

## License

[MIT](LICENSE).
