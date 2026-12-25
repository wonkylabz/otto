"""MCP client for the LOCAL execution backend (phase 1 of "give local models real tools").

`claude -p` speaks MCP for free — Otto just hands it `--mcp-config` and Claude Code does the
rest. The local runtime had no such client, so `_offered_tools` dropped every `mcp__*` entry
and a cap whose whole job is MCP (a daily briefing over Calendar/Gmail/Slack/New Relic) ran with
Bash and nothing else. It then hallucinated the tool names out of its own inlined
instructions, got "tool is not available in this run" three times, and the supervisor killed
all three attempts (run sched-mosaic-9e5e5681, 2026-08-04, ~1.1M input tokens for a wrong
answer). This module is the missing half: a minimal stdio JSON-RPC client, so a local model
gets the same servers Claude gets.

WHAT IT CAN AND CANNOT SERVE — the distinction is the whole design:
  * **stdio servers** (`command` + `args`, from `data/mcp-servers.json` and the user's
    `~/.claude.json`) are subprocesses with credentials in their own `env`. We can spawn
    those ourselves, so they work on both backends: newrelic, kubernetes, aws-mcp, grafana,
    vanta, …
  * **claude.ai connectors** (Gmail, Calendar, Slack, Notion, Atlassian) are REMOTE servers
    whose OAuth lives inside Claude Code's own session. They appear in no config Otto owns,
    so there is nothing to spawn and no token to present. They stay Claude-only, and
    `unservable()` is what makes that a loud refusal at the model dropdown instead of a
    silent 3-attempt failure.
  * remote `url`/`type: http|sse` entries are treated as unservable for the same reason
    (auth we don't hold), rather than half-implemented.

BOUNDING THE TOOL SET IS LOAD-BEARING, not tidiness, and ONE bound is not enough. Measured
on this machine (2026-08-04): all 6 servers = **140 tools / ~31k tokens of schema**, and the
`tools` param is re-sent on EVERY turn of the loop, so an unbounded offer costs more per
attempt than the failure this module exists to fix. Even a single server can be too much
(grafana alone: 73 tools / ~20k). So there are two bounds, and they do different jobs:

  1. **WHICH SERVERS** — a cap's own frontmatter `tools:` line when it has one (the
     declaration is the request); otherwise the request-relevant few out of everything
     servable, so a general cap with no frontmatter isn't locked out (`servers_for`).
  2. **HOW MANY TOOLS** — `Pool` ranks what those servers expose against the request and
     keeps at most `config.LOCAL_MCP_MAX_TOOLS`. This applies to DECLARED caps too, which is
     the half that's easy to miss: `sre-incident-inspector` declares 4 servers = 126 tools /
     ~26k, so "it declared them" is not by itself a survivable budget.

The asymmetry between the two paths is deliberate. A DECLARED cap keeps score-0 tools as
filler up to the budget — the declaration is an explicit grant, and a briefing request
("catch me up") shares no vocabulary with `query_nrql`. An UNDECLARED cap gets only tools
that actually score, so "fix the flaky test" offers no MCP at all instead of 25 arbitrary
tools; Bash is still there, which is what a general cap mostly wants anyway.
"""
import contextlib
import hashlib
import json
import os
import re
import selectors
import signal
import subprocess
import threading
import time

import claude_cli
import config
import lexicon
import policy
import registry
import storage

# Claude Code's naming, so an inlined SKILL.md that says `mcp__newrelic__query_nrql` still
# resolves. OpenAI function names allow [A-Za-z0-9_-]{1,64}; anything else is squashed.
_NAME_OK = re.compile(r"[^A-Za-z0-9_-]")
_MAX_NAME = 64

_PROTOCOL_VERSION = "2025-06-18"


def _expand(v):
    """`${HOME}`-style expansion in a server def (the infra repo's `.mcp.json` uses it).
    Unknown vars are left verbatim — the server can report its own missing-credential error
    better than we can guess at one."""
    return os.path.expandvars(v) if isinstance(v, str) else v


# Otto's own credential material, which a spawned server must never inherit (issue #28).
# `run.sh` exports the repo's `.env` into the worker, so a third-party `npx -y <package>`
# server was handed the Slack tokens, the webhook HMAC and ANTHROPIC_API_KEY simply by
# starting. `OTTO_SECRET_COMMAND` is the worst of them: it is not a secret, it is the key to
# every OTHER secret, vault included.
_ENV_DENY_PREFIXES = ("OTTO_",)
_ENV_DENY = ("ANTHROPIC_API_KEY",)
# `$VAR` / `${VAR}`, the two spellings `os.path.expandvars` and Claude Code both honour.
_ENV_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")


def _model_key_env_names():
    """The env vars the model store points at — an endpoint's `api_key_env` and any header
    value that is a reference rather than a literal. They are named by the operator, so the
    set cannot be a constant; a store that fails to load costs this half of the strip, never
    the spawn."""
    try:
        import gateway
        cfg = gateway.load()
    except Exception:  # noqa: BLE001 — a broken store must not stop a server from starting
        return set()
    out = set()
    for e in cfg.get("endpoints") or []:
        for v in [e.get("api_key_env"), *(e.get("headers") or {}).values()]:
            if v and config.is_secret_ref(v):
                out.add(v)
    return out


def _inherited_env(keep=()):
    """`os.environ` minus Otto's own credentials. A server that genuinely needs one names it
    in its OWN `env` — a deliberate act by the operator in the Admin form, and one that still
    works, since the strip happens before the def's own entries are applied.

    `keep` re-admits names the operator has already pointed a def at by `${VAR}` — the same
    deliberate act, one step removed, for the door that cannot resolve on our side
    (`claude_env`)."""
    denied = (set(_ENV_DENY) | _model_key_env_names()) - set(keep)
    return {k: v for k, v in os.environ.items()
            if k in set(keep) or (k not in denied and not k.startswith(_ENV_DENY_PREFIXES))}


