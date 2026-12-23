"""Shared fixtures for the split test suite.

test_core.py was 15,297 lines and the repo's #1 churn file — every change touched it, and a
1,100-test file is where a test that proves nothing hides. The classes are now grouped by the
layer they cover, mirroring `.claude/rules/*.md`; everything they SHARE lives here.

`setUpModule` is imported by every test module so unittest calls it once per module: it
re-points each live-state alias at a temp dir. Splitting the suite without carrying it into
all of them would have put the phantom-row bug (`LiveStoreIsolationTests`) straight back.
"""
import atexit
import contextlib
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.request
import chats
import config
import engine
import gateway
import knowledge
import registry
import storage

# `redirect_live_state` re-points each store through `sys.modules[mod]`, so every module named
# in _DATA_STORES/_LAZY_STORES has to be IMPORTED somewhere first — these are that import, and
# they read as dead to a linter. Drop one and the redirect KeyErrors, or worse, the store it
# names stays pointed at the developer's real data/.
import api_auth
import bench_store  # noqa: F401
import board  # noqa: F401
import claude_cli  # noqa: F401
import codex_cli  # noqa: F401
import conventions  # noqa: F401
import delivery  # noqa: F401
import digest  # noqa: F401
import sweep  # noqa: F401
import estop  # noqa: F401
import events  # noqa: F401
import local_runtime  # noqa: F401
import mcp_client  # noqa: F401
import onboarding  # noqa: F401
import policy  # noqa: F401
import pr_review  # noqa: F401
import repos  # noqa: F401
import runbooks  # noqa: F401
import scheduler  # noqa: F401
import server  # noqa: F401
import slack  # noqa: F401
import slack_triggers  # noqa: F401
import ui  # noqa: F401
import workspace  # noqa: F401

try:                                       # the Temporal layer — absent under a bare python3
    import activities   # noqa: F401 - the import IS the probe; deleting it strands _HAS_TEMPORAL True
    import workflows    # noqa: F401 - and every Temporal test then fails instead of self-skipping
    _HAS_TEMPORAL = True
except Exception:  # noqa: BLE001
    _HAS_TEMPORAL = False

_TEMP_PREFIX = "otto-tests-"
_TEMP_STALE_S = 7 * 86400     # age, not liveness: far past any run, even one suspended for days


def _own_temp_dir():
    """Send every temp file this process makes to one directory, removed when it exits: a full run
    left 351 behind, and 28,000 filled the shared /tmp quota. A run killed too hard to clean up is
    swept by a later one.

    Python's default only, never `TMPDIR`: the Temporal SDK caches its 84MB test server there."""
    try:
        entries = list(os.scandir(tempfile.gettempdir()))
    except OSError:          # writable but not listable: nothing to sweep, still usable
        entries = []
    for e in entries:
        try:
            if (e.name.startswith(_TEMP_PREFIX) and e.is_dir(follow_symlinks=False)
                    and time.time() - e.stat(follow_symlinks=False).st_mtime > _TEMP_STALE_S):
                shutil.rmtree(e.path, ignore_errors=True)
        except OSError:      # another run swept it first
            pass
    root, owner = tempfile.mkdtemp(prefix=_TEMP_PREFIX), os.getpid()
    # A forked child inherits this handler and must not delete its parent's files.
    atexit.register(lambda: os.getpid() == owner and shutil.rmtree(root, ignore_errors=True))
    tempfile.tempdir = root


_own_temp_dir()

