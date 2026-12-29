"""LOCAL execution runtime — the non-Claude execution backend (issue: run whole tasks on a
local model, no `claude -p`).

`claude_cli.run_json` drives Claude Code; this module is its OpenAI-compatible mirror: a
tool-use loop against a LOCAL /chat/completions endpoint (vLLM / Ollama / LM Studio). The
model is offered real tool definitions (Bash, Read, Grep, Glob, WebFetch — plus Edit/Write
for write-risk caps), each tool call it emits is executed here, the result is fed back, and
the loop continues until the model produces a final text answer.

Contract-compatible on purpose:
  * run_json(...) returns the SAME dict shape claude_cli.run_json returns
    (result / total_cost_usd / usage / session_id / is_error), so the verify ladder, audit,
    budgets, and the workflow never know which backend ran.
  * Transcript events are written in the Claude stream-json shapes (`assistant` messages
    with text/tool_use blocks, `user` messages with tool_result blocks), so the live chat
    progress endpoint and the shadow supervisor (`supervisor.compact_event`) work unchanged.
  * Sessions persist to data/local-sessions/<sid>.json; session ids are prefixed "local-",
    which is how engine.run_attempt routes a resumed follow-up back to this runtime.

Guardrails: the offered tools are the intersection of the caller's per-risk allowlist and
what this runtime can serve — a read-risk cap is never offered Edit/Write (and a tool call
outside the offered set returns an error result to the model, mutating nothing). As on the
Claude path, Bash is inherently open-ended — the approval gate, not the toolset, is the real
guard for writes.

MCP: served by `mcp_client` for STDIO servers the caller names in `mcp_servers` (New Relic,
Kubernetes, Grafana, AWS, Vanta, …). claude.ai connectors (Gmail/Calendar/Slack) cannot be
served here — their OAuth lives inside Claude Code — so `engine.run_attempt` keeps a cap that
needs one on the Claude backend rather than letting it discover the gap one hallucinated call
at a time. Caps that need a repo `.mcp.json` (`cap.mcp_config`) also stay on Claude.
"""
import collections
import fcntl
import glob as globmod
import html.parser
import http.client
import io
import json
import os
import re
import select
import shlex
import shutil
import signal
import struct
import stat
import subprocess
import tempfile
import termios
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import contextvars

import attachments as attachments_mod
import claude_cli
import codex_cli
import config
import error_classifier
import file_safety
import gateway
import mcp_client
from mcp_client import ToolError
import registry
import storage
from ui import trace

SESSIONS = os.path.join(config.DATA_DIR, "local-sessions")

# Bounds. Tool output is truncated (a huge `cat` would blow the local model's context);
# the turn budget stops a model that loops forever re-running the same command.
_TOOL_OUT_CHARS = 16_000
_SKILL_CHARS = 24_000     # a skill is instructions, not output: bounded like an inlined cap
_READ_MAX_LINES = 2_000
_WEB_MAX_CHARS = 8_000
_WEB_READ_BYTES = 1_000_000   # raw page: its text can start well past the first 200 KB of markup
_MAX_CONTINUATIONS = 3   # stitch at most this many max_tokens-cut final answers


def session_path(sid):
    return os.path.join(SESSIONS, f"{sid}.json")


def new_session_id():
    return "local-" + uuid.uuid4().hex[:12]


def is_local_session(sid):
    """True when a session id was minted by this runtime — how a resumed follow-up is
    routed back here instead of `claude -p --resume` (which would reject it anyway)."""
    return bool(sid) and str(sid).startswith("local-")


def session_backend(sid):
    """Which BACKEND minted this session id — the resume half of `gateway.backend_of`, and the
    only correct thing to compare a resolved pool entry against. A session is bound for life to
    the runtime that minted it, so every resume path (engine.run_attempt, plans.plan_preview,
    /api/continue's rebind) has to ask the same question in the same shape, or one of them
    disagrees and hands a session to a runtime that cannot read it.

    Claude is the default rather than a third prefix because its ids are bare uuids — the two
    runtimes that prefix theirs are the ones that had to be told apart from it."""
    if is_local_session(sid):
        return "local"
    return "codex" if codex_cli.is_codex_session(sid) else "claude"


def gc_sessions(ttl_h=None):
    """Best-effort sweep of stale session files (mirrors claude_cli.gc_transcripts)."""
    ttl_h = config.TRANSCRIPT_TTL_H if ttl_h is None else ttl_h
    if not os.path.isdir(SESSIONS):
        return
    cutoff = time.time() - ttl_h * 3600
    for name in os.listdir(SESSIONS):
        p = os.path.join(SESSIONS, name)
        try:
            # `.json.lock` is storage.mutate_json's sidecar for the file of the same name —
            # swept on the same TTL, or the directory keeps one lock per session forever.
            if name.endswith((".json", ".json.lock")) and os.path.getmtime(p) < cutoff:
                os.unlink(p)
        except OSError:
            pass


# --- tool implementations ---------------------------------------------------
# Names + argument shapes deliberately match the Claude Code tools the caps' own
# instructions reference, so an inlined SKILL.md that says "use Grep" still works.

_TOOL_SCHEMAS = {
    "Bash": {"description": "Run a shell command and return its combined stdout+stderr.",
             "parameters": {"type": "object", "properties": {
                 "command": {"type": "string", "description": "the command to run"}},
                 "required": ["command"]}},
    "Read": {"description": "Read a text file. Returns numbered lines.",
             "parameters": {"type": "object", "properties": {
                 "file_path": {"type": "string"},
                 "offset": {"type": "integer", "description": "1-based first line"},
                 "limit": {"type": "integer", "description": "max lines"}},
                 "required": ["file_path"]}},
    "Grep": {"description": "Search file contents recursively for a regex pattern.",
             "parameters": {"type": "object", "properties": {
                 "pattern": {"type": "string"},
                 "path": {"type": "string", "description": "directory or file to search (default .)"}},
                 "required": ["pattern"]}},
    "Glob": {"description": "List files matching a glob pattern (supports **).",
             "parameters": {"type": "object", "properties": {
                 "pattern": {"type": "string"}}, "required": ["pattern"]}},
    "WebFetch": {"description": "HTTP GET a URL and return its readable text, truncated. A page's "
                                "links are listed as [text](url): follow those rather than "
                                "guessing addresses.",
                 "parameters": {"type": "object", "properties": {
                     "url": {"type": "string"}}, "required": ["url"]}},
    "Skill": {"description": "Load a skill's instructions by name (e.g. `k8s-health` or "
                         "`plugin:k8s-health`). When your instructions say to invoke or use a "
                         "skill, call this and then follow what it returns yourself, with your "
                         "other tools.",
              "parameters": {"type": "object", "properties": {
                  "skill": {"type": "string"},
                  "args": {"type": "string", "description": "what to apply it to"}},
                  "required": ["skill"]}},
    "Edit": {"description": "Replace an exact string in a file (must match exactly once "
                            "unless replace_all).",
             "parameters": {"type": "object", "properties": {
                 "file_path": {"type": "string"}, "old_string": {"type": "string"},
                 "new_string": {"type": "string"}, "replace_all": {"type": "boolean"}},
                 "required": ["file_path", "old_string", "new_string"]}},
    "Write": {"description": "Write content to a file (creating or overwriting it).",
              "parameters": {"type": "object", "properties": {
                  "file_path": {"type": "string"}, "content": {"type": "string"}},
                  "required": ["file_path", "content"]}},
}


def _abspath(p, cwd):
    p = os.path.expanduser(p or "")
    return p if os.path.isabs(p) else os.path.join(cwd or os.getcwd(), p)


# --- the read-only PLAN pass -------------------------------------------------
# `claude -p --permission-mode plan` is what makes the approval preview read-only on the Claude
# backend, and it has no local equivalent. Two layers reproduce it, best first:
#
#   1. SANDBOX (`bwrap`): the whole filesystem is bind-mounted read-only with a throwaway tmpfs
#      on /tmp, so the shell runs UNRESTRICTED and the kernel refuses every write. This is the
#      only version that reaches parity — measured on this box's plan transcripts, 78% of the
#      Bash a Claude planner runs is pipes/redirection/chaining, so any argv-only guard makes the
#      local planner structurally poorer, not slightly poorer.
#   2. ALLOWLIST (`bash_refusal`): no sandbox available (no bwrap, or userns disabled — macOS
#      installs), so fall back to argv-only prefix matching over `config.PLAN_BASH_FALLBACK`.
#
# Neither layer bounds the NETWORK, and that is deliberate: reading the ticket is the point of
# giving the planner Bash at all, and `claude -p`'s plan mode permits read-only network commands
# for the same reason. `gh api -X POST` is refused by the allowlist and NOT by the sandbox; the
# approval gate is what stands between a plan pass and a remote mutation, as it always was.
# The deny-set mounts and the bwrap probe live in `file_safety` — it owns the deny set, and a
# second copy of the mount rules drifts from the globs it is derived from (issue #115, where the
# Codex backend needed exactly the same two pieces). Aliased rather than re-exported by name so
# every existing caller and every test that patches them keeps working.
_read_deny_mounts = file_safety.read_deny_mounts
_write_deny_mounts = file_safety.write_deny_mounts
sandbox_available = file_safety.sandbox_available
seatbelt_available = file_safety.seatbelt_available


def _sandboxed():
    """Either kernel sandbox: `bwrap` where it works, else macOS Seatbelt (`file_safety`'s
    section on it). Same deny-set, same two modes — only the instrument differs."""
    return sandbox_available() or seatbelt_available()


def _bwrap_argv(command, cwd=None):
    """Read-only root, a throwaway tmpfs on /tmp, Otto's own state masked, network left alone.

    `--chdir` is the trap: the tmpfs MASKS anything under /tmp, so a run whose cwd lives there
    (tests, a scratch clone) died with "Can't chdir" before it ran a thing. Re-bind such a cwd
    read-only AFTER the tmpfs — later mounts win — so the tree is still visible and unwritable."""
    argv = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--tmpfs", "/tmp", "--unshare-pid", "--die-with-parent"]
    argv += file_safety.scratch_mounts(cwd, "--ro-bind")
    argv += _read_deny_mounts(cwd)
    if cwd and os.path.realpath(cwd).startswith("/tmp/"):
        real = os.path.realpath(cwd)
        argv += ["--ro-bind", real, real]
        cwd = real
    if cwd:
        argv += ["--chdir", cwd]
    return argv + ["bash", "-lc", command]


# --- the EXECUTION shell (issue #208) ------------------------------------------
# Writable root, but the read deny-set masked and a private PID namespace: `env` was stripped in
# #204, yet `cat .env` and `/proc/<worker>/environ` still handed a run the same tokens.
# Env-only for the same reason as `OTTO_CODEX_ALLOW_UNGUARDED`: it decides whether a run can read
# the plaintext key store, and the settings API is unauthenticated.
ALLOW_UNGUARDED = os.environ.get("OTTO_LOCAL_ALLOW_UNGUARDED", "") == "1"

UNGUARDED_MESSAGE = (
    "\u26d4 **Stopped — nothing ran.** The local backend needs a working `bwrap` to confine its "
    "shell: without it a run can read `.env`, `data/models.json` and the worker's own "
    "environment, i.e. every credential Otto holds.\n\nInstall `bubblewrap` and enable "
    "unprivileged user namespaces on the machine running the worker, or choose a different "
    "execution model. Set `OTTO_LOCAL_ALLOW_UNGUARDED=1` only if that exposure is acceptable "
    "to you.")


def _confined_argv(command, cwd=None):
    """`--unshare-user` is what refuses `/proc/<worker>/environ` — explicit, since a setuid bwrap
    skips the userns by default. No PID ns: it killed every background process at the call's end.
    `/dev` is bound whole, not minimal — this shell does real work."""
    argv = ["bwrap", "--bind", "/", "/", "--dev-bind", "/dev", "/dev", "--proc", "/proc",
            "--unshare-user", "--die-with-parent"]
    argv += _write_deny_mounts(cwd)     # before the read masks: a later mount wins
    argv += file_safety.code_mounts(cwd)
    argv += file_safety.scratch_mounts(cwd)
    argv += _read_deny_mounts(cwd, writable=True)
    argv += file_safety.rebound_write_deny_mounts(cwd)
    if cwd:
        argv += ["--chdir", cwd]
    return argv + ["bash", "-lc", command]




# Shell composition. Rejected under the ALLOWLIST layer only: without a sandbox the command must
# be argv, or the prefix match is comparing a different string to the one that runs. Quotes are
# NOT here — the fallback execs argv directly with no shell, so quoting composes nothing.
_SHELL_META = set(";|&<>$`\\\n\r(){}!")


