"""Paths no run may write, enforced by the executor rather than by a judgement.

Otto's write guard is the approval gate: a human reads a plan and says yes. That gate is real,
but it is a judgement about a *plan*, and `config.READ_TOOLS` still contains unscoped `Bash` —
Otto's own rules already concede a read cap can mutate external state. This is the second layer
under it, and the only one that holds without anyone reading anything: a small set of paths
that stay unwritable whatever the request said, whatever the plan said, and whatever the model
decided.

Deliberately NOT a general sandbox. It denies the handful of files where a write is never the
task and is always someone else's bad day: SSH private keys, Otto's own credentials and audit
trail, and the settings file that would let a run turn this very guard off for the next one.
Plus one broader category: every REGISTERED project repo's live checkout (issue #59) — a run
with no cwd of its own has no business editing ANY of them in place, isolation is the point of
repo-mode, and `allow_cwd` is the single exemption (a project capability's own designated repo).

Writes are the main event. Reads are denied for TWO narrow sets — Otto's own runtime state
under `data/`, and the pure credential stores (`_secret_store_globs`) — and left alone
everywhere else, so a run can still inspect what it must not edit (`~/.aws/credentials` stays
readable on purpose: "which profiles exist" is a routine question in this operator's work, and
the write deny is what stops it being rewritten).

`data/` is denied to READ because it is not source, it is the service's live memory: `otto.db`
holds every chat, memory row and audit entry across every project and Slack conversation,
`models.json` holds endpoint API keys in plaintext, and `transcripts/` holds the full text of
other runs. A repo-mode run has no reason to read any of it, and `web-d2438694` is what it looks
like when one does — a model that could not find the code it was asked to fix spent twenty
minutes and 784k input tokens reading `otto.db`, `transcripts/` and `local-sessions/` trying to
reverse-engineer how the platform would deliver its change. `data/workspaces/**` is deliberately
NOT denied: every repo-mode clone lives there.

## How it is enforced (all four of these were established by probe, not by documentation)

- The rule must be spelled `Edit(...)`. A `Write(...)` rule is silently ignored for file
  permission checks — the CLI prints a notice and writes anyway. `Edit(...)` covers every
  file-editing tool.
- An absolute path needs a DOUBLE slash: `Edit(//home/u/.ssh/**)`. With one slash the rule
  parses, raises nothing, and matches nothing — indistinguishable from a working guard until
  someone checks the file. `_rule` is the only place that builds this string.
- It has to arrive as `permissions.deny` via `--settings`. The same rule on `--disallowedTools`
  does not bite.
- A matching deny beats an explicit `--allowedTools Bash`/`Write` grant, and covers Bash
  redirection (`echo x > file`), not merely the Write and Edit tools.

Guarded by `test_core.FileSafetyTests`, whose syntax cases exist because every one of those
four mistakes produces a guard that looks installed and blocks nothing.

Ported in spirit from hermes-agent's `agent/file_safety.py` (MIT), which enforces the same idea
in-process because Hermes owns its own tool loop. Otto delegates execution to `claude -p`, so
the list has to be handed to the executor instead.
"""
import collections
import contextlib
import contextvars
import functools
import glob as globmod
import hashlib
import os
import re
import shutil
import subprocess
import threading
import time
import uuid

import api_auth
import config
import storage
from ui import trace

# Extra paths from the operator, `os.pathsep`-separated. Additive only — there is deliberately
# no way to REMOVE a built-in entry, since the env of a run is exactly what a compromised run
# would try to edit first.
_EXTRA_ENV = "OTTO_WRITE_DENY"


def _home():
    return os.path.expanduser("~")


def _sentinel_name():
    """The ESTOP filename, read from estop rather than duplicated. Imported lazily: estop pulls
    in `ui`, and this module is imported by claude_cli on the hot execution path."""
    import estop
    return estop.SENTINEL_NAME


def _otto_root():
    """Otto's own checkout — the parent of DATA_DIR, resolved live rather than at import so a
    relocated install (or a test pointing DATA_DIR at a temp dir) protects the right tree."""
    return os.path.dirname(os.path.abspath(config.DATA_DIR))


def _code_root():
    """The checkout this process runs from. Not `_otto_root()`, which follows DATA_DIR."""
    return os.path.dirname(os.path.abspath(config.__file__))


# What a CLI loads from its cwd by itself.
_AGENT_CONFIG = ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", "AGENTS.override.md", ".mcp.json",
                 ".claude", ".codex", ".agents")
# In the shared parent a `.git` counts too: Codex walks up to one, reading AGENTS.md on the way.
_PARENT_CONFIG = (*_AGENT_CONFIG, ".git")


_SHARED = "_shared"
_LOCK = threading.RLock()          # one worker process runs every turn
_LIVE = collections.Counter()      # run folder -> turns running in it now
_TURN = threading.local()


def one_turn(run_json):
    """Marks the scratch folder a backend's `run_json` works in as in use until it returns."""
    @functools.wraps(run_json)
    def turn(*args, **kwargs):
        outer, _TURN.held = getattr(_TURN, "held", None), []
        try:
            cwd = kwargs.get("cwd")
            if cwd and os.path.dirname(cwd) == config.SCRATCH_DIR:
                _hold(cwd)
            return run_json(*args, **kwargs)
        finally:
            with _LOCK:
                for p in _TURN.held:
                    _LIVE[p] -= 1
                    if not _LIVE[p]:
                        del _LIVE[p]
            _TURN.held = outer
    return turn


def _hold(path):
    if getattr(_TURN, "held", None) is not None:
        with _LOCK:
            _LIVE[path] += 1
        _TURN.held.append(path)


def scratch_dir(transcript=None, session=None):
    """The working folder for a run anchored to no repo: its own, shared by its retries, and the
    one `session` ran in for a follow-up. Never the worker's cwd, which is the live checkout. A
    call with no transcript (the cheap tiers) shares one, so its prompt cache keeps hitting."""
    _sweep_scratch()
    run = re.sub(r"-(a\d+|plan)\.jsonl$", "", os.path.basename(transcript or "")) or _SHARED
    name = storage.read_json(_sessions_path(), {}).get(session) if session else None
    if not (isinstance(name, str) and re.fullmatch(r"\w[^/\0]*", name)):
        name = None
    with _LOCK:
        path = enter_scratch(os.path.join(config.SCRATCH_DIR, name or run))
        _hold(path)
    return path


_TEMP, _GONE = "tmp-", ".gone-"
_TEMP_TTL_H = 24      # longer than any attempt; a run's temp files can be large