# Every live-state path Otto derives from `config.DATA_DIR`, as (module, attribute, relative
# name). The suite stands ONE temp directory in for `data/` and re-derives all of them from it,
# so a store is redirected by construction rather than by someone remembering to add a fourth
# mkdtemp. `LiveStoreIsolationTests.test_the_redirect_table_covers_every_data_dir_store` scans
# the source for module-level DATA_DIR joins and fails if one is missing from this table, which
# is what makes the list self-maintaining: a store added tomorrow is covered or the suite is red.
_DATA_STORES = (
    ("bench_store", "_DB", "otto.db"),
    ("board", "_CFG", "board.json"),
    ("claude_cli", "TRANSCRIPTS", "transcripts"),
    ("codex_cli", "CODEX_HOME", "codex-home"),
    ("config", "DB_PATH", "otto.db"),
    ("conventions", "_STORE", "conventions.json"),
    ("delivery", "_STATE", "notify-state.json"),
    ("memory_gc", "STATE", "memory-gc.json"),
    ("digest", "QUEUE", "digest-queue.json"),
    ("sweep", "_CFG", "sweep.json"),
    ("sweep", "_STATE", "sweep-state.json"),
    ("events", "_RULES", "event-rules.json"),
    ("events", "_SEEN_FILE", "event-replay.json"),
    ("gateway", "_PATH", "models.json"),
    ("gateway", "_STATS_PATH", "gateway-stats.json"),
    ("local_runtime", "SESSIONS", "local-sessions"),
    ("mcp_client", "_CATALOGUE", "mcp-tools.json"),
    ("onboarding", "_STATE", "onboarding.json"),
    ("policy", "_PATH", "policy.json"),
    ("policy", "_CUSTOM", "capabilities.json"),
    ("policy", "_MCPDEF", "mcp-servers.json"),
    ("policy", "_CONN_CACHE", "mcp-connectors-cache.json"),
    ("pr_review", "_CFG", "pr-review.json"),
    ("pr_review", "_STATE", "pr-review-state.json"),
    ("registry", "CUSTOM_FILE", "capabilities.json"),
    ("registry", "PROJECTS_FILE", "projects.json"),
    ("repos", "MANAGED", "repos"),
    ("scheduler", "_LEGACY_STORE", "schedules.json"),
    ("server", "_DISMISSED_PATH", "dismissed.json"),
    ("server", "_RETRIES_PATH", "retries.json"),
    ("server", "_HANDLED_PATH", "handled.json"),
    ("slack", "_CFG", "slack.json"),
    ("slack", "_STATE", "slack-state.json"),
    ("slack_triggers", "_RULES", "slack-triggers.json"),
    ("slack_triggers", "_STATE", "slack-triggers-state.json"),
    ("ui", "LOG_DIR", "logs"),
    ("workspace", "WORKSPACES", "workspaces"),
)

# Stores whose path is resolved LAZILY (on first use, from config.DATA_DIR) rather than bound at
# import. Re-pointing DATA_DIR covers a resolver that has not run yet; clearing the cache is what
# covers one that has — an earlier module in the same process may already have frozen the live
# path into it. Kept beside the table above so the two are read together.
_LAZY_STORES = (
    ("config", "_SETTINGS_PATH", None),   # settings.json — None means "fall through to DATA_DIR"
    ("api_auth", "_PATH", None),          # .api/token, the API credential (#217)
    ("estop", "_PATH", None),             # the ESTOP sentinel
    ("runbooks", "_STORE", None),         # runbooks.json, via runbooks.store_path()
    ("runbooks", "_ORDER_STORE", None),   # runbook-order.json, via runbooks.order_path()
)