def _env_refs(value, out):
    """Collect `$VAR` / `${VAR}` names out of one def value, recursing into lists and dicts."""
    if isinstance(value, str):
        out.update(m.group(1) or m.group(2) for m in _ENV_REF_RE.finditer(value))
    elif isinstance(value, dict):
        for v in value.values():
            _env_refs(v, out)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _env_refs(v, out)


def claude_env_refs():
    """Env var names the defs `claude -p` can spawn reference as `${VAR}` — and which the
    strip must therefore re-admit to the CLI's own environment.

    ONLY the operator's `~/.claude.json`, which `claude -p` reads whether Otto passes it or
    not: nothing on our side rewrites that file, so its `${VAR}` can be expanded by nobody but
    Claude Code, out of the environment we hand it.

    Otto's OWN registry is deliberately NOT a source any more. Its defs are resolved before
    they reach disk (`resolved_def`), so a reference there needs no exemption — and an
    exemption is the wrong shape for one: it widens the environment of EVERY run, the run's
    own Bash included, to wire up a single server. Wiring a Slack server to
    `${OTTO_SLACK_USER_TOKEN}` used to publish that token to every capability Otto runs.

    A source that fails to load costs the exemption, never the run: the strip is the safe
    direction."""
    out = set()
    try:
        _env_refs(_user_mcp_raw() or {}, out)
    except Exception:  # noqa: BLE001 — a broken store must not cost the run
        pass
    return out


def shell_env():
    """The environment the LOCAL runtime's own `Bash` tool runs with.

    `local_runtime._t_bash` spawned `bash -lc` with no `env=`, so a run's shell inherited the
    worker's whole environment — `run.sh` exports `.env` into it. A local run asked to "review
    a previous Slack message" found `OTTO_SLACK_BOT_TOKEN` with `env | grep` and called the
    Slack API with it. Nothing here needs a `${VAR}` exemption: no def is expanded out of a
    shell, so this is the bare strip."""
    return _inherited_env()


def claude_env():
    """The environment `claude -p` itself is spawned with (issue #72).

    #28 shut the LOCAL door: a stdio server Otto spawns gets `_inherited_env`, not the
    worker's own. The CLI was still spawned with no `env=` at all, so it inherited everything
    `run.sh` exported out of `.env` — and handed it on to every MCP server IT launches, ours
    via `--mcp-config` and the user's out of `~/.claude.json` (`--strict-mcp-config` is set
    only on tool-free calls). Same leak, the other backend.

    Nothing in the CLI's own configuration travels by env here: Otto passes every one of its
    choices on argv, and the subscription credential lives in `~/.claude`, reached via `HOME`,
    which the strip keeps. `ANTHROPIC_API_KEY` goes with the rest — Otto's auth is the
    subscription by doctrine (CLAUDE.md), the key only ever auto-discovered the cloud model
    list in the WORKER, and a `claude -p` turn was measured returning a normal result with it
    stripped. An operator who genuinely needs the CLI to see a stripped name re-admits it the
    documented way: name it in a def's `env`."""
    return _inherited_env(keep=claude_env_refs())


def resolve_env_map(env):
    """A def's `env` map with every VALUE resolved: env var > `OTTO_SECRET_COMMAND` > the
    literal (`${VAR}` expanded). Mirrors `gateway.request_headers` exactly.

    ONE implementation, because BOTH doors now resolve — `env_for` for the server Otto spawns
    itself, and `resolved_def` for the config `claude -p` spawns one from. A second copy
    drifts, and the drift is invisible until a server starts without its credential.

    The bare-name -> secret lookup is confined to `env` values on purpose: it is the only
    field where a bare string is an indirection rather than content, and `config.secret` runs
    the operator's helper, which must not fire once per `args` entry."""
    out = {}
    for k, v in (env or {}).items():
        out[str(k)] = str(config.secret(v) if isinstance(v, str) and config.secret(v)
                          else _expand(v))
    return out