def temp_dir(cwd):
    """The temp folder for turns in `cwd`: on the main disk, since `/tmp` is often a small tmpfs
    that one `terraform init` fills. Short on purpose: a socket path must fit in 108 bytes."""
    _sweep_scratch()
    key = hashlib.sha256(os.path.realpath(cwd).encode()).hexdigest()[:12]
    return enter_scratch(os.path.join(config.SCRATCH_DIR, _TEMP + key))


def _sessions_path():
    return os.path.join(config.DATA_DIR, "scratch_sessions.json")


def remember_scratch(session, path):
    """Which folder `session` worked in, so a follow-up (a new run id) goes back to its files. In
    Otto's own store, which no run can write."""
    def put(d):
        d[session] = os.path.basename(path)
        return {s: n for s, n in d.items() if os.path.isdir(os.path.join(config.SCRATCH_DIR, n))}
    storage.mutate_json(_sessions_path(), put, {})


def _check_scratch_root():
    """The worker sweeps and purges here outside any sandbox, so a root (or its parent) swapped
    for a link would aim those deletes at someone else's files. Refuse instead."""
    root = config.SCRATCH_DIR
    code = os.path.realpath(_code_root()) + os.sep
    if (os.path.islink(root) or os.path.islink(os.path.dirname(root))
            or (os.path.realpath(root) + os.sep).startswith(code)):
        raise RuntimeError(f"{root} is a link or inside Otto's checkout: refusing to run there")


def enter_scratch(path):
    """`path`, made safe to start a turn in. This runs in the worker, outside any sandbox, on a
    folder a run could write, so it never follows a link out of the scratch folder."""
    with _LOCK:
        return _enter_scratch(path)


def _enter_scratch(path):
    _check_scratch_root()
    root = config.SCRATCH_DIR
    os.makedirs(root, mode=0o700, exist_ok=True)
    if os.path.islink(path):
        os.unlink(path)
    try:
        os.mkdir(path, 0o700)
        existed = False
    except FileExistsError:
        existed = True
    if os.path.dirname(os.path.realpath(path)) != os.path.realpath(root):
        raise RuntimeError(f"scratch folder {path} is not directly under {root}")
    os.utime(path)
    # What is left here must never instruct or configure the next turn, not even in a clone: a run
    # can make a `.git` too. A folder another turn may be using is only purged: swapping it would
    # lose that turn's files.
    name = os.path.basename(path)
    temp = name.startswith(_TEMP)
    alone = name != _SHARED and not temp and not _LIVE[path]
    if not alone:
        os.chmod(path, 0o700)
    elif existed:            # even when empty: a process left there may write later
        _renew(path)
    for p in (*(os.path.join(path, n) for n in (() if alone else _AGENT_CONFIG)),
              *(os.path.join(root, n) for n in _PARENT_CONFIG)):
        if not os.path.lexists(p):
            continue
        gone = os.path.join(root, _GONE + uuid.uuid4().hex)
        with contextlib.suppress(OSError):       # aside first: some trees can't be deleted
            if os.path.isdir(p) and not os.path.islink(p):
                os.chmod(p, 0o700)
                os.rename(p, gone)
                _remove_tree(gone)
            else:
                os.unlink(p)
        if os.path.lexists(p) and not (temp and p.startswith(path + os.sep)):   # no turn starts there
            raise RuntimeError(f"could not remove {p}: refusing to start a turn beside it")
    return path


def _renew(path):
    """A new folder at `path` with the old one's files, minus agent config. Deleting in place is not
    enough: a process the last turn left running puts it back, but its mount is the old folder."""
    # Not `.gone-` until it is emptied: a sweep in another process deletes those at once.
    old = os.path.join(config.SCRATCH_DIR, ".renew-" + uuid.uuid4().hex)
    os.rename(path, old)
    os.mkdir(path, 0o700)
    os.chmod(old, 0o700)
    skip = {n.casefold() for n in _AGENT_CONFIG}
    for n in os.listdir(old):
        if n.casefold() in skip:
            continue
        src, dst = os.path.join(old, n), os.path.join(path, n)
        try:
            try:
                os.rename(src, dst)
            except PermissionError:          # moving a folder needs write access to it
                if os.path.islink(src):
                    raise
                os.chmod(src, 0o700)
                os.rename(src, dst)
        except OSError as e:
            trace("SCRATCH", f"{n} could not be kept for the next turn: {e}")
    gone = os.path.join(config.SCRATCH_DIR, _GONE + uuid.uuid4().hex)
    os.rename(old, gone)
    _remove_tree(gone)


def foreign_scratch(path, cwd):
    """Is `path` in another run's scratch folder? The sandboxes hide those; the local backend's
    in-process file tools never enter one, so they ask."""
    root = os.path.realpath(config.SCRATCH_DIR)
    real, own = os.path.realpath(os.path.expanduser(path)), os.path.realpath(cwd or os.sep)
    return (real.startswith(root + os.sep)
            and not (os.path.dirname(own) == root and (real + os.sep).startswith(own + os.sep)))


def scratch_mounts(cwd, bind="--bind", temp=None):
    """bwrap mounts leaving a run only its OWN scratch folder: the others hold other people's
    output, and one it could write to is one it could swap for a link."""
    root = os.path.realpath(config.SCRATCH_DIR)
    if not os.path.isdir(root):
        return []
    real = os.path.realpath(cwd) if cwd else ""
    own = [real] if os.path.dirname(real) == root else []
    return ["--tmpfs", root, *(a for p in (*own, *([os.path.realpath(temp)] if temp else []))
                               for a in (bind, p, p))]


def _expired(path):
    name = os.path.basename(path)
    ttl = (0 if name.startswith(_GONE) else _TEMP_TTL_H if name.startswith(_TEMP)
           else max(config.TRANSCRIPT_TTL_H, 24))                     # never a live run's
    return time.time() - os.lstat(path).st_mtime > 3600 * ttl


def _sweep_scratch():
    """Drop run folders idle past the transcript TTL, the window a run can be looked into."""
    _check_scratch_root()        # here, so no caller can delete through a root that leads elsewhere
    try:
        with os.scandir(config.SCRATCH_DIR) as it:
            old = [e.path for e in it if e.is_dir(follow_symlinks=False) and _expired(e.path)]
    except OSError:
        return
    for p in old:
        try:
            if not _expired(p):              # a run picked it up while an earlier one was deleted
                continue
            # Renamed first: a run starting here now makes a new folder instead of losing this one.
            gone = os.path.join(config.SCRATCH_DIR, _GONE + uuid.uuid4().hex)
            os.rename(p, gone)
        except OSError:
            continue
        _remove_tree(gone)


