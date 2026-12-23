"""Thin wrapper around headless Claude Code. Used INSIDE Temporal activities
(never inside workflow code - subprocess calls are non-deterministic).

Runs `claude -p` with `--output-format stream-json` (issue #89) so the full exchange —
assistant turns, tool calls, tool results — streams out line-by-line while the turn
executes. Each event is appended to a per-run transcript (`data/transcripts/
<wid>-a<attempt>.jsonl`) as it arrives, which is what the run-detail view, live chat
progress, and the mid-attempt budget kill consume. The FINAL `result` event carries the
exact same fields the old `--output-format json` object did (result / total_cost_usd /
usage / session_id / is_error), so run_json's return contract is unchanged and callers
(and their test mocks) don't know the difference.
"""
import json
import os
import re
import selectors
import signal
import subprocess
import threading
import time

import config
import file_safety
import privacy

TRANSCRIPTS = os.path.join(config.DATA_DIR, "transcripts")


def plan_transcript_path(wid):
    """The plan preview's transcript. The preview is a full agentic `claude -p` pass with
    PLAN_TOOLS, but it wrote nothing here — so its tool calls were invisible in Debug and the
    board's model chip (which resolves the model BY reading a transcript) stayed blank for the
    whole phase, which reads as "no model is running". Its own name, not `-a0`, so nothing
    that enumerates execution attempts mistakes it for one."""
    return os.path.join(TRANSCRIPTS, f"{wid}-plan.jsonl")


def transcript_path(wid, attempt):
    """Canonical transcript location for one execution attempt of one workflow."""
    return os.path.join(TRANSCRIPTS, f"{wid}-a{attempt}.jsonl")


def partial_path(transcript):
    """The live DRAFT of the reply an attempt is writing, beside its transcript. Its own file,
    not transcript lines: a token delta per line would bury every tool call the Debug drawer and
    the supervisor read, and swell `events` into a number that measures nothing."""
    return transcript[:-len(".jsonl")] + ".partial" if transcript else None


class PartialSink:
    """Accumulates the reply as it streams and rewrites the draft file, throttled. Scrubbed like
    a transcript line and swapped in atomically, so a reader never sees half a write. Both
    runtimes feed it; a write failure costs the draft, never the run."""

    EVERY_S = 0.25

    def __init__(self, transcript):
        self.path = partial_path(transcript)
        self.text, self._at = "", 0.0

    def reset(self):
        self.text = ""

    def add(self, delta):
        if not self.path or not delta:
            return
        self.text += delta
        if time.time() - self._at >= self.EVERY_S:
            self.flush()

    def flush(self):
        if not self.path or not self.text:
            return
        self._at = time.time()
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                f.write(privacy.redact(self.text))
            os.replace(tmp, self.path)
        except OSError:  # noqa: BLE001 - a lost draft must never break the run
            pass


def _feed_partial(partial, event):
    """Route one top-level `stream_event` into the draft. A subagent's (`parent_tool_use_id`) is
    not the reply, and a new message starts a new draft."""
    if event.get("parent_tool_use_id"):
        return
    ev = event.get("event") or {}
    if ev.get("type") == "message_start":
        partial.reset()
    elif ev.get("type") == "content_block_delta":
        delta = ev.get("delta") or {}
        if delta.get("type") == "text_delta":
            partial.add(delta.get("text") or "")
    elif ev.get("type") == "message_stop":
        partial.flush()


def keep_walled_transcript(transcript, wall):
    """Move a walled local pass's transcript aside before a Claude re-dispatch truncates it.

    Both writers open the SAME path `w` (`local_runtime.run_json`, `run_json` below), so a
    recovery erased its own evidence: `/api/run/detail` showed a clean Claude-written result and
    nothing anywhere said the chosen model had failed. The wall itself only ever reached a trace
    line in a worker log under /tmp, which a service restart wipes.

    A sibling name, not the canonical one — `server._run_model` resolves a run's model BY reading
    the canonical transcript, and that must stay the pass that produced the result. The suffix is
    unparseable as an attempt number, so nothing enumerating attempts picks it up.

    THE ONE impl: the plan preview (`plans`) and the execution ladder (`engine.run_attempt`) hit
    the same wall through the same two writers, so which layer noticed it must not change whether
    the evidence survives."""
    if not transcript or not os.path.exists(transcript):
        return
    try:
        os.replace(transcript, transcript.replace(".jsonl", f"-walled-{wall}.jsonl"))
    except OSError:  # noqa: BLE001 - keeping evidence must never break the run
        pass