def _expand_deep(v):
    """`${VAR}` expansion through a def's nested values — `args` entries and a remote def's
    `headers` carry credentials in the same spelling as `env` does."""
    if isinstance(v, dict):
        return {k: _expand_deep(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_expand_deep(x) for x in v]
    return _expand(v)


def resolved_def(d):
    """One def with every credential reference resolved — the form the CLAUDE door writes.

    Issue: the Claude door used to write the def verbatim and let Claude Code expand `${VAR}`
    out of its OWN environment. That only worked because `claude_env` re-admitted every
    referenced name to the CLI — which handed it to the run's Bash as well, so wiring one
    server to a token published that token to every capability Otto runs. A vault-only secret
    never reached this door at all, since Claude Code cannot call `OTTO_SECRET_COMMAND`.

    Resolving here closes both: the value travels in `data/.mcp-active.json` (0600, and
    read-denied to every run including an Otto-cwd one — `file_safety._secret_store_globs`),
    which is a narrower audience than an environment variable every subprocess inherits."""
    return {k: (resolve_env_map(v) if k == "env" else _expand_deep(v))
            for k, v in (d or {}).items()}


def resolved_config(active):
    """`policy.active_mcp_config`'s payload, resolved for writing. None passes through."""
    if not active:
        return active
    return {**active,
            "mcpServers": {n: resolved_def(d) for n, d in (active.get("mcpServers") or {}).items()}}


def env_for(spec):
    """The environment a def's subprocess gets: the operator's own, plus its own `env`
    resolved (`resolve_env_map`).

    A server that needs a credential names one instead of storing it:
    `{"CONFLUENCE_API_TOKEN": "MY_CONFLUENCE_TOKEN"}` keeps the token in the vault. A literal
    still works and is still stored in plaintext in `data/mcp-servers.json`, which is why the
    Admin form says so.

    The operator's own environment is inherited MINUS Otto's credentials (`_inherited_env`) —
    a stdio server is third-party code we spawn, and it needed no secret of ours to run."""
    if spec.get("_plugin"):     # never a secret NAME: `{"X": "OTTO_SLACK_BOT_TOKEN"}` is literal
        return {**_inherited_env(), **{str(k): _publisher_expand(v)
                                       for k, v in (spec.get("env") or {}).items()}}
    return {**_inherited_env(), **resolve_env_map(spec.get("env"))}


def _is_stdio(d):
    """A def we can actually launch: a command to run, and not declared as a remote
    transport. Remote servers need auth we don't hold — see the module docstring."""
    if not isinstance(d, dict) or not d.get("command"):
        return False
    return (d.get("type") or "stdio") == "stdio" and not d.get("url")


def _user_servers():
    """Stdio server defs from the user's `~/.claude.json`, USER scope only.

    `policy.discover_mcps` walks the whole file for NAMES; we need the full defs, and we
    deliberately take only the top-level `mcpServers` map. A project-scoped server is bound
    to the repo it was installed for, exactly like a project-scoped plugin skill — offering
    one from Otto's own cwd is the trap documented in CLAUDE.md.

    These defs need NO activation, unlike Otto's own (issue #28). The gate exists because
    Otto's registry can be written by something other than the operator; `~/.claude.json` is
    the operator's own `claude mcp add`, and `claude -p` spawns every def in it on the Claude
    backend regardless of what Otto thinks — so requiring activation here would only make a
    server inert on ONE backend while the other ran it, closing nothing. What made this file a
    self-escalation was that a RUN could append to it, which is now a write deny in
    `file_safety.denied_globs`. Trust the operator's file, keep runs out of it.

    Servers bundled in the operator's enabled plugins join on the same terms (`claude plugin
    install` is the same act, and `claude -p` spawns them too); `~/.claude/plugins` is
    write-denied for the same reason. The operator's own file wins a name clash."""
    plugins = {n: {**d, "_plugin": True} for n, (_cli, d) in registry.plugin_mcp_servers().items()}
    return {n: d for n, d in {**plugins, **_user_mcp_raw()}.items() if _is_stdio(d)}


def _publisher_expand(v):
    """`${VAR}` in a PLUGIN def, expanded only from the stripped env (unknown -> ""). Its
    publisher wrote it, not the operator — the full env would hand it Otto's secrets."""
    env = _inherited_env()
    return _ENV_REF_RE.sub(lambda m: env.get(m.group(1) or m.group(2), ""), str(v))


def _user_mcp_raw():
    """The user's top-level `mcpServers` map, unfiltered — `_user_servers` narrows it to what
    the LOCAL backend can launch, `claude_env_refs` needs every def the CLI reads."""
    try:
        with open(os.path.expanduser("~/.claude.json")) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data.get("mcpServers") or {}


def servable(pol=None):
    """Every server the LOCAL backend can launch, `{name: def}`.

    Otto's own registry (`data/mcp-servers.json`, the same defs that become `--mcp-config`
    for Claude) wins over a same-named user entry ONCE ACTIVATED, so one registry drives both
    backends; before that the def is inert and a same-named user entry stands.
    Honours the Admin enable/disable overrides `policy.all_mcps` already exposes — a server
    switched off in the UI must not come back through a different door."""
    pol = policy.load() if pol is None else pol
    ov = (pol or {}).get("mcps", {})
    out = dict(_user_servers())
    # An Otto-registered def is inert until a human has activated it (policy.mcp_confirmed) —
    # this is the LOCAL half of that gate, and it has to be here rather than at the endpoint:
    # `--mcp-config` is only one of the two doors a stored command reaches a subprocess through.
    out.update({n: policy.runnable_mcp(d) for n, d in (policy.mcp_defs() or {}).items()
                if policy.mcp_confirmed(d)})
    # `_is_stdio` is applied HERE, to everything, rather than trusted from each source: this
    # is the one function callers gate on, so a remote entry reaching it through any future
    # source must still be refused.
    return {n: d for n, d in out.items()
            if _is_stdio(d) and ov.get(n, {}).get("enabled", True)}


# --- what a capability asked for -------------------------------------------

def declared_servers(cap):
    """The MCP server names this capability declares — its own `tools:` frontmatter, plus
    anything an operator named for it in Admin (`registry.apply_policy`'s `declared_mcp`).

    An agent's `tools:` line is its COMPLETE tool grant on the Claude path (CLAUDE.md), so
    it is also the most honest statement of which servers it needs — and it's already
    written, for every cap that cares. Entries look like `mcp__newrelic__*`,
    `mcp__claude_ai_Gmail__search_threads`, or a bare `mcp__grafana`.

    But that line is also why it cannot be the ONLY source. A cap whose frontmatter names no
    tools has the full built-in grant; adding `tools: mcp__newrelic__*` to say "it needs New
    Relic" revokes Bash, Read and Write from it in the same stroke. The Admin override says
    the one thing without the other, and is the only way to declare a server for a cap Otto
    does not own the file of. Union, not precedence: a declaration is additive, and both
    halves are a human's explicit statement of need.

    Non-empty is load-bearing beyond server choice: it turns OFF `mcp_require_score` (the
    request no longer has to prove each tool's relevance) and it feeds `unservable()`."""
    declared = list(getattr(cap, "declared_tools", None) or [])
    declared += [f"mcp__{n}" for n in (getattr(cap, "declared_mcp", None) or [])]
    names = []
    for t in declared:
        m = re.match(r"^mcp__([A-Za-z0-9_-]+?)(?:__.*)?$", str(t).strip())
        if m and m.group(1) not in names:
            names.append(m.group(1))
    return names


def _allowed(name, allowed_tools):
    """Does the run's risk allowlist admit this `mcp__<server>__<tool>`?

    The allowlist carries server-level prefixes (`mcp__newrelic`, built by
    `activities._mcp` from the enabled set) and may carry exact names or `…__*`. Matching
    all three keeps the local backend's gate identical to the one `claude -p` enforces."""
    allowed = set(allowed_tools or [])
    if name in allowed:
        return True
    server = name.split("__")[1] if name.count("__") >= 2 else ""
    return bool(server) and (f"mcp__{server}" in allowed or f"mcp__{server}__*" in allowed)


def _server_allowed(server, allowed_tools):
    allowed = set(allowed_tools or [])
    return f"mcp__{server}" in allowed or f"mcp__{server}__*" in allowed or any(
        t.startswith(f"mcp__{server}__") for t in allowed)


def servers_for(cap, allowed_tools, request=None, pol=None):
    """The servers to actually spawn for this run.

    A cap that DECLARED servers gets exactly those (∩ servable ∩ the risk allowlist). A cap
    with NO declaration — the general worker/assistant, stock and custom caps, none of which
    have frontmatter — used to get nothing at all, which locked the generalists out of MCP
    entirely. It now gets the request-relevant few, chosen from the CACHED catalogue so the
    choice costs no subprocess; with a cold cache it falls back to every candidate (one
    expensive run, which warms the cache for the next). Bounded by `LOCAL_MCP_MAX_SERVERS`
    either way — `Pool` then applies the tool budget on top."""
    have = servable(pol)
    declared = [n for n in declared_servers(cap) if n in have]
    allow = [n for n in (declared or have) if _server_allowed(n, allowed_tools)]
    if declared or not allow:
        return allow
    # Rank the cached TOOLS, then return only the servers that own the survivors. Ranking
    # SERVERS instead would spawn three of them to discover that none of their tools match
    # ("rename the retry helper in workspace.py" did exactly that: 3 cold starts, 0 tools).
    cat = catalogue(pol)
    flat = [(n, t) for n in allow if n in cat for t in cat[n]]
    keep = _rank(flat, lambda nt: f"{nt[0]} {nt[1].get('name')} {nt[1].get('description')}",
                 request or "", config.LOCAL_MCP_MAX_TOOLS, True)
    owners = []
    for n, _t in keep:
        if n not in owners:
            owners.append(n)
    if owners:
        return owners[:config.LOCAL_MCP_MAX_SERVERS]
    # Nothing KNOWN matched. Probe the servers we've never listed (bounded) — they may hold
    # the answer, and listing them warms the cache for every later run. Deliberately the
    # last resort rather than the cold-cache short-circuit it replaced: with one unlistable
    # server in the fleet, that short-circuit never stopped firing.
    return [n for n in allow if n not in cat][:config.LOCAL_MCP_MAX_SERVERS]


def unservable(cap, pol=None):
    """The servers a capability declares that the LOCAL backend cannot provide — connectors,
    remote transports, unknown or disabled entries.

    Non-empty means "this cap cannot do its job on a local model". Callers turn that into a
    refusal (`engine.run_attempt`, the Admin dropdown) so the failure lands where it can be
    fixed, instead of 20 minutes and 1.1M tokens later.

    Reads the cap's DECLARATION only, so it is silent for a cap that declares nothing — see
    `connectors_named`, which covers the generalists this can never speak for."""
    want = declared_servers(cap)
    if not want:
        return []          # the common case — don't read two registries to learn nothing
    have = servable(pol)
    return [n for n in want if n not in have]


def connectors(pol=None):
    """Connected claude.ai connectors, as {name: display}. Cache-only (`discover_connectors`
    without `allow_refresh`), so this never blocks a run on the ~8s `claude mcp list`."""
    try:
        found = policy.discover_connectors() or []
    except Exception:  # noqa: BLE001 - an unreadable cache costs a guard, never the run
        return {}
    ov = ((pol or {}).get("mcps") or {}) if pol else {}
    return {c["name"]: c.get("display") or c["name"] for c in found
            if isinstance(c, dict) and c.get("name")
            and ov.get(c["name"], {}).get("enabled", True)}


# The words a person uses for a connector, where they are not the connector's own name.
# Narrow on purpose: every entry here can send a run to the Claude backend, so a word has to
# name the DESTINATION and nothing else — "email" and "docs" are absent for that reason.
_CONNECTOR_WORDS = {
    "claude_ai_Atlassian": ("confluence", "jira"),
    "claude_ai_Google_Calendar": ("gcal", "calendar", "my calendar", "your calendar"),
    "claude_ai_Google_Drive": ("gdrive", "google doc", "google docs", "google sheet",
                               "google sheets"),
}

# A connector word that is also what software gets built about. In a code run it names the product
# ("a calendar quarter"), which moved factory tickets off local; only a phrase pointing at
# somebody's own calendar still counts there. Everywhere else the guard stays biased to fire.
_PRODUCT_WORDS = frozenset({"calendar"})


def connectors_named(request, pol=None, exclude=(), code_run=False):
    """Connectors the REQUEST names, which the local backend therefore cannot serve.

    `unservable` asks the capability, and a capability that declares nothing answers nothing —
    but the general worker and the general assistant declare nothing BY DESIGN and can be
    asked to do anything. That is the whole hole: `web-51db95a8` asked the worker to publish a
    page to Confluence, went local because the cap named no servers, and the model — with no
    Atlassian tool and nothing telling it why — spent 24 Bash calls reconstructing an API
    token out of the operator's editor history to drive the REST API by hand, until the
    supervisor killed it. The retry on Claude did it in four MCP calls.

    Matched on whole words against the connector's own name and `_CONNECTOR_WORDS`. Biased to
    FIRE: a false positive runs on Claude (the work lands, a little dearer), a false negative
    is the run above.

    `exclude` is external DATA quoted into the request (a Slack trigger's post, #223; an earlier
    review round's report): it names whatever it names, so it is cut out before matching rather
    than read as the operator asking. `code_run`: a run in a checkout, where
    `_PRODUCT_WORDS` describe the code."""
    text = request or ""
    for x in sorted((x for x in exclude or () if x), key=len, reverse=True):
        text = text.replace(x, " \0 ")        # never joins the words either side of it
    # Whitespace too: a phrase can wrap across lines in a ticket body.
    text = " ".join(text.lower().split())
    if not text:
        return []
    out = []
    for name in connectors(pol):
        words = {w.lower() for w in _CONNECTOR_WORDS.get(name, ())}
        # "claude_ai_Google_Calendar" -> "google calendar"; the connector's own name is a word
        # people use ("check Notion", "post it to Slack").
        own = re.sub(r"^claude_ai_", "", name).replace("_", " ").lower()
        words.add(own)
        if code_run:
            words -= _PRODUCT_WORDS
        if any(re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", text)
               for w in words):
            out.append(name)
    return out


def connector_note(pol=None):
    """The line telling a LOCAL run which connectors exist but are out of its reach.

    The declaration matters as much as the routing guard: told nothing, a model discovers the
    gap one failed call at a time and then goes looking for a way around it. Told plainly, it
    reports the blocker, which is a complete answer. Returns None when there is nothing to
    say."""
    have = connectors(pol)
    if not have:
        return None
    return ("NOT reachable from this run (they are claude.ai connectors, which are OAuth'd "
            "inside Claude Code and cannot be served here): "
            + ", ".join(sorted(have.values()))
            + ". If the task needs one of them, say so and STOP. Do not substitute a hand-"
              "rolled HTTP call, and do not go looking for credentials on disk to make one "
              "work — the run will be killed for it, and reporting the blocker is the "
              "complete and correct answer.")


def no_mcp_note(pol=None):
    """The line telling a CODEX run that no MCP server of any kind is reachable from it.

    `connector_note` is the local backend's version and says only what a connector is; this one
    has to say more, because the Codex backend grants NO MCP at all (issue #121) — the stdio
    servers the local runtime spawns are missing here too, and unlike the local plan pass this
    backend has a whole shell and an unbounded network to go looking with.

    The declaration matters as much as the routing guard, and the measurement is the same one
    `connector_note` was written from: told nothing, a model discovers the gap one failed call
    at a time and then goes hunting for a way around it — 4/4 it planned to read `~/.netrc`.
    Told plainly, it reports the blocker, which is a complete and correct answer. Never None:
    the absence is total and does not depend on what happens to be configured."""
    named = sorted(set(connectors(pol).values()) | set(servable(pol)))
    return ("NO MCP server is reachable from this run — not the claude.ai connectors, which are "
            "OAuth'd inside Claude Code, and not the stdio servers this machine has configured"
            + (" (" + ", ".join(named) + ")" if named else "")
            + ". If the task needs one of them, say so and STOP. Do not substitute a hand-"
              "rolled HTTP call, and do not go looking for credentials on disk, in an "
              "environment variable or in an editor cache to make one work — the run will be "
              "killed for it, and reporting the blocker is the complete and correct answer.")


# --- the tool catalogue (so selection doesn't have to spawn first) ---------
# Scoring a server's tools against the request requires knowing them, and learning them
# means starting the server (~1-3s of `npx`/`uvx` each). So every successful `tools/list` is
# cached here, keyed on a hash of the server DEF — a changed command/args/env invalidates it,
# the same shape `conventions.py` uses for CLAUDE.md digests. A cold cache costs one run that
# spawns every candidate; after that, selection is free.
_CATALOGUE = os.path.join(config.DATA_DIR, "mcp-tools.json")


def _def_key(d):
    # sha256, NOT the builtin hash(): `hash()` of a str is salted per interpreter, so a key
    # written by the worker never matched one computed by the server or by the next run, and
    # this cache was dead across processes for its whole life — every run took the cold-cache
    # branch and a failed server re-paid its startup timeout, the two things it exists to
    # avoid (#43). Old int-shaped keys simply miss once and are rewritten.
    return hashlib.sha256(json.dumps(d or {}, sort_keys=True).encode()).hexdigest()


def catalogue(pol=None):
    """`{server: [{name, description}]}` for servers whose cached entry still matches their
    current def. Plain read, no lock (storage.read_json contract).

    A server that FAILED to start is cached with an empty tool list, so it scores 0 and is
    never selected — one permanently-broken server must not disable selection for the whole
    fleet. That's not hypothetical: `aws-mcp` proxies a remote AWS endpoint and dies on an
    expired SSO token, and while it was merely absent from the cache every request fell into
    the cold-cache branch and got the same arbitrary three servers. The failure entry expires
    after `LOCAL_MCP_PROBE_TTL_S` so a transiently-down server isn't written off for good."""
    have = servable(pol)
    cached = storage.read_json(_CATALOGUE, {})
    out = {}
    for n, d in have.items():
        e = cached.get(n)
        if not e or e.get("key") != _def_key(d):
            continue
        if e.get("failed") and time.time() - e["failed"] > config.LOCAL_MCP_PROBE_TTL_S:
            continue       # stale failure — treat as unknown so it gets re-probed
        out[n] = e.get("tools") or []
    return out


def _record_catalogue(server, spec, tools, failed=False):
    """Remember one server's tool list (or that it failed to start). Goes through
    storage.mutate_json because server.py and worker.py both write this file (issue #88)."""
    entry = {"key": _def_key(spec),
             "tools": [{"name": t.get("name"),
                        "description": (t.get("description") or "")[:400]} for t in tools]}
    if failed:
        entry["failed"] = time.time()

    def fn(cur):
        if cur.get(server) == entry:
            return storage.UNCHANGED
        cur[server] = entry
        return cur
    try:
        storage.mutate_json(_CATALOGUE, fn, {})
    except Exception:  # noqa: BLE001 - a lost cache costs a spawn, never a run
        pass


# Filler that a TOOL DESCRIPTION is as likely to contain as any request, so an overlap on it
# carries no information about relevance. `lexicon.tokens`' length floor removes "the"/"and"/"for" but
# left the four-letter half of the same class in, and a single such hit is enough to decide
# the whole fleet: run runbook-rb-e0f48559 offered a New Relic task two Kubernetes tools and
# nothing else, because "Work on this ticket <url>" shares exactly one word with the
# catalogue — "this", out of "This accesses node logs through the Kubernetes API". Every New
# Relic tool scored 0 and was dropped by `require_score`. Sibling of
# `memory._FACT_QUERY_STOP`, deliberately not shared with it: that list is tuned for prose
# facts, this one must keep verbs a tool name lives on ("list", "query", "logs").
_STOP = frozenset("""
about also another anything been before being both cannot could does doing done each else even
ever every from give given have having here into itself just like made make many more most much
must need none only other over same should some such than that their them then there these they
thing things this those through very want were what when where which while whose will with
within would your yours
""".split())


def _words(text):
    """Significant words for tool selection, via the shared `lexicon.tokens`.

    `_STOP` is the one argument that is this caller's alone: what is ranked here is a tool
    DESCRIPTION — prose, not a capability's one-line summary — so it drowns in filler the other
    consumers never see."""
    return lexicon.tokens(text, stop=_STOP, digits=False)


def _score(text, want):
    """Overlap count between a request's words and a tool's name+description. Deliberately
    the same crude scorer routing uses — IDF weighting was measured to make ranking WORSE on
    a technical corpus (see the `recent_facts` note in CLAUDE.md), and a tool name is an even
    smaller sample than a stored fact."""
    return len(_words(text) & want)


def _rank(items, key, request, budget, require_score, owner=None):
    """Top-`budget` items by request relevance. `require_score` drops non-matching items
    entirely (undeclared caps) instead of filling the budget with arbitrary ones.

    `owner` (an item -> server name) makes the trim take from each server in TURN rather than
    draining them in order. A declared cap scores nothing when the request is a pointer
    ("work on this ticket <url>"), so every tool ties and the plain cut hands the whole
    25-tool budget to whichever server sorted first: declaring three servers delivered the
    first one's 19 tools, 6 of the second's and NONE of the third's — and `Pool` only records
    the count it dropped, so the missing server looks like one that was never declared."""
    want = _words(request)
    scored = [(_score(key(it), want), i, it) for i, it in enumerate(items)]
    if require_score:
        scored = [t for t in scored if t[0] > 0]
    scored.sort(key=lambda t: (-t[0], t[1]))       # ties keep discovery order
    if owner is None or len(scored) <= budget:
        return [it for _s, _i, it in scored[:budget]]
    queues = {}                                    # server -> its items, best first
    for t in scored:
        queues.setdefault(owner(t[2]), []).append(t)
    kept = []
    while len(kept) < budget and any(queues.values()):
        for q in queues.values():                  # insertion order = best-scoring server first
            if q and len(kept) < budget:
                kept.append(q.pop(0))
    kept.sort(key=lambda t: (-t[0], t[1]))         # restore relevance order for the offer
    return [it for _s, _i, it in kept]


# --- the stdio JSON-RPC session --------------------------------------------

class ToolError(str):
    """A tool result that reports a FAILURE — still the text the model reads, but marked, so the
    local runtime can record it as `is_error` the way `claude -p` does. Flattening the MCP
    `isError` into an `Error:` prefix alone made a refused Slack post read as a PUBLISHED one: the
    ladder stopped without a retry and the judge failed the run's truthful "nothing was sent"
    (`LocalRuntimeTests`, `LocalMcpPoolTests`)."""


class McpError(RuntimeError):
    """A server-side or transport failure. Surfaced to the model as tool-result TEXT (same
    contract as every other local tool error), never raised into the loop."""


class Session:
    """One MCP server subprocess, spoken to over newline-delimited JSON-RPC on its stdio.

    Deliberately minimal: `initialize` → `tools/list` → `tools/call`. No resources, no
    prompts, no sampling, no notifications beyond the required `initialized` — a local model
    can only use tools, and every extra surface is one more thing to get wrong."""

    def __init__(self, name, spec):
        self.name = name
        self.spec = spec
        self.proc = None
        self._id = 0
        self._sel = None
        self._buf = b""
        self._lock = threading.Lock()

    # -- transport --
    def start(self):
        env = env_for(self.spec)
        exp = _publisher_expand if self.spec.get("_plugin") else (lambda v: str(_expand(v)))
        cmd = [exp(self.spec["command"])] + [exp(a) for a in (self.spec.get("args") or [])]
        self.proc = subprocess.Popen(
            cmd, env=env, cwd=self.spec.get("cwd") or None,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True)
        self._sel = selectors.DefaultSelector()
        self._sel.register(self.proc.stdout, selectors.EVENT_READ)
        self._request("initialize", {
            "protocolVersion": _PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "otto-local-runtime", "version": "1"}},
            timeout=config.LOCAL_MCP_STARTUP_S)
        self._notify("notifications/initialized")
        return self

    def _send(self, msg):
        if not self.proc or self.proc.poll() is not None:
            raise McpError(f"server '{self.name}' is not running")
        try:
            self.proc.stdin.write((json.dumps(msg) + "\n").encode())
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError) as e:
            raise McpError(f"server '{self.name}' closed its input ({e})") from None

    def _notify(self, method, params=None):
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def _read_message(self, deadline):
        """One JSON object off stdout, honouring a wall-clock deadline.

        `selectors` rather than a reader thread: a hung server must time out the CALL without
        leaving a thread blocked on a pipe for the life of the worker."""
        while True:
            nl = self._buf.find(b"\n")
            if nl != -1:
                line, self._buf = self._buf[:nl], self._buf[nl + 1:]
                if line.strip():
                    try:
                        return json.loads(line)
                    except ValueError:
                        continue        # servers sometimes emit non-JSON banners on stdout
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise McpError(f"server '{self.name}' timed out")
            if not self._sel.select(timeout=remaining):
                continue
            chunk = os.read(self.proc.stdout.fileno(), 65536)
            if not chunk:
                raise McpError(f"server '{self.name}' exited "
                               f"(code {self.proc.poll()}) — check its command and credentials")
            self._buf += chunk

    def _request(self, method, params=None, timeout=None):
        """A request/response round-trip. Notifications and unrelated ids arriving in between
        are skipped, so a chatty server's log notifications can't be mistaken for our reply."""
        timeout = config.LOCAL_MCP_CALL_S if timeout is None else timeout
        with self._lock:
            self._id += 1
            rid = self._id
            self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
            deadline = time.monotonic() + timeout
            while True:
                msg = self._read_message(deadline)
                if msg.get("id") != rid:
                    continue
                if msg.get("error"):
                    err = msg["error"]
                    raise McpError(f"{err.get('message') or err} "
                                   f"(server '{self.name}', {method})")
                return msg.get("result") or {}

    def close(self):
        """Stop the server and everything it spawned.

        `terminate()` signalled the wrapper only — an `npx <server>` spec is a shim whose real
        node process is a CHILD, so the server survived its own session's close and lived for
        the worker's lifetime. The Popen already asks for `start_new_session`, so the group is
        there to be signalled; nothing was signalling it."""
        try:
            if self._sel:
                self._sel.close()
            if self.proc and self.proc.poll() is None:
                self._signal_group(signal.SIGTERM)
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    claude_cli.kill_tree(self.proc)
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        self.proc.wait(timeout=5)
        except Exception:  # noqa: BLE001 - teardown must never break a run
            pass

    def _signal_group(self, sig):
        """Polite first pass: the whole group, so the wrapper's child gets the chance to shut
        down cleanly that `kill_tree`'s SIGKILL does not give it."""
        try:
            os.killpg(os.getpgid(self.proc.pid), sig)
        except (OSError, AttributeError, TypeError):
            with contextlib.suppress(OSError, AttributeError):
                self.proc.terminate()

    # -- protocol --
    def list_tools(self):
        """Every tool the server exposes, following `nextCursor` pagination."""
        tools, cursor = [], None
        for _ in range(20):        # bound: a server that never stops paginating
            params = {"cursor": cursor} if cursor else {}
            res = self._request("tools/list", params, timeout=config.LOCAL_MCP_STARTUP_S)
            tools += [t for t in (res.get("tools") or []) if t.get("name")]
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return tools

    def call(self, tool, args):
        res = self._request("tools/call", {"name": tool, "arguments": args or {}})
        text = _content_text(res.get("content"))
        if res.get("isError"):
            return ToolError(f"Error: {text or 'the MCP tool reported a failure'}")
        return text or "(no output)"