def _remove_tree(top):
    """`rmtree` that also empties read-only folders, such as Go's module cache."""
    def open_up(d):
        with contextlib.suppress(OSError):       # one we don't own must not stop the others
            if not os.path.islink(d):
                os.chmod(d, 0o700)
    open_up(top)
    for d, subs, _ in os.walk(top):
        for s in subs:
            open_up(os.path.join(d, s))
    shutil.rmtree(top, ignore_errors=True)


def _is_code_cwd(cwd):
    """A run deliberately started in Otto's checkout. A clone under `data/` is not one."""
    if not cwd:
        return False
    cwd, root = os.path.realpath(os.path.expanduser(cwd)), os.path.realpath(_code_root())
    if cwd == os.path.join(root, "data") or cwd.startswith(os.path.join(root, "data") + os.sep):
        return False
    return cwd == root or cwd.startswith(root + os.sep)


def _code_globs():
    """Otto's own source. Entry by entry: `data/` holds every clone, and a deny beats any allow."""
    root = _code_root()
    with os.scandir(root) as it:
        dirs = sorted(e.name for e in it if e.name != "data" and e.is_dir(follow_symlinks=False))
    return [*(os.path.join(root, f"*{ext}") for ext in (".py", ".sh", ".md", ".txt", ".toml")),
            *(os.path.join(root, d, "**") for d in dirs)]


def _registered_repo_paths():
    """Every registered project repo that's an actual git working tree, as absolute paths.
    Deliberately NOT `workspace.git_repos()` — that also shells out to `git remote get-url`
    per repo (for the origin field this caller doesn't need), and this runs on every `claude
    -p` invocation. `registry.projects()` is a JSON read; only the `.git` check touches disk."""
    import registry
    out = []
    for path in registry.projects():
        p = os.path.realpath(os.path.expanduser(path))
        if os.path.isdir(os.path.join(p, ".git")):
            out.append(p)
    return out


_GLOB_CHARS = "*?["


def _both_spellings(pattern):
    """`pattern` plus its symlink-resolved twin, when they differ.

    A deny glob is handed to the executor as text and matched against whatever path the model
    actually used — which may be either side of a symlink. `os.path.realpath` can't be run on
    the pattern as a whole (the glob segments name nothing on disk), so only the leading
    glob-free prefix is resolved and the wildcard tail is re-attached. Both spellings are
    emitted rather than one being chosen, because either may be the one a run writes through:
    on macOS `/tmp` and `/var` are symlinks into `/private`, so the temp dirs the tests (and
    repo-mode clones under a relocated DATA_DIR) live in have two equally valid names."""
    parts = os.path.expanduser(pattern).split(os.sep)
    cut = next((i for i, seg in enumerate(parts) if any(c in seg for c in _GLOB_CHARS)),
               len(parts))
    prefix = os.sep.join(parts[:cut]) or os.sep
    resolved = os.path.join(os.path.realpath(prefix), *parts[cut:])
    return [pattern] if resolved == pattern else [pattern, resolved]


def denied_globs(allow_cwd=None):
    """The protected set, as absolute path globs. Order is stable so the rules (and therefore
    the command line, and therefore any diff of it) are reproducible.

    Every REGISTERED project repo's live checkout is denied too (issue #59) — a run with no
    cwd of its own (the general worker, routed with no repo picked) had nothing stopping it
    from reaching sideways into a sibling checkout and editing it in place, live, uncommitted:
    the in-place-edit guard (`workspace.diff`) only DETECTED that after the fact, never
    prevented it. `allow_cwd` is the one exemption — a project capability's own cwd IS a
    registered repo path, and it's trusted to drive its own git there directly (e.g.
    sre-minion); denying it too would break that feature outright. A repo-mode run's cwd is
    the isolated CLONE (under `data/workspaces/`), never a registered path, so no registered
    repo ever matches the exemption there — the live checkout stays denied regardless."""
    home, root = _home(), _otto_root()
    out = [
        # SSH private keys and the file that decides who may log in as this user. `~/.ssh/config`
        # is deliberately absent: it carries no key bytes and editing it (host aliases,
        # ProxyJump) is a plausible real task.
        os.path.join(home, ".ssh", "id_*"),
        os.path.join(home, ".ssh", "authorized_keys"),
        # Cloud and forge credentials. Denying the write only — a run may still READ these to
        # answer "which profiles exist", which is a routine question in this operator's work.
        os.path.join(home, ".aws", "credentials"),
        os.path.join(home, ".config", "gh", "hosts.yml"),
        # The file that grants tool permissions to every future run, including permission to
        # edit the things above. A run that can write here can switch this guard off.
        os.path.join(home, ".claude", "settings.json"),
        # ... and its neighbour, which is the same self-escalation by another route (issue #28):
        # `~/.claude.json`'s `mcpServers` map is spawned as the operator by BOTH backends —
        # `claude -p` reads it directly, and `mcp_client._user_servers` merges it into
        # `servable()` with no activation gate — so a run that can append a def to it hands
        # itself arbitrary command execution on the next run. Already READ-denied for its OAuth
        # material (`_secret_store_globs`); a read deny is a separate rule and does not cover
        # the write.
        os.path.join(home, ".claude.json"),
        # ... and the plugin installs, whose bundled MCP defs both backends spawn the same way
        # (`registry.plugin_mcp_servers`): editing a plugin's `.mcp.json` is the same escalation.
        os.path.join(home, ".claude", "plugins", "**"),
        # Otto's own secrets (OTTO_SLACK_USER_TOKEN, the event HMAC) ...
        os.path.join(root, ".env"),
        # ... its audit trail, which is immutable by design and the only durable record that a
        # run happened at all — a run able to rewrite it can erase itself. `otto.db*` catches the
        # WAL and SHM sidecars, which are just as good a way to corrupt it.
        os.path.join(config.DATA_DIR, "otto.db*"),
        # ... the JSON state stores (policy, models, projects, board, runbooks, settings, slack
        # state): a write here re-risks a capability or re-points an ingress for every LATER run.
        os.path.join(config.DATA_DIR, "*.json"),
        # ... the execution transcripts, for the same reason as the trail.
        os.path.join(config.DATA_DIR, "transcripts", "**"),
        # ... and the durable trace log (issue #128), which is now the only record of a run that
        # survives a worker restart. Read-denying it without this left a run with Bash able to
        # truncate the evidence of itself — the same self-erasure the trail and the ESTOP
        # sentinel are on this list for. A subdirectory, so nothing above reaches it.
        os.path.join(config.DATA_DIR, "logs", "**"),
        # ... and the global-pause sentinel. Deleting it RELEASES the pause, so without this a
        # run can hand itself the one lever an operator has for stopping Otto — the same
        # self-escalation as ~/.claude/settings.json above, and the reason `rm` had to be
        # measured rather than assumed: a deny rule does cover deletion through Bash, verified
        # against a control that deleted the file when the rule was absent. Named from
        # estop.SENTINEL_NAME so renaming the sentinel cannot silently unprotect it.
        os.path.join(config.DATA_DIR, _sentinel_name()),
        # ... and chat attachments (#161): only the server writes them, and a run rewriting one
        # changes what a LATER turn of that chat reads as the user's own file.
        os.path.join(config.DATA_DIR, "uploads", "**"),
        # ... and the API token (#217): the server re-reads it when it changes, so a run that
        # rewrites it has chosen the token, and with it every route the API serves.
        os.path.join(api_auth.directory(), "**"),
        # DELIBERATELY absent: data/workspaces/**. Every repo-mode clone lives there, so denying
        # DATA_DIR wholesale silently blocks the entire repo-mode feature — the thing most write
        # runs exist to do. Guarded by test_core.FileSafetyTests.
    ]
    extra = os.environ.get(_EXTRA_ENV, "")
    out += [p for p in (x.strip() for x in extra.split(os.pathsep)) if p]
    if not _is_code_cwd(allow_cwd):
        out += _code_globs()
    planted = [*(os.path.join(config.SCRATCH_DIR, "*", n) for n in _AGENT_CONFIG),
               *(os.path.join(config.SCRATCH_DIR, n) for n in _PARENT_CONFIG)]
    out += [p for n in planted for p in (n, os.path.join(n, "**"))]
    allow = os.path.realpath(os.path.expanduser(allow_cwd)) if allow_cwd else None
    for p in _registered_repo_paths():
        if allow and (allow == p or allow.startswith(p + os.sep)):
            continue                    # this run's own project-cap cwd — trusted to edit it
        out.append(os.path.join(p, "**"))
    # Dict, not set: order is part of this function's contract (see the docstring).
    return [*dict.fromkeys(s for g in out for s in _both_spellings(g))]