def transcript_line(event):
    """One transcript line: serialize if needed, scrub credentials, terminate with a newline.

    THE ONE WRITER for both backends (`local_runtime._emit` routes here too), because a
    transcript records what a run actually did — including the times it handled a credential.
    `web-51db95a8` is what that costs: the model reconstructed a live Atlassian API token out
    of an editor history cache and passed it on a curl command line, so it landed in the tool
    argv, in the tool result, and eleven times over in the file, readable for the whole
    `TRANSCRIPT_TTL_H` window by anything running as this user.

    Scrubbing the SERIALIZED line, not the event tree, is deliberate: a secret is as likely to
    be inside a Bash command string as in a field of its own. The line still parses only because
    `REDACTED` carries no quote, backslash or newline AND no pattern consumes one — the k/v rule
    once ate the `\\` of an escaped quote and broke the line (`RedactTests`).
    `privacy.redact` is idempotent, so a line that arrives already scrubbed is unchanged."""
    line = event if isinstance(event, str) else json.dumps(event)
    line = privacy.redact(line)
    return line if line.endswith("\n") else line + "\n"


def child_env():
    """The environment every `claude` subprocess is spawned with (issue #72).

    NOT `os.environ`. `claude -p` launches MCP servers of its own — Otto's via `--mcp-config`
    and every def in the operator's `~/.claude.json`, since `--strict-mcp-config` is set only
    on tool-free calls — so whatever the CLI inherits, third-party `npx -y <package>` code
    inherits too. `run.sh` exports the repo's gitignored `.env` into the worker, which made
    that exactly the leak issue #28 closed on the local backend and no more.

    The strip itself lives in `mcp_client` with its local-backend twin, so there is one list
    of what counts as Otto's credential material. Imported at call time: `mcp_client` imports
    THIS module, so the dependency can only run one way at import time."""
    import mcp_client            # noqa: PLC0415 — deferred, mcp_client imports claude_cli
    return mcp_client.claude_env()


def kill_tree(proc):
    """SIGKILL the child's whole process GROUP, not just the child.

    `proc.kill()` reaches `claude` alone. A watchdog firing mid `Bash(terraform apply ...)`
    therefore left the command — and Claude Code's own MCP servers — running while the ladder
    started a retry in the same workspace. Measured: killing a `bash -c "sleep 30; ..."` child
    left `sleep` behind. Every child Otto kills is spawned with `start_new_session=True`, so
    the group id IS the child's pid and no bystander shares it.

    Falls back to `proc.kill()` when there is no group to signal (the process is already
    reaped, or a test double stands in for it) — a teardown must never raise.
    """
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        return
    except (OSError, AttributeError, TypeError):
        pass          # no pid, no group, or already reaped — fall through to the plain kill
    try:
        proc.kill()
    except (OSError, AttributeError):
        pass


def gc_transcripts(ttl_h=None):
    """Best-effort sweep of transcripts older than the TTL (mirrors workspace.gc) — run
    opportunistically before each captured run so the directory can't grow forever."""
    ttl_h = config.TRANSCRIPT_TTL_H if ttl_h is None else ttl_h
    if not os.path.isdir(TRANSCRIPTS):
        return
    cutoff = time.time() - ttl_h * 3600
    for name in os.listdir(TRANSCRIPTS):
        p = os.path.join(TRANSCRIPTS, name)
        try:
            if name.endswith((".jsonl", ".partial", ".partial.tmp")) and os.path.getmtime(p) < cutoff:
                os.unlink(p)
        except OSError:
            pass


def assistant_texts(path):
    """Every assistant text block a transcript holds, in order, stripped and non-empty.

    Both backends write the SAME `{"type":"assistant","message":{"content":[{"type":"text",…}]}}`
    shape (`local_runtime._assistant_event` exists to make that true), so one reader serves all
    three. Best-effort by contract: a missing, swept, truncated or half-written file yields []
    rather than raising — every caller is recovering from something already, and a reader that
    throws turns a degraded result into a dead run.
    """
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for raw in f:
                try:
                    ev = json.loads(raw)
                except ValueError:
                    continue                    # a torn final line: the rest is still good
                if not isinstance(ev, dict) or ev.get("type") != "assistant":
                    continue
                msg = ev.get("message")
                if not isinstance(msg, dict):
                    continue
                for block in msg.get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text = str(block.get("text") or "").strip()
                        if text:
                            out.append(text)
    except (OSError, TypeError):
        return []
    return out