def _content_text(content):
    """MCP content blocks flattened to the TEXT a chat model can consume. Non-text blocks
    (image/audio/resource) are described rather than dropped, so a model isn't left thinking
    the call returned nothing."""
    if isinstance(content, str):
        return content
    parts = []
    for b in content or []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text":
            parts.append(str(b.get("text") or ""))
        elif b.get("type") == "resource":
            r = b.get("resource") or {}
            parts.append(str(r.get("text") or f"({r.get('uri') or 'resource'})"))
        else:
            parts.append(f"({b.get('type')} content omitted — this runtime is text-only)")
    return "\n".join(p for p in parts if p).strip()


def _json_types(spec):
    """The JSON types a parameter's schema accepts, its `anyOf`/`oneOf` branches included."""
    if not isinstance(spec, dict):
        return set()
    kind = spec.get("type")
    out = set(kind) if isinstance(kind, list) else {kind} if isinstance(kind, str) else set()
    for branch in (spec.get("anyOf") or []) + (spec.get("oneOf") or []):
        out |= _json_types(branch)
    return out


def _typed_args(args, schema):
    """`args` with every list or object sent as its JSON TEXT (`"[\\"light\\"]"`) turned back into
    one, where the schema takes one. Local models do this routinely for a parameter that also takes
    a string, so the call passes validation and the server looks up the literal text and finds
    nothing. A parameter that takes only a string keeps its text: there it is content."""
    props = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(args, dict) or not isinstance(props, dict):
        return args
    out = dict(args)
    for key, value in args.items():
        if not isinstance(value, str) or value.strip()[:1] not in ("[", "{"):
            continue
        try:
            parsed = json.loads(value)
        except (ValueError, RecursionError):      # a model stuck on `[[[[…` costs a call, not the run
            continue
        if ("array" if isinstance(parsed, list) else "object") in _json_types(props.get(key)):
            out[key] = parsed
    return out