def _otto_state_globs():
    """Otto's own runtime state under `data/`, enumerated rather than denied wholesale.

    `data/**` would be one line and would silently disable repo-mode: every clone lives in
    `data/workspaces/`, and a matching deny beats any allow, so there is no way to carve it back
    out. The write list avoids `data/**` for exactly this reason — this mirrors its entries."""
    d = config.DATA_DIR
    return [
        os.path.join(d, "otto.db*"),          # audit trail, memory, chats, solutions, knowledge
        os.path.join(d, "*.json"),            # models.json carries endpoint API keys in plaintext
        os.path.join(d, "*.log"),             # the frozen pre-SQLite audit copies
        # The durable trace log (issue #128). A SUBDIRECTORY, so `*.log` above does not reach
        # it — and without this line the one piece of Otto's runtime state every run could read
        # would be the newest one: routing decisions, wall reasons, and whatever a trace
        # interpolated, for the whole TTL.
        os.path.join(d, "logs", "**"),
        os.path.join(d, "transcripts", "**"),  # every other run's full tool-by-tool transcript
        os.path.join(d, "local-sessions", "**"),
        os.path.join(d, "memory", "**"),
    ]


def _reads_allowed_from(allow_cwd):
    """Is `allow_cwd` a run that legitimately reads Otto's own state?

    Yes for a run whose cwd is Otto's checkout — that is the audit-runs skill and anything else
    deliberately pointed at this service, and denying it would break the one capability whose
    entire job is reading the trail. No for a cwd UNDER `data/`, which is where repo-mode clones
    live: a run editing someone else's repo is not an Otto-introspection run, and that is the
    exact case this guard exists for."""
    if not allow_cwd:
        return False
    cwd = os.path.realpath(os.path.expanduser(allow_cwd))
    root, data = os.path.realpath(_otto_root()), os.path.realpath(config.DATA_DIR)
    if cwd == data or cwd.startswith(data + os.sep):
        return False
    return cwd == root or cwd.startswith(root + os.sep)


def _secret_store_globs():
    """Files that hold nothing but credentials, and the caches that hold copies of them.

    Denied to READ for every run, including one entitled to Otto's own state: no task is
    served by the bytes of a token, only by using the tool the token is already wired into.
    That is not a hypothetical ordering of priorities — `web-51db95a8` asked a local model to
    publish a page to Confluence, the Atlassian connector does not exist on the local backend
    (see mcp_client), and rather than say so the model spent 24 Bash calls walking ~/.netrc,
    the 1Password config, ~/.claude.json and Cursor's editor History until it reconstructed a
    live Atlassian API token, then put it on a curl command line. The supervisor killed the
    attempt; nothing else would have.

    The editor history caches are the entry that matters most and the least obvious: they are
    verbatim copies of every file the operator has edited, so a secret redacted out of its
    real home is still sitting in one of them under a hashed directory name.

    `~/.aws/credentials` is deliberately NOT here — see `denied_globs`, where the write is
    denied and the read left open on purpose, because "which profiles exist" is a routine
    question in this operator's work. The entries below have no such reading."""
    home = _home()
    return [
        os.path.join(home, ".netrc"),
        os.path.join(home, ".ssh", "id_*"),          # write-denied above; the bytes are the risk
        os.path.join(home, ".gnupg", "**"),
        # Claude Code's own OAuth material — the run that prompted this list enumerated the
        # `claudeAiOauth` keys out of it.
        os.path.join(home, ".claude.json"),
        os.path.join(home, ".claude", ".credentials.json"),
        os.path.join(home, ".config", "1Password", "**"),
        os.path.join(home, ".op", "**"),
        # gcloud's login and ADC: a factory run planned against a live GCS backend with the
        # operator's Owner credentials and left a state lock (gcp#27). repo_checks masks it too.
        os.path.join(home, ".config", "gcloud", "**"),
        # Editor history: a copy of every version of every file, tokens included.
        os.path.join(home, ".config", "Cursor", "User", "History", "**"),
        os.path.join(home, ".config", "Code", "User", "History", "**"),
        # Every `--mcp-config` payload Otto writes for `claude -p` — `.mcp-active.json` and each
        # project cap's merge of it (`engine._effective_mcp`) — carries the credentials RESOLVED
        # (`mcp_client.resolved_def`), so the family is a credential store, not Otto state.
        # A directory, so a mask survives the per-run atomic replace; the dotfile glob is the
        # pre-#225 layout, still on disk in an upgraded install.
        os.path.join(config.DATA_DIR, ".mcp", "**"),
        os.path.join(config.DATA_DIR, ".mcp-*.json"),
        *_api_credential_globs(),
    ]