def _flag_forms(token):
    """Every spelling a denied flag can wear, so membership is not defeated by punctuation.

    An exact-equality test shipped allowing `--method=POST`, `-XPOST` and `-fa=b` past a rule
    that refused `-X` — three ways to write the same flag, and `_SHELL_META` has no `=` to stop
    the first (a review caught it; reproduced against the live ruleset). Attached-value and
    bundled forms both collapse to the flag itself here.

    Deliberately over-generous: a single-dash token expands as GNU bundling (`-la` -> `-l`,
    `-a`), which is wrong for a CLI using single-dash long options (`find -iname` yields `-i`).
    That mis-expansion can only ever cause a REFUSAL, never an allow, which is the direction
    this thing is required to fail in."""
    if not token.startswith("-") or token in ("-", "--"):
        return {token}
    head = token.split("=", 1)[0]
    forms = {token, head}
    if not head.startswith("--") and len(head) > 2:
        forms.add(head[:2])
        forms.update("-" + c for c in head[1:])
    return forms


def bash_refusal(command, rules):
    """None when `command` is permitted under `rules`, else the refusal text handed back to the
    model as the tool result. The ALLOWLIST layer only — under the sandbox nothing is parsed.

    Three gates, all closed by default:

      1. no shell metacharacter, so the string is argv and nothing composes onto it. One
         character test replaces enumerating redirection/substitution/chaining forms.
      2. the argv prefix matches a rule TOKEN-WISE. Token-wise, or `gh pr view` admits
         `gh pr viewers`; prefix, because a rule names a command, not a whole invocation.
      3. none of that rule's write flags appear. Per-rule, since `-i` writes for `sed` and means
         ignore-case for `grep`.

    Empty `rules` refuses everything: a caller that offered Bash while granting no rule has a
    bug, and falling open there hands an unscoped shell to a pre-approval pass."""
    cmd = (command or "").strip()
    if not cmd:
        return "Error: Bash called with no command."
    bad = sorted(set(cmd) & _SHELL_META)
    if bad:
        return ("Error: refused. This pass takes a plain command with no shell syntax (no pipes, "
                f"redirection, substitution or chaining); found {' '.join(bad)}.")
    try:
        toks = shlex.split(cmd)
    except ValueError as e:
        return f"Error: refused. Could not parse the command ({e})."
    for prefix, denied in rules:
        if tuple(toks[:len(prefix)]) == tuple(prefix):
            hit = [t for t in toks if _flag_forms(t) & set(denied)]
            if hit:
                return (f"Error: refused. `{' '.join(prefix)} {' '.join(hit)}` writes; this pass "
                        "is read-only.")
            return None
    return (f"Error: refused. '{' '.join(toks[:3])}' is not permitted in a read-only plan pass. "
            f"Permitted: {_rule_text(rules)}.")


def _rule_text(rules):
    return ", ".join(" ".join(p) for p, _ in rules) or "(nothing)"


# What one Bash result keeps of a pipe: its head and its tail, under `_clip`'s char budget.
_DRAIN_HEAD, _DRAIN_TAIL, _DRAIN_RING = 4_000, 10_000, 256_000
_DRAIN_SETTLE_MAX_S = 2.0
# The process groups this run's Bash calls started, killed when `run_json` ends: a `server &`
# lives for the rest of the run, never past it (no port held, no drainer pinned in the worker).
_JOBS = contextvars.ContextVar("otto_local_jobs", default=None)


_BG_NOISE_HINT = ("\n(A background job started here still writes to this output and crowded it. "
                  "Redirect it: `cmd > /tmp/job.log 2>&1 &`.)")


def _unread(fd):
    """Bytes waiting in the pipe."""
    return struct.unpack("i", fcntl.ioctl(fd, termios.FIONREAD, b"\0\0\0\0"))[0]


def _drain(stream):
    """Read `stream` to EOF on a daemon thread, so a background job holding it never blocks the
    call or dies of SIGPIPE. Its head and a rolling tail are kept; `_drained` asks for a MARK."""
    fd = stream.fileno()
    sink = {"head": bytearray(), "ring": bytearray(), "total": 0, "upto": None, "mark": None,
            "want": threading.Event(), "marked": threading.Event()}

    def snap(upto):
        ring = bytes(sink["ring"])
        ring = ring[:len(ring) - (sink["total"] - upto)]
        sink["mark"] = (bytes(sink["head"][:upto]), ring, upto)
        sink["marked"].set()

    def run():
        try:
            while True:
                # The shell has exited (want), so all it wrote is either read or still in the
                # pipe: it ends by `upto`. Bytes past it are a background job's, and dropped.
                if sink["want"].is_set() and sink["upto"] is None:
                    sink["upto"] = sink["total"] + _unread(fd)
                if (sink["upto"] is not None and not sink["marked"].is_set()
                        and sink["total"] >= sink["upto"]):
                    snap(sink["upto"])
                if not select.select([fd], [], [], 0.05)[0]:
                    continue
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                room = _DRAIN_HEAD - len(sink["head"])
                if room > 0:
                    sink["head"] += chunk[:room]
                sink["ring"] = (sink["ring"] + chunk)[-_DRAIN_RING:]
                sink["total"] += len(chunk)
        except OSError:
            pass
        finally:
            if not sink["marked"].is_set():
                snap(sink["total"])
            stream.close()
    sink["thread"] = threading.Thread(target=run, daemon=True)
    sink["thread"].start()
    return sink


def _drained(sink):
    """The pipe's output up to the mark (bounded wait; a pipe a job never lets empty falls back
    to what was read so far), as head + tail."""
    sink["want"].set()
    sink["marked"].wait(_DRAIN_SETTLE_MAX_S)
    head, ring, total = sink["mark"] or (bytes(sink["head"]), bytes(sink["ring"]), sink["total"])
    if total <= _DRAIN_HEAD + _DRAIN_TAIL:
        out = ring[-total:] if total else b""
    else:
        tail = ring[-_DRAIN_TAIL:]
        gap = f"\n… ({total - len(head) - len(tail)} bytes elided) …\n".encode()
        out = head + gap + tail
        if sink["thread"].is_alive():
            # Output interleaved with the command's own can't be told apart from it.
            out += _BG_NOISE_HINT.encode()
    return out.decode(errors="replace")


def _group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _reap(pgids):
    """Kill what this run's Bash calls left running. POSIX never reuses a group's id while the
    group lives, and its leader (the shell) was already waited on — so a live PROCESS holding
    the number means the group ended and the number was reused: never ours to kill. Accepted:
    a reused number whose new leader already EXITED looks like ours (needs a pid wrap mid-run)."""
    for pgid in pgids or ():
        try:
            os.getsid(pgid)
            continue
        except ProcessLookupError:
            pass
        except PermissionError:
            continue
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def _t_bash(args, cwd, mode=None):
    """`mode` is "confined" for the execution shell, None only under `OTTO_LOCAL_ALLOW_UNGUARDED`,
    "sandbox" for a bwrap read-only one,
    "allowlist" for the argv-only fallback (already vetted by `bash_refusal`, so it execs the
    tokens directly — no shell to compose onto)."""
    cmd = args["command"]
    env, scratch = mcp_client.shell_env(), None
    if mode in ("sandbox", "confined") and not sandbox_available():
        # Seatbelt has no tmpfs: the read-only pass gets a throwaway scratch dir as its /tmp.
        if mode == "sandbox":
            scratch = tempfile.mkdtemp(prefix="otto-plan-")
            env["TMPDIR"] = scratch
        argv, use_shell_cwd = file_safety.seatbelt_argv(cmd, cwd, scratch), True
        env = file_safety.seatbelt_env(env)
    elif mode == "sandbox":
        argv, use_shell_cwd = _bwrap_argv(cmd, cwd), False
    elif mode == "confined":
        argv, use_shell_cwd = _confined_argv(cmd, cwd), True
    elif mode == "allowlist":
        argv, use_shell_cwd = shlex.split(cmd), True
    else:
        argv, use_shell_cwd = ["bash", "-lc", cmd], True
    try:
        # The call waits on the SHELL, never on EOF: a `cmd &` inherits the pipes and holds them
        # open. A thread per pipe keeps draining after the call returns, so that job never blocks
        # it, never dies of SIGPIPE, and never fills a file nobody reads; only the head is kept.
        proc = subprocess.Popen(argv, cwd=(cwd or None) if use_shell_cwd else None,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True, env=env)
        sinks = [_drain(proc.stdout), _drain(proc.stderr)]
        try:
            proc.wait(timeout=config.LOCAL_TOOL_TIMEOUT_S)
        except subprocess.TimeoutExpired as e:
            claude_cli.kill_tree(proc)
            proc.wait()
            for s in sinks:
                s["thread"].join(0.5)   # at EOF, or `_drained` takes it for a background job's
            e.output = "\n".join(filter(None, (_drained(s).strip() for s in sinks)))
            raise                       # the caller turns this into the tool's error text
        if _JOBS.get() is not None and _group_alive(proc.pid):
            _JOBS.get().append(proc.pid)        # start_new_session: its pid IS its pgid
        stdout, stderr = (_drained(s) for s in sinks)
        out = (stdout or "") + (("\n" + stderr) if stderr else "")
        out = out.strip() or "(no output)"
        if proc.returncode != 0:
            # A non-zero exit is an ERROR result, as `claude -p` records it.
            return ToolError(out + f"\n(exit code {proc.returncode})")
        return out
    finally:
        if scratch:
            shutil.rmtree(scratch, ignore_errors=True)


def _open_file(path, mode="r"):
    """Regular files only: opening a FIFO waits for its other end, with no time limit."""
    def opener(p, flags):
        fd = os.open(p, flags | os.O_NONBLOCK, 0o666)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise ValueError(f"{p} is not a regular file")
        return fd
    return open(path, mode, errors="replace" if mode == "r" else None, opener=opener)


def _t_read(args, cwd):
    path = _abspath(args["file_path"], cwd)
    _read_guard(path, cwd)
    offset = max(1, int(args.get("offset") or 1))
    limit = min(int(args.get("limit") or _READ_MAX_LINES), _READ_MAX_LINES)
    with _open_file(path) as f:
        lines = f.readlines()
    picked = lines[offset - 1:offset - 1 + limit]
    return "".join(f"{i}\t{line}" for i, line in enumerate(picked, start=offset)) or "(empty file)"


def _t_grep(args, cwd):
    # Resolved, so a link can't lend a protected file a name the filter below doesn't know.
    root = os.path.realpath(_abspath(args.get("path") or ".", cwd))
    res = subprocess.run(["grep", "-rnIH", "--null", "--exclude-dir=.git", "-e", args["pattern"], "--", root],
                         capture_output=True, text=True, timeout=config.LOCAL_TOOL_TIMEOUT_S)
    # Grep returns matching LINES, so it reads contents exactly as Read does. Guarding the ROOT
    # instead would not hold: the denied set is files under `data/`, never `data/` itself, so
    # `grep -r <pattern> data/` passes an ancestor check and prints models.json anyway. Filter
    # the OUTPUT — that is precise wherever the search started, including `/`. `-H`: for a single
    # file grep names no path, and the guard then judged the line number instead.
    denied, out = {}, []
    for ln in res.stdout.split("\n"):
        path, nul, rest = ln.partition("\0")
        if nul and path not in denied:
            denied[path] = file_safety.is_read_denied(path, allow_cwd=cwd)
        if nul and not denied[path]:
            out.append(f"{path}:{rest}")
    return "\n".join(out).strip() or "(no matches)"


def _t_glob(args, cwd):
    hits = globmod.glob(os.path.join(cwd or os.getcwd(), args["pattern"]), recursive=True)
    hits = [h for h in hits if not file_safety.foreign_scratch(h, cwd)]
    return "\n".join(sorted(hits)[:500]) or "(no matches)"