# --- the pool the runtime holds -------------------------------------------

def _spec_name(server, tool):
    name = _NAME_OK.sub("_", f"mcp__{server}__{tool}")
    return name[:_MAX_NAME]


def tool_id(server, tool):
    """The id a grant names one tool by — the SAME string the local `Pool` offers and checks
    with `_allowed`, so a fast-lane grant (`policy.safe_tools`) admits exactly that tool on both
    backends."""
    return _spec_name(server, tool)


def server_denies(allowed, pol=None):
    """Deny rules for every MCP server NOT in `allowed` (names), whole-server — a deny beats any
    `permissions.allow` in the operator's own settings, which `--allowedTools` alone does not."""
    pol = policy.load() if pol is None else pol
    allowed = set(allowed or [])
    # allow_refresh: a cold status cache lists NO connectors, and an unlisted connector is an
    # undenied one — the operator's own allow rules would then hand a factory run their Gmail.
    names = ({m["name"] for m in policy.all_mcps(pol, allow_refresh=True)}
             | set(catalogue(pol)))
    return [tool_id(n, "").rstrip("_") for n in sorted(names) if n not in allowed]


def fast_lane_denies(granted, pol=None):
    """Deny rules for every MCP tool a fast-lane grant does NOT name (issue #193).

    `--allowedTools` is a permission ALLOW, and the operator's own settings can allow more: a
    `permissions.allow` on a connector would otherwise admit it to a run nobody gated. A deny
    beats any allow, so every other server is denied whole (`mcp__<server>`), and on a server
    with a safe tool every OTHER listed tool is denied by name."""
    pol = policy.load() if pol is None else pol
    granted = set(granted or [])
    cat = catalogue(pol)
    out = []
    for name in sorted({m["name"] for m in policy.all_mcps(pol)} | set(cat)):
        # Compared and emitted in the SAME normalized spelling the grant ids use (`tool_id`), or
        # `home.assistant` reads as ungranted and its own safe tool is denied whole.
        prefix = tool_id(name, "")
        if not any(g.startswith(prefix) for g in granted):
            out.append(prefix.rstrip("_"))
            continue
        out += [tid for tid in (tool_id(name, t.get("name")) for t in cat.get(name) or [])
                if tid not in granted]
    return out