def _api_credential_globs():
    """The API token (#217) — holding it IS the operator's authority over every route, gate
    approval and the global pause included — and the browser profiles its login cookie lands in.
    Its own list because `claude_argv` masks exactly these: the rest of the secret set includes
    files the `claude` process itself must read."""
    home = _home()
    return [
        os.path.join(api_auth.directory(), "**"),
        os.path.join(home, ".mozilla", "**"),
        os.path.join(home, ".config", "google-chrome", "**"),
        os.path.join(home, ".config", "chromium", "**"),
        os.path.join(home, ".config", "BraveSoftware", "**"),
        os.path.join(home, "snap", "firefox", "**"),
        os.path.join(home, "Library", "Application Support", "Google", "Chrome", "**"),
        os.path.join(home, "Library", "Application Support", "Firefox", "**"),
        os.path.join(home, "Library", "Cookies", "**"),
    ]


def _secret_store_globs_resolved():
    """`_secret_store_globs` in the same both-spellings form `read_denied_globs` emits."""
    return [*dict.fromkeys(s for g in _secret_store_globs() for s in _both_spellings(g))]


# The upload directories the CURRENT run may read (#161). A ContextVar, not a kwarg threaded
# through every backend's `run_json`: `engine.run_attempt`/`plan_preview` set it around the call,
# and anything that misses it fails CLOSED — the run can't read its attachment, nobody else's leaks.
_UPLOAD_GRANT = contextvars.ContextVar("otto_upload_grant", default=())


@contextlib.contextmanager
def upload_grant(dirs):
    token = _UPLOAD_GRANT.set(tuple(os.path.basename(os.path.normpath(d)) for d in dirs or ()))
    try:
        yield
    finally:
        _UPLOAD_GRANT.reset(token)


def _upload_globs():
    """Every chat upload but the ones this run was handed. A Slack colleague's run must not be
    able to `ls` its way into the owner's screenshots, so this binds an Otto-cwd run too.
    Siblings are enumerated when the run starts; one uploaded mid-run stays readable to it."""
    root = os.path.join(config.DATA_DIR, "uploads")
    granted = set(_UPLOAD_GRANT.get())
    if not granted:
        return [os.path.join(root, "**")]
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    return [os.path.join(root, n, "**") for n in names if n not in granted]


def read_denied_globs(allow_cwd=None):
    """Paths no run may READ, as absolute globs. See the module docstring for why the set is
    this small.

    Two tiers, and only the first is exempted by `_reads_allowed_from`: Otto's own state is
    denied to everyone EXCEPT a run pointed at Otto itself (the audit-runs skill), while the
    credential stores are denied to that run too — nothing legitimately reads a token."""
    out = [*_secret_store_globs(), *_upload_globs()]
    if not _reads_allowed_from(allow_cwd):
        out += [*_otto_state_globs(), os.path.join(_otto_root(), ".env")]
    return [*dict.fromkeys(s for g in out for s in _both_spellings(g))]


def is_read_denied(path, allow_cwd=None):
    """Would a read of `path` be refused? Same matching as `is_denied`, against the read set —
    the local runtime needs to ask, since `claude -p`'s permission system never sees its tools."""
    return (foreign_scratch(path, allow_cwd)
            or _matches_any(path, read_denied_globs(allow_cwd=allow_cwd)))


# --- confining a SUBPROCESS to the deny set (issue #115) ---------------------------------
#
# `claude -p` enforces the deny set itself, through `permissions.deny` (see the module
# docstring). Neither other backend can: the local runtime bypasses that permission system
# entirely, and `codex exec` has no read-deny mechanism at all — probed against
# `--strict-config`, it accepts `sandbox_workspace_write.{network_access,writable_roots,
# exclude_slash_tmp,exclude_tmpdir_env_var}` and rejects any `sandbox_read_only.*` or
# `sandbox_deny_read` outright. Its sandbox is a WRITE allowlist and nothing else: measured,
# a run under `-s read-only` read `data/models.json` — the endpoint API keys in plaintext —
# straight off disk.
#
# So for those two backends the deny set is enforced by the KERNEL instead, and these are the
# pieces both of them build their `bwrap` invocation from. One owner, because the deny set has
# one owner: a second copy of the mount rules drifts from the globs it is derived from, and the
# drift is invisible until something reads a key.
_SANDBOX = None
_SANDBOX_PROBE = "/var/tmp/.otto-sandbox-probe"


def _ro_mounts(patterns):
    """`--ro-bind` every EXISTING path a deny glob names (`/**` = the whole directory).
    A path that does not exist yet cannot be protected by a mount. `-try` under `data/` only:
    SQLite deletes `otto.db-wal`/`-shm` constantly, and one gone by exec time made bwrap abort
    the command. Anywhere else a vanished target still fails closed."""
    data = os.path.realpath(config.DATA_DIR) + os.sep
    mounts = []
    for pattern in patterns:
        targets = [pattern[:-3]] if pattern.endswith("/**") else sorted(globmod.glob(pattern))
        mounts += [a for t in targets if os.path.exists(t)
                   for a in ("--ro-bind-try" if os.path.realpath(t).startswith(data)
                             else "--ro-bind", t, t)]
    return mounts


def _mask_mounts(patterns, skip=()):
    mounts = []
    for pattern in patterns:
        targets = [pattern[:-3]] if pattern.endswith("/**") else sorted(globmod.glob(pattern))
        for path in targets:
            if os.path.realpath(path) in skip:
                continue
            if os.path.isdir(path):
                mounts += ["--tmpfs", path]
            elif os.path.isfile(path):
                # --dev-bind: --ro-bind mounts nodev, so the device could not be opened (EACCES)
                # and a mere read failed, e.g. terraform parsing ~/.netrc (gcp#19).
                mounts += ["--dev-bind", "/dev/null", path]
    return mounts


# Read-denied files the `claude` process ITSELF must read: its config and OAuth login. Only the
# text-matching `Read(...)` deny stands between a run and these (#225).
def _claude_needs():
    home = _home()
    return {os.path.realpath(os.path.join(home, ".claude.json")),
            os.path.realpath(os.path.join(home, ".claude", ".credentials.json"))}


def _bound_back(cwd):
    """The `data/` subtrees `_data_allowlist` binds back over its tmpfs: the clones, and the
    run's own cwd when it lives under `data/`."""
    data = os.path.realpath(config.DATA_DIR)
    c = os.path.realpath(cwd) if cwd else ""
    return [os.path.join(data, "workspaces"), os.path.join(data, "repos"),
            *([c] if c.startswith(data + os.sep) else [])]