# A PUBLISH is a tool call that put something in front of other people: it cannot be retracted,
# so a retry repeats it. Matched on the tool's own words: MCP names are verb-first in every
# spelling (snake, kebab, camel), a `get`/`list`/`read` lead is a read, a draft is not sent.
_PUBLISH_VERBS = {"send", "post", "reply", "forward", "publish", "comment", "schedule"}
_PUBLISH_CREATES = {"issue", "page", "pages", "pull", "incident", "event", "ticket", "message"}
_READ_LEADS = {"get", "list", "read", "search", "query", "fetch", "find", "lookup", "download"}
_PUBLISH_SHELL = re.compile(
    r"\bgh\s+(?:pr|issue)\s+(?:create|comment|review)\b"
    r"|\bgh\s+api\b[^|;&]*(?:-X\s*|--method[\s=]+)(?:POST|PATCH|PUT)\b"
    r"|hooks\.slack\.com/|slack\.com/api/chat\.(?:postMessage|scheduleMessage)"
    r"|discord(?:app)?\.com/api/webhooks/", re.I)
# What a publish was AIMED at — enough for a human to find it, never its content.
_PUBLISH_TARGET_KEYS = ("channel_id", "channel", "thread_ts", "to", "repo", "issueIdOrKey",
                        "issue_number", "pull_number", "pageId", "parent", "calendarId")


def _tool_words(name):
    tool = str(name).rsplit("__", 1)[-1]
    tool = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", tool)
    return [w for w in re.split(r"[^a-z0-9]+", tool.lower()) if w]


def is_publish(name, tool_input=None, *, repo_mode=False):
    """Whether one tool call published something. `repo_mode`: a PR opened from Otto's own
    workspace is the deliverable Otto manages — a retry amends that branch, never a second PR."""
    if not isinstance(tool_input, dict):
        tool_input = {}
    if name in ("Bash", "shell"):
        cmd = str(tool_input.get("command") or "")
        if repo_mode:
            cmd = re.sub(r"\bgh\s+pr\s+create\b", "", cmd)
        return bool(_PUBLISH_SHELL.search(cmd))
    if not str(name).startswith("mcp__"):
        return False
    words = _tool_words(name)
    if "draft" in words:
        return False
    # The FIRST verb decides: a server prefix (`slack_get_comment`) must not hide a read.
    for i, w in enumerate(words):
        if w in _READ_LEADS:
            return False
        if w in _PUBLISH_VERBS:
            return True
        if w == "create":
            return bool((_PUBLISH_CREATES | _PUBLISH_VERBS) & set(words[i + 1:]))
    return False


def _publish_label(name, tool_input):
    if not isinstance(tool_input, dict):
        tool_input = {}
    if name in ("Bash", "shell"):
        return f"{name}: {str(tool_input.get('command') or '')[:120]}"
    where = ", ".join(f"{k}={tool_input[k]}" for k in _PUBLISH_TARGET_KEYS
                      if isinstance(tool_input, dict) and tool_input.get(k) not in (None, ""))
    return f"{name}" + (f" ({where})" if where else "")


def _note_publish_event(ev, path, calls, failed, order):
    """Fold one transcript event into `published_actions`' call table."""
    if not isinstance(ev, dict):
        return
    item = ev.get("item")
    if (ev.get("type") == "item.completed" and isinstance(item, dict)
            and item.get("type") == "command_execution"):
        key = ("codex", len(order))
        calls[key] = ("shell", {"command": item.get("command")})
        order.append(key)
        if item.get("exit_code") not in (None, 0):
            failed.add(key)
        return
    msg = ev.get("message")
    for block in (msg.get("content") if isinstance(msg, dict) else None) or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use" and block.get("name"):
            key = (path, str(block.get("id")))
            calls[key] = (str(block["name"]), block.get("input"))
            order.append(key)
        elif block.get("type") == "tool_result" and block.get("is_error"):
            failed.add((path, str(block.get("tool_use_id"))))


def _tool_calls(paths):
    """(name, input) for every tool call the transcript(s) record that did not come back an ERROR,
    in order. Best-effort like `assistant_texts`: an unreadable file contributes nothing."""
    calls, failed = {}, set()
    order = []
    for path in paths:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for raw in f:
                    try:
                        _note_publish_event(json.loads(raw), path, calls, failed, order)
                    except Exception:  # noqa: BLE001 - one bad line must not hide the rest
                        continue
        except OSError:
            continue
    return [calls[k] for k in order if k not in failed]


def skills_loaded(paths):
    """The skills an attempt loaded with the Skill tool, in order, each once."""
    names = [str(i.get("skill") or "").strip() for n, i in _tool_calls(paths)
             if n == "Skill" and isinstance(i, dict)]
    return list(dict.fromkeys(n for n in names if n))