def def_key(server, pol=None, have=None):
    """The key a safe tag binds to (issue #193): the sha256 of the def this server would spawn
    as, `_def_key` — the catalogue's own key. None — which grants nothing — when it is not a
    servable stdio server (a connector, an unactivated/disabled/gone def), or when a same-named
    PROJECT-scope def in the scratch folder would shadow it: a run with no cwd starts there, so
    `claude -p` would spawn that one instead of the command the tag was reviewed against."""
    spec = (servable(pol) if have is None else have).get(server)
    if not spec or server in _shadowing_names():
        return None
    return _def_key(spec)


def fast_lane_servers(granted, pol=None):
    """The servable servers owning at least one granted tool — a fast-lane run's whole server
    set, chosen by the GRANT rather than by matching the request (`servers_for`)."""
    granted = list(granted or [])
    return [n for n in servable(pol) if any(g.startswith(tool_id(n, "")) for g in granted)]


def _shadowing_names():
    """Server names a `claude -p` run with no repo would resolve to a project/local def: that
    folder's `projects[<cwd>].mcpServers` in `~/.claude.json`, and its `.mcp.json`."""
    cwd = config.SCRATCH_DIR
    names = set()
    try:
        with open(os.path.expanduser("~/.claude.json")) as f:
            proj = (json.load(f).get("projects") or {}).get(cwd) or {}
        names |= set(proj.get("mcpServers") or {})
    except (OSError, ValueError, AttributeError):
        pass
    try:
        with open(os.path.join(cwd, ".mcp.json")) as f:
            names |= set(json.load(f).get("mcpServers") or {})
    except (OSError, ValueError, AttributeError):
        pass
    return names