def _data_allowlist(cwd, writable=True):
    """A tmpfs over DATA_DIR with only what a run may see bound back: the clones, its own cwd,
    its own uploads. An allowlist, so a store added tomorrow is hidden by
    default — and a DIRECTORY mask, so a store's atomic replace (which detaches a file mask,
    see the token-rotation test) can't re-expose it, nor can a WAL sidecar SQLite recreates.
    `writable=False` for a read-only root, which must not gain writable holes here."""
    data = os.path.realpath(config.DATA_DIR)
    bind = "--bind" if writable else "--ro-bind"
    binds = [a for p in _bound_back(cwd) if os.path.isdir(p) for a in (bind, p, p)]
    for name in _UPLOAD_GRANT.get():
        p = os.path.join(data, "uploads", name)
        if os.path.isdir(p):
            binds += ["--ro-bind", p, p]
    return ["--tmpfs", data, *binds]


def claude_argv(cmd, cwd=None, keep=(), temp=None):
    """`cmd` (a `claude` invocation) with the read deny-set enforced by the KERNEL (#217, #225).

    `claude -p`'s `permissions.deny` matches command TEXT: measured, `cat <file>` was refused
    while `python3 -c "open(<file>)"` printed it (2/2). So `data/` is masked whole with the
    allowed parts bound back, and every secret store `claude` doesn't read itself is masked. A
    run whose cwd IS Otto keeps Otto's state, never the credentials. `keep` names the argv files
    `claude` must read (`--mcp-config`). Everything else is bound read-write, so auth, MCP, the
    network and the cwd behave as before. Without a usable bwrap the run proceeds unmasked:
    walling every Claude run is not an option."""
    if not sandbox_available():
        return cmd
    api_auth.token()        # mask an EXISTING file: one created after the mount would be readable
    keep = {os.path.realpath(k) for k in keep if k}
    secrets = [*_secret_store_globs(), *_upload_globs()]
    data = []
    if not _reads_allowed_from(cwd):
        secrets = [*secrets, os.path.join(_otto_root(), ".env")]
        if os.path.isdir(config.DATA_DIR):
            data = _data_allowlist(cwd)
            inside = os.path.realpath(config.DATA_DIR) + os.sep
            secrets = [g for g in secrets if not os.path.realpath(g).startswith(inside)]
    mounts = _mask_mounts([*dict.fromkeys(s for g in secrets for s in _both_spellings(g))],
                          skip=_claude_needs() | keep)
    # Last, so an argv file inside a masked directory is bound back over the mask.
    kept = [a for p in sorted(keep) if os.path.isfile(p) for a in ("--ro-bind", p, p)]
    return ["bwrap", "--dev-bind", "/", "/", "--die-with-parent",
            *_pin_ancestors([os.path.join(d, "**") for d in (config.SCRATCH_DIR, _code_root())
                             if d == config.SCRATCH_DIR or not _is_code_cwd(cwd)]),
            *code_mounts(cwd), *scratch_mounts(cwd, temp=temp), *data,
            *mounts, *kept,
            "--", *cmd]


def code_mounts(cwd):
    """Otto's checkout read-only, `data/` writable again. The deny rules match command TEXT, so
    `python3 -c "open('server.py','w')"` walks past them. Mount AFTER `write_deny_mounts`, whose
    ancestor pins re-bind the checkout writable, and BEFORE the masks over `data/`."""
    if _is_code_cwd(cwd):
        return []
    root, data = _code_root(), os.path.join(_code_root(), "data")
    return ["--ro-bind", root, root, *(["--bind", data, data] if os.path.isdir(data) else [])]


def read_deny_mounts(cwd=None, writable=False):
    """bwrap mounts that make the READ deny-set unreadable inside the sandbox.

    Without these a sandbox is a WRITE guard only, and "read-only" reads as safe when it is not.
    A directory glob is masked with an empty tmpfs; a file is bound over /dev/null. Otto's state
    is masked as the `data/` DIRECTORY (`_data_allowlist`), never per file: a file globbed at
    argv time aborted bwrap once SQLite deleted it, and one created later was readable.
    A run entitled to Otto's state (cwd IS Otto's checkout) still gets the credential-store
    mounts — `read_denied_globs` drops only Otto's state for it. `writable`: the sandbox root is
    read-write, so the clones bound back keep it."""
    globs, data = read_denied_globs(allow_cwd=cwd), []
    if not _reads_allowed_from(cwd) and os.path.isdir(config.DATA_DIR):
        data = _data_allowlist(cwd, writable=writable)
        inside = os.path.realpath(config.DATA_DIR) + os.sep
        globs = [g for g in globs if not os.path.realpath(g).startswith(inside)]
    return [*data, *_mask_mounts(globs)]


def write_deny_mounts(cwd=None):
    """bwrap mounts that make the WRITE deny-set read-only inside a shell whose root is writable
    (#216). Without them `rm data/ESTOP` or `>> ~/.claude.json` works from Bash, the one path the
    Write/Edit guard cannot see. `allow_cwd` exemption as in `denied_globs`. A path absent at
    start (a missing `data/ESTOP`) cannot be mounted over: creating it only PAUSES Otto, and
    deleting it needs it to exist, which is what is protected."""
    patterns = denied_globs(allow_cwd=cwd)
    return [*_pin_ancestors(patterns), *_ro_mounts(patterns)]


def rebound_write_deny_mounts(cwd=None):
    """The write-deny mounts the `data/` mask undid: `_data_allowlist` binds the clones back
    read-write AFTER `write_deny_mounts`, and a registered repo's managed clone (`data/repos/`)
    is write-denied. Mount these after `read_deny_mounts(writable=True)`; they are all readable."""
    if _reads_allowed_from(cwd) or not os.path.isdir(config.DATA_DIR):
        return []
    roots = _bound_back(cwd)
    m = _ro_mounts(denied_globs(allow_cwd=cwd))
    return [a for i in range(0, len(m), 3)
            if any(os.path.realpath(m[i + 1]) == r or os.path.realpath(m[i + 1]).startswith(r + os.sep)
                   for r in roots)
            for a in m[i:i + 3]]


def _pin_ancestors(patterns):
    """Bind each writable ancestor of a protected path onto itself, outermost first. A mount point
    cannot be renamed (EBUSY), but a directory merely CONTAINING one can: `mv ~/.claude x; mkdir
    ~/.claude` swapped the protected file for a fresh writable one. Measured against bwrap."""
    pins = set()
    for pattern in patterns:
        top = pattern[:-3] if pattern.endswith("/**") else pattern
        for t in (sorted(globmod.glob(top)) if top is pattern else [top]):
            d = os.path.dirname(t)
            while d != os.sep:      # no early stop: a dir is renamable if ITS parent is writable
                if os.path.isdir(d) and os.access(os.path.dirname(d), os.W_OK):
                    pins.add(d)
                d = os.path.dirname(d)
            if os.path.isdir(t) and os.access(os.path.dirname(t), os.W_OK):
                pins.add(t)
    return [a for d in sorted(pins, key=lambda x: x.count(os.sep)) for a in ("--bind", d, d)]