def redirect_live_state():
    """Stand a fresh temp directory in for `data/` and re-point every store at it.

    NOTHING in the suite may write to the developer's real data/. This used to be per-class
    opt-in, and the cost was not hypothetical: 163 phantom rows accumulated in the LIVE audit
    trail — which is immutable by design, so they are permanent — including a fixture-only
    capability that scored 10 runs at 100% on /api/stats. The DB aliases were then redirected
    module-wide, but every OTHER store stayed opt-in and two leaked the same way (issue #41):
    the pool tests' fake stdio server sat in the live data/mcp-tools.json, its `broken` entry
    carrying a `failed` stamp that suppresses a real server of that name for
    LOCAL_MCP_PROBE_TTL_S, and a bundle-import test wrote fixture caps into data/capabilities.json.

    The specific damage a missed store does, store by store, is why this is one call and not a
    convention: `slack-state.json` — a bogus cursor makes a real channel deaf; `projects.json` —
    `workspace.refresh_repos` git-fetches every registered checkout, so an unpinned run reaches
    the network and rewrites refs inside the developer's actual repos (observed: all six fetched
    during one run); `pr-review-state.json` — a stray poll marks their real review queue
    already-reviewed and only a genuine re-request brings those PRs back; `notify-state.json` —
    a test push poisons the dedupe window, so the next real approval push inside NTFY_DEDUPE_S is
    dropped and the phone never rings; `models.json`/`policy.json` — the Admin config, which
    gateway.save round-trips and so silently normalizes; `gateway-stats.json` — the live
    /api/health numbers and a phantom "model failing" badge; `settings.json` — a knob the
    developer flipped in Admin changes what the suite tests.

    The temp dir stands in for `data/` and is deliberately a CHILD of a second temp dir rather
    than the mkdtemp root itself, because `file_safety._otto_root()` is `dirname(DATA_DIR)` —
    i.e. "Otto's own checkout". With DATA_DIR as the mkdtemp root, that resolves to the SYSTEM
    temp dir, and two things follow: `<tmpdir>/.env` joins the deny set, and any run whose cwd is
    under the system temp dir is treated as an Otto-introspection run, so `_reads_allowed_from`
    exempts it and Otto's own state stops being read-denied. That is invisible on macOS, where
    `tempfile.gettempdir()` is a per-user `/var/folders/...` path, and fires on Linux, where it is
    the shared `/tmp` that tests legitimately use as an unrelated cwd. Mirroring the real layout
    (`<checkout>/data`) keeps `_otto_root()` a private directory nothing else can collide with.

    Returns the temp directory, for a test that wants to inspect what was written."""
    home = tempfile.mkdtemp(prefix="otto-home-")
    root = os.path.join(home, "data")
    os.makedirs(root, exist_ok=True)
    # config.DATA_DIR itself, because not every path is a module constant: the per-run MCP config
    # (`engine._mcp_config_path`, `activities`' `.mcp-active.json`) and file_safety's deny globs
    # join it at CALL time, and those are the writes no table can enumerate.
    config.DATA_DIR = root
    config.SCRATCH_DIR = os.path.join(home, "scratch")
    for mod, attr, rel in _DATA_STORES:
        setattr(sys.modules[mod], attr, os.path.join(root, rel))
    for mod, attr, value in _LAZY_STORES:
        setattr(sys.modules[mod], attr, value)
    # The three DB aliases are copies of config.DB_PATH taken at import, so re-pointing the
    # constant above does not move them. All six stores in otto.db resolve through one of these.
    engine._DB = chats._DB = knowledge._DB = config.DB_PATH
    # The operator's real plugin installs would otherwise join `mcp_client.servable()`.
    registry.PLUGINS_FILE = os.path.join(home, "installed_plugins.json")
    registry.PLUGIN_SETTINGS_FILE = os.path.join(home, "claude-settings.json")
    _pin_cloud_model_discovery()
    _authenticate_http_clients()
    # A read run's judge would otherwise reach a real `claude -p` past every `gateway.complete`
    # double in the suite; JudgeToolsTests turns it back on against its own double.
    os.environ["OTTO_JUDGE_TOOLS"] = "off"
    return root


# What a process RECORDS, as opposed to the config it reads. regress.py needs the real models,
# repos and policy, so it redirects only these: its runs otherwise land in the live audit trail.
_RECORD_STORES = ("otto.db", "transcripts", "logs", "gateway-stats.json", "local-sessions")


def redirect_records():
    """Re-point only the record sinks at a temp dir, leaving every config store live."""
    home = tempfile.mkdtemp(prefix="otto-records-")
    for mod, attr, rel in _DATA_STORES:
        if rel in _RECORD_STORES and mod != "bench_store":   # results must outlive the run
            setattr(sys.modules[mod], attr, os.path.join(home, rel))
    engine._DB = chats._DB = knowledge._DB = config.DB_PATH
    return home