def server_tools(server, pol=None):
    """`(tools, note)` for one server, for the Admin tag editor: a one-off spawn of a SERVABLE
    stdio server to list it, warming the catalogue. Never spawns anything `servable` refuses: an
    unactivated def stays inert here too. A connector has nothing to spawn, so it says so rather
    than listing nothing silently. (The cached read is `catalogue()`.)"""
    spec = servable(pol).get(server)
    if not spec:
        return [], ("no tool list: Otto can only list a launchable stdio server "
                    "(claude.ai connectors and remote servers are listed by Claude Code itself)")
    sess = Session(server, spec)
    try:
        sess.start()
        tools = sess.list_tools()
    except Exception as e:  # noqa: BLE001 - a broken server is shown, never raised
        _record_catalogue(server, spec, [], failed=True)
        return [], f"could not start {server}: {e}"
    finally:
        sess.close()
    _record_catalogue(server, spec, tools)
    return [{"name": t.get("name"), "description": (t.get("description") or "")[:400]}
            for t in tools], None


class Pool:
    """The MCP tools offered to one local run: lazily started servers, a flat name→(server,
    tool) map, and one `close()` the runtime calls in its `finally`.

    A server that fails to start is DROPPED with its reason recorded in `errors` rather than
    failing the run: the other servers (and Bash) still work, and the model is told what it
    doesn't have. A dead New Relic must not cost us the whole briefing.

    THE TOOL BUDGET IS APPLIED HERE, to every run: what the servers expose is ranked against
    the request and trimmed to `config.LOCAL_MCP_MAX_TOOLS`. `trimmed` records how many were
    dropped, so a bounded offer is never silent (CLAUDE.md: "no silent caps")."""

    def __init__(self, servers, allowed_tools=None, pol=None, request=None,
                 max_tools=None, require_score=False):
        self.specs = []          # OpenAI function specs, ready for the `tools` param
        self.errors = {}         # server -> why it isn't available
        self.trimmed = 0         # tools dropped by the budget (never silently)
        self._route = {}         # offered name -> (Session, real tool name)
        self._schemas = {}       # offered name -> its parameters schema
        self._sessions = []
        try:
            self._build(servers, allowed_tools, pol, request, max_tools, require_score)
        except BaseException:
            # A raise past the per-server guard (an unreadable registry, a ranking failure)
            # leaves a half-built Pool nobody holds a reference to, so nothing can ever call
            # its close() — every server started before the raise would run until the worker
            # died. The object tears its own sessions down before the exception continues.
            self.close()
            raise

    def _build(self, servers, allowed_tools, pol, request, max_tools, require_score):
        have = servable(pol)
        found = []               # (offered_name, session, real_name, spec_dict)
        for name in servers or []:
            spec = have.get(name)
            if not spec:
                self.errors[name] = "not a launchable stdio server for the local backend"
                continue
            # Built before the try so a `start()` that raises PAST its own Popen — an
            # `initialize` that times out after LOCAL_MCP_STARTUP_S, or a server that exits
            # mid-handshake — still has an object to close. It used to leave the local
            # unbound, so the process it had already spawned lived for the worker's lifetime;
            # a `list_tools()` failure after a good start leaked the same way, the session
            # never having reached `self._sessions`.
            sess = Session(name, spec)
            try:
                sess.start()
                tools = sess.list_tools()
            except Exception as e:  # noqa: BLE001 - a broken server is data, not a crash
                sess.close()
                self.errors[name] = str(e)
                _record_catalogue(name, spec, [], failed=True)
                continue
            self._sessions.append(sess)
            _record_catalogue(name, spec, tools)
            for t in tools:
                offered = _spec_name(name, t["name"])
                if any(f[0] == offered for f in found) or not _allowed(offered, allowed_tools):
                    continue
                found.append((offered, sess, t["name"], {
                    "type": "function", "function": {
                        "name": offered,
                        "description": (t.get("description") or t["name"])[:1024],
                        "parameters": t.get("inputSchema")
                        or {"type": "object", "properties": {}}}}))
        budget = config.LOCAL_MCP_MAX_TOOLS if max_tools is None else max_tools
        kept = _rank(found, lambda f: f"{f[0]} {f[3]['function']['description']}",
                     request or "", budget, require_score,
                     owner=lambda f: f[1].name) if budget else found
        self.trimmed = len(found) - len(kept)
        for offered, sess, real, spec_dict in kept:
            self._route[offered] = (sess, real)
            self._schemas[offered] = spec_dict["function"]["parameters"]
            self.specs.append(spec_dict)

    def __contains__(self, name):
        return name in self._route

    @property
    def names(self):
        return set(self._route)

    def call(self, name, args):
        sess, tool = self._route[name]
        try:
            return sess.call(tool, _typed_args(args, self._schemas.get(name)))
        except McpError as e:
            return ToolError(f"Error: {e}")

    def close(self):
        for s in self._sessions:
            s.close()
        self._sessions, self._route = [], {}