def _probe_argv(command):
    """The probe's own confinement — its own function so a test can substitute a BROKEN one and
    prove the probe rejects it. A sandbox that fails open is worse than none."""
    return ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--tmpfs", "/tmp", "--unshare-pid", "--die-with-parent", "bash", "-lc", command]


def sandbox_available():
    """True when a read-only `bwrap` actually works here — PROBED, never assumed from the binary
    being on PATH. `bwrap` installs fine on a host with unprivileged user namespaces disabled,
    where every invocation fails at runtime; believing PATH there turns a whole backend into an
    error loop instead of falling back.

    Cached for the process: a worker that starts during a transient userns failure serves the
    fallback for its whole life. Accepted, because which mode served a run is recorded per run,
    so the degradation is visible where it matters rather than silent."""
    global _SANDBOX
    if _SANDBOX is None:
        _SANDBOX = False
        if shutil.which("bwrap"):
            try:
                # Must do BOTH: run the command, and refuse the write. A sandbox that fails open
                # is worse than none, so a probe that cannot prove the refusal is a no. Outside
                # /tmp on purpose: /tmp is a writable scratch tmpfs INSIDE the sandbox, so a
                # probe there succeeds under a perfectly good sandbox.
                r = subprocess.run(_probe_argv(f"echo ok; touch {_SANDBOX_PROBE}"),
                                   capture_output=True, text=True, timeout=30)
                _SANDBOX = r.returncode != 0 and "ok" in (r.stdout or "")
            except Exception:  # noqa: BLE001 - an unusable sandbox is a fallback, not a crash
                _SANDBOX = False
            # A confinement broken enough to let the probe through leaves the file behind; a
            # working one never creates it, so FileNotFoundError here is the GOOD case.
            try:
                os.unlink(_SANDBOX_PROBE)
            except OSError:
                pass
    return _SANDBOX


# --- macOS: Seatbelt (`sandbox-exec`) ------------------------------------------
# `bwrap` is Linux-only, so on macOS the local backend walled every run. Seatbelt is the macOS
# kernel's own sandbox, and it reaches the same two properties from the other direction:
# instead of MOUNTING a mask over a path, the profile DENIES the path. Measured on macOS 27:
#
# * a `file-read*` deny holds against `cat` AND `python3 open()`, and through a symlink — the
#   kernel matches the RESOLVED path, so a rule must name the realpath (a `/tmp/...` spelling
#   of a `/private/tmp/...` file matched nothing).
# * the LAST matching rule wins, so a deny on `data/` with `data/workspaces` allowed back
#   behaves like `_data_allowlist`.
# * another process's environment is already out of reach: macOS returns argv only from
#   KERN_PROCARGS2 for any process but your own, so there is no `/proc/<pid>/environ` to close.
# * the Keychain is a door `bwrap` never had to close: Claude's OAuth login lives there, not in
#   `~/.claude/.credentials.json`. Denying `securityd`'s mach services shuts it, and with it
#   `gh`'s own token — which `seatbelt_env` hands back as `GH_TOKEN`, the same exposure a
#   readable `~/.config/gh/hosts.yml` is under bwrap.
# * profiles do not NEST (`sandbox_apply: Operation not permitted`), which is why this serves
#   the local runtime only: Codex and Claude Code both apply Seatbelt themselves.
_SEATBELT = None
_KEYCHAIN = ("com.apple.SecurityServer", "com.apple.securityd.xpc", "com.apple.security.agent")


def _sbpl(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _sbpl_filter(pattern):
    """`(filter, parent)`: one deny-set glob as a Seatbelt path filter on its RESOLVED spelling,
    and the directory whose rename would move it out from under that filter. A regex, not an
    expansion: unlike a mount, a rule needs nothing on disk, so a file created mid-run (or an
    atomic replace) is covered too."""
    if pattern.endswith("/**") and not any(c in pattern[:-3] for c in _GLOB_CHARS):
        real = os.path.realpath(pattern[:-3])
        return f"(subpath {_sbpl(real)})", os.path.dirname(real)
    pattern = _both_spellings(pattern)[-1]
    if not any(c in pattern for c in _GLOB_CHARS):
        real = os.path.realpath(pattern)
        return f"(literal {_sbpl(real)})", os.path.dirname(real)
    cut = pattern.split(os.sep)
    cut = os.sep.join(cut[:next(i for i, seg in enumerate(cut)
                                if any(c in seg for c in _GLOB_CHARS))]) or os.sep
    rx, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            rx, i = rx + ".*", i + 2
        elif pattern[i] == "*":
            rx, i = rx + "[^/]*", i + 1
        elif pattern[i] == "?":
            rx, i = rx + "[^/]", i + 1
        else:
            rx, i = rx + ("\\" + pattern[i] if pattern[i] in ".^$|()[]{}+\\" else pattern[i]), i + 1
    return f"(regex {_sbpl('^' + rx + '$')})", cut


def _ancestors(path):
    out = []
    while True:
        out.append(path)
        parent = os.path.dirname(path)
        if parent == path:
            return out
        path = parent


def seatbelt_profile(cwd=None, scratch=None):
    """The SBPL profile confining one local shell: the READ deny-set denied outright, the
    Keychain closed, and — when `scratch` is given — every write refused except into `scratch`
    and `/dev` (the plan pass's read-only root; `scratch` stands in for bwrap's /tmp tmpfs).
    The deny-set goes LAST so no allow above can re-open it."""
    rules = ["(version 1)", "(allow default)",
             "(deny mach-lookup " + " ".join(f"(global-name {_sbpl(n)})" for n in _KEYCHAIN) + ")",
             # `open X.app` has launchd spawn the app OUTSIDE this profile — a bundle written to
             # the scratch dir then read and wrote anything. Denying launchservicesd's mach
             # name does not stop it; only the operation does.
             "(deny lsopen)"]
    if scratch:
        # `cfprefsd` writes a plist on the caller's behalf, so `defaults write` passed the file
        # deny; preferences are a write door of their own.
        rules += ["(deny file-write*)", "(deny user-preference-write)",
                  f"(allow file-write* (subpath {_sbpl(os.path.realpath(scratch))}) "
                  "(subpath \"/dev\"))"]
    if not _is_code_cwd(cwd):
        root = os.path.realpath(_code_root())
        rules.append(f"(deny file-write* (require-all (subpath {_sbpl(root)}) (require-not "
                     f"(subpath {_sbpl(os.path.join(root, 'data'))}))))")
    pairs = [_sbpl_filter(g) for g in read_denied_globs(allow_cwd=cwd)]
    denied = [*dict.fromkeys(f for f, _ in pairs)]
    if denied:
        rules.append("(deny file-read* file-write* " + " ".join(denied) + ")")
        # A rule names a PATH, checked at access: renaming any directory above it moves the file
        # out of the rule's reach (bwrap's mountpoints refuse that rename with EBUSY). A literal
        # on a directory stops its rename or removal, never a write inside it.
        parents = dict.fromkeys(a for _, p in pairs for a in _ancestors(p))
        rules.append("(deny file-write* " + " ".join(f"(literal {_sbpl(a)})" for a in parents)
                     + ")")
    return "\n".join(rules)


def seatbelt_argv(command, cwd=None, scratch=None):
    return ["sandbox-exec", "-p", seatbelt_profile(cwd, scratch), "bash", "-lc", command]


def seatbelt_env(env):
    """`env` for a Seatbelt shell: `gh` keeps working with the Keychain closed. Only an EXISTING
    login is resolved — never a prompt, never a failure: no token means `gh` says so itself."""
    env = dict(env)
    if not env.get("GH_TOKEN") and shutil.which("gh"):
        try:
            r = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True,
                               timeout=10)
            if r.returncode == 0 and r.stdout.strip():
                env["GH_TOKEN"] = r.stdout.strip()
        except Exception:  # noqa: BLE001 - a missing gh login costs gh, not the run
            pass
    return env