def _authenticate_http_clients():
    """Every `/api/*` route needs the install's token (#217). The suite's ~30 HTTP tests drive
    the API as the operator, so the process-wide urllib opener carries the (temp) token for
    them; `ApiTokenAuthTests` builds a bare opener to test the refusal."""
    opener = urllib.request.build_opener()
    opener.addheaders = [("X-Otto-Token", api_auth.token())]
    urllib.request.install_opener(opener)


def _pin_cloud_model_discovery():
    """Keep `gateway._discover_claude` off the network for the whole suite.

    It queries `api.anthropic.com/v1/models` whenever a key resolves, and `_default_cfg()` calls
    it — which `_normalize(None)` reaches whenever `models.json` is absent. Standing a temp dir
    in for `data/` makes that ALWAYS true, so the suite started making real outbound requests
    (measured: 7 per run, each with a 15s timeout to hang on). The keys sent were fixtures from
    the MCP env-narrowing tests, which set `ANTHROPIC_API_KEY` in `os.environ` to assert what a
    spawned server inherits — but a developer who runs the suite with a REAL key exported (run.sh
    exports .env) sends that one instead.

    The stub returns exactly what the no-key branch returns, so nothing observable changes;
    `ResidentRuleGuardTests` pins that the key is discovery-only, and no test covers the query
    itself. A test that wants the querying branch re-points this the way it would any seam."""
    gateway.CLI_CATALOG_DIR = os.path.join(os.devnull, "model-catalog")
    gateway._discover_claude = lambda: [
        {"name": n, "provider": "claude", "model": mid} for n, mid in gateway._KNOWN_CLAUDE]


def setUpModule():
    """Hermetic live state for every class in the module — see redirect_live_state()."""
    redirect_live_state()


class _Cap:
    """Minimal capability stand-in — mcp_client only reads `declared_tools`."""
    def __init__(self, tools=(), name="c"):
        self.name, self.declared_tools = name, list(tools)


_FAKE_MCP_SERVER = '''
import json, sys
TOOLS = [{"name": "echo", "description": "echo back", "inputSchema":
          {"type": "object", "properties": {"text": {"type": "string"}}}},
         {"name": "boom", "description": "always fails", "inputSchema": {"type": "object"}}]
def send(o):
    sys.stdout.write(json.dumps(o) + "\\n"); sys.stdout.flush()
send({"jsonrpc": "2.0", "method": "notifications/message",
      "params": {"level": "info", "data": "a banner before anything"}})
for line in sys.stdin:
    if not line.strip():
        continue
    msg = json.loads(line)
    m, rid = msg.get("method"), msg.get("id")
    if m == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2025-06-18",
              "serverInfo": {"name": "fake", "version": "1"}, "capabilities": {"tools": {}}}})
    elif m == "tools/list":
        cur = (msg.get("params") or {}).get("cursor")
        if not cur:
            send({"jsonrpc": "2.0", "id": rid,
                  "result": {"tools": TOOLS[:1], "nextCursor": "page2"}})
        else:
            send({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS[1:]}})
    elif m == "tools/call":
        p = msg.get("params") or {}
        if p.get("name") == "boom":
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": "it broke"}], "isError": True}})
        else:
            send({"jsonrpc": "2.0", "id": rid, "result": {"content": [
                {"type": "text", "text": "echo: " + str((p.get("arguments") or {}).get("text"))},
                {"type": "image", "data": "..."}]}})
    elif m and m.startswith("notifications/"):
        pass
    else:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "no such method"}})
'''


def _cap_stub():
    c = registry.Capability("custom", "worker", "a worker")
    c.risk = "write"
    return c


def _fake_embed(texts, model_name=None):
    """Deterministic stand-in for gateway.embed: a 3-dim topic vector so cosine ranking is
    testable without a real embedding model/network."""
    def vec(t):
        t = (t or "").lower()
        return [float("vpn" in t), float("rds" in t or "database" in t), float("cat" in t or "poem" in t)]
    return [vec(t) for t in texts]