def _t_webfetch(args, cwd):
    url = args["url"]
    if not re.match(r"^https?://", url):
        raise ValueError("only http(s) URLs")
    req = urllib.request.Request(_ascii_url(url), headers={"User-Agent": "otto-local-runtime"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw, kind = r.read(_WEB_READ_BYTES), r.headers.get_content_type()
        charset, base = r.headers.get_content_charset() or "utf-8", r.geturl()
    try:
        body = raw.decode(charset, errors="replace")
    except (LookupError, ValueError):         # no such codec, or `undefined`, which only raises
        body = raw.decode("utf-8", errors="replace")
    body = body.removeprefix("\ufeff")        # a byte order mark is not text to read
    if kind in ("text/html", "application/xhtml+xml"):
        body = _page_text(body, base)
        if not body:
            return ToolError(
                "Error: the page loaded but holds no readable text. It is probably drawn by "
                "JavaScript, which this tool does not run, so other addresses on the same site "
                "will likely read the same: use a different source.")
    if len(body) > _WEB_MAX_CHARS:
        body = body[:_WEB_MAX_CHARS] + f"\n… (truncated: the first {_WEB_MAX_CHARS} of {len(body)} characters)"
    return body


_HTML_SKIP = {"script", "style", "svg", "template", "noscript"}
_HTML_REGIONS = {"nav", "header", "footer"}
_HTML_INLINE = {"a", "abbr", "b", "bdi", "bdo", "cite", "code", "data", "dfn", "em", "font", "i",
                "img", "kbd", "label", "mark", "q", "s", "samp", "small", "span", "strong", "sub",
                "sup", "time", "u", "var", "wbr"}
_PAGE_PARSE_S = 5            # real pages take well under one
_MENU_CHARS = 1_000          # a <header> or <footer> longer than this is a menu, not a heading
_PRE = {ord(" "): "\x00", ord("\t"): "\x01", ord("\r"): None}     # layout to keep, hidden from split()
_UNPRE = {0: " ", 1: "\t"}


def _ascii_url(url):
    """`url` as a request can carry it: an address on a page may hold spaces or accents. Escapes
    already in it are kept. ValueError when it is no address at all."""
    def label(m):
        # Python's codec follows the 2003 rules, where these letters name ANOTHER site: ß -> ss.
        kept = re.search("[ßς]", m[0])
        return "xn--" + m[0].lower().encode("punycode").decode() if kept else m[0].encode("idna").decode()
    parts = urllib.parse.urlsplit(url.strip())
    host = re.sub(r"[^.:@]*[^\x00-\x7f][^.:@]*", label, parts.netloc)
    path, query = (re.sub(r"[^\x21-\x7e]", lambda m: urllib.parse.quote(m[0]), p)
                   for p in (parts.path, parts.query))
    return urllib.parse.urlunsplit((parts.scheme, host, path, query, ""))


class _PageText(html.parser.HTMLParser):
    """The readable half of a page: its text, one block per line, links as `[text](absolute url)`.
    Menus go LAST, so they are what truncation drops: every `<nav>`, and a `<header>` or `<footer>`
    too long to be a heading or a byline."""

    def __init__(self, base):
        super().__init__()
        self.base, self.based = base, False
        self.title, self.main, self.menus = [], [], []      # a part is text, or a (label, url) link
        self.regions, self.open = [], collections.Counter()   # unclosed _HTML_REGIONS: (tag, parts)
        self.skipping, self.templates = 0, []
        self.in_title, self.pre = False, 0
        self.link = None                     # the open <a>: (href, its name if it has no text, text)
        self.deadline = time.monotonic() + _PAGE_PARSE_S

    def _put(self, *parts):
        (self.regions[-1][1] if self.regions else self.main).extend(parts)

    def _url(self, href):
        """`href` as an address the tool can fetch, "" when it is not one."""
        try:
            url = _ascii_url(urllib.parse.urljoin(self.base, href.strip()))
        except ValueError:
            return ""
        return url if re.match(r"https?://", url) else ""

    def _put_pointer(self, label, href):
        """A page this one only points at. Nothing without an address: a blank helper frame would
        make an empty page look read."""
        if url := self._url(href):
            self._put("\n", (label, url), "\n")

    def _end_link(self):
        if self.link is None:
            return
        (href, name, text), self.link = self.link, None
        text = "".join(text)
        label = " ".join(text.split()) or " ".join(name.split())
        if label:
            self._put(" " if text[:1].isspace() else "")
            url = self._url(href)
            self._put((label, url) if url else label, " " if text[-1:].isspace() else "")

    def _end_region(self):
        tag, parts = self.regions.pop()
        self.open[tag] -= 1
        size = sum(len(p) if isinstance(p, str) else len(p[0]) + len(p[1]) for p in parts)
        if tag == "nav" or size > _MENU_CHARS:
            self.menus += ["\n", *parts]
        else:
            self._put(*parts)
        return tag

    def handle_starttag(self, tag, attrs):
        attrs, self.in_title = {k: v or "" for k, v in attrs}, False
        if tag in _HTML_SKIP:
            # A declarative shadow root is the page's own text, shown without running any script.
            hidden = tag != "template" or "shadowrootmode" not in attrs
            if tag == "template":
                self.templates.append(hidden)
            self.skipping += hidden
        elif self.skipping:
            return
        elif tag == "title":
            self.in_title = True
        elif tag == "base" and attrs.get("href") and not self.based:
            self.base, self.based = self._url(attrs["href"]) or self.base, True
        elif tag == "meta" and attrs.get("http-equiv", "").lower() == "refresh":
            to = re.search(r"url\s*=\s*['\"]?([^'\"]+)", attrs.get("content", ""), re.I)
            if to:
                self._put_pointer("This page redirects here", to[1])
        elif tag in ("iframe", "frame") and attrs.get("src"):
            self._put_pointer(attrs.get("title") or "embedded page", attrs["src"])
        elif tag == "a":
            self._end_link()
            if attrs.get("href"):
                self.link = (attrs["href"], attrs.get("aria-label") or attrs.get("title") or "", [])
        elif self.link:
            self.link[2].append(f" {attrs.get('alt', '')} " if tag == "img" else
                                "" if tag in _HTML_INLINE else " ")
        elif tag not in _HTML_INLINE:
            self._put("\n")
            if tag in _HTML_REGIONS:
                self.regions.append((tag, []))
                self.open[tag] += 1
            self.pre += tag == "pre"

    def handle_endtag(self, tag):
        if tag in _HTML_SKIP:
            hidden = tag != "template" or bool(self.templates and self.templates.pop())
            self.skipping = max(0, self.skipping - hidden)
        elif self.skipping:
            return
        elif tag == "title":
            self.in_title = False
        elif tag == "a":
            self._end_link()
        elif self.open[tag] or (tag == "pre" and self.pre):      # opened outside any link, so an
            self._end_link()                                     # open one was never closed
            if tag == "pre":
                self.pre -= 1
            else:
                while self._end_region() != tag:
                    pass
            self._put("\n")
        elif self.link:
            self.link[2].append("" if tag in _HTML_INLINE else " ")
        elif tag not in _HTML_INLINE:
            self._put("\n")

    def handle_data(self, data):
        # Every tag the parser gives up on lands here, and before 3.12.12 each one rescans the rest
        # of the page: 1 MB of unclosed tags held the worker for over an hour.
        if time.monotonic() > self.deadline:
            raise TimeoutError
        if self.skipping:
            return
        if self.in_title:
            self.title.append(data)
        elif self.link:
            self.link[2].append(data)
        else:
            self._put(data.translate(_PRE) if self.pre else re.sub(r"\s+", " ", data))

    def text(self):
        """Everything read so far, "" when that is nothing but a title."""
        self._end_link()
        for _tag, parts in self.regions:      # never closed, so the page itself may be inside
            self.main += parts
        self.regions, linked, out = [], set(), []
        for part in [*self.main, "\n", *self.menus]:
            if not isinstance(part, str):     # its address once, where it is read first
                label, url = part
                part = label if url in linked else f"[{label}]({url})"
                linked.add(url)
            out.append(part)
        lines = [" ".join(raw.split()).translate(_UNPRE) for raw in "".join(out).split("\n")]
        lines = [ln for ln in lines if ln.strip()]
        title = " ".join("".join(self.title).split())
        return "\n".join([title] * bool(title) + lines) if lines else ""


def _page_text(markup, base):
    """`markup` as text a model can read, "" when it holds none. The head of a modern page is tens
    of KB of script, so the raw first 8 KB carried no content at all and the model, seeing no
    links either, guessed addresses until its budget ran out."""
    page, cut = _PageText(base), ""
    try:
        page.feed(markup)
        page.close()
    except (TimeoutError, AssertionError):       # out of time, or markup an older parser refuses
        cut = "\n… (cut short: the rest of this page's markup could not be read)"
    text = page.text()
    return text and text + cut


def _deny_guard(path, cwd=None):
    """The LOCAL backend runs its own tool loop, so `claude -p`'s permission system — which is
    what enforces file_safety on the Claude backend — never sees these writes. Same deny-list,
    enforced here instead, or the guard would hold on one backend and not the other. `cwd` is
    this run's own working directory, forwarded so a project capability keeps write access to
    its own repo (see `file_safety.denied_globs`).

    `Bash` is NOT covered: intercepting `echo x > f` means parsing a shell, and a guard that
    catches the obvious form while missing `tee`/`sed -i`/`python -c` reads as protection it
    isn't. Stated in .claude/rules/gateway-backends.md rather than faked here."""
    if file_safety.is_denied(path, allow_cwd=cwd):
        raise ValueError(f"refused: {path} is on Otto's write deny-list (file_safety.py)")


def _read_guard(path, cwd=None):
    """Same shape as `_deny_guard`, for the much smaller READ deny set (Otto's own runtime
    state — see file_safety). `claude -p` enforces this from a `Read(...)` deny rule and covers
    `cat` with it; this runtime drives its own tools, so it has to check here or the guard holds
    on one backend and not the other.

    `Bash` is NOT covered, for the same reason it isn't for writes: catching `cat` while missing
    `sed -n`/`python -c`/`sqlite3` reads as protection it isn't. This is the one place the two
    backends genuinely differ, and it is stated in .claude/rules/gateway-backends.md."""
    if file_safety.is_read_denied(path, allow_cwd=cwd):
        raise ValueError(f"refused: {path} is on Otto's read deny-list (file_safety.py)")


def _t_edit(args, cwd):
    path = _abspath(args["file_path"], cwd)
    _deny_guard(path, cwd)
    with _open_file(path) as f:
        text = f.read()
    old, new = args["old_string"], args["new_string"]
    n = text.count(old)
    if n == 0:
        raise ValueError("old_string not found in file")
    if n > 1 and not args.get("replace_all"):
        raise ValueError(f"old_string occurs {n} times; pass replace_all or make it unique")
    with _open_file(path, "w") as f:
        f.write(text.replace(old, new) if args.get("replace_all") else text.replace(old, new, 1))
    return f"edited {path}"


def _t_write(args, cwd):
    path = _abspath(args["file_path"], cwd)
    _deny_guard(path, cwd)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with _open_file(path, "w") as f:
        f.write(args["content"])
    return f"wrote {path}"


def _t_skill(args, cwd):
    cap = registry.find_skill(args.get("skill"))
    if cap is None:
        raise ValueError(f"no single installed skill is named {args.get('skill')!r}")
    with open(cap.path, errors="replace") as f:
        body = f.read()
    if body.startswith("---"):
        end = body.find("\n---", 3)
        body = body[end + 4:] if end != -1 else body
    body = body.strip()
    if len(body) > _SKILL_CHARS:
        body = body[:_SKILL_CHARS] + f"\n[CUT at {_SKILL_CHARS} of {len(body)} characters.]"
    return (f"Skill '{cap.name}' — base directory: {os.path.dirname(cap.path)}\n"
            f"Apply it to: {args.get('args') or '(the current task)'}\n\n{body}")


_TOOL_IMPL = {"Bash": _t_bash, "Read": _t_read, "Grep": _t_grep, "Glob": _t_glob,
              "WebFetch": _t_webfetch, "Edit": _t_edit, "Write": _t_write, "Skill": _t_skill}


def _offered_tools(allowed_tools, mcp_specs=(), bash_mode=None):
    """The tools handed to the model: the caller's per-risk allowlist ∩ what this runtime can
    serve — the built-ins below, plus whatever `mcp_client` resolved for the run's servers
    (already allowlist-filtered by the pool). Anything else unknown is silently dropped; the
    risk-based guardrail (a read cap never sees Edit/Write) rides in on the allowlist.

    A SCOPED Bash grant (`Bash(gh pr view:*)`, i.e. `config.PLAN_TOOLS`) offers Bash too — the
    match is on rules, not on the literal name. Dropping those entries is what made the local
    plan preview unable to read the ticket it was planning from.

    `bash_mode` shapes the DESCRIPTION, which is the model's only map of the boundary: one that
    has to discover it by being refused spends turns on it, and a small one gives up on the
    ticket instead. The two modes are genuinely different instruments and must not read alike —
    under the sandbox the shell is whole, under the fallback it is argv."""
    allowed = set(allowed_tools or [])
    _bare, scoped = config.scoped_bash_rules(allowed_tools)
    names = [n for n in _TOOL_IMPL if n in allowed or (n == "Bash" and scoped)]
    if names and "Skill" not in names:        # instructions only: grants nothing the rest doesn't
        names.append("Skill")
    out = []
    for n in names:
        schema = _TOOL_SCHEMAS[n]
        if n == "Bash" and bash_mode == "sandbox":
            schema = dict(schema, description=(
                schema["description"] + " READ-ONLY PASS: the full shell is available (pipes, "
                "redirection, chaining) and the network is up, but the filesystem is mounted "
                "read-only — every write fails except scratch files under ${TMPDIR:-/tmp}. Read "
                "whatever you need."))
        elif n == "Bash" and bash_mode == "confined":
            schema = dict(schema, description=(
                schema["description"] + " Sandboxed: Otto's own state and credential stores "
                "are masked." + ("" if sandbox_available() else
                                 " setuid programs cannot run here (`ps`, `top`): use "
                                 "`pgrep`/`lsof` to inspect processes.")))
        elif n == "Bash" and bash_mode == "allowlist":
            schema = dict(schema, description=(
                schema["description"] + " READ-ONLY PASS: only these commands are permitted — "
                + _rule_text(config.plan_bash_rules()) + " — each as a plain command with no "
                "shell syntax (no pipes, redirection, substitution or chaining). Run them one "
                "at a time; anything else is refused."))
        out.append({"type": "function", "function": {"name": n, **schema}})
    return out + list(mcp_specs)


def _run_tool(name, args, cwd, offered_names, mcp=None, bash_mode=None, bash_rules=None):
    """Execute one tool call, always returning TEXT for the model (errors included — the
    model gets to read the failure and adapt, mirroring how Claude Code surfaces tool
    errors). A call outside the offered set mutates nothing.

    `bash_mode` is "confined" for the execution shell (None only under the unguarded hatch),
    "sandbox" when the kernel enforces read-only and NOTHING is parsed, "allowlist" when it
    falls to `bash_refusal`. The check sits HERE rather than in `_t_bash` so a refusal is a tool
    RESULT the model reads and adapts to, and so it sits next to `offered_names`, the other thing
    standing between a tool call and the machine."""
    if name not in offered_names:
        return ToolError(f"Error: tool '{name}' is not available in this run.")
    if name == "Bash" and bash_mode:
        if bash_mode == "allowlist":
            refusal = bash_refusal((args or {}).get("command"), bash_rules or [])
            if refusal:
                # No trace: the refusal is returned as the tool RESULT, so it is already in the
                # transcript the same way every other tool outcome is.
                return ToolError(refusal)
        try:
            return _clip(_t_bash(args or {}, cwd, mode=bash_mode))
        except subprocess.TimeoutExpired as e:
            return _clip(_timeout_error(name, e))
        except Exception as e:  # noqa: BLE001 - tool failures are data for the model
            return _clip(ToolError(f"Error: {e}"))
    if mcp is not None and name in mcp:
        return _clip(mcp.call(name, args or {}))
    try:
        out = _TOOL_IMPL[name](args or {}, cwd)
    except subprocess.TimeoutExpired as e:
        out = _timeout_error(name, e)
    except Exception as e:  # noqa: BLE001 - tool failures are data for the model, not crashes
        out = ToolError(f"Error: {e}")
    return out if name == "Skill" else _clip(out)


def _timeout_error(name, e):
    # Bash alone says what it had printed: Grep's output is not yet filtered for protected files.
    said = f". Before that it printed:\n{e.output}" if name == "Bash" and e.output else ""
    return ToolError(f"Error: {name} timed out after {config.LOCAL_TOOL_TIMEOUT_S:.0f}s{said}")


def _budget_used(turn, max_turns, started, deadline):
    """'N of M turns' / 'N% of its time' once either crosses `LOCAL_WRAP_UP_AT`, else ''."""
    if turn >= max(1, int(max_turns * config.LOCAL_WRAP_UP_AT)):
        return f"{turn} of {max_turns} turns"
    span = deadline - started
    if span > 0 and time.time() - started >= span * config.LOCAL_WRAP_UP_AT:
        return f"{round(100 * (time.time() - started) / span)}% of its time"
    return ""


def _must_report(turn, max_turns, wrap_turn, started, deadline):
    """Is this turn offered NO tools, so the model has to answer? The last turn by count; the
    `LOCAL_WRAP_UP_GRACE_TURNS`-th turn after the wrap-up; or past `LOCAL_FORCE_REPORT_AT` of the
    clock — a model that ignores the wrap-up otherwise works on until the deadline discards it."""
    if max_turns > 1 and turn == max_turns - 1:
        return True
    if wrap_turn is not None and turn >= wrap_turn + config.LOCAL_WRAP_UP_GRACE_TURNS:
        return True
    span = deadline - started
    return span > 0 and time.time() - started >= span * config.LOCAL_FORCE_REPORT_AT


def _clip(out):
    """Bound one tool result. Applies to MCP results too — a `pods_list` or an NRQL dump is
    exactly the kind of payload that would otherwise eat a small local context window."""
    failed = isinstance(out, ToolError)
    out = str(out)
    if len(out) > _TOOL_OUT_CHARS:
        out = out[:_TOOL_OUT_CHARS] + f"\n… (truncated at {_TOOL_OUT_CHARS} chars)"
    return ToolError(out) if failed else out


# --- recovering text-embedded tool calls ------------------------------------
# Some local models (qwen3 family especially) emit tool calls as TEXT inside the message
# content instead of the structured OpenAI `tool_calls` field — this happens when the serving
# stack has no tool-call parser wired up (vLLM `--tool-call-parser hermes|qwen3_coder`). The
# loop would otherwise see no `tool_calls`, treat the turn as a final answer, and deliver the
# raw `<think>…</think><tool_call>…` syntax as the "result" (report: a qwen3.6 PR review that
# returned its reasoning + an unrun `<function=Bash>` block, then failed verify). We recover
# them here so the loop executes them exactly as if the server had structured them.
_TOOLCALL_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL | re.IGNORECASE)
_FUNC_RE = re.compile(r"<function=([^>\s]+)\s*>(.*?)</function>", re.DOTALL | re.IGNORECASE)
_PARAM_RE = re.compile(r"<parameter=([^>\s]+)\s*>\n?(.*?)\n?</parameter>", re.DOTALL | re.IGNORECASE)


# The reasoning-leak helpers live in gateway (the lower-level owner of raw-model-output
# interpretation, alongside looks_like_thinking/reasoning_text) so the cheap-tier completion
# path and the verdict parsers reuse the same logic. Re-exported here under their long-standing
# names — this module, its tests, and CLAUDE.md reference local_runtime._strip_reasoning /
# _is_reasoning_stream.
_strip_reasoning = gateway._strip_reasoning
_is_reasoning_stream = gateway._is_reasoning_stream

_RESTART_MIN = 200     # only judge parts this long — short continuations can look alike harmlessly
_RESTART_PREFIX = 120  # a duplicated opening of this many normalized chars == a restart


def _restarted(part, parts):
    """True when a 'continue where you left off' turn RE-EMITS an earlier part's opening instead
    of continuing. Some local models answer a continuation nudge by starting the whole reply over;
    stitching those accretes near-duplicate truncated copies into one huge blob (run web-96799819:
    a review restarted 4x into a 97KB result). Model-agnostic — keys on a duplicated opening, not
    any model's phrasing. Only judges parts long enough (>= _RESTART_MIN) for the signal to be
    real, so a genuine short continuation is never penalised."""
    norm = re.sub(r"\s+", " ", part or "").strip()
    if len(norm) < _RESTART_MIN:
        return False
    head = norm[:_RESTART_PREFIX]
    return any(re.sub(r"\s+", " ", p or "").strip()[:_RESTART_PREFIX] == head for p in parts)


class _RepeatGuard:
    """Refuses a call the model already has the answer to, once it is going in circles. The streak
    counts consecutive calls that returned a (tool, args, result) this run has seen; a new call or a
    changed result ends it, and only calls made since then are refused, so a check re-run after an
    edit always runs. Successful edits and waits are never refused and end the streak: both change things."""

    def __init__(self, limit):
        self.limit, self.refused = limit, 0
        self.forget()

    def forget(self):
        self.streak, self.calls, self.results = 0, set(), set()

    @staticmethod
    def _key(name, args):
        return str(name), json.dumps(args, sort_keys=True, default=str)

    def refusal(self, name, args):
        if (self.limit <= 0 or self.streak < self.limit or _waits(args)
                or self._key(name, args) not in self.calls):
            return None
        self.refused += 1
        return config.REPEAT_REFUSAL.format(streak=self.streak, refused=self.refused)

    def record(self, name, args, out):
        """Returns whether the call did or said anything new: an edit, or a result not seen before."""
        key = self._key(name, args)
        edited = name in _EDIT_TOOLS and not isinstance(out, ToolError)
        new = edited or (key, str(out)) not in self.results
        changes = (edited or _waits(args)
                   or (isinstance(out, ToolError) and " timed out after " in out))
        self.streak = 0 if changes or new else self.streak + 1
        if not self.streak:
            self.calls.clear()
        if not changes:
            self.calls.add(key)
        self.results.add((key, str(out)))
        return new


class _GuessGuard:
    """Refuses a GUESSED address once fetching is going nowhere. The streak counts WebFetch
    failures in a row; at the limit only an address the model was SHOWN (the request, a page, any
    tool output), one that already loaded, or a site's front page is fetched, so a real link always
    works, and one page that loads ends it. `_RepeatGuard` cannot see this loop: every guess is a
    new call."""

    def __init__(self, limit):
        self.limit, self.refused, self.loaded = limit, 0, set()
        self.forget()

    def forget(self):
        self.streak = 0

    def refusal(self, name, args, messages):
        if name != "WebFetch" or self.limit <= 0 or self.streak < self.limit:
            return None
        page = _address(args)
        if page is None or "/" not in page or page in self.loaded or _shown(page, messages):
            return None
        self.refused += 1
        return config.GUESS_REFUSAL.format(streak=self.streak, refused=self.refused)

    def record(self, name, args, out):
        if name != "WebFetch":
            return
        if isinstance(out, ToolError):
            self.streak += 1
        else:
            self.streak = 0
            self.loaded.add(_address(args))


class _WaitGuard:
    """Refuses to ask for a web page again once every answer for `limit` seconds, first to latest, has
    been the same. Each page has its own clock. A new answer from any of them, or any other call that
    learned something, starts them all again. `_RepeatGuard` cannot see this loop: it never refuses a
    wait, because a wait is how a poll is written."""

    def __init__(self, limit):
        self.limit, self.refused = limit, 0
        self.forget()

    def forget(self):
        self.answers, self.clocks = {}, {}

    def refusal(self, name, args):
        since, latest = self.clocks.get(_page_poll(name, args), (0.0, 0.0))
        if self.limit <= 0 or latest - since < self.limit:
            return None
        self.refused += 1
        return config.PAGE_WAIT_REFUSAL.format(refused=self.refused, minutes=round((latest - since) / 60))

    def record(self, name, args, out, learned):
        """`learned`: did this call return anything the run had not seen?"""
        poll = _page_poll(name, args)
        # Ended by the tool's time limit, or saved to a file without a word on what came back.
        unseen = poll and ((isinstance(out, ToolError) and re.match(r"Error: Bash timed out after \d+s", out))
                           or (_copies(str(args["command"]))
                               and re.fullmatch(r"\(no output\)|2\d\d", str(out).strip())))
        # A pause is compared as a poll is, or `sleep 100`, then `sleep 110`, would each be news.
        asked = poll or (_SLEEP.sub("sleep", str(args["command"])) if name == "Bash" and _waits(args) else None)
        if asked and not unseen:
            answer = _page_answer(str(args["command"]), str(out)) if poll else (str(out), [])
            learned = asked not in self.answers or not _same_answer(answer, self.answers[asked])
            if learned:
                self.answers[asked] = answer
        if unseen or learned:
            self.clocks.clear()
        if poll and not unseen:
            now = time.time()
            self.clocks[poll] = (self.clocks.get(poll, (now, now))[0], now)


_SLEEP = re.compile(r"\bsleep\s+[\d.]+")
_QUOTED = r"""'[^']*'|"(?:\\[\s\S]|[^"\\])*\""""
# One curl or wget and its arguments. A `;`, `|`, `&` or line end that is quoted or escaped does not
# end it, nor does an `&` inside an address.
_FETCH = re.compile(rf"\b(curl|wget)\b(?:\\[\s\S]|{_QUOTED}|[^;|&\n]|&(?![&\s]))*")
# What names the copy: an option, or a `>` that ends the command. Quoted text is stepped over: it is
# asked for. curl's `-O` takes no name, and wget's `-o` names a log.
_SAVES = {tool: re.compile(rf"""(\s{option}[\s=]+["']?|\s>\s*(?=[^\s"'`;|&<>]+\s*$))([^\s"'`;|&<>]+)["']?|\\[\s\S]|{_QUOTED}""")
          for tool, option in (("curl", r"(?:-\w*o(?=\s)|--output)"),
                               ("wget", r"(?:-\w*O(?=\s)|--output-document)"))}


def _page_poll(name, args):
    """A command that fetches a page, less what a model changes each time it repeats one: how long it
    waits and what it calls its copy. None when it fetches none. What is requested stays whole, even
    where the copy is named after it, so fetching one page after another is not waiting on one."""
    if name != "Bash" or not isinstance(args, dict):
        return None
    command = str(args.get("command") or "")
    if not (_FETCH.search(command) and re.search(r"https?://", command)):
        return None
    copies, kept, end = _copies(command), [], 0
    for fetch in _FETCH.finditer(command):
        kept += [_SLEEP.sub("sleep", _unnamed(command[end:fetch.start()], copies)),
                 _SAVES[fetch[1]].sub(lambda m: m[1] + "<copy>" if m[1] else m[0], fetch[0])]
        end = fetch.end()
    kept.append(_SLEEP.sub("sleep", _unnamed(command[end:], copies)))
    return "".join(kept)


def _page_answer(command, out):
    """What a poll printed, less its copy's name and curl's own count of how long it hung, and the
    sizes in it if it measures the page. A number under 600 stays in the text: it may be the status."""
    out, sizes = _unnamed(out, _copies(command)), []
    out = re.sub(r"(?<= timed out after )\d+(?= milliseconds)", "", out)

    def size(n):
        if int(n[0]) < 600:
            return n[0]
        sizes.append(int(n[0]))
        return "<size>"
    if re.search(r"\bwc\s+-c\b|\bsize_download\b", command):
        out = re.sub(r"(?<![\w.])\d{3,15}(?![\w.])", size, out)
    return out, sizes


def _same_answer(one, other):
    """Sizes within 2% are the same: a page that blocks a request differs by a few bytes each time."""
    return one[0] == other[0] and all(abs(a - b) <= 0.02 * max(a, b) for a, b in zip(one[1], other[1]))


def _copies(command):
    """A pattern for the names `command` saves its pages under, except where one is quoted or part
    of a path, address or value: there it may be what is asked for. None when it names none."""
    names = {saved[2] for fetch in _FETCH.finditer(command)
             for saved in _SAVES[fetch[1]].finditer(fetch[0]) if saved[2]} - {"-"}
    if not names:
        return None
    longest_first = "|".join(map(re.escape, sorted(names, key=lambda name: (-len(name), name))))
    return re.compile(rf"""(?<![\w./="'-])(?:{longest_first})(?![\w-])""")


def _unnamed(text, copies):
    return copies.sub("<copy>", text) if copies else text


def _address(args):
    """The page a WebFetch call names, spelled so two ways of writing it compare equal: no scheme,
    `www.`, case, escapes or trailing slash. No query either, so paging or searching an address is
    not a new one. None when the call names no address."""
    url = args.get("url") if isinstance(args, dict) else None
    if not isinstance(url, str):
        return None
    page = _folded(re.split(r"[?#]", url.strip(), maxsplit=1)[0])
    return re.sub(r"^https?://(www\.)?", "", page).rstrip("/")


def _folded(text):
    """Unescaped, THEN lowercased: `%C3%89` holds a capital the other order leaves in."""
    return urllib.parse.unquote(text).lower()


def _shown(page, messages):
    """Is `page` (an `_address`) in anything the model was given rather than wrote? Its path alone
    counts where a tool's output holds it as a value: an API and raw HTML both write a link so."""
    host, _, path = page.partition("/")
    # Whole names only: not the tail of a longer host, nor the start of a longer path.
    whole = re.compile(rf"""(?:(?<![\w.-])(?:www\.)?{re.escape(host)}|(?<=["'(=])){re.escape("/" + path)}"""
                       r"(?![\w-])")
    for m in messages:
        if m.get("role") == "assistant":
            continue
        content = m.get("content") or ""
        if isinstance(content, list):         # a request with a picture attached
            content = "\n".join(str(c.get("text") or "") for c in content if isinstance(c, dict))
        # A tool's JSON is searched as text, so its escapes are still in it.
        plain = re.sub(r"\\[nrt]", " ", str(content).replace("\\/", "/"))
        if whole.search(_folded(plain)):
            return True
    return False


_EDIT_TOOLS = ("Edit", "Write")


def _waits(args):
    """Does this command pause (`sleep 5`, `sleep "$N"`, `time.sleep(1)`)? Then it is a poll."""
    command = args.get("command") if isinstance(args, dict) else None
    return bool(re.search(r"""\bsleep(?:\s+|\s*\(\s*)["']?[\d$.]""", str(command or "")))


def _unique_call_ids(calls, seen):
    """Give every tool call an id no earlier call in this run used, in place. The transcript is
    read keyed on (file, id) — the publish ledger drops a call whose id has an ERROR result — so a
    recovered `call_local_0` reused on every turn, or an endpoint minting ids per response, let
    one failed call hide a later publish that landed, and the retry posted it twice."""
    for tc in calls or []:
        cid = str(tc.get("id") or "")
        if not cid or cid in seen:
            cid = f"call_{uuid.uuid4().hex[:12]}"
            tc["id"] = cid
        seen.add(cid)


def _recover_tool_calls(content, offered_names):
    """Parse text-embedded tool calls out of `content`, in either the Hermes JSON form
    (`<tool_call>{"name":…,"arguments":{…}}</tool_call>`) or the qwen3_coder XML form
    (`<tool_call><function=Bash><parameter=command>…</parameter></function></tool_call>`, with
    or without the outer `<tool_call>` wrapper). Returns `(calls, residual_content)` where
    `calls` are structured exactly like native `tool_calls`. Only names this runtime actually
    implements are accepted, so ordinary prose that mentions a tag never misfires; the per-risk
    guardrail still applies downstream at `_run_tool` (via `offered_names`)."""
    text = _strip_reasoning(content or "")
    calls = []

    def _add(name, args):
        if name in _TOOL_IMPL and isinstance(args, dict):
            calls.append({"id": f"call_local_{len(calls)}", "type": "function",
                          "function": {"name": name, "arguments": json.dumps(args)}})

    def _parse_block(block):
        fm = re.search(r"<function=([^>\s]+)", block)
        if fm:   # XML function form (robust to a missing </parameter>/</function> on a cut turn)
            _add(fm.group(1), {k: v.strip() for k, v in _PARAM_RE.findall(block)})
            return
        try:     # Hermes JSON form
            obj = json.loads(block.strip())
        except ValueError:
            return
        if isinstance(obj, dict) and obj.get("name"):
            _add(obj["name"], obj.get("arguments") or obj.get("parameters") or {})

    blocks = _TOOLCALL_RE.findall(text)
    if blocks:
        for b in blocks:
            _parse_block(b)
        residual = _TOOLCALL_RE.sub("", text)
    else:   # no <tool_call> wrapper — accept bare <function=…>…</function>
        found = _FUNC_RE.findall(text)
        for name, body in found:
            _add(name, {k: v.strip() for k, v in _PARAM_RE.findall(body)})
        residual = _FUNC_RE.sub("", text) if found else text
    return calls, residual.strip()


# --- the loop ----------------------------------------------------------------

class LocalWall(RuntimeError):
    """This endpoint cannot serve ANY run — the engine re-dispatches the attempt to Claude
    instead of spending the verify ladder reaching the same dead end. Carries the classifier's
    `Reason` so the engine can report which wall it hit without re-parsing a message.

    ToolsUnsupported and Unavailable predate the classifier and stay as named subclasses: they
    are the two the engine already keys its own flags on, and existing tests name them."""
    reason = error_classifier.Reason.unknown

    def __init__(self, message, reason=None):
        super().__init__(message)
        if reason is not None:
            self.reason = reason


class ToolsUnsupported(LocalWall):
    """The serving stack REJECTS tool definitions (vLLM without --enable-auto-tool-choice /
    --tool-call-parser). Not a model-quality failure: no retry on this backend can ever
    succeed for a tool-using run, so the engine falls the attempt back to Claude instead of
    burning the whole verify ladder (observed: 3 dead attempts + a needs-human banner for a
    config flag)."""
    reason = error_classifier.Reason.tools_unsupported


class Unavailable(LocalWall):
    """The local server is momentarily unreachable — a 502/503/504 ('temporarily unavailable,
    try again later') or a connection-level error (refused/reset). TRANSIENT infra, not a
    model-quality failure, so `_chat_step` backs off in place before raising this. Stays local
    by design (no Claude fallback): a persistently-down server dead-ends with this actionable
    reason instead of a bare 'HTTP 503' the ladder re-hits identically (report: a qwen3.6 run
    that had passed the plan gate died on a 503 blip with nothing executed)."""
    reason = error_classifier.Reason.overloaded


class RunDeadline(Exception):
    """The RUN's wall clock expired while a model call was in flight. Deliberately NOT a
    LocalWall: the endpoint is healthy, we simply ran out of budget, so latching the ladder
    off local (or lighting the health badge) would punish a working server for our own clock.
    `run_json` turns it into the same "(timed out)" the between-turns deadline check produces."""


# Which statuses a backoff is even worth spending. Sourced from the classifier rather than
# listed here so one table decides, and 500 joins them: an internal error is at least as likely
# to be transient as a bad gateway, but it used to be permanent while 502/503/504 backed off.
def _is_transient(status, detail=""):
    return error_classifier.classify(status, detail).action is error_classifier.Action.retry_in_place


_TRANSIENT_CODES = frozenset({500, 502, 503, 504, 429})


def _retry_after_s(e):
    """A server's `Retry-After` in seconds (int form only — an HTTP-date form is ignored),
    clamped to the configured max so a hostile/huge value can't stall the run."""
    try:
        v = float((e.headers or {}).get("Retry-After", ""))
    except (TypeError, ValueError):
        return None
    return max(0.0, min(v, config.LOCAL_RETRY_MAX_BACKOFF_S)) if v >= 0 else None


# The live draft of the reply (`claude_cli.PartialSink`), set by `run_json` for the run's turns.
# None = nobody is watching, so `_post` asks for the plain non-streamed body.
_PARTIAL = contextvars.ContextVar("otto_local_partial", default=None)
# Endpoints that refused `stream`, by (base_url, model): learned once, never asked again.
_NO_STREAM = set()


def _post(m, body, timeout):
    """One raw POST to the local model's /chat/completions. Kept separate so tests can
    script the model's turns without a network. Streams when a draft is being watched,
    reassembled into the same non-streamed shape every caller reads."""
    partial = _PARTIAL.get()
    key = (m.get("base_url"), m.get("model"))
    if partial is not None and key not in _NO_STREAM:
        try:
            return _post_stream(m, {**body, "stream": True,
                                    "stream_options": {"include_usage": True}}, timeout, partial)
        except _StreamFailure:
            raise
        except urllib.error.HTTPError as e:
            raw = e.read() if e.code in (400, 422) else b""
            if b"stream" not in raw.lower():
                # A complaint about the REQUEST: re-raised readable, never re-sent plain — the
                # overflow prune loop would otherwise pay every over-long prompt twice.
                raise urllib.error.HTTPError(e.url, e.code, e.msg, e.hdrs,
                                             io.BytesIO(raw)) if raw else e from None
            data = _post_plain(m, body, timeout)
            _NO_STREAM.add(key)
            return data
    return _post_plain(m, body, timeout)


def _post_plain(m, body, timeout):
    req = urllib.request.Request(
        m["base_url"].rstrip("/") + "/chat/completions",
        method="POST", headers=gateway.request_headers(m), data=json.dumps(body).encode())
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _post_stream(m, body, timeout, partial):
    req = urllib.request.Request(
        m["base_url"].rstrip("/") + "/chat/completions",
        method="POST", headers=gateway.request_headers(m), data=json.dumps(body).encode())
    with urllib.request.urlopen(req, timeout=timeout) as r:
        if "text/event-stream" not in (r.headers.get("Content-Type") or ""):
            return json.loads(r.read())     # the server ignored `stream`
        partial.reset()
        # `timeout` bounds each READ, so a trickling stream would outlive the run's deadline.
        return _assemble_sse(r, partial, until=time.time() + timeout)


_STREAM_ERROR_TYPES = {"invalid_request_error": 400, "authentication_error": 401,
                       "permission_error": 403, "rate_limit_error": 429}


class _StreamFailure(urllib.error.HTTPError):
    """An HTTPError raised from INSIDE a stream the server had already accepted, so `_post` must
    not read it as a refusal of `stream` itself."""


def _stream_failure(error):
    """An error sent INSIDE a 200 stream, as the HTTPError it would have been before the headers
    went out, so `_chat_step` classifies it like any other. As a bare RuntimeError it skipped the
    retries, and one proxy hiccup threw away a long run's every earlier turn. OpenAI's dialect
    spells `code` as a word and puts the class in `type`, and a 500 is never read for its body,
    so an overflow spelled that way would resend the same prompt until it walled. With neither,
    it is a 500: the stream failed, and nothing says the request was at fault."""
    kind = error.get("type") if isinstance(error, dict) else None
    try:
        code = int(error.get("code"))
    except (AttributeError, TypeError, ValueError):
        code = _STREAM_ERROR_TYPES.get(kind, 500) if isinstance(kind, str) else 500
    if not 400 <= code <= 599:
        code = 500
    return _StreamFailure("", code, "error in stream", None,
                          io.BytesIO(json.dumps({"error": error}).encode()))


def _assemble_sse(lines, partial, until=None):
    """SSE chunks -> the non-streamed `{"choices": [{"message", "finish_reason"}], "usage"}`.
    Every string field of a delta concatenates (content, reasoning, …); tool calls merge by
    index. Content deltas also feed the draft. Pure over an iterable of byte lines.

    A stream that stops with neither `[DONE]` nor a `finish_reason`, or mid-chunk, was CUT, and
    its half a reply is not an answer: raised as IncompleteRead, which `_chat_step` retries."""
    msg, calls, finish, usage, done = {"role": "assistant"}, {}, None, None, False
    for raw in lines:
        if until is not None and time.time() > until:
            raise TimeoutError("stream outlived its timeout")
        line = raw.decode("utf-8", "replace").strip() if isinstance(raw, bytes) else raw.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            done = True
            break
        try:
            chunk = json.loads(payload)
        except ValueError:
            raise http.client.IncompleteRead(b"") from None
        if chunk.get("error"):
            raise _stream_failure(chunk["error"])
        usage = chunk.get("usage") or usage
        for choice in chunk.get("choices") or []:
            finish = choice.get("finish_reason") or finish
            delta = choice.get("delta") or {}
            for k, v in delta.items():
                if k == "tool_calls":
                    for tc in v or []:
                        cur = calls.setdefault(tc.get("index", len(calls)),
                                               {"type": "function",
                                                "function": {"name": "", "arguments": ""}})
                        if tc.get("id"):
                            cur["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        cur["function"]["name"] += fn.get("name") or ""
                        cur["function"]["arguments"] += fn.get("arguments") or ""
                elif isinstance(v, str) and k != "role":
                    msg[k] = msg.get(k, "") + v
                    if k == "content":
                        partial.add(v)
    if not done and finish is None:
        raise http.client.IncompleteRead(b"")
    partial.flush()
    if calls:
        msg["tool_calls"] = [calls[i] for i in sorted(calls)]
    msg.setdefault("content", None)
    return {"choices": [{"message": msg, "finish_reason": finish}], "usage": usage or {}}


def _context_fit(detail):
    """Parse a server's context-overflow 400 into (max_context, prompt_tokens), or None.
    vLLM phrases it: 'This model's maximum context length is 16384 tokens. … your prompt
    contains at least 8193 input tokens'. Pure + unit-tested."""
    m1 = re.search(r"maximum context length is (\d+)", detail or "")
    m2 = re.search(r"(\d+) input tokens", detail or "")
    return (int(m1.group(1)), int(m2.group(1))) if m1 and m2 else None


_PRUNE_KEEP_LAST = 2      # most recent tool results stay verbatim — likely still in play
_PRUNE_TOOL_CHARS = 300   # what an elided tool output keeps (enough to know what it was)
_PRUNE_MARK = "elided to fit the context window"   # also the already-pruned sentinel


def _prune(messages):
    """Compact an over-long wire history, cheapest-to-lose first: OLD tool outputs (they
    dominate the token count and the assistant has already digested them into its own
    turns), then long old assistant prose. Returns (pruned_copy, changed) — changed=False
    when nothing prunable remains (the _PRUNE_MARK sentinel keeps an already-elided message
    from counting as fresh progress, which would loop forever). This is what keeps a long
    session usable on a small-context model (observed: a github-pr-review session whose
    PR-diff tool outputs alone outgrew a 16k window)."""
    out = [dict(m) for m in messages]
    changed = False
    tool_idx = [i for i, m in enumerate(out) if m.get("role") == "tool"]
    for i in (tool_idx[:-_PRUNE_KEEP_LAST] if _PRUNE_KEEP_LAST else tool_idx):
        c = str(out[i].get("content") or "")
        if len(c) > _PRUNE_TOOL_CHARS and _PRUNE_MARK not in c:
            out[i]["content"] = (c[:_PRUNE_TOOL_CHARS]
                                 + f"\n…[{len(c) - _PRUNE_TOOL_CHARS} chars of old tool "
                                   f"output {_PRUNE_MARK}]")
            changed = True
    if not changed:
        for m in out[:-4]:   # keep the recent turns whole
            if m.get("role") == "assistant":
                c = str(m.get("content") or "")
                if len(c) > 1500 and _PRUNE_MARK not in c:
                    m["content"] = c[:1500] + f"\n…[{_PRUNE_MARK}]"
                    changed = True
    return out, changed


def _chat_step(m, body, timeout, _rounds=10, deadline=None, learned=None):
    """One model call, hardened: HTTP errors carry the SERVER'S error body (a bare 'HTTP
    Error 400' hid the real reason across three debugging rounds), and a context-overflow
    400 is recovered in two escalating moves. The server's own numbers are USELESS for
    arithmetic — vLLM caps its 'prompt contains at least N tokens' at just-over-the-limit,
    so N tracks whatever max_tokens we ask for (observed: six 'refits' that each gained ~65
    tokens, run web-85951a17). So on each overflow:
      1. PRUNE the history (old tool outputs, then old assistant prose) — the usual real
         cause is an accreted session, and this frees the most tokens;
      2. once nothing is left to prune, HALVE max_tokens down to a 256 floor — covers the
         fresh-long-prompt case where there's no history to compact;
      3. both spent -> a real 'context window full' failure for the retry ladder.

    Returns (response, compacted) — `compacted` is the pruned history when step 1 fired, and
    None otherwise. The caller MUST adopt it as its own history: pruning only a local copy of
    the wire body meant every later turn rebuilt the full history and re-paid the same 400,
    and the session saved to disk kept growing, so every future resume re-paid it too.
    A named output ceiling is written to `learned`, so later turns don't re-pay its 400."""
    detail, max_len, prompt_tokens = "", 0, 0
    v = None          # the last verdict, so the give-up message names what actually happened
    transient = 0
    compacted = None   # the history as it had to be shrunk to fit — handed back to the caller
    for _ in range(max(1, _rounds)):
        # `timeout` was clamped to the run's deadline before the first send, so a retry after a
        # late drop has to re-clamp it or it outlives the run's wall clock.
        left = timeout
        if deadline is not None:
            left = min(timeout, deadline - time.time())
            if left <= 0:
                raise RunDeadline()
        try:
            return _post(m, body, left), compacted
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode("utf-8", errors="replace")[:400]
            except Exception:  # noqa: BLE001
                detail = ""
            v = error_classifier.classify(e.code, detail)
            # The endpoint naming a parameter it will not accept is a fact about its dialect,
            # not a failed turn: rewrite the body, remember it for every later turn and run,
            # and re-send. Bounded by `adapt_for` returning None once nothing changes.
            if v.action is error_classifier.Action.adapt:
                adapted = gateway.adapt_for(m, e.code, detail, body)
                if adapted is not None:
                    body = adapted
                    continue
                # Every rewrite we know is already in this body and the server said the same
                # thing again — so `adapt` was never the real verdict. Re-read it with the
                # dialect path closed, or the complaint falls through as an anonymous 400 and
                # the run spends the ladder on a body that cannot be fixed.
                v = error_classifier.classify(e.code, detail, adaptable=False)
            if v.reason is error_classifier.Reason.tools_unsupported:
                # The remedy comes from the server's own words: "start vLLM with
                # --enable-auto-tool-choice" is useless advice to someone whose endpoint is
                # api.openai.com and whose model simply cannot take tools here.
                raise ToolsUnsupported(
                    error_classifier.tools_refused_message(detail)) from None
            # A deterministic rejection — bad credentials, no credit. Retrying reaches the same
            # answer, so it becomes a wall immediately rather than after the backoffs.
            if v.is_wall:
                raise LocalWall(f"{v.message} — {detail[:160] or e.reason}", v.reason) from None
            # Transient ("try again later") — back off in place instead of surfacing a bare error
            # the local-only ladder would re-hit identically. 429 and 500 are here too now: the
            # first means the server is serving someone else, the second is usually a blip.
            if v.action is error_classifier.Action.retry_in_place:
                if transient < config.LOCAL_RETRY_ATTEMPTS:
                    transient += 1
                    after = _retry_after_s(e)
                    time.sleep(after if after is not None
                               else min(config.LOCAL_RETRY_MAX_BACKOFF_S,
                                        config.LOCAL_RETRY_BACKOFF_S * (2 ** (transient - 1))))
                    continue
                # Budget spent. Unavailable keeps its own name and message for the unreachable
                # case, which is the one an operator sees most and acts on.
                w = error_classifier.escalate(v)
                if v.reason is error_classifier.Reason.overloaded:
                    raise Unavailable(
                        f"local model server unavailable after {transient + 1} attempts "
                        f"(HTTP {e.code}) — start/restart the local server, then Retry") from None
                raise LocalWall(f"{w.message} (after {transient + 1} attempts)", w.reason) from None
            # Whether this 400 is an overflow is `classify`'s call, not a regex at this call
            # site: only vLLM spells out both numbers, while OpenAI ("your messages resulted
            # in N tokens") and a bare `context_length_exceeded` carry none. Gating the prune
            # on _context_fit meant every non-vLLM endpoint fell through to the anonymous
            # RuntimeError below, which the verify ladder reads as a model-quality failure and
            # retries with the identical over-long prompt twice more.
            if v.action is not error_classifier.Action.prune:
                raise RuntimeError(f"HTTP {e.code}: {detail or e.reason}") from None
            # The server named the model's own output ceiling, so clamp to it rather than
            # discovering it by halving: this is not a full context, it is one number
            # (LOCAL_EXEC_MAX_TOKENS) applied to every model regardless of what it can emit.
            clamped = gateway.clamp_output(m, detail, body)
            if clamped is not None:
                body = clamped
                if learned is not None:
                    learned["out_cap"] = clamped[gateway.token_key(m)]
                continue
            fit = _context_fit(detail)          # numbers for the final message, when offered
            if fit:
                max_len, prompt_tokens = fit
            pruned, changed = _prune(body.get("messages") or [])
            if changed:
                body = {**body, "messages": pruned}
                compacted = pruned
                continue
            # The budget's KEY is the endpoint's, not a literal: reading `max_tokens` off a
            # body carrying `max_completion_tokens` both loses the halving and writes back the
            # very parameter this endpoint rejects.
            key = gateway.token_key(m)
            cur = int(body.get(key) or config.LOCAL_EXEC_MAX_TOKENS)
            if cur > 256:
                body = {**body, key: max(256, cur // 2)}
                continue
            raise RuntimeError(
                "context window full "
                + (f"(≥{prompt_tokens} prompt tokens vs {max_len} max — " if max_len
                   else "(")
                + "the conversation/tool history no longer fits this model)") from None
        except (OSError, http.client.IncompleteRead) as e:
            # Connection-level failure (refused/reset/DNS/socket timeout) — the server is down
            # or restarting. Same transient treatment as a 5xx: back off, then fail clean.
            # OSError, because urllib wraps only the SEND in URLError: a server dropping the
            # socket raises a bare RemoteDisconnected or SSLError out of getresponse(), so one
            # spent a run's whole ladder in seconds. Not all of HTTPException: InvalidURL or a
            # non-HTTP reply is bad config, and retrying sends the operator to a healthy server.
            # TimeoutError (== socket.timeout) is NOT a URLError subclass, so a read that
            # outlived its timeout used to escape this handler into run_json's bare
            # `except Exception`: no backoff, no classification, just a raw error string.
            # But `timeout` is clamped to what's left of the RUN, so the commonest read
            # timeout is our own deadline on a healthy server — blaming the endpoint there
            # would latch the whole ladder off local over our clock.
            if deadline is not None and time.time() >= deadline:
                raise RunDeadline() from None
            reason = getattr(e, "reason", e)
            if transient < config.LOCAL_RETRY_ATTEMPTS:
                transient += 1
                time.sleep(min(config.LOCAL_RETRY_MAX_BACKOFF_S,
                               config.LOCAL_RETRY_BACKOFF_S * (2 ** (transient - 1))))
                continue
            raise Unavailable(
                f"cannot reach the local model server after {transient + 1} attempts "
                f"({reason}) — start/restart the local server, then Retry") from None
    # Named from the LAST verdict, not from the branch that usually spends the rounds: a loop
    # that ran out adapting the body reported a context overflow that never happened, and the
    # server's real complaint (which was right there in `detail`) read as noise after it.
    raise RuntimeError(f"the endpoint refused every attempt after {_rounds} rounds "
                       f"({(v.reason.value if v else 'unknown')}): {detail}")


def _emit(sink, on_event, event):
    """Write one transcript event + feed the watcher — same semantics as claude_cli's
    stream loop (watcher errors are swallowed; the transcript is flushed per line)."""
    if sink:
        sink.write(claude_cli.transcript_line(event))   # ONE writer, ONE scrub — see there
        sink.flush()
    if on_event is not None:
        try:
            on_event(event)
        except Exception:  # noqa: BLE001 - a watcher must never break the run
            pass


def _assistant_event(msg):
    """The model's OpenAI-shaped turn as a Claude stream-json `assistant` event, so
    transcript consumers (progress endpoint, supervisor) need no second format."""
    blocks = []
    reasoning = gateway.reasoning_text(msg)
    if reasoning.strip():
        blocks.append({"type": "thinking", "thinking": reasoning})
    if msg.get("content"):
        blocks.append({"type": "text", "text": str(msg["content"])})
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except ValueError:
            args = {"raw": fn.get("arguments")}
        blocks.append({"type": "tool_use", "id": tc.get("id"),
                       "name": fn.get("name"), "input": args})
    return {"type": "assistant", "message": {"content": blocks}}


def _wire(messages):
    """Messages as actually SENT to the server. Assistant messages are stored verbatim as
    the server returned them — decoration fields included (`reasoning`, `refusal`,
    `annotations`, `function_call: null`, …) — but echoing those back on the next request
    is a hard 400 on vLLM (resume run web-2310063f), and gemma's chat template rejects a
    system message anywhere but the start. Keep only the wire-legal fields, coerce null
    content to '' — and never replay reasoning text (it's thinking, not conversation)."""
    out = []
    for m in messages:
        if not isinstance(m, dict) or not m.get("role"):
            continue
        w = {"role": m["role"],
             "content": "" if m.get("content") is None else m["content"]}
        if m.get("tool_calls"):
            w["tool_calls"] = m["tool_calls"]
        if m.get("tool_call_id"):
            w["tool_call_id"] = m["tool_call_id"]
        out.append(w)
    return out


def _without_images(msg, labels):
    """`msg` as persisted: image parts collapse to their text label, so no base64 reaches disk
    and a resume never re-sends an earlier turn's images (#162)."""
    content = msg.get("content")
    if not isinstance(content, list):
        return msg
    text = [p.get("text", "") if p.get("type") == "text"
            else labels.get((p.get("image_url") or {}).get("url"), "[image]")
            for p in content if isinstance(p, dict)]
    return {**msg, "content": "\n\n".join(t for t in text if t)}


def _load_session(sid):
    try:
        with open(session_path(sid)) as f:
            return json.load(f).get("messages") or []
    except (OSError, ValueError):
        return []


def _save_session(sid, messages, model=None):
    """Persist a local session's history ATOMICALLY (issue #40). A raw open(..., "w") leaves a
    truncated file when the write is interrupted — a supervisor ENFORCE kill or a worker restart
    mid-turn — and `_load_session` swallows the resulting ValueError and returns [], so the next
    `--resume` silently runs with NO history and no sign anything was lost. storage.write_json
    fsyncs a temp file and os.replace()s it, so a reader sees the old history or the new one."""
    try:
        os.makedirs(SESSIONS, exist_ok=True)
        storage.write_json(session_path(sid),
                           {"messages": messages, "at": time.time(), "model": model})
    except OSError:
        pass   # a lost session only costs resumability, never the run


def session_model(sid):
    """The pool-entry NAME that minted this session, or None (a pre-#299 file, or no session).
    A resume is bound to this runtime by its id, but the model was picked independently — so
    without this the caller falls back to the phase assignment and can hand a CLAUDE pool entry
    to the local runtime. Callers resolve the name against the live pool and tolerate a miss:
    a model deleted from the pool since must not make the session unresumable."""
    if not is_local_session(sid):
        return None
    try:
        with open(session_path(sid)) as f:
            return json.load(f).get("model") or None
    except (OSError, ValueError):
        return None


def resume_entry(session_id):
    """The pool entry that can serve a RESUME of `session_id`, or None if the pool holds nothing
    on that backend.

    A session is bound for life to the backend that MINTED it: `claude -p --resume` rejects a
    `local-` id outright ("is not a UUID and does not match any session title"), and this runtime
    has no history for a Claude uuid. The model ENTRY is resolved independently, though — a phase
    assignment, cap_exec, a chat override — so every resume path has to snap it back onto the
    session's own backend, which is why this is one function and not a copy per caller
    (engine.run_attempt, plans.plan_preview). Prefers the model that minted the session, else ANY
    entry on that backend: local history is plain, portable messages, so a pre-#299 file that
    records no model at all is still resumable."""
    want = session_backend(session_id)

    def _on_this_backend(e):
        return bool(e) and gateway.backend_of(e) == want

    bound = gateway.resolve_model(session_model(session_id))
    if _on_this_backend(bound):
        return bound
    pool = gateway.load().get("pool", [])
    if want == "claude":
        fb = gateway._default_claude()      # the operator's Fall pick, not the top pool row
        pool = sorted(pool, key=lambda e: e.get("model") != fb)
    return next((e for e in pool if _on_this_backend(e)), None)


def fork_session(sid):
    """Copy a local session's history into a THROWAWAY id, or None when there is nothing to fork.

    What `claude -p --permission-mode plan --resume` gives the Claude backend for free: print-mode
    copies the history FORWARD into a new session, so a read-only preview reads the conversation
    without ever writing back into it. This runtime resumes IN PLACE — `run_json` saves the turn
    under the same id — so a preview run straight against the real session would leave the plan
    instruction and the plan itself in the history the actual execution resumes next. The caller
    owns the fork and should `drop_session` it when done."""
    messages = _load_session(sid)
    if not messages:
        return None
    fork = new_session_id()
    _save_session(fork, messages, session_model(sid))
    return fork if os.path.exists(session_path(fork)) else None


def drop_session(sid):
    """Delete a session file — a spent `fork_session`. Best-effort: a leaked fork costs disk
    until `gc_sessions` sweeps it, never correctness."""
    if not is_local_session(sid):
        return
    try:
        os.remove(session_path(sid))
    except OSError:
        pass


@file_safety.one_turn
def run_json(prompt, allowed_tools=None, model_entry=None, timeout=None,
             resume_session=None, system_context=None, cwd=None, transcript=None,
             on_event=None, abort=None, mcp_servers=None, mcp_request=None,
             mcp_require_score=False, steer=None, effort=None, attachments=None):
    """One execution turn on a LOCAL model — the drop-in counterpart of
    claude_cli.run_json (same return contract, same transcript side-effects, same
    supervisor `abort` kill-switch semantics — checked between turns and tool calls).

    `steer` (a supervisor.Steer) is the same non-destructive mid-run correction the Claude
    backend takes, and it is strictly SIMPLER here: the Claude path needs `--input-format
    stream-json` to reach a child process's stdin, whereas this loop owns `messages` outright, so
    a steer is one appended user turn. Local models are the reason to keep the two at parity —
    a run that gets steered on Claude and silently does not on a local model would make the
    feature's behaviour a function of which tier happened to serve it.

    `effort` is the counterpart of `claude -p --effort`, sent as the OpenAI-compatible
    `reasoning_effort` body field. It is ADVISORY here and deliberately not reported as anything
    stronger: measured against vLLM (qwen38-flash-next, 2026-09-01) the field is accepted with no
    400 and no observable change, so a server that does not implement it ignores it silently. Sent
    only when a level is set, so an endpoint that rejects unknown fields is unaffected by default."""
    m = model_entry or {}
    cwd = cwd or file_safety.scratch_dir(transcript, resume_session)
    # Normalized once, here, not per turn — and via the same normalizer the Claude backend uses,
    # so "default" means "send no field" on both backends rather than a level named twice.
    effort_level = config.effort_level(effort)
    if not m.get("base_url"):
        return {"result": "(local runtime: model has no base_url)", "is_error": True,
                "total_cost_usd": 0}
    # A WALL, not a failure — it fails identically every attempt, so the ladder re-dispatches.
    if (config.scoped_bash_rules(allowed_tools)[0] and not ALLOW_UNGUARDED
            and not _sandboxed()):
        return {"result": UNGUARDED_MESSAGE, "is_error": True, "total_cost_usd": 0,
                "usage": {}, "session_id": None, "runtime": "local",
                "wall_reason": "read_guard_unavailable", "wall_detail": UNGUARDED_MESSAGE,
                "tools_used": [], "tools_failed": []}

    # MCP servers for this run (stdio only — see the module docstring). Started BEFORE the
    # history is assembled so a server that fails to launch can be declared in the system
    # context: a model told "New Relic is unavailable" adapts, one left to discover it burns
    # turns re-calling a tool that will never work.
    mcp = None
    if mcp_servers and config.LOCAL_MCP:
        try:
            mcp = mcp_client.Pool(mcp_servers, allowed_tools=allowed_tools,
                                  request=mcp_request or prompt,
                                  require_score=mcp_require_score)
        except Exception:  # noqa: BLE001 - an unreadable MCP registry costs tools, not the run
            mcp = None
        if mcp and mcp.errors:
            system_context = "\n\n".join(filter(None, [
                system_context,
                "Unavailable this run (do NOT attempt these, work with what you have and say "
                "in your report what you could not check): "
                + "; ".join(f"{n} MCP ({why})" for n, why in mcp.errors.items())]))
    # Said whether or not any stdio server was started, and whether or not this cap asked for
    # one: a connector is missing from the local backend ALWAYS, and silence about it is what
    # the model fills in by itself. `engine.run_attempt` keeps a run that NAMES a connector off
    # this backend entirely; this is the backstop for the request whose words missed.
    if config.LOCAL_MCP:
        note = mcp_client.connector_note()
        if note:
            system_context = "\n\n".join(filter(None, [system_context, note]))

    if resume_session and is_local_session(resume_session):
        sid = resume_session
        messages = _load_session(sid)
        # System context merges into the OPENING system message (or becomes one) — never
        # appended mid-history: gemma-style chat templates 400 on a non-leading system role.
        # Skip if this exact context is already in the opener (every resume sends the same
        # resume contract; without the guard it accretes once per follow-up).
        if system_context:
            if messages and messages[0].get("role") == "system":
                opener = str(messages[0].get("content") or "")
                if system_context not in opener:
                    messages[0] = {"role": "system",
                                   "content": opener + "\n\n" + system_context}
            else:
                messages.insert(0, {"role": "system", "content": system_context})
    else:
        sid = new_session_id()
        messages = ([{"role": "system", "content": system_context}] if system_context else [])
    # Images ride this turn only, and only for a `vision` entry; the note covers everything else.
    images = attachments_mod.image_parts(attachments) if gateway.supports_vision(m) else []
    image_labels = {p["image_url"]["url"]: label for p, label in images}
    messages.append({"role": "user", "content": (
        [{"type": "text", "text": prompt}] + [p for p, _ in images] if images else prompt)})

    # A scoped Bash grant marks this as the READ-ONLY PLAN PASS. Sandbox if the kernel will do
    # it, else the argv allowlist. A bare "Bash" (every execution grant) is "confined" (#208).
    #   KNOWN, and fine only while PLAN_TOOLS is the sole caller: the grant enforced is the plan
    # ruleset (or, sandboxed, a whole shell), NOT the specific rules the allowlist named. A
    # future caller passing only `Bash(gh pr view:*)` would be handed more than it asked for —
    # widen this into a per-caller grant before adding one, rather than after.
    _bare_bash, _scoped = config.scoped_bash_rules(allowed_tools)
    bash_mode, bash_rules = None, None
    if _bare_bash and _sandboxed():
        bash_mode = "confined"
    elif _scoped and not _bare_bash:
        bash_mode = "sandbox" if _sandboxed() else "allowlist"
        bash_rules = config.plan_bash_rules(_scoped)
    tools = _offered_tools(allowed_tools, mcp.specs if mcp else (), bash_mode=bash_mode)
    offered_names = {t["function"]["name"] for t in tools}
    if "Bash" not in offered_names:
        bash_mode, bash_rules = None, None

    # What the endpoint will actually be sent, which a learned quirk can differ from what was
    # asked for. Recorded in the meta line beside `effort`, and traced ONCE per run when they
    # disagree — the alternative is a reasoning model quietly doing every tool-using turn, the
    # approval plan included, at its weakest setting with nothing saying so.
    effort_sent = gateway.effective_effort(m, effort_level, tools=tools or None)
    if effort_sent != effort_level:
        trace("LOCAL", f"{m.get('name') or m.get('model')}: effort "
                       f"{effort_level or 'default'} -> {effort_sent or 'unset'} "
                       f"(endpoint quirk on tool-carrying turns)")

    # `gc_sessions` (not gc_transcripts): this runtime's sweep also collects the stored
    # session files a local resume reads back.
    sink = claude_cli.open_transcript(transcript, {
        "type": "otto-meta", "prompt": prompt, "system_context": system_context,
        "model": m.get("model"),
        "cwd": cwd, "at": time.time(), "runtime": "local",
        # WHICH CLASS of model this endpoint serves: this runtime dispatches
        # both a laptop vLLM and a vendor API, and `runtime: local` alone
        # told the board's chip they were the same thing — a hosted frontier
        # model was labelled "local ·" for as long as that was the only field.
        "kind": gateway.model_kind(m),
        "tools": sorted(offered_names), "bash_mode": bash_mode,
        "sandbox": (None if bash_mode in (None, "allowlist")
                    else "bwrap" if sandbox_available() else "seatbelt"),
        "effort": effort_level, "effort_sent": effort_sent,
        "images": [label for _, label in images],
        "mcp": sorted(mcp_servers or []) if mcp else [],
        "mcp_errors": (mcp.errors if mcp else {}),
        "mcp_trimmed": (mcp.trimmed if mcp else 0),
        "supervised": on_event is not None}, gc=gc_sessions)

    # No literal default here: a hardcoded one is invisible to every env knob, and the last
    # one (900s) silently outlived a Claude path that had already moved to 1100s.
    deadline = time.time() + (timeout if timeout is not None else config.LOCAL_RUN_TIMEOUT_S)
    usage = {"input_tokens": 0, "output_tokens": 0}
    learned = {}                   # an output ceiling the endpoint named, kept for later turns
    result, is_error = None, False
    call_ids = set()        # every tool-call id this run has used — see `_unique_call_ids`
    repeats = _RepeatGuard(config.LOCAL_REPEAT_LIMIT)
    guesses = _GuessGuard(config.LOCAL_FETCH_FAIL_LIMIT)
    waits = _WaitGuard(config.LOCAL_PAGE_WAIT_S)
    parts, continuations = [], 0   # stitched final answer across max_tokens cutoffs
    nudged = False                 # one shot at converting a reasoning-only turn into an answer
    started, wrap_msg = time.time(), None   # one budget wrap-up per run (config.WRAP_UP_MESSAGE)
    wrap_turn = None                         # the turn it was sent on — the grace counts from here
    forced_refusals = 0                      # tool calls refused on a no-tools turn
    tools_unsupported = False      # server rejects the tools param → engine re-dispatches to Claude
    # The endpoint could not be reached at all after the backoffs. Distinct from the model
    # answering badly: retrying it on the same server fails identically, so the engine latches
    # the rest of the verify ladder onto Claude instead of spending every attempt on a dead
    # endpoint (observed: run web-e5248517 burned all three attempts on the same HTTP 503).
    unavailable = False
    wall_reason = None             # error_classifier.Reason value when a deterministic wall hit
    # The wall's OWN words — which HTTP code, which socket error, how many attempts. The
    # engine replaces this with one fixed operator-facing summary per reason, so without it
    # nothing on disk could tell a 503 from a connection refusal from a DNS failure (issue
    # #26). `record_health` keeps a copy but is last-write-wins per model, so the next
    # successful call on the same run overwrites it.
    wall_detail = None
    tools_used = set()             # tools this turn actually CALLED — the judge's real grant
    max_turns = m.get("max_turns") or config.LOCAL_RUNTIME_MAX_TURNS
    draft = _PARTIAL.set(claude_cli.PartialSink(transcript) if transcript else None)
    jobs = _JOBS.set([])
    try:
        for _turn in range(max_turns):
            if abort is not None and abort.is_set():
                result, is_error = f"(aborted by supervisor: {abort.reason})"[:400], True
                break
            if time.time() > deadline:
                result, is_error = "(timed out)", True
                break
            # Mid-run steering, taken at the same turn boundary the Claude backend's child reads
            # its stdin at: after the previous turn's tool results are already appended, so the
            # history stays well-formed (a user turn between an assistant tool call and its
            # results is what 400s a strict chat template).
            if steer is not None:
                for instruction in steer.take():
                    messages.append({"role": "user",
                                     "content": config.STEER_MESSAGE.format(instruction=instruction)})
                    _emit(sink, on_event, {"type": "otto-steer", "text": instruction,
                                           "delivered": True})
                    repeats.forget()       # the correction may ask for a re-run
                    waits.forget()
            used = _budget_used(_turn, max_turns, started, deadline)
            if wrap_msg is None and used:
                wrap_msg = {"role": "user", "content": config.WRAP_UP_MESSAGE.format(used=used)}
                messages.append(wrap_msg)
                wrap_turn = _turn
                _emit(sink, on_event, {"type": "otto-wrap-up", "used": used})
            last = _must_report(_turn, max_turns, wrap_turn, started, deadline)   # no tools: answer
            # gateway.chat_body, never a literal dict: the parameter NAMES are per-endpoint
            # (issue #10 — OpenAI's newer models reject `max_tokens` and a non-default
            # `temperature`), and a body built here would speak a dialect the other three
            # call sites had already learned was wrong.
            body = gateway.chat_body(m, _wire(messages),
                                     learned.get("out_cap", config.LOCAL_EXEC_MAX_TOKENS),
                                     reasoning_effort=effort_level or None,
                                     tools=None if last else (tools or None))
            data, compacted = _chat_step(m, body,
                                         min(config.LOCAL_EXEC_TIMEOUT_S,
                                             max(1, deadline - time.time())), deadline=deadline,
                                         learned=learned)
            if compacted is not None:
                # The history no longer fits and was shrunk to make this call. Keep the shrunk
                # form: it is what the model actually saw, and it is what the next turn (and
                # every later resume of this session) must send.
                messages = compacted
                repeats.forget()       # old results were elided: re-reading one is not a loop
                guesses.forget()       # ...and an address they showed is no longer there to find
                waits.forget()
            u = data.get("usage") or {}
            usage["input_tokens"] += u.get("prompt_tokens", 0) or 0
            usage["output_tokens"] += u.get("completion_tokens", 0) or 0
            choice = (data.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            # A server with no tool-call parser leaves tool calls as text in `content`. Recover
            # them into the structured field BEFORE emitting/appending, so the transcript shows
            # real tool_use blocks and the loop runs them instead of delivering the raw syntax.
            if not (msg.get("tool_calls")):
                recovered, residual = _recover_tool_calls(str(msg.get("content") or ""), offered_names)
                if recovered:
                    msg["tool_calls"] = recovered
                    msg["content"] = residual
            _unique_call_ids(msg.get("tool_calls"), call_ids)
            messages.append(msg)
            _emit(sink, on_event, _assistant_event(msg))
            calls = msg.get("tool_calls") or []
            if not calls:
                # message_text: content may be null/empty with the text in a reasoning field
                # (qwen3 `reasoning_content` / gemma-4 `reasoning`) — never lose the final
                # answer to that.
                # finish_reason "length" = the answer was CUT by max_tokens, not finished.
                # A completions API just stops there (run web-7b957bc6: a 13k-char PR review
                # ending mid-hunk, silently delivered as complete) — so ask the model to
                # continue where it left off, bounded, and stitch the parts together. Only
                # REAL content is continued/stitched: a length-cut that produced nothing but
                # reasoning means the model never started answering — continuing mid-think
                # stitches thinking fragments into garbage (observed live at tiny budgets).
                raw = str(msg.get("content") or "")
                # Strip a leaked think-stream, but ONLY when one is present — otherwise keep the
                # content byte-for-byte so continuation-stitching preserves boundary whitespace.
                part = _strip_reasoning(raw) if re.search(r"</?think>", raw, re.IGNORECASE) else raw
                # An UNPARSEABLE tool call (a `<tool_call>`/`<function=…>` the recovery above
                # couldn't structure — typically one truncated mid-emission by the token limit)
                # must never ship as the answer: it's tool syntax, not a result. Fail with an
                # actionable reason so the ladder retries/escalates instead of delivering garbage.
                if re.search(r"<tool_call|<function=", part, re.IGNORECASE):
                    result, is_error = (
                        "(local model emitted a tool call the runtime could not parse — likely "
                        "truncated by the token limit, or the server's --tool-call-parser doesn't "
                        "match the model's format: Qwen3 models emit XML "
                        "(<function=…><parameter=…>) that the 'hermes' parser can't read — use "
                        "the Qwen3 XML parser (--tool-call-parser qwen3_xml) — or raise "
                        "OTTO_LOCAL_EXEC_MAX_TOKENS)"), True
                    break
                # Only stitch a length-cut part that's real ANSWER material. An unfenced
                # reasoning stream cut by max_tokens must NOT be stitched — "continue where you
                # left off" just accretes more chain-of-thought (report web-ccbb5378: 4 stitched
                # turns = 27KB of deliberation). Fall through to the nudge instead.
                reasoning = gateway.looks_like_thinking(part) or _is_reasoning_stream(part)
                if (choice.get("finish_reason") == "length" and part.strip()
                        and not reasoning and continuations < _MAX_CONTINUATIONS):
                    if _restarted(part, parts):
                        # The model restarted its answer instead of continuing — stitching would
                        # accrete duplicated truncated copies (the 97KB-blob bug). Fail cleanly so
                        # a fresh run's verify ladder retries/escalates and a resume run gets an
                        # honest short error, never the blob.
                        result, is_error = (
                            "(local model kept restarting its answer after an output-limit cutoff "
                            "instead of continuing — the reply couldn't be completed within the "
                            "token budget; raise OTTO_LOCAL_EXEC_MAX_TOKENS)"), True
                        break
                    continuations += 1
                    parts.append(part)
                    messages.append({"role": "user", "content":
                                     "Your reply was cut off by the output token limit. "
                                     "Continue EXACTLY where you left off — no preamble, "
                                     "no repetition."})
                    continue
                # Reasoning-only final: the model thought but never gave a clean answer — whether
                # the reasoning came in a `reasoning_content`/`reasoning` field with empty content,
                # a leaked <think> stream, or (qwen3.6) unfenced first-person deliberation. NEVER
                # deliver it as the result. Nudge ONCE for the actual answer; a model that still
                # won't produce one is a failed attempt for the retry ladder.
                if not parts and (not part.strip() or reasoning):
                    thinking = part if reasoning else gateway.reasoning_text(msg)
                    if thinking.strip() and not nudged:
                        nudged = True
                        part = ""   # a leaked think-stream is not answer material
                        messages.append({"role": "user", "content":
                                         "You reasoned but did not give the final answer. "
                                         "Reply now with ONLY the final answer/result — no "
                                         "reasoning, no meta-commentary, no notes to self."})
                        continue
                    if reasoning:
                        part = ""   # nudge exhausted: fail below rather than deliver thinking
                result = "".join(parts + [part]).strip()
                if not result:
                    # Still nothing: a FAILED attempt with a reason the retry ladder and
                    # the user can act on.
                    reason = choice.get("finish_reason") or "no content"
                    result, is_error = (f"(local model produced reasoning but no final "
                                        f"answer — finish_reason: {reason}; if 'length', "
                                        f"raise OTTO_LOCAL_EXEC_MAX_TOKENS)"), True
                break
            if last:
                # Offered no tools and called one anyway: one refusal, then stop — refusing every
                # turn to the turn cap loses the report exactly as the deadline did.
                forced_refusals += 1
                if forced_refusals > 1:
                    result, is_error = ("(local model kept calling tools after its run budget "
                                        "was spent, and wrote no report)"), True
                    break
            for tc in calls:
                fn = tc.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    args = {}
                refused = None if last else (repeats.refusal(fn.get("name"), args)
                                             or guesses.refusal(fn.get("name"), args, messages)
                                             or waits.refusal(fn.get("name"), args))
                if fn.get("name") and not last and not refused:   # a refused call never RETURNED
                    tools_used.add(str(fn["name"]))   # ground truth for the judge's tool grant
                if abort is not None and abort.is_set():
                    out = ToolError("Error: attempt aborted by the supervisor before this tool call")
                elif last:
                    # Offered no tools and called one anyway (structured, or recovered from its
                    # text): refused, never run, or the enforced report is a request again.
                    out = ToolError("Error: this run's budget is spent — no more tool calls. Reply "
                                    "now with your final report from what you already have.")
                elif time.time() > deadline:
                    out = ToolError("Error: run timed out before this tool call")
                elif refused:
                    out = ToolError(refused)
                else:
                    out = _run_tool(fn.get("name"), args, cwd, offered_names, mcp,
                                    bash_mode=bash_mode, bash_rules=bash_rules)
                    news = repeats.record(fn.get("name"), args, out)
                    guesses.record(fn.get("name"), args, out)
                    waits.record(fn.get("name"), args, out, learned=news)
                messages.append({"role": "tool", "tool_call_id": tc.get("id"),
                                 "content": out})
                block = {"type": "tool_result", "tool_use_id": tc.get("id"), "content": out}
                if isinstance(out, ToolError):
                    # Same shape as `claude -p`: what reads the transcript (the publish ledger,
                    # the judge's evidence) needs the FLAG, never a guess at the text.
                    block["is_error"] = True
                _emit(sink, on_event, {"type": "user", "message": {"content": [block]}})
        else:
            result, is_error = f"(local runtime hit the {max_turns}-turn budget)", True
    except RunDeadline:
        # Same outcome as the between-turns check above: a failed attempt the ladder retries,
        # never a wall — no `wall_reason`, no health write, local stays eligible.
        result, is_error = "(timed out)", True
    except LocalWall as e:
        # One handler for every deterministic wall. The two legacy flags stay set for the exact
        # reasons the engine already keys on them; `wall_reason` carries the rest, so a new
        # reason needs no new boolean threaded through the engine and the workflow.
        result, is_error = f"(local runtime error: {e})"[:500], True
        wall_reason = e.reason.value if hasattr(e.reason, "value") else str(e.reason)
        tools_unsupported = isinstance(e, ToolsUnsupported)
        unavailable = isinstance(e, Unavailable)
        wall_detail = str(e)
        # Health: only "cannot serve any run" conditions light the badge, which every LocalWall
        # is by definition — a bad-but-served answer never reaches here.
        gateway.record_health(m.get("name"), False, str(e))
    except Exception as e:  # noqa: BLE001 - contract: an error dict, never a raise
        result, is_error = f"(local runtime error: {e})"[:500], True
    finally:
        _PARTIAL.reset(draft)
        _reap(_JOBS.get())
        _JOBS.reset(jobs)
        # Persist the session only for a SUCCESSFUL turn: saving on error left the failed
        # resume's unanswered user message (and duplicated context) in the stored history,
        # compounding on every retry (observed: a session with three stacked user turns).
        if not is_error:
            # The wrap-up is this run's budget, not the conversation's: a resume must not inherit it.
            _save_session(sid, [_without_images(mm, image_labels) for mm in messages
                                if isinstance(mm, dict) and mm != wrap_msg], m.get("name"))
            # A completed turn proves the server is serving — clears an earlier unhealthy mark
            # without any separate reset path (gateway._set_health is last-write-wins).
            gateway.record_health(m.get("name"), True, "completed an execution turn")
        final = {"type": "result", "result": result or "", "is_error": is_error,
                 "total_cost_usd": 0, "session_id": sid, "runtime": "local",
                 "usage": dict(usage)}
        _emit(sink, on_event, final)
        if sink:
            sink.close()
        if mcp is not None:
            mcp.close()
    return {"result": result or "", "is_error": is_error, "total_cost_usd": 0,
            "session_id": sid, "usage": dict(usage), "tools_unsupported": tools_unsupported,
            "wall_reason": wall_reason, "tools_used": sorted(tools_used), "tools_failed": [],
            "unavailable": unavailable, "wall_detail": wall_detail}