def _publish_calls(paths, *, repo_mode=False):
    """(name, input, label) for every publish the transcript(s) record, in order — the one walk
    `published_actions` and `published_posts` share, so the ladder's stop and the judge's evidence
    can never disagree on what counted as a publish.

    Counted unless its result came back an ERROR: a call with no result at all (killed mid-call)
    may well have landed, and the cost of a phantom is one needs-you card, not a duplicate post.
    Reads both shapes — Claude/local `tool_use`+`tool_result`, Codex `command_execution`."""
    out = []
    for name, tool_input in _tool_calls(paths):
        try:
            if is_publish(name, tool_input, repo_mode=repo_mode):
                out.append((name, tool_input, _publish_label(name, tool_input)))
        except Exception:  # noqa: BLE001 - fail CLOSED: unclassifiable costs a card, not a repost
            out.append((name, tool_input, f"{name} (unclassified)"))
    return out


def published_actions(paths, *, repo_mode=False):
    """Every publish an attempt's transcript(s) record, in order, as short labels."""
    return [label for _, _, label in _publish_calls(paths, repo_mode=repo_mode)]


# A post's body is bounded here only so one runaway payload can't bloat the activity result; the
# judge clips again, with its own marker, to its prompt budget.
_POST_BODY_CHARS = 20_000


def _publish_body(name, tool_input):
    """What one publish put in front of people — every field of its input except the target keys
    (already in the label). Field-agnostic on purpose: `text`, `message`, `body`, `markdown`,
    `blocks` all occur, and a list of known names misses the next server's spelling."""
    if not isinstance(tool_input, dict):
        return str(tool_input or "")
    if name in ("Bash", "shell"):
        return str(tool_input.get("command") or "")
    parts = []
    for k, v in tool_input.items():
        if k in _PUBLISH_TARGET_KEYS or v in (None, "", [], {}):
            continue
        parts.append(f"{k}: {v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}")
    body = "\n".join(parts)
    if len(body) > _POST_BODY_CHARS:
        body = body[:_POST_BODY_CHARS] + f"\n[CUT at {_POST_BODY_CHARS} of {len(body)} characters]"
    return body


def published_posts(paths, *, repo_mode=False):
    """Every publish as {target, text}: the label plus the CONTENT it sent, read off the tool
    call's own input. The judge needs it because it otherwise sees only the final report — a cap
    whose contract shapes the POST was failed for a report not repeating what the post carried.
    The transcript is scrubbed as written (`transcript_line`), so this carries no raw secret."""
    calls = _publish_calls(paths, repo_mode=repo_mode)
    out, total = [], 0
    for i, (name, tool_input, label) in enumerate(calls):
        if total >= _POST_BODY_CHARS:
            # The judge reads far less than this; a cap posting per item must not ride every
            # rung's activity payload toward Temporal's size limit. Counted, never dropped silently.
            out.append({"target": f"{len(calls) - i} more publish(es)",
                        "text": "[NOT shown: past the content budget]"})
            break
        text = _publish_body(name, tool_input)
        total += len(text)
        out.append({"target": label, "text": text})
    return out


def _drain(stream, sink):
    """Read a pipe to EOF into `sink` (list) from a thread, so a chatty stderr can never
    fill its pipe buffer and deadlock the child while we're blocked reading stdout."""
    try:
        sink.append(stream.read() or "")
    except (OSError, ValueError):
        pass


def open_transcript(path, meta, *, gc=None):
    """Start a transcript at `path` and write its self-describing `otto-meta` first line.

    The ONE bootstrap for all three backends. It was four lines copied into `claude_cli`,
    `codex_cli` and `local_runtime`, and the reason each step is there is not obvious from
    reading them:

    - the stale file at this path is TRUNCATED first, because a re-dispatch after a wall reuses
      the path and a half-written transcript from the dead attempt would read as this one's;
    - it is then reopened in APPEND mode rather than kept as the "w" handle, because the
      supervisor appends its checkpoint lines to the same path from a background thread through a
      second fd, and O_APPEND is what makes two fds interleave at EOF instead of clobbering;
    - `gc` runs first so the sweep never races the file just created.

    `gc` defaults to `gc_transcripts`; `local_runtime` passes its own session sweep. Returns the
    sink, or None when `path` is falsy (a run with no transcript)."""
    if not path:
        return None
    (gc or gc_transcripts)()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").close()
    sink = open(path, "a")
    sink.write(transcript_line(meta))
    sink.flush()
    return sink


def close_transcript(sink, *, stderr="", timed_out=False, timeout=None, after_result=False):
    """Write a subprocess turn's closing records and close the sink. Safe with `sink=None`.

    `after_result` separates the two cases one line used to conflate: a turn the watchdog CUT
    OFF, and a finished turn whose process was merely slow to exit. Only the first is a timeout,
    and reading it as one spent a rung of `max_harness_retries` on a turn that had succeeded."""
    if not sink:
        return
    if stderr:
        sink.write(transcript_line({"type": "stderr", "text": stderr[:20_000]}))
    if timed_out:
        sink.write(transcript_line({"type": "otto-timeout", "after_s": timeout,
                                    "after_result": after_result}))
    sink.close()