def seatbelt_available():
    """True when `sandbox-exec` actually confines here — PROBED, like `sandbox_available`, and
    on BOTH halves: a write must be refused AND a denied file must be unreadable, since the
    read deny-set is the whole reason the local backend wants a sandbox at all."""
    global _SEATBELT
    if _SEATBELT is None:
        _SEATBELT = False
        if shutil.which("sandbox-exec"):
            import tempfile
            d = tempfile.mkdtemp(prefix="otto-seatbelt-probe-")
            secret, probe = os.path.join(d, "secret"), os.path.join(d, "probe")
            try:
                with open(secret, "w") as f:
                    f.write("canary")
                profile = "\n".join([
                    "(version 1)", "(allow default)", "(deny file-write*)",
                    f"(deny file-read* (literal {_sbpl(os.path.realpath(secret))}))"])
                r = subprocess.run(
                    ["sandbox-exec", "-p", profile, "bash", "-c",
                     f"echo ok; cat {secret!r}; touch {probe!r}"],
                    capture_output=True, text=True, timeout=30)
                _SEATBELT = ("ok" in (r.stdout or "") and "canary" not in (r.stdout or "")
                             and not os.path.exists(probe))
            except Exception:  # noqa: BLE001 - an unusable sandbox is a fallback, not a crash
                _SEATBELT = False
            finally:
                shutil.rmtree(d, ignore_errors=True)
    return _SEATBELT


def _rule(glob_path, tool="Edit"):
    """One `permissions.deny` entry. The leading extra slash is load-bearing — see the module
    docstring. Kept as the single place that knows the spelling.

    `Read(...)` denies reads and, measured against a control, covers `cat` through Bash the same
    way `Edit(...)` covers `echo x > file` — the deny is on the PATH, not on the tool that
    reaches it."""
    return f"{tool}(/{glob_path})" if glob_path.startswith("/") else f"{tool}({glob_path})"


def deny_rules(allow_cwd=None):
    return ([_rule(p) for p in denied_globs(allow_cwd=allow_cwd)]
            + [_rule(p, "Read") for p in read_denied_globs(allow_cwd=allow_cwd)])


def settings_arg(allow_cwd=None):
    """The value for `claude -p --settings`: an inline JSON string, so there is no temp file to
    manage or leave behind. Returns None when the set is empty (nothing to enforce).

    `allow_cwd` is this run's own cwd (the workflow's resolved `cwd`, whatever it is) —
    forwarded so a project capability keeps write access to its own repo; see
    `denied_globs`."""
    import json
    rules = deny_rules(allow_cwd=allow_cwd)
    if not rules:
        return None
    return json.dumps({"permissions": {"deny": rules}}, separators=(",", ":"))


def _match(path, pattern):
    """Segment-wise glob: `*` matches within ONE path segment, `**` matches any number of them.

    Not `fnmatch`, whose `*` happily crosses `/` — under it `data/*.json` also matches
    `data/workspaces/clone/pkg.json`, i.e. every repo-mode clone, which is precisely the
    over-match this module must not have. The executor's own matcher is segment-wise, so this
    has to be too or `is_denied` answers a different question than the deny rule enforces."""
    import fnmatch
    p, g = path.split(os.sep), pattern.split(os.sep)

    def go(i, j):
        while j < len(g):
            if g[j] == "**":
                return any(go(k, j + 1) for k in range(i, len(p) + 1))
            if i >= len(p) or not fnmatch.fnmatchcase(p[i], g[j]):
                return False
            i, j = i + 1, j + 1
        return i == len(p)

    return go(0, 0)


def is_denied(path, allow_cwd=None):
    """Would a write to `path` be refused? Otto never enforces with this — the executor does —
    but the local runtime, the doctor and the tests need to ask, and no caller should
    re-implement the matching. `allow_cwd` is this run's own cwd; see `denied_globs`.

    BOTH spellings of the target are tried, for the same reason `denied_globs` emits both of a
    pattern: a symlinked path resolves one way and is written the other, and a guard that only
    knows one of them is off on this platform (macOS `/tmp` and `/var` are symlinks into
    `/private`, so a run whose cwd is a temp dir defeated the local-backend guard entirely)."""
    # The globs can only name what the checkout holds today; a new package is as dangerous.
    if not _is_code_cwd(allow_cwd) and _is_code_cwd(path) or foreign_scratch(path, allow_cwd):
        return True
    return _matches_any(path, denied_globs(allow_cwd=allow_cwd))


def _matches_any(path, globs):
    """`path` against a glob list, trying BOTH spellings of the target — see `is_denied`."""
    expanded = os.path.expanduser(path)
    targets = {os.path.realpath(expanded), os.path.abspath(expanded)}
    for g in globs:
        gp = os.path.expanduser(g)
        if any(_match(t, gp) for t in targets):
            return True
        # A directory pattern denies everything beneath it, so `data/transcripts/**` covers the
        # directory itself as well as its contents.
        if gp.endswith(os.sep + "**") and any(_match(t, gp[:-3]) for t in targets):
            return True
    return False