@contextlib.contextmanager
def _patched_registry_dirs(*, agents, skills, plugins, custom, projects):
    saved = (registry.AGENTS_DIR, registry.SKILLS_DIR, registry.PLUGINS_FILE,
             registry.CUSTOM_FILE, registry.PROJECTS_FILE)
    registry.AGENTS_DIR, registry.SKILLS_DIR = agents, skills
    registry.PLUGINS_FILE, registry.CUSTOM_FILE, registry.PROJECTS_FILE = plugins, custom, projects
    try:
        yield
    finally:
        (registry.AGENTS_DIR, registry.SKILLS_DIR, registry.PLUGINS_FILE,
         registry.CUSTOM_FILE, registry.PROJECTS_FILE) = saved


def _storage_hammer(path, worker_id, iterations):
    """Module-level so multiprocessing can pickle it: each worker appends `iterations`
    entries through the locked read-modify-write path."""
    for i in range(iterations):
        storage.mutate_json(path, lambda data: data + [[worker_id, i]], default=[])


_UI_ROOT = os.path.dirname(os.path.abspath(__file__))
_UI_TAG = re.compile(r'^<script src="/js/([\w.-]+)"></script>$|'
                     r'^<link rel="stylesheet" href="/css/([\w.-]+)">$', re.M)


def ui_src():
    """The UI as the BROWSER receives it: `web/index.html` with every `<script src>` and
    stylesheet `<link>` replaced by the file's own text, in document order.

    `web/index.html` is a tag list now, so a test that opened it directly would assert
    against 14 KB of tags and pass vacuously. Inlining here keeps every existing assertion
    valid — including the ordering ones (`src.index(a) < src.index(b)`), which only mean
    anything against one document in load order. This is the ONE reader; a new UI file needs
    no change here as long as it is pulled in by a tag.
    """
    path = os.path.join(_UI_ROOT, "web", "index.html")
    with open(path, encoding="utf-8") as fh:
        doc = fh.read()

    def inline(m):
        js, css = m.group(1), m.group(2)
        sub = os.path.join("js", js) if js else os.path.join("css", css)
        with open(os.path.join(_UI_ROOT, "web", sub), encoding="utf-8") as fh:
            body = fh.read()
        return (f"<script>\n{body}</script>" if js else f"<style>\n{body}</style>")

    return _UI_TAG.sub(inline, doc)


_SRV_MODULES = ("srv_runs.py", "srv_ingress.py", "srv_memory.py", "srv_admin.py", "srv_bench.py")


def server_src():
    """The HTTP server's code as ONE document: `server.py` followed by every route mixin
    `Handler` is composed from. Same reason as `workflow_src()`: ~40 guards grep or `ast.parse`
    the server, and pointed at `server.py` alone they stop covering whatever moved and still pass.
    """
    root = os.path.dirname(os.path.abspath(__file__))
    parts = []
    for name in ("server.py",) + _SRV_MODULES:
        with open(os.path.join(root, name), encoding="utf-8") as fh:
            parts.append(fh.read())
    return "\n".join(parts)


_WF_MODULES = ("wf_runtime.py", "wf_repo.py", "wf_postpr.py", "wf_swarm.py", "wf_frontman.py")


def workflow_src():
    """The run pipeline's deterministic code as ONE document: `workflows.py` followed by every
    mixin/constants module it is composed from, in the order they are mixed in.

    `OttoWorkflow` is one class at runtime but four files on disk (issue #58), and ~40 guard
    tests here read the pipeline by GREPPING or `ast.parse`-ing its source. Pointed at
    `workflows.py` alone, every one of them silently stops covering the half that moved — the
    post-PR loops, the repo tail, the swarm — and keeps passing. This is the ONE reader, the
    analogue of `ui_src()`: a new mixin needs no change here beyond `_WF_MODULES`, and the
    concatenation parses as a module, so the `ast` walkers keep working unchanged.
    """
    root = os.path.dirname(os.path.abspath(__file__))
    parts = []
    for name in ("workflows.py",) + _WF_MODULES:
        with open(os.path.join(root, name), encoding="utf-8") as fh:
            parts.append(fh.read())
    return "\n".join(parts)