def arm_watchdog(proc, timeout):
    """Arm the turn's wall clock. Returns (timed_out_event, timer); the caller cancels the timer
    in its own `finally`. The event is what tells the teardown a kill happened rather than an
    ordinary exit."""
    timed_out = threading.Event()

    def _kill():
        timed_out.set()
        kill_tree(proc)

    timer = threading.Timer(timeout, _kill)
    timer.start()
    return timed_out, timer


def watch_abort(proc, abort):
    """Kill `proc` if the supervisor signals an abort. No-op when `abort` is None.

    POLLS rather than waiting outright so the thread dies with the child — a bare wait() leaks
    one blocked-forever daemon thread per run."""
    if abort is None:
        return

    def _abort_watch():
        while proc.poll() is None:
            if abort.wait(0.5):
                kill_tree(proc)
                return

    threading.Thread(target=_abort_watch, daemon=True).start()


_AFTER_EXIT_BYTES = 1 << 20      # more than a pipe holds


def stream_lines(proc):
    """The child's stdout by line, ending when the CHILD does. EOF alone is not enough: a process
    it left behind can hold the pipe open, and the turn would never end."""
    try:
        fd = proc.stdout.fileno()
    except (AttributeError, OSError):        # not a real pipe
        yield from proc.stdout
        return
    os.set_blocking(fd, False)      # a process left behind can take the bytes select just saw
    parts, after = [], 0            # parts: the line so far, joined once so a long one stays cheap
    with selectors.DefaultSelector() as sel:
        sel.register(fd, selectors.EVENT_READ)
        while after < _AFTER_EXIT_BYTES:
            dead = proc.poll() is not None        # before the read: then all it wrote is in the pipe
            if not sel.select(0 if dead else 0.5):
                if dead:
                    break
                continue
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                break
            after += len(chunk) if dead else 0
            *lines, rest = chunk.split(b"\n")
            for line in lines:
                yield b"".join((*parts, line)).decode("utf-8", "replace") + "\n"
                parts = []
            parts.append(rest)
    if any(parts):
        yield b"".join(parts).decode("utf-8", "replace")


def drain_stderr(proc):
    """Start draining the child's stderr. Returns (thread, buf); `buf[0]` holds the text once
    joined. Unread, a chatty child fills the pipe buffer and blocks on its own write."""
    buf = []
    thread = threading.Thread(target=_drain, args=(proc.stderr, buf), daemon=True)
    thread.start()
    return thread, buf


def _note_tools(event, seen, worked, failed):
    """Record which tools this turn called, and whether each call actually RETURNED anything.

    A `--allowedTools` list does not describe the real grant: a subagent cap contributes its own
    `tools:` frontmatter and MCP servers are inherited from the user's config, so what a turn can
    reach is routinely a superset. But "was called" is not "was available" either — a connector
    the operator has not granted answers every call with "you haven't granted it yet". Both halves
    matter to the judge: crediting a refused tool as present makes a truthful "that source was
    blocked" read as an invented excuse (measured on probe-e2e-0001).

    `seen` maps tool_use id -> name so a later `tool_result` can be attributed. Best-effort and
    total: an unrecognised shape adds nothing and never raises, because a transcript detail must
    not be able to break a run."""
    try:
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name"):
                seen[block.get("id")] = str(block["name"])
            elif block.get("type") == "tool_result":
                name = seen.get(block.get("tool_use_id"))
                if name:
                    (failed if block.get("is_error") else worked).add(name)
    except Exception:  # noqa: BLE001 - observability must never break the stream loop
        pass


@file_safety.one_turn
def run_json(prompt, allowed_tools=None, model=None, timeout=900, mcp_config_path=None,
             resume_session=None, system_context=None, cwd=None, transcript=None,
             on_event=None, abort=None, meta=None, permission_mode=None,
             disallowed_tools=None, setting_sources=None, strict_mcp=False, steer=None,
             effort=None, bare_system=None):
    """One headless Claude Code turn. Returns the parsed final `result` event — the same
    dict shape `--output-format json` produced. With `transcript` set, every stream event
    (and stderr) is appended there as it arrives; without it, nothing is captured (the
    cheap gateway tiers pass no transcript).

    `on_event` is the stream-loop watcher seam (issue #143; also where the mid-attempt
    budget kill #100 and activity heartbeats #133 plug in): called with each parsed stream
    event, on the reader thread. Watcher errors are swallowed — a watcher can observe but
    never break the run — and the callback must return fast (it blocks stream reading).

    `abort` (a supervisor.Abort) is the ENFORCE-mode kill switch: when the supervisor sets
    it mid-attempt, the child is killed and the call returns an error dict carrying the
    supervisor's reason — the verify ladder folds it into the next attempt.

    `steer` (a supervisor.Steer) is the non-destructive counterpart: instructions queued on it
    are written to the LIVE child as extra user messages, which it consumes at its next turn
    boundary without losing any context. That requires a different invocation — the prompt moves
    off argv and onto stdin under `--input-format stream-json` — so it is taken ONLY when a
    steer channel is passed, and every unsteered call keeps the exact argv it always had.
    Measured against claude 2.1.251: an instruction written at t=9s of a five-step task was
    consumed when the in-flight tool call returned at t=13.5s and redirected the agent."""
    # Streaming stdin is what makes mid-run steering possible; it also changes the child's exit
    # contract (see the read loop — it no longer EOFs on its own once the result arrives, it
    # waits for more input), so the two are introduced together and never apart.
    streaming_in = steer is not None
    cwd = cwd or file_safety.scratch_dir(transcript, resume_session)
    cmd = ["claude", "-p", "--output-format", "stream-json", "--verbose"]
    if streaming_in:
        # --replay-user-messages echoes our injected messages back on stdout, so the transcript
        # shows the steer in the position the model actually received it — the same reason
        # `system_context` is recorded in the meta line: a transcript that cannot say what the
        # model was told cannot be debugged.
        cmd += ["--input-format", "stream-json", "--replay-user-messages"]
    else:
        cmd.insert(2, prompt)
    if model:
        cmd += ["--model", model]
    # How hard the model thinks. Normalized here rather than trusted: an unknown value is a
    # WARNING on stderr, not a failure, so the run silently proceeds at the default effort while
    # every caller believes it applied (see config.effort_level).
    effort = config.effort_level(effort)
    if effort:
        cmd += ["--effort", effort]
    # Only a transcript has a reader for thinking (the debug drawer); a cheap tier gains nothing.
    if transcript and config.setting("thinking_display") == "summarized":
        cmd += ["--thinking-display", "summarized"]
    # Token deltas feed the chat's live draft (`PartialSink`); only a transcript has a reader.
    if transcript:
        cmd += ["--include-partial-messages"]
    # `--permission-mode plan` is how the read-only PLAN preview reads private tickets: without
    # it, a SCOPED Bash allow (e.g. Bash(gh issue view:*)) still trips Claude Code's command
    # classifier, which gates any NETWORK command to interactive approval that a headless
    # `claude -p` can never satisfy ("This command requires approval") — so `gh issue view`
    # died and the planner fell back to "I could not read issue #N". Plan mode reclassifies the
    # scoped read-only network commands as allowed AND independently forbids every mutation
    # (Write/Edit and outward-facing bash like `gh pr create`/`git push`), so it also hardens
    # the preview. (Blanket `Bash` in READ/WRITE_TOOLS bypasses the classifier, so normal
    # execution never hit this — the bug was isolated to the scoped PLAN_TOOLS pass.)
    # ALWAYS explicit: omitted, the run inherits the OPERATOR's interactive `defaultMode` from
    # ~/.claude/settings.json. Under "auto" a classifier vetted every Bash call of an unattended
    # run and refused ordinary ones (a QA reproduction loop), which no headless run can answer.
    # Otto's grant is `--allowedTools` + the `file_safety` deny rules + the approval gate.
    cmd += ["--permission-mode", permission_mode or "default"]
    if allowed_tools:
        cmd += ["--allowedTools", *allowed_tools]
    # `--allowedTools` is a PERMISSION filter — every built-in tool, skill and agent stays in
    # the system prompt regardless, re-read on every turn of every attempt. `--disallowedTools`
    # is what actually unloads them (config.DISALLOWED_TOOLS / ALL_BUILTIN_TOOLS). Beyond the
    # token bill this is a quality lever: a small model picking from ~35 tools it may not use
    # follows instructions worse than one shown the 10 it may.
    if disallowed_tools:
        cmd += ["--disallowedTools", *disallowed_tools]
    # `user` skips project+local setting sources. When these runs still started in the worker's
    # own directory, Otto's own CLAUDE.md (a guide to editing Otto) was being loaded into every run that
    # isn't anchored to a repo of its own — thousands of tokens per turn of instructions about
    # an unrelated codebase. Only ever passed when there is no cwd (engine.run_attempt): a
    # repo-mode or project cap MUST keep its repo's CLAUDE.md and .claude/ config.
    # `is not None`, not truthiness: "" is a MEANINGFUL value — it loads no settings sources at
    # all, which is the only way to run with no CLAUDE.md whatsoever. Omitting the flag is NOT
    # that; the CLI then defaults to user+project+local, i.e. strictly MORE than "user". Measured
    # from a neutral cwd, asking for a path that only the user's global CLAUDE.md defines:
    # `--setting-sources user` answered it, no flag answered it, `--setting-sources ""` said NONE.
    if setting_sources is not None:
        cmd += ["--setting-sources", setting_sources]
    # Unconditional path deny-list (file_safety.py) — the one write guard that does not depend on
    # a human reading a plan. Applied to EVERY turn including the plan preview: `--permission-mode
    # plan` already forbids mutations, but the deny costs nothing there and means no call site can
    # forget it. `--settings` takes inline JSON, so there is no temp file to manage.
    #   Order matters only in that this must not be merged into `disallowed_tools`: the same rule
    # on --disallowedTools is accepted and does nothing (see file_safety's docstring).
    deny = file_safety.settings_arg(allow_cwd=cwd)
    if deny:
        cmd += ["--settings", deny]
    if mcp_config_path:
        cmd += ["--mcp-config", mcp_config_path]
    # Only for calls that use no tools at all — Otto adds no MCP servers of its own
    # (policy.active_mcp_config is normally None), so the servers a capability needs are
    # INHERITED from the user's config and `--strict-mcp-config` would strip every one.
    if strict_mcp:
        cmd += ["--strict-mcp-config"]
    if resume_session:
        cmd += ["--resume", resume_session]
    if bare_system:     # a call that uses no tools: no tool definitions, and this system prompt only
        cmd += ["--tools", "", "--system-prompt", bare_system]
    if system_context:
        cmd += ["--append-system-prompt", system_context]

    # `stdin` is passed ONLY when steering, so an unsteered call reaches Popen with byte-identical
    # arguments to the ones it always had — the pre-steering invocation is the well-tested one and
    # must not become a special case of the new one.
    # `start_new_session` is what makes the kill paths able to reach the whole tree: it gives
    # the child its own process group, so `kill_tree` can signal the group without touching
    # the worker or its siblings.
    env, temp = child_env(), file_safety.temp_dir(cwd)
    env.setdefault("TMPDIR", temp)                      # an operator's own choice wins
    env.setdefault("CLAUDE_CODE_TMPDIR", env["TMPDIR"])
    if streaming_in:
        # The read loop ends on the first `result`, before a background task can report back.
        env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"
    proc = subprocess.Popen(file_safety.claude_argv(cmd, cwd=cwd, keep=[mcp_config_path], temp=temp), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            cwd=cwd, start_new_session=True, env=env,
                            **({"stdin": subprocess.PIPE} if streaming_in else {}))
    send_lock = threading.Lock()

    def _close_stdin():
        if getattr(proc, "stdin", None) is not None:
            try:
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass

    def _send_user(text):
        """Write one user message to the live child. False once the pipe is gone (the child
        exited, or the watchdog/abort killed it) — never raises: an undeliverable steer must
        cost a log line, not the attempt."""
        with send_lock:
            if getattr(proc, "stdin", None) is None or proc.poll() is not None:
                return False
            try:
                proc.stdin.write(json.dumps(
                    {"type": "user",
                     "message": {"role": "user",
                                 "content": [{"type": "text", "text": text}]}}) + "\n")
                proc.stdin.flush()
                return True
            except (BrokenPipeError, ValueError, OSError):
                return False

    if streaming_in:
        _send_user(prompt)
    # A meta first line so the transcript is self-describing (the stream itself never
    # echoes the invocation). Consumers skip unknown types. `meta` lets the caller stamp
    # extra facts (e.g. fallback_from when this run replaces a failed local attempt —
    # the board's model chip reads them).
    # `system_context` is recorded ALONGSIDE the prompt, not folded into it. Everything Otto
    # tells a run that is not the request itself travels this argument — the approved plan,
    # the workspace-mismatch note, the output contract, recalled memory — and none of it was
    # in the transcript, so Debug could not answer "what was this model actually told?".
    # Measured the hard way: a check for the mismatch note in `prompt` came back False on a
    # run that had been given one, because the note was never in that field to begin with.
    sink = open_transcript(transcript, {
        "type": "otto-meta", "prompt": prompt, "model": model,
        "system_context": system_context,
        # Same reason as system_context: effort changes what the model did, so a
        # transcript that cannot say which level served the run cannot answer "was this
        # a max-effort attempt or not?".
        "effort": effort,
        "cwd": cwd, "at": time.time(),
        "supervised": on_event is not None, **(meta or {})})
    timed_out, watchdog = arm_watchdog(proc, timeout)
    steer_thread = None
    if steer is not None:
        def _steer_watch():
            # Same shape as _abort_watch: poll so the thread dies with the child instead of
            # leaking one blocked forever. Deliveries land between turns because that is when
            # the CLI reads stdin — never mid-tool-call.
            while proc.poll() is None:
                for instruction in steer.take():
                    ok = _send_user(config.STEER_MESSAGE.format(instruction=instruction))
                    # Own fd, not `sink`: the supervisor already appends through a second
                    # O_APPEND handle for exactly this reason — two threads sharing one file
                    # object interleave, two O_APPEND fds do not.
                    if transcript:
                        try:
                            with open(transcript, "a") as f:
                                f.write(transcript_line({"type": "otto-steer",
                                                         "at": time.time(),
                                                         "text": instruction,
                                                         "delivered": ok}))
                        except OSError:
                            pass
                time.sleep(0.5)
        steer_thread = threading.Thread(target=_steer_watch, daemon=True)
        steer_thread.start()

    stderr_thread, stderr_buf = drain_stderr(proc)
    watch_abort(proc, abort)

    final, tail = None, ""
    # Every tool the turn ACTUALLY called, harvested from the stream it is already parsing.
    # This is the only ground truth about the grant: `allowed_tools` is a FLOOR, not the set —
    # an `agent` cap's own `tools:` frontmatter and every inherited MCP server add to it. Handing
    # the judge the floor as if it were exhaustive is what made it call real Calendar/Gmail/Slack
    # results fabricated (see judging.verify).
    seen, worked, failed = {}, set(), set()
    partial = PartialSink(transcript)
    try:
        for line in stream_lines(proc):
            if line.startswith('{"type":"stream_event"'):
                try:
                    _feed_partial(partial, json.loads(line))
                except ValueError:
                    pass
                continue
            if sink:
                sink.write(transcript_line(line))
                sink.flush()                     # live tailers (chat progress) see it now
            tail = line
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if on_event is not None:
                try:
                    on_event(event)
                except Exception:  # noqa: BLE001 - a watcher must never break the run
                    pass
            if isinstance(event, dict):
                if event.get("type") == "result":
                    final = event
                    if streaming_in:
                        # With stdin still open the child waits for another message instead of
                        # ending the stream, so the read loop would block until the watchdog
                        # killed it and the attempt would report "(timed out)" having already
                        # succeeded. The result event IS the end of the turn: stop reading and
                        # let `finally` close stdin, which is what lets the child exit.
                        break
                _note_tools(event, seen, worked, failed)
        # Closing stdin is what tells a streaming-input child the turn is over; it must happen
        # BEFORE the wait or the wait is the hang. Repeated in `finally` because every early
        # exit from this block (abort kill, watchdog, a raise) needs it too, and close() twice
        # is a no-op.
        _close_stdin()
        proc.wait()
    finally:
        partial.flush()
        _close_stdin()
        watchdog.cancel()
        # A steer's transcript record is written by that thread AFTER the delivery that unblocks
        # the child's result, so returning without joining races the record away — under suite
        # load it lost, and the transcript is the only place it can afterwards be said what the
        # model was actually told. The loop exits on proc.poll(), already true by here.
        if steer_thread is not None:
            steer_thread.join(timeout=5)
        stderr_thread.join(timeout=5)
        stderr = (stderr_buf[0] if stderr_buf else "").strip()
        close_transcript(sink, stderr=stderr, timed_out=timed_out.is_set(),
                         timeout=timeout, after_result=final is not None)

    # A tool that succeeded even once was available. One that ONLY ever failed was not — and an
    # output reporting that source as blocked is telling the truth, so the judge must be told.
    tools_used = sorted(worked)
    tools_failed = sorted(failed - worked)
    if abort is not None and abort.is_set():
        return {"result": f"(aborted by supervisor: {abort.reason})"[:400],
                "is_error": True, "total_cost_usd": 0, "aborted": True,
                "tools_used": tools_used, "tools_failed": tools_failed}
    # A `result` event OUTRANKS the watchdog. The turn ends when that event arrives, but the
    # watchdog stays armed through the unbounded `proc.wait()` that follows — so a child slow
    # to exit (draining MCP servers, flushing) was reported as "(timed out)" with
    # `total_cost_usd: 0` for a turn that had finished and been billed, and it spent a rung of
    # `max_harness_retries` doing it. The kill is still right; calling it a timeout was not.
    if final is not None:
        final["tools_used"] = tools_used
        final["tools_failed"] = tools_failed
        if timed_out.is_set():
            final["late_exit"] = True
        return final
    if timed_out.is_set():
        return {"result": "(timed out)", "is_error": True, "total_cost_usd": 0,
                "tools_used": tools_used, "tools_failed": tools_failed}
    # The stream ended without a result event (crash, auth failure, garbage output) —
    # same contract as the old JSONDecodeError branch: an error dict, never a raise.
    return {"result": (tail or stderr)[:4000], "is_error": True, "total_cost_usd": 0,
            "tools_used": tools_used, "tools_failed": tools_failed}
