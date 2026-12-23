"""LAYER 4 - Model gateway (Router #2).

Otto makes small LLM calls of its own - routing and clarification. Those are the
"simpler tasks" that can run on a cheap or self-hosted model, while capability
EXECUTION runs through Claude Code (`claude -p`). This gateway maps each task tier
to a model from a configurable pool: cloud Claude, or a local OpenAI-compatible
endpoint (vLLM / Ollama / LM Studio). Config persists to data/models.json and is
edited from the Admin tab. If a local model fails, we fall back to Claude so Otto
keeps working.

The cloud pool is auto-discovered from the Anthropic API when ANTHROPIC_API_KEY is
set; otherwise it falls back to a known current list. Either way the pool is fully
user-editable, so nothing is hard-locked.
"""
import concurrent.futures
import contextvars
import copy
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import claude_cli
import codex_cli
import config
import error_classifier
import ledger
import storage
import ui
from ui import trace

_PATH = os.path.join(config.DATA_DIR, "models.json")
_STATS_PATH = os.path.join(config.DATA_DIR, "gateway-stats.json")
# "plan" is the swarm planner (engine.decompose) — a simple, local-capable tier like routing,
# but separate so the fan-out decision can use a stronger model than Router #1 if wanted.
# "preview" is the PLAN-FIRST APPROVAL PREVIEW, which is a different thing entirely and used to
# have no tier at all: it took the EXECUTION model, so an operator who set "plan" to Opus got a
# stronger swarm decomposer and a preview that had never read that setting. Worse, an execution
# tier on a LOCAL model could not run `claude -p --permission-mode plan`, so it fell through to
# `_default_claude` — deliberately the CHEAPEST tier — and the plan a human approves was written
# by Haiku, invisibly. The preview is the one phase with no ladder above it: it runs once and its
# output is what the human reads, so cheap-first is exactly wrong there. It is now servable on
# either backend (`plans._local_preview`), which makes the tier a real pick rather than a
# Claude-only label — the no-ladder point stands, so pick a weak model here deliberately.
# "supervise" is the shadow-mode run supervisor (issue #143) — mid-attempt checkpoints over
# the live execution stream; local-capable like verify (load() backfills it into old configs).
# "memory_gc" is the memory garbage collector (`memory.gc_preview`), which is TWO
# model calls, neither of which used to be a tier: the batched KEEP/STALE/VERIFY classifier rode
# "verify" (so downshifting the JUDGE silently downshifted what decides which memories die), and
# the live tool-verification turn was hardcoded to `_default_claude` — the same invisible-default
# mistake the "preview" note above describes, on the one pass that DELETES the operator's memory.
# One tier covers both: the classifier is local-capable, the live check needs Claude for tools and
# degrades to `_default_claude` (see `memory_gc_model_id`).
TASKS = ["routing", "plan", "preview", "clarify", "memory", "verify",
         "supervise", "memory_gc", "triage", "execution", "fallback"]

# Last-resort list: used only when neither the API nor Claude Code's cached catalog answers.
_KNOWN_CLAUDE = [
    ("claude-opus",   "claude-opus-5-5"),
    ("claude-sonnet", "claude-sonnet-5"),
    ("claude-haiku",  "claude-haiku-4-5-20251001"),
    ("claude-fable",  "claude-fable-5-1"),
]
# Claude Code caches its login's live model catalog here; every `claude -p` refreshes it.
CLI_CATALOG_DIR = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"),
                               "cache", "model-catalog")
_cli_cat_memo = {}

_LAST = {}   # task -> {"model": name, "fell_back": bool, "unreached"?: bool}  (what actually ran)
# Local models marked down after a failure: name -> epoch until which they're skipped
# (per-process; the persisted copy in gateway-stats.json feeds the UI, issue #90).
_local_down_until = {}


class LocalFallbackDisabled(RuntimeError):
    """Raised INSTEAD of substituting Claude when a local call fails under strict mode
    (config.LOCAL_FALLBACK false — OTTO_LOCAL_FALLBACK=0). Carries the loud, self-explaining
    body in `.message` so whatever surfaces the failure (attempt result, activity error, HTTP
    error) shows the same actionable text. Never raised in the default mode, and never for the
    exempt `verify` tier."""

    def __init__(self, model, what, task=None, entry=None):
        # `model` may be the pool ENTRY (preferred — the copy then names its kind and endpoint)
        # or just its name.
        if isinstance(model, dict):
            entry, model = model, model.get("name", "")
        self.model, self.what, self.task, self.entry = model, what, task, entry
        self.message = config.strict_stop_message(model, what, task=task, entry=entry)
        # The SHORT str() is what a Temporal ActivityError / HTTP 500 shows, so it has to name the
        # flag too — `.message` (the full body) doesn't survive those layers.
        super().__init__(f"OTTO_LOCAL_FALLBACK=0 stopped this run: {task or 'execution'} on "
                         f"{model_kind(entry) if entry else 'local'} model '{model}' — {what}")


def _strict_stop(task, m, what, *, unreached=False):
    """Record + raise a strict-mode stop. Traced under its own STRICT tag and counted separately
    from fallbacks (a stop is the opposite of a fallback — nothing continued on Claude).
    `m` is the pool entry, so the operator copy can name the endpoint and its kind.
    `unreached`: the model never answered (call failed / marked down), vs answered badly."""
    name = m["name"] if isinstance(m, dict) else m
    trace("STRICT", f"{task or 'execution'}: {name} failed ({what}) and OTTO_LOCAL_FALLBACK=0 "
                    f"— stopping instead of falling back to Claude")
    _LAST[task or "execution"] = {"model": name + " ⛔ (strict stop)", "fell_back": False,
                                  "strict_stop": True, "unreached": unreached}
    _bump(task or "execution", fell_back=False, strict=True)
    raise LocalFallbackDisabled(m, what, task=task)


def _cli_catalog():
    """The models Claude Code's own login offers, read from the catalog it caches on disk.
    Returns `(models, fetched_at_epoch)`, `([], None)` when there is no readable cache."""
    try:
        files = [os.path.join(CLI_CATALOG_DIR, f) for f in os.listdir(CLI_CATALOG_DIR)
                 if f.endswith(".json")]
        path = max(files, key=os.path.getmtime)
        key = (path, os.path.getmtime(path))
        hit = _cli_cat_memo.get("v")   # one slot, replaced whole: server.py is threaded
        if hit and hit[0] == key:
            return hit[1]
        with open(path) as f:
            data = json.load(f)
        rows = ((data.get("catalog") or {}).get("config") or {}).get("models") or []
        models = [{"id": m["id"], "name": m["id"], "display": m.get("name") or "",
                   "section": m.get("section") or ""}
                  for m in rows if isinstance(m, dict) and str(m.get("id", "")).startswith("claude-")]
        out = (models, (data.get("fetchedAt") or 0) / 1000 or None)
        _cli_cat_memo["v"] = (key, out)
        return out
    except (OSError, ValueError, TypeError, AttributeError):
        return [], None


def _tier_ids():
    """Tier label -> model id: the CLI catalog's first MAIN entry per family, else `_KNOWN_CLAUDE`."""
    ids = dict(_KNOWN_CLAUDE)
    seen = set()
    for m in _cli_catalog()[0]:
        tier = "-".join(m["id"].split("-")[:2])
        if tier in ids and tier not in seen and m.get("section") == "main":
            ids[tier] = m["id"]
            seen.add(tier)
    return ids


def claude_catalog(timeout=15):
    """The Claude models that can be added, and WHERE the list came from — the Admin
    "discover" flow's source, and what builds the default pool on a fresh install.

    Sources in order: the Anthropic models API (needs ANTHROPIC_API_KEY), then the catalog
    Claude Code caches for its own login (`source: cli` — the `claude -p` install's live list),
    then `_KNOWN_CLAUDE` with `detail` naming why. A stale built-in list read as a live one is
    the worse failure, so `source` always says which it is.

    An API/CLI entry is named by its own id; a fallback entry keeps its TIER label (claude-sonnet),
    because `_normalize` re-pins those ids on upgrade and a literal id would freeze the bump."""
    detail = ""
    key = config.secret("ANTHROPIC_API_KEY")
    if key:
        try:
            req = urllib.request.Request(
                "https://api.anthropic.com/v1/models",
                headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read())
            models = [{"id": m["id"], "name": m["id"], "display": m.get("display_name") or ""}
                      for m in (data.get("data") or []) if m.get("id")]
            if models:
                return {"ok": True, "source": "api", "models": models, "detail": ""}
            detail = "the Anthropic API returned no models"
        except Exception as e:  # noqa: BLE001 - an unreachable API is operator-facing text
            detail = str(e)[:180]
    cli, fetched = _cli_catalog()
    if cli:
        age = f"fetched {time.strftime('%Y-%m-%d %H:%M', time.localtime(fetched))}" if fetched else ""
        note = "; ".join(x for x in (age, detail and f"Anthropic API failed: {detail}") if x)
        return {"ok": True, "source": "cli", "models": cli, "detail": note}
    if not key:
        detail = ("no ANTHROPIC_API_KEY set and no Claude Code model catalog cached at "
                  f"{CLI_CATALOG_DIR} — run claude once to populate it")
    return {"ok": True, "source": "known", "detail": detail,
            "models": [{"id": mid, "name": n, "display": ""} for n, mid in _KNOWN_CLAUDE]}


def _discover_claude():
    """The default pool's Claude entries: the live API list if there is one, else the known list."""
    return [{"name": m["name"], "provider": "claude", "model": m["id"]}
            for m in claude_catalog()["models"]]


def _default_cfg():
    pool = _discover_claude()
    default = next((m["name"] for m in pool if "sonnet" in m["model"]), pool[0]["name"])
    return {"pool": pool, "assign": {t: default for t in TASKS}}


# --- endpoints --------------------------------------------------------------------------
# One OpenAI-compatible server usually serves MANY models, but every pool entry used to carry
# its own base_url + api_key_env — so adding a second model from the same server meant pasting
# the URL and the key again, and rotating the key meant editing every entry. An endpoint holds
# those fields ONCE and a pool entry references it by name (`endpoint`).
#
# Consumers (gateway._chat, embed, test_model, local_runtime, doctor) all read base_url /
# api_key_env off the pool ENTRY, so load() HYDRATES those fields from the referenced endpoint
# and save() strips them back out. That keeps data/models.json normalized — editing the
# endpoint moves every model on it — without touching a single reader.
_EP_FIELDS = ("base_url", "api_key_env", "headers")

# An endpoint's KIND is what the model behind it is — a weak model on a box we run (`local`),
# or a frontier model behind a vendor's API (`hosted`). It is a stored fact the operator can set,
# NOT derived from `provider`: `provider` says how the request travels (OpenAI-compatible HTTP
# vs `claude -p`) and every model on any such endpoint used to be classed local by that alone.
# `guess_kind` is only the default for an endpoint that never stated one — well-known vendor
# hosts and nothing else, so a proxy or a home server can never be guessed hosted.
KINDS = ("local", "hosted")
HOSTED_HOSTS = ("api.openai.com", "openrouter.ai", "api.together.xyz", "api.groq.com",
                "api.mistral.ai", "api.deepseek.com", "api.x.ai", "api.fireworks.ai",
                "api.perplexity.ai", "generativelanguage.googleapis.com", "api.cohere.com",
                "api.cerebras.ai", "api.sambanova.ai", "api.moonshot.ai")


def guess_kind(base_url):
    """`hosted` for a well-known vendor API host, else `local`. PURE. A hint only — the
    stored `kind` on the endpoint is the authority once set."""
    host = (urllib.parse.urlsplit(base_url or "").hostname or "").lower()
    return "hosted" if any(host == h or host.endswith("." + h) for h in HOSTED_HOSTS) else "local"


def model_kind(m):
    """`claude` | `hosted` | `local` for a pool entry. The CLASS question — is this a weak
    model the write latch, the cross-run cap latch and the operator copy were written for?
    Transport questions (which runtime dispatches it) ask `backend_of` below.

    A `codex` entry is `hosted`: it is a frontier model behind a vendor's CLI, so the latches
    written for a weak local model must never exile it — the same reason a frontier model on an
    OpenAI-compatible URL is `hosted` rather than `local`."""
    if not m or backend_of(m) == "claude":
        return "claude"
    if backend_of(m) == "codex" or m.get("kind") == "hosted":
        return "hosted"
    return "local"


# The TRANSPORT question — which runtime dispatches this entry. `model_kind` above answers the
# CLASS question (how good is the model); this one answers where the subprocess goes, and the
# two are deliberately separate: a frontier model behind an OpenAI-compatible URL is `hosted`
# CLASS on the `local` BACKEND.
#
# This exists because the transport used to be a BOOLEAN — `provider != "claude"` read as
# "therefore local", in 34 places across 10 modules. That spelling has no room for a third
# runtime: a Codex entry has no `base_url`, so every one of those sites would have handed it to
# `local_runtime` to POST /chat/completions at nothing (issue #115). One interpreter instead,
# and a guard test keeps site #35 from reintroducing the boolean.
#
# An unknown or missing provider is `local`, which is exactly what the boolean did — a
# hand-edited models.json or an imported profile must not silently change backend.
BACKENDS = ("claude", "local", "codex")


def backend_of(m):
    """`claude` | `local` | `codex` for a pool entry — the ONE place a `provider` string is
    interpreted as a runtime. PURE."""
    p = (m or {}).get("provider")
    return p if p in BACKENDS else "local"


def is_claude(m):
    """Does this entry dispatch to `claude -p`? (`claude_cli.run_json`)"""
    return backend_of(m) == "claude"


def is_local(m):
    """Does this entry dispatch to the local agent runtime? (`local_runtime.run_json`)"""
    return backend_of(m) == "local"


def supports_vision(m):
    """Does this entry take `image_url` parts (#162)? Set by hand in Admin; local runtime only."""
    return is_local(m) and bool((m or {}).get("vision"))


def _norm_headers(h):
    """An endpoint's optional headers as a clean {name: value} dict. Names/values carrying a
    newline are DROPPED, not escaped — a header split is a request-smuggling seam, and the
    value can come from a profile import."""
    out = {}
    for k, v in (h or {}).items():
        k, v = str(k).strip(), str("" if v is None else v).strip()
        if k and "\n" not in k + v and "\r" not in k + v:
            out[k] = v
    return out


def _ep_key(m):
    return ((m.get("base_url") or "").rstrip("/"), m.get("api_key_env") or "")


def _ep_name(base_url, taken):
    """A stable, human-readable name for an endpoint adopted from a legacy entry: its host."""
    base = urllib.parse.urlsplit(base_url).netloc or (base_url or "endpoint")
    name, n = base, 1
    while name in taken:
        n += 1
        name = f"{base}-{n}"
    return name


def _hydrate(cfg):
    """Fill each local pool entry's connection fields from the endpoint it references, and
    ADOPT legacy per-entry connections into the shared list (identical base_url + key join the
    same endpoint). The endpoint is authoritative for base_url/api_key_env — that is the point
    of configuring it once — including its optional extra headers, which a server behind a
    proxy demands of every model on it. An endpoint holds CONNECTION facts only — `max_turns` stays on the
    model, since a budget of turns measures the model's competence and one server happily serves
    a 4B and a frontier one. An entry whose endpoint no longer exists keeps its own fields if it
    still has them, so a profile import or a hand-edited file self-heals instead of breaking."""
    eps = [dict(e) for e in (cfg.get("endpoints") or []) if e.get("name")]
    for e in eps:
        if e.get("kind") not in KINDS:
            e["kind"] = guess_kind(e.get("base_url"))
    by_name = {e["name"]: e for e in eps}
    by_key = {_ep_key(e): e for e in eps}
    for m in cfg.get("pool", []):
        # Everything that is not a Claude tier may reference an endpoint. A CODEX entry usually
        # does not — it talks to OpenAI through the CLI's own auth — but it may, which is how
        # it is pointed at a self-hosted Responses API instead (`codex_config` turns the
        # endpoint into the `-c model_providers.…` override that does it).
        if is_claude(m):
            continue
        ep = by_name.get(m.get("endpoint"))
        if ep is None and m.get("base_url"):
            ep = by_key.get(_ep_key(m))
            if ep is None:
                ep = {"name": _ep_name(m["base_url"], by_name), "base_url": m["base_url"],
                      "api_key_env": m.get("api_key_env", ""),
                      "headers": _norm_headers(m.get("headers")),
                      "kind": m.get("kind") if m.get("kind") in KINDS
                      else guess_kind(m["base_url"])}
                eps.append(ep)
                by_name[ep["name"]] = ep
                by_key[_ep_key(ep)] = ep
            m["endpoint"] = ep["name"]
        if ep is None:
            continue
        m["base_url"] = ep.get("base_url", "")
        m["api_key_env"] = ep.get("api_key_env", "")
        m["headers"] = _norm_headers(ep.get("headers"))
        m["kind"] = ep["kind"]
    cfg["endpoints"] = eps
    return cfg


def _dehydrate(cfg):
    """The inverse of _hydrate, applied on the way to disk: a hydrated copy of the endpoint's
    fields must never be persisted on the entry, or the next endpoint edit would leave stale
    copies behind and the models would keep dialling the old server."""
    cfg = copy.deepcopy(cfg)
    # `dangling` is DERIVED by _normalize from the pool on every load — a persisted copy would
    # go stale the moment the operator re-added the label it names.
    cfg.pop("dangling", None)
    # Endpoints persist as their DEFINITION only — the read side decorates them with the models
    # riding on each (gateway.endpoints), and the Admin tab posts that decorated shape straight
    # back, so a derived `models` list would otherwise be written to disk and go stale.
    cfg["endpoints"] = [{k: (_norm_headers(v) if k == "headers" else v)
                         for k, v in e.items() if k in ("name", "kind") + _EP_FIELDS}
                        for e in (cfg.get("endpoints") or []) if e.get("name")]
    by_name = {e["name"]: e for e in cfg["endpoints"]}
    for m in cfg.get("pool", []):
        ep = by_name.get(m.get("endpoint"))
        if not ep:
            continue                       # legacy or dangling: the entry owns its own fields
        m.pop("base_url", None)
        m.pop("api_key_env", None)
        m.pop("headers", None)
        m.pop("kind", None)
    return cfg


# --- masking a stored credential for the API (issue #27) -------------------------------
# `api_key_env` is SUPPOSED to name an env var, but `api_key()` also accepts a literal key
# pasted into that field, and an endpoint's header values resolve the same way. Both therefore
# hold real credentials on a live install — and GET /api/models handed them to any client. That
# also defeated `file_safety`'s `Read data/models.json` deny: a run with unscoped Bash could
# curl the API for what the deny hides.

MASK = "\u2022" * 4


def mask_value(v):
    """A stored credential rendered for a screen: the shape, never the bytes.

    An env var NAME is configuration, not a secret — it is returned verbatim, or the operator
    could not see which var an endpoint reads (nor fix a typo in it). Only a value that is NOT
    an indirection is masked, keeping the last 4 characters so a rotated key is recognizable."""
    v = str(v or "")
    if not v or config.is_secret_ref(v):
        return v
    return MASK + v[-4:] if len(v) > 4 else MASK


def is_masked(v):
    """True for a value that came back from a client still wearing its mask — i.e. one the
    client was never shown and cannot have edited."""
    return isinstance(v, str) and v.startswith(MASK)


def _mask_entry(d):
    d = dict(d)
    if d.get("api_key_env"):
        d["api_key_env"] = mask_value(d["api_key_env"])
    if d.get("headers"):
        d["headers"] = {k: mask_value(v) for k, v in _norm_headers(d["headers"]).items()}
    return d


def masked(cfg):
    """`cfg` with every literal credential masked — the ONE view the API may serialize. Both
    the endpoint DEFINITIONS and the pool entries `_hydrate` copied them onto are covered."""
    cfg = copy.deepcopy(cfg)
    cfg["pool"] = [_mask_entry(m) for m in cfg.get("pool") or []]
    cfg["endpoints"] = [_mask_entry(e) for e in cfg.get("endpoints") or []]
    return cfg


def unmask(cfg, stored=None):
    """The inverse, applied to a config posted BACK by a client: a masked value means "keep what
    is stored", never "the operator typed four bullets". Without it every Admin save would
    overwrite the key with its own mask and silently 401 the endpoint.

    An endpoint is matched by name, then by base_url — a rename keeps the URL, and the reference
    from the pool is the name, so the old one is gone from the posted list. A masked value with
    no stored match (renamed AND repointed in one save) is unrecoverable: it is dropped rather
    than persisted as a bogus key, and named in the returned list so the caller can say so."""
    cfg = copy.deepcopy(cfg)
    stored = load() if stored is None else stored
    by_name, by_url = {}, {}
    for e in stored.get("endpoints") or []:
        if e.get("name"):
            by_name[e["name"]] = e
        if e.get("base_url"):
            by_url.setdefault(e["base_url"], e)
    pool_by_name = {m.get("name"): m for m in stored.get("pool") or []}
    lost = []

    def _restore(d, prior, label):
        prior = prior or {}
        if is_masked(d.get("api_key_env")):
            if prior.get("api_key_env"):
                d["api_key_env"] = prior["api_key_env"]
            else:
                d["api_key_env"] = ""
                lost.append(label)
        if d.get("headers"):
            prior_h = _norm_headers(prior.get("headers"))
            headers = {}
            for k, v in _norm_headers(d["headers"]).items():
                if is_masked(v):
                    if prior_h.get(k):
                        v = prior_h[k]
                    else:
                        v = ""
                        lost.append(f"{label} header {k}")
                headers[k] = v
            d["headers"] = headers
        return d

    cfg["endpoints"] = [_restore(dict(e),
                                 by_name.get(e.get("name")) or by_url.get(e.get("base_url")),
                                 e.get("name") or e.get("base_url") or "?")
                        for e in cfg.get("endpoints") or []]
    # Pool entries carry their own copies only when legacy/dangling; `_dehydrate` drops the rest.
    cfg["pool"] = [_restore(dict(m), pool_by_name.get(m.get("name")), m.get("name") or "?")
                   for m in cfg.get("pool") or []]
    return cfg, lost


def endpoints(cfg=None):
    """The configured endpoints, each with the pool entries riding on it."""
    cfg = cfg or load()
    used = {}
    for m in cfg.get("pool", []):
        if m.get("endpoint"):
            used.setdefault(m["endpoint"], []).append(m["name"])
    return [{**e, "models": used.get(e["name"], [])} for e in cfg.get("endpoints", [])]


def discover_models(base_url, api_key_env="", timeout=8, headers=None):
    """The MODELS an OpenAI-compatible server serves (GET /models), one entry per model:
    `{id, aliases, context}`. The whole reason an endpoint is configured once — adding its
    second model is a pick from this list, not a re-paste of the URL and key.

    Grouped by `root`, NOT one row per id: vLLM lists a served alias and its canonical repo
    path as separate entries sharing a root (`gemma-e4b` + `leon-se/gemma-4-E4B-it-FP8-Dynamic`),
    so a raw id list showed one 4-model server as 8 near-identical models. Both ids answer, and
    the short served name is the one a human recognizes, so it becomes `id` and the rest ride
    along as `aliases` (the caller needs them to tell that an already-added model IS this one).
    Raises on an unreachable/refusing server — the caller turns that into operator-facing text."""
    hdrs = request_headers({"api_key_env": api_key_env, "headers": headers}, content_json=False)
    req = urllib.request.Request((base_url or "").rstrip("/") + "/models", headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read())
    groups = {}
    for x in (data.get("data") or []):
        mid = str(x.get("id") or "")
        if not mid:
            continue
        g = groups.setdefault(str(x.get("root") or mid), {"ids": set(), "context": None})
        g["ids"].add(mid)
        g["context"] = g["context"] or x.get("max_model_len")
    out = []
    for root, g in groups.items():
        # The served name is any id that ISN'T the canonical path; shortest wins if a server
        # registers several. With no alias at all the canonical path is the only thing to call.
        served = sorted(g["ids"] - {root}, key=lambda s: (len(s), s))
        primary = served[0] if served else root
        out.append({"id": primary, "aliases": sorted(g["ids"] - {primary}),
                    "context": g["context"]})
    return sorted(out, key=lambda e: e["id"])


def _normalize(cfg):
    """Migrations + backfills over a RAW stored config. Split out of `load()` so a
    read-modify-write can apply the same view inside storage's lock (see `_mutate`)."""
    if cfg is None:
        cfg = _default_cfg()
    pool = cfg.get("pool") or _default_cfg()["pool"]
    # Migration: refresh Claude-tier model ids from `_tier_ids()` (CLI catalog, else built-in). A
    # saved pool pins the id it was created with (e.g. "claude-sonnet" -> "claude-sonnet-4-6"),
    # so a model bump in the fallback list wouldn't otherwise reach an existing install — the
    # entry keeps invoking the stale id. Assignments reference the entry by name, so repointing
    # the id in place is safe and propagates every future bump automatically.
    _known = _tier_ids()
    for m in pool:
        if m.get("name") in _known:
            m["model"] = _known[m["name"]]
    cfg["pool"] = pool
    # Backfill any task tier missing from an older saved config (e.g. "memory").
    default = next((m["name"] for m in pool if "sonnet" in m["model"]), pool[0]["name"])
    assign = cfg.setdefault("assign", {})
    for t in TASKS:
        assign.setdefault(t, default)
    # "preview" used to be REPOINTED here whenever it held a non-Claude model, because
    # `claude -p --permission-mode plan` is the only thing that could write a plan and a
    # non-Claude pick was therefore a silent substitution — the store, the API and the Admin
    # radio all naming a model that never wrote one (user-observed: preview pinned to qwen,
    # every plan written by sonnet). The local backend now has plan mode of its own
    # (`plans._local_preview` + `local_runtime.bash_refusal`), so the pick is real and dispatches
    # on TRANSPORT like execution does — see `preview_model_entry`. Nothing to repoint.
    # Per-capability execution overrides (capability name -> pool model name). Empty by
    # default; falls back to the phase-level execution model below.
    cap_exec = cfg.setdefault("cap_exec", {})
    # Per-capability LOCAL execution overrides (issue #42): a deliberately separate map from
    # cap_exec (Claude-only) so the narrow tool-free carve-out never weakens that seam.
    cap_local = cfg.setdefault("cap_local_exec", {})
    pool_names = {m["name"] for m in pool}
    # A pin naming a label that is no longer in the pool is SURFACED, not silently obeyed-then-
    # ignored. `exec_model_entry` falls through such a pin to the phase-level model with no
    # trace, so four caps (observed live, including the stock code-reviewer) ran on the
    # default model while Admin still showed the operator's pick, and
    # `unhealthy_models` could not attribute them to anything.
    #
    # cap_exec keeps the pin: a pool entry is a LABEL, so re-adding it under the same name
    # restores the operator's intent, and dropping it loses a choice they never revoked.
    # cap_local_exec is still pruned — `set_cap_local_exec` refuses Claude models, so a stale
    # entry there can silently become an invalid pin rather than merely an absent one.
    cfg["dangling"] = {
        "cap_exec": {c: m for c, m in cap_exec.items() if m not in pool_names},
        "cap_local_exec": {c: m for c, m in cap_local.items() if m not in pool_names},
    }
    for cap in [c for c, mdl in cap_local.items() if mdl not in pool_names]:
        cap_local.pop(cap)
    return _hydrate(cfg)


def load():
    return _normalize(storage.read_json(_PATH, None))


def save(cfg):
    storage.write_json(_PATH, _dehydrate(cfg))


def _mutate(fn):
    """Serialized read-modify-write of models.json: `fn(cfg)` sees the same hydrated,
    migrated view `load()` returns, INSIDE storage's lock. An unlocked load/modify/save
    pair loses concurrent writes (server.py is threaded) and can persist a torn read as
    the DEFAULT config, silently dropping every endpoint and assignment."""
    out = {}
    def _apply(raw):
        cfg = _normalize(raw)
        fn(cfg)
        out["cfg"] = cfg
        return _dehydrate(cfg)
    storage.mutate_json(_PATH, _apply, default=None)
    return out["cfg"]


def _model_for(task, cfg=None):
    """The pool entry assigned to `task`, or the default-Claude entry if that assignment names
    a label the pool no longer has.

    The fallback used to be `pool[0]`, which live is `claude-opus` — exactly the "first entry
    meant surprise opus" case `_default_claude`'s docstring says was fixed. A dangling phase
    assignment is the same mistake arriving by a different door, so it lands where every other
    fallback does: sonnet."""
    cfg = cfg or load()
    pool = cfg.get("pool") or _default_cfg()["pool"]
    name = cfg.get("assign", {}).get(task)
    m = next((m for m in pool if m["name"] == name), None)
    if m:
        return m
    mid = _default_claude(cfg)
    return next((m for m in pool if m.get("model") == mid), None) or pool[0]


def _default_claude(cfg=None):
    """The Claude model a FALLBACK lands on: the operator's `assign["fallback"]` pick (Admin →
    Fall) if it is a Claude pool entry, else SONNET, then opus, then haiku only if neither is in
    the pool. Volume paths — local-model failures on the cheap tiers, the execution re-dispatch
    when a local server can't do tool calls, and the approval preview.

    Two mistakes bracket this choice. 'First pool entry' meant OPUS by default (user-observed:
    execution set to gemma, every run silently billed as opus). Correcting that to CHEAPEST
    overshot: haiku became the silent answer everywhere a local model couldn't serve, including
    the plan preview — the one phase with no verify ladder above it to escalate a weak result,
    where the output is what a human reads and approves. Sonnet is the tier that is neither
    surprise-expensive nor quietly too weak, and an operator who wants either end can assign it
    explicitly per phase."""
    cfg = cfg or load()
    claude = [m for m in cfg.get("pool", []) if is_claude(m)]
    # The operator's pick (Admin → Fall) wins; a dangling or non-Claude one is ignored.
    picked = (cfg.get("assign") or {}).get("fallback")
    m = next((m for m in claude if m["name"] == picked), None)
    if m:
        return m["model"]
    for tier in ("sonnet", "opus", "haiku"):
        m = next((m for m in claude if tier in m["model"]), None)
        if m:
            return m["model"]
    return claude[0]["model"] if claude else config.ROUTER_MODEL


def _claude_model(name, cfg):
    """Pool entry for `name`, but only if it's a Claude model (execution must drive
    `claude -p`). Returns None otherwise."""
    m = next((m for m in cfg.get("pool", []) if m["name"] == name), None)
    return m if m and is_claude(m) else None


def exec_model_id(cap_name=None):
    """CLAUDE model id for capability execution on the `claude -p` backend.

    With cap_name, a per-capability override (set in the Admin tab, persisted under
    cap_exec) wins — letting cheap capabilities run on a cheaper Claude tier while
    high-stakes ones stay on Opus. A LOCAL override/assignment is not an error, it just
    doesn't resolve here (this function feeds the Claude dispatch + the escalation/
    downshift fallbacks): it falls through to the phase model, then the default Claude.
    Backend CHOICE is exec_model_entry's job."""
    cfg = load()
    if cap_name:
        ovr = (cfg.get("cap_exec") or {}).get(cap_name)
        m = _claude_model(ovr, cfg) if ovr else None
        if m:
            return m["model"]
    m = _model_for("execution", cfg)
    return m["model"] if is_claude(m) else _default_claude(cfg)


def preview_model_id(cfg=None):
    """CLAUDE model id for the plan-first approval preview (`plans.plan_preview`).

    An explicit tier, so "which model writes the plan I approve" is a setting rather than a
    consequence of the execution assignment. This is the CLAUDE-dispatch half only: a non-Claude
    assignment does not resolve here and falls back to `_default_claude`, exactly as
    `exec_model_id` does. Backend CHOICE is `preview_model_entry`'s job."""
    cfg = cfg or load()
    m = _model_for("preview", cfg)
    return m["model"] if is_claude(m) else _default_claude(cfg)


def preview_model_entry(cfg=None):
    """The FULL pool entry for the approval preview — the backend dispatch source, same TRANSPORT
    question `exec_model_entry` answers, and now the same THREE answers: `claude` →
    `claude -p --permission-mode plan`, `local` → `plans._local_preview` over Otto's own tool
    loop, `codex` → `plans._codex_preview` under `-c sandbox_mode="read-only"`.

    The preview is the one phase with no verify rung above it — it runs once and its output is
    what a human approves — so an operator pointing it at a local model is opting into that. The
    tier stays a deliberate, separate setting for exactly that reason."""
    return _model_for("preview", cfg or load())


def memory_gc_model_id(cfg=None):
    """CLAUDE model id for the memory GC's LIVE verification turn (`memory._gc_verify_live`).

    That turn is a real `claude -p` pass with read-only tools, so a LOCAL assignment on this
    tier cannot serve it and degrades to `_default_claude` — same shape as `preview_model_id`.
    The tier's local-capable half is the batch classifier, which goes through `complete()`."""
    cfg = cfg or load()
    m = _model_for("memory_gc", cfg)
    return m["model"] if is_claude(m) else _default_claude(cfg)


def exec_model_entry(cap_name=None, cfg=None):
    """The FULL pool entry resolved for capability execution. This is the backend dispatch
    source — a TRANSPORT question: provider "claude" → `claude -p` (claude_cli.run_json),
    anything else → Otto's own agent runtime over OpenAI-compatible HTTP
    (local_runtime.run_json), whether the endpoint is a laptop vLLM or a vendor API. What KIND
    of model it is (`model_kind`) is a separate, stored fact. Per-cap cap_exec override wins
    over the phase-level execution assignment."""
    cfg = cfg or load()
    if cap_name:
        ovr = (cfg.get("cap_exec") or {}).get(cap_name)
        m = next((m for m in cfg.get("pool", []) if m["name"] == ovr), None) if ovr else None
        if m:
            return m
    return _model_for("execution", cfg)


def resolve_model(name, cfg=None):
    """Pool entry for an arbitrary model name, or None if unknown. Used for a per-run
    execution override (the chat model picker) that bypasses cap_exec/phase assignment
    entirely for that one run — never persisted, never touches data/models.json."""
    if not name:
        return None
    cfg = cfg or load()
    return next((m for m in cfg.get("pool", []) if m["name"] == name), None)


# Retired pool entries whose rows are still in the audit trail. A pool entry is the operator's
# LABEL for a model; deleting the entry loses the mapping, so the id has to be recorded here or
# every historical row under that label stops joining. Add an entry when you delete a pool one.
# Nothing goes in here on a guess: an unresolvable label passes through unchanged (see model_id),
# which leaves the row honest instead of attributing it to a model that may not have served it.
_RETIRED_MODEL_IDS = {}


def model_id(name, cfg=None):
    """The CANONICAL model id for a pool-entry label — `claude-sonnet` -> `claude-sonnet-5`.

    A pool entry has two names: `name` (the operator's label, freely editable) and `model` (the
    id the server actually serves). The Claude paths recorded the id and every local path
    recorded the LABEL, so `model` and `verdict_model` in the audit trail held two namespaces for
    one model and `scorecard` could not join them: 43 of 58 attributed verdicts said
    `claude-sonnet` while every execution row for the same model said `claude-sonnet-5`, which is
    exactly the split `verdict_model` exists to make possible. This is the ONE resolver; `_audit`
    applies it so no writer can reintroduce the second namespace.

    Two labels can point at one id (the same weights on two endpoints) and they deliberately
    collapse here — for model QUALITY they are the same model, and WHICH endpoint served it is
    per-entry state that lives in `record_health`/`fallback_from`. A label matching one entry's
    `name` and another's `model` resolves by `name`, the namespace the ambiguity came from.

    Fails OPEN: an unknown label (a retired entry, a hand-edited row) returns unchanged rather
    than None, so normalizing can never erase what actually ran."""
    if not name or not isinstance(name, str):
        return name
    cfg = cfg or load()
    m = next((m for m in cfg.get("pool", []) if m.get("name") == name), None)
    if m and m.get("model"):
        return m["model"]
    return _RETIRED_MODEL_IDS.get(name, name)


def set_cap_exec(cap_name, model_name):
    """Set (or clear, when model_name is falsy) a capability's execution-model override.
    Accepts any pool model: a Claude pick runs through `claude -p`, a LOCAL pick runs the
    capability on the local agent runtime (no Claude at all). Returns the updated map."""
    def _apply(cfg):
        overrides = cfg.setdefault("cap_exec", {})
        known = {m["name"] for m in cfg.get("pool", [])}
        if model_name and model_name in known:
            overrides[cap_name] = model_name
        else:
            overrides.pop(cap_name, None)   # clear / "default", or an unknown model
    return _mutate(_apply).get("cap_exec", {})


def _local_model(name, cfg):
    """Pool entry for `name`, but only if it's a usable LOCAL model (OpenAI-compatible with a
    base_url). The mirror of _claude_model, for the tool-free execution carve-out (issue #42)."""
    m = next((m for m in cfg.get("pool", []) if m["name"] == name), None)
    return m if m and is_local(m) and m.get("base_url") else None


def set_cap_local_exec(cap_name, model_name):
    """Set (or clear) a capability's LOCAL execution model (issue #42). The inverse constraint
    of set_cap_exec: only local models are accepted — a Claude pick belongs in cap_exec. The
    override only ever takes effect for a tool-free read capability (engine.run_attempt guards
    eligibility); storing it for any cap is harmless. Returns the updated cap_local_exec map."""
    def _apply(cfg):
        overrides = cfg.setdefault("cap_local_exec", {})
        if model_name and _local_model(model_name, cfg):
            overrides[cap_name] = model_name
        else:
            overrides.pop(cap_name, None)   # clear / "default", or an invalid (non-local) pick
    return _mutate(_apply).get("cap_local_exec", {})


def local_exec_model(cap_name, cfg=None):
    """The LOCAL pool entry assigned as `cap_name`'s execution model, or None (no override,
    invalid entry, or the model is currently marked down after a failure — one timeout per
    LOCAL_SKIP_S, same degraded-mode memo as complete())."""
    cfg = cfg or load()
    name = (cfg.get("cap_local_exec") or {}).get(cap_name)
    m = _local_model(name, cfg) if name else None
    if m and _local_down_until.get(m["name"], 0) > time.time():
        if not config.local_fallback_allowed():
            _strict_stop(None, m, "the model is marked down after an earlier failure "
                                          f"(skipped for {config.LOCAL_SKIP_S:.0f}s)", unreached=True)
        trace("GATEWAY", f"local exec: {m['name']} marked down; using Claude this attempt")
        return None
    return m


def local_execute(cap_name, prompt, system_context=None):
    """One EXECUTION-grade turn on `cap_name`'s assigned local model (issue #42): a real
    completion (not the 300-token _openai_complete cap), for tool-free capabilities only —
    there are no tools to drive, so plain text in/out is the whole job.

    Returns {result, tokens, model} on success, or None whenever the Claude path should run
    instead: no local override configured, the model is marked down, or the call failed
    (unavailability falls back to Claude, consistent with complete()). Raises only
    LocalFallbackDisabled — strict mode (OTTO_LOCAL_FALLBACK=0) turns the marked-down/failed
    cases into a hard stop instead of a silent Claude substitution; "no override configured" is
    never a strict stop (that cap is simply assigned to Claude)."""
    m = local_exec_model(cap_name)
    if not m:
        return None
    trace("GATEWAY", f"execution [{cap_name}] -> {m['name']} (local:{m.get('model', '')})")
    try:
        messages = ([{"role": "system", "content": system_context}] if system_context else [])
        messages.append({"role": "user", "content": prompt})
        data = _chat(m, messages, config.LOCAL_EXEC_MAX_TOKENS, config.LOCAL_EXEC_TIMEOUT_S)
        msg = (data.get("choices") or [{}])[0].get("message") or {}
        text = message_text(msg)
        thinking = text if looks_like_thinking(text) else ("" if text.strip() else reasoning_text(msg))
        if thinking.strip() and (not text.strip() or thinking is text):
            # Reasoning-only turn: nudge once for the bare answer (see _openai_complete) —
            # cheaper than burning a whole verify attempt on "(no output)".
            messages += [{"role": "assistant", "content": thinking[-2000:]},
                         {"role": "user", "content": _NUDGE}]
            data = _chat(m, messages, config.LOCAL_EXEC_MAX_TOKENS, config.LOCAL_EXEC_TIMEOUT_S)
            text = message_text((data.get("choices") or [{}])[0].get("message"))
            if looks_like_thinking(text):
                text = ""
        usage = data.get("usage") or {}
        _LAST["execution"] = {"model": m["name"], "fell_back": False}
        _bump("execution", fell_back=False, health=(m["name"], True))
        return {"result": text, "model": m["name"],
                "tokens": {"input": usage.get("prompt_tokens", 0) or 0,
                           "output": usage.get("completion_tokens", 0) or 0,
                           "cache_read": 0, "cache_write": 0}}
    except Exception as e:  # noqa: BLE001 - any failure -> the caller runs the Claude path
        down_until = time.time() + config.LOCAL_SKIP_S
        _local_down_until[m["name"]] = down_until
        bad = (m["name"], False, f"the tool-free local completion failed: {e}")
        if not config.local_fallback_allowed():
            _bump("execution", fell_back=False, down_model=m["name"], down_until=down_until,
                  health=bad)
            _strict_stop(None, m, f"the tool-free local completion failed: {str(e)[:200]}",
                         unreached=True)
        trace("GATEWAY", f"local exec {m['name']} failed ({e}); this attempt runs on Claude")
        _LAST["execution"] = {"model": m["name"] + " → claude (fallback)", "fell_back": True,
                              "unreached": True}
        _bump("execution", fell_back=True, down_model=m["name"], down_until=down_until, health=bad)
        return None


# Capability tiers, strongest first — the escalation ladder for the verify->retry loop.
_TIER_ORDER = ["opus", "sonnet", "haiku"]


def escalation_model_id(cfg=None):
    """The model to fall back to on the FINAL verify->retry attempt.

    The loop's first attempts use the configured execution model (which may be a
    cheap Claude tier — or, once per-capability local execution lands, a local one
    that already routes through Claude here). The last attempt escalates to the most
    capable Claude model in the pool so a struggling executor gets one strong shot
    before we give up. Falls back to the normal execution model if nothing stronger
    is available."""
    cfg = cfg or load()
    claude = [m for m in cfg.get("pool", []) if is_claude(m)]
    for tier in _TIER_ORDER:
        m = next((m for m in claude if tier in m["model"]), None)
        if m:
            return m["model"]
    return exec_model_id()


def downshift_model_id(cfg=None):
    """The CHEAPEST Claude model in the pool — used when a run crosses its SOFT cost budget, so
    the remaining attempts finish on a cheaper tier. The mirror of escalation_model_id (strongest).
    Falls back to the normal execution model if no known tier is present."""
    cfg = cfg or load()
    claude = [m for m in cfg.get("pool", []) if is_claude(m)]
    for tier in reversed(_TIER_ORDER):   # cheapest first
        m = next((m for m in claude if tier in m["model"]), None)
        if m:
            return m["model"]
    return exec_model_id()


def last(task):
    return _LAST.get(task)


def _bump(task, fell_back, down_model=None, down_until=None, strict=False, health=None):
    """Persist one gateway call outcome to the cross-process stats file (issue #90). The
    counters must survive process boundaries: most complete() calls run inside worker.py
    activities, while /api/health is served by server.py — an in-memory counter would
    under-report to the UI. Best-effort: stats must never fail a call.

    `health` is a (name, ok, detail) triple folded into the SAME mutation as the counters, so
    recording model health costs no extra lock/write per call."""
    def _mut(d):
        if not d.get("tasks"):
            d["since"] = time.time()   # counters are all-time; this is where they start
        t = d.setdefault("tasks", {}).setdefault(task, {"calls": 0, "fallbacks": 0})
        t["calls"] += 1
        if fell_back:
            t["fallbacks"] += 1
        if strict:
            # Strict-mode stops are NOT fallbacks (nothing continued on Claude) — counted apart so
            # /api/health can show "local is failing and being allowed to fail" as its own signal.
            t["strict_stops"] = t.get("strict_stops", 0) + 1
        if down_model:
            d.setdefault("down", {})[down_model] = down_until
        if health:
            _set_health(d, *health)
        return d
    try:
        storage.mutate_json(_STATS_PATH, _mut, default={})
    except OSError:
        pass


def _bump_cost(task, cost):
    """Add one Claude-backed tier call's USD to the cross-process ledger, per task.

    Separate from `_bump` because the two do not fire together: `_bump` books the call once per
    `complete()`, while the cost is only known after the Claude turn returns and a fallback path
    pays it on top of a local call that already counted. Same store, same lock. LOCAL models book
    nothing — self-hosted inference has no per-call price, and inventing one would make the
    ledger disagree with the bill."""
    def _mut(d):
        t = d.setdefault("tasks", {}).setdefault(task, {"calls": 0, "fallbacks": 0})
        t["cost_usd"] = round((t.get("cost_usd") or 0) + cost, 6)
        return d
    try:
        storage.mutate_json(_STATS_PATH, _mut, default={})
    except OSError:
        pass


# --- model health -----------------------------------------------------------------------
# A model that is unreachable, mis-configured or rejecting calls used to be invisible: with
# Claude fallback on, every run still succeeds and the only trace is a fallback percentage
# nobody reads. Health is recorded from REAL outcomes wherever a call runs, and refreshed by
# an on-demand probe when the Admin view asks — the same errors-visible shape as MCP health
# (policy.mcp_health), so it can feed the same Admin-tab warning badge.
_HEALTH_TTL = 900       # a probe result older than this is stale; the Admin view re-probes it
_PROBE_TIMEOUT_S = 4    # socket budget for the page-load refresh (a /models list takes ms)


def _set_health(d, name, ok, detail="", via="run"):
    """Write one model's last-known outcome into the stats dict (caller owns the lock).

    Deliberately LAST-WRITE-WINS rather than sticky-with-decay: an unhealthy mark stays until
    something actually succeeds — a later call, a probe, the Recheck button — exactly like the
    MCP pills, and a success clears it with no separate reset path to forget. That also means a
    model nothing has called since it broke keeps warning, which is the point."""
    if not name:
        return d
    d.setdefault("health", {})[name] = {"ok": bool(ok), "detail": str(detail or "")[:300],
                                        "at": time.time(), "via": via}
    return d


def _probe_would_erase_a_wall(entry):
    """Is this model's last outcome a REAL failure that a page-load probe must not clear?

    `_set_health` is last-write-wins, and the unforced refresh fires for any local entry whose
    last result is older than `_HEALTH_TTL` — regardless of what that result was. So a
    `tools_unsupported`, 401 or 402 wall written by a run at t0 was erased simply by opening
    Admin at t0+16min, while every run still walled.

    The probe cannot see what it is overwriting: it is a `GET /models`, which says nothing
    about tools, quota or auth. A run's verdict is strictly better evidence, so it stands until
    something that could actually disprove it says otherwise — a later real call, or the
    operator's Recheck button (`force=True`), which is the deliberate way to clear one."""
    return (isinstance(entry, dict) and entry.get("ok") is False
            and (entry.get("via") or "run") == "run")


def record_health(name, ok, detail="", via="run"):
    """Standalone health write for the callers that have no counter to bump — the local
    execution runtime (an unreachable/tool-rejecting server) and test_model. Best-effort."""
    if not name:
        return
    try:
        storage.mutate_json(_STATS_PATH, lambda d: _set_health(d, name, ok, detail, via),
                            default={})
    except OSError:
        pass


# --- the per-capability local latch ----------------------------------------------------
# `record_health` answers "can this MODEL serve anything"; this answers the different question
# "can this CAPABILITY do its job on this model". They are not the same and must not share a
# store: a local model that answers every call perfectly is healthy, and still cannot run a cap
# whose work needs tools it was never given.
#
# Why it has to persist ACROSS runs. Within one run the ladder already self-corrects — a write
# cap that fails verification on local re-dispatches the rest of the ladder to Claude (issue
# #172). But nothing remembered that, so the NEXT run paid the identical doomed first attempt.
# Measured over the trail 2026-07-06..2026-08-25: `github-pr-review` failed on qwen3.6 fifteen
# times across separate runs (7/22 local vs 13/13 on Claude), `sre-secretary` went 0-for-9 on
# DeepSeek, and `daily-summary` 0-for-3 — every one of them re-litigated from scratch.
#
# Keyed on (capability, model) because they are different questions: `sre-pm` passes 8/12 on
# qwen3.6 and 5/15 on Qwen 3.6 35b, so latching the cap outright would throw away a pairing
# that works. Threshold and TTL were calibrated against that trail rather than picked: at three
# CONSECUTIVE judged failures it latches every genuine loser while sparing `board-status` and
# `sre-pm`/qwen3.6, whose failures are interleaved with real passes.
#
# A latch is a CIRCUIT BREAKER, not a ban. It expires, and the next run gets one probationary
# local attempt: a pass clears it, a fail re-arms it immediately. Without that half-open state
# the same trail shows what it would cost — `github-pr-review` ends PPFPP, so a permanent latch
# would have refused four attempts that went on to pass.


def _latch_key(cap_name, model_name):
    return f"{cap_name}\u0000{model_name}"


def record_cap_local(cap_name, model_name, passed):
    """One JUDGED local attempt's outcome for this (capability, model). Best-effort.

    Judged verdicts ONLY — the same denominator `scorecard` uses. A harness death or a
    supervisor kill is not evidence about the pairing (nobody read the output), and counting one
    would latch a cap off local because the worker restarted."""
    if not cap_name or not model_name:
        return
    def _mut(d):
        latches = d.setdefault("cap_local", {})
        key = _latch_key(cap_name, model_name)
        e = latches.get(key) or {}
        if passed:
            # A pass clears everything, including a live latch — this is the probation path.
            latches.pop(key, None)
            return d
        fails = int(e.get("fails") or 0) + 1
        now = time.time()
        e.update({"fails": fails, "at": now})
        # Re-arm on the PROBATION failure too, not only the first time. Keying the TTL to the
        # original latch instead would make the breaker one-shot: it expires, the probationary
        # attempt fails, and because `latched_at` was already set the latch stays expired
        # forever — every later run paying the doomed attempt again, which is the exact bug
        # this store exists to end. A live latch is never extended, so a burst of failures
        # inside one window cannot push the re-test out.
        if (fails >= max(1, config.setting("cap_local_latch_fails"))
                and not _latched_at(e, now)):
            e["latched_at"] = now
        latches[key] = e
        return d
    try:
        storage.mutate_json(_STATS_PATH, _mut, default={})
    except OSError:
        pass


def _latched_at(entry, now):
    """Is this entry's latch still live? Shared by the reader and the writer so "latched" means
    one thing — the writer's re-arm test and the run path's refusal cannot drift apart."""
    at = entry.get("latched_at")
    if not at:
        return False
    ttl = config.setting("cap_local_latch_ttl_s")
    return True if ttl <= 0 else (now - at) < ttl


def cap_local_latched(cap_name, model_name, now=None):
    """Is this (capability, model) currently latched off the local backend?

    False once the TTL has expired — that expiry IS the probation window, and the run it lets
    through re-arms the latch on a fail because `fails` was never reset. `now` is injectable so
    the TTL can be tested without sleeping."""
    if not cap_name or not model_name:
        return False
    latches = storage.read_json(_STATS_PATH, {}).get("cap_local")
    e = (latches or {}).get(_latch_key(cap_name, model_name))
    if not isinstance(e, dict):
        return False
    return _latched_at(e, now if now is not None else time.time())


def cap_local_latches(now=None):
    """{(cap, model): {fails, latched_at, expired}} for the Admin surface. Read-only."""
    latches = storage.read_json(_STATS_PATH, {}).get("cap_local") or {}
    now = now if now is not None else time.time()
    out = {}
    for key, e in latches.items():
        if not isinstance(e, dict) or "\u0000" not in key:
            continue
        cap_name, model_name = key.split("\u0000", 1)
        if e.get("latched_at"):
            out[(cap_name, model_name)] = {
                "fails": e.get("fails"), "latched_at": e.get("latched_at"),
                "expired": not cap_local_latched(cap_name, model_name, now)}
    return out


def clear_cap_local(cap_name=None, model_name=None):
    """Forget a latch (Admin) — the escape hatch for "I fixed the cap / swapped the server, give
    local another chance NOW" rather than waiting out the TTL.

    Three scopes, because the caller rarely knows the model: no cap = forget everything; a cap
    with no model = forget that capability's latches on EVERY model (what the Admin button
    sends, since the latch is displayed per-cap); both = forget exactly that pairing."""
    def _mut(d):
        if cap_name is None:
            d.pop("cap_local", None)
            return d
        latches = d.get("cap_local") or {}
        if model_name:
            latches.pop(_latch_key(cap_name, model_name), None)
            return d
        prefix = cap_name + "\u0000"
        for key in [k for k in latches if k.startswith(prefix)]:
            latches.pop(key, None)
        return d
    try:
        storage.mutate_json(_STATS_PATH, _mut, default={})
    except OSError:
        pass


def model_health():
    """{name: {ok, detail, at, via}} — the last known outcome per pool entry, or {} if nothing
    has run or been probed yet. Read-only: never probes, so the run path and the 15s badge poll
    both stay free."""
    data = storage.read_json(_STATS_PATH, {})
    h = data.get("health")
    return h if isinstance(h, dict) else {}


def unhealthy_models(cfg=None):
    """Pool entries whose LAST outcome was a failure — the actionable signal behind the
    Admin-tab warning badge. Cache only (no probing). Scoped to the current pool so a model
    that was removed after it broke stops warning about a config that no longer exists."""
    cfg = cfg or load()
    h = model_health()
    out = []
    for m in cfg.get("pool", []):
        e = h.get(m["name"])
        if isinstance(e, dict) and not e.get("ok", True):
            # WHAT IT IS USED FOR is the actionable half. A phase assignment is the obvious one;
            # a per-capability pin is the one that bites hardest and is easiest to forget — a cap
            # with `cap_exec` set to a dead local endpoint runs every attempt against it (observed
            # 2026-08-04: sre-pm pinned to an unreachable local model).
            out.append({"name": m["name"], "provider": m.get("provider"),
                        "model": m.get("model", ""), "detail": e.get("detail") or "",
                        "at": e.get("at"), "via": e.get("via") or "run",
                        "phases": [t for t, n in (cfg.get("assign") or {}).items() if n == m["name"]],
                        "caps": sorted(c for c, n in {**(cfg.get("cap_exec") or {}),
                                                      **(cfg.get("cap_local_exec") or {})}.items()
                                       if n == m["name"])})
    return out


def probe_models(force=False, cfg=None):
    """Refresh model health for the Admin view; returns the full {name: entry} map.

    LOCAL entries are probed whenever their last result is stale — a GET /models is
    milliseconds and needs no inference — EXCEPT when that result is a wall a run observed
    (`_probe_would_erase_a_wall`), which the probe has no evidence to overturn. CLAUDE entries
    are probed ONLY on `force` (the Recheck button): each one is a real `claude -p` turn that costs tokens and seconds, so it
    must never ride on a page load. An un-probed Claude entry still reports health from its
    real calls, which is the signal that matters anyway.

    The un-forced refresh runs CONCURRENTLY on a shorter timeout because it blocks a page load
    and the cost is paid by the DEAD endpoints: measured on the real pool, one unreachable local
    model spent the full 8s socket timeout and served /api/models in 8.8s — serial probes would
    make that N×8s. A forced Recheck keeps the generous timeout (the user asked, and sees the
    button say so)."""
    cfg = cfg or load()
    now = time.time()
    health = model_health()
    due = []
    for m in cfg.get("pool", []):
        entry = health.get(m["name"]) or {}
        stale = (now - (entry.get("at") or 0)) > _HEALTH_TTL
        if not is_local(m):
            if not force:
                continue
        elif force:
            pass                       # Recheck: the operator asked, so nothing is skipped
        elif not stale or _probe_would_erase_a_wall(entry):
            continue
        due.append(m["name"])
    if not due:
        return health
    timeout = None if force else _PROBE_TIMEOUT_S
    if force or len(due) == 1:
        for name in due:
            test_model(name, cfg=cfg, timeout=timeout)   # records health itself
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(due))) as pool:
            # test_model swallows its own failures into a verdict, so nothing here can raise.
            list(pool.map(lambda n: test_model(n, cfg=cfg, timeout=timeout), due))
    return model_health()


def stats():
    """Per-task call/fallback/cost counters plus any local models currently marked down (seconds
    remaining). Feeds /api/health, /api/stats and the Admin badge.

    `overhead_usd` is the total Otto spent JUDGING rather than executing — the figure the audit
    trail cannot hold, because an audit row exists only for an execution attempt."""
    data = storage.read_json(_STATS_PATH, {})
    now = time.time()
    down = {name: int(until - now)
            for name, until in (data.get("down") or {}).items() if until and until > now}
    tasks = data.get("tasks") or {}
    overhead = round(sum((t.get("cost_usd") or 0) for t in tasks.values()), 4)
    return {"tasks": tasks, "down": down, "overhead_usd": overhead,
            "since": data.get("since")}


# Keep it this bare. A version that added "you have no tools" and "nothing before or after" made
# the verify judge pass half-done work 12/12 (regress `verify-fails-a-missing-part`).
_TIER_SYSTEM = "Answer the request."


def _claude_complete(prompt, model):
    """One cheap-tier `claude -p` turn with a BOUNDED timeout, raising on error. The 900s
    default is an execution-attempt budget; a routing/clarify call that stalls (observed: a
    haiku routing call sat ≥180s — likely a rate-limit wait — until Temporal killed the whole
    activity, run web-d8853d79) must die fast enough for complete()'s in-process fallback to
    get its shot INSIDE the activity's 180s window. Raising (instead of returning the error
    dict) also keeps the literal "(timed out)" string out of the tiers' parsers, where it
    would read as a clarifying question / verify critique."""
    # A cheap tier is a pure text judgement — it never calls a tool — but it was still paying
    # the full preamble (every built-in tool, 26 MCP servers, 75 skills, 16 agents, plus the
    # worker cwd's CLAUDE.md) on every call, and there are ~10 of these per run. Stripping them
    # and Claude Code's own prompt takes one call from 45.4k to ~650 tokens. Safe here precisely BECAUSE the call is
    # tool-free: nothing it could invoke has been taken away.
    out = claude_cli.run_json(prompt, model=model, timeout=config.CLAUDE_TIER_TIMEOUT_S,
                              disallowed_tools=config.ALL_BUILTIN_TOOLS,
                              setting_sources="", strict_mcp=True,
                              bare_system=_TIER_SYSTEM)
    if out.get("is_error"):
        raise RuntimeError(f"claude tier call failed: {str(out.get('result'))[:120]}")
    # (text, cost). Returning the cost is the whole point: every judge-side call — verify,
    # supervise, routing, clarify, the plan critique, memory extraction — reported nothing, so
    # the audit total and the scorecard's average were EXECUTION-only and a run that spent
    # three judged rungs looked exactly as cheap as one that passed first time.
    u = out.get("usage") or {}
    tokens = sum(u.get(k, 0) or 0 for k in ("input_tokens", "output_tokens",
                                            "cache_read_input_tokens", "cache_creation_input_tokens"))
    _count_out(u.get("output_tokens"))
    return (out.get("result", "") or ""), (out.get("total_cost_usd", 0) or 0), tokens


def _claude_tier(task, prompt, model):
    """`_claude_complete` with its cost booked against `task`. Every Claude-backed tier call
    goes through here — a bare `_claude_complete` is spend that never reaches the ledger."""
    text, cost, tokens = _claude_complete(prompt, model)
    if cost:
        _bump_cost(task, cost)
    acc = _CALL.get()
    if acc is not None:
        acc["cost"] += cost
        acc["tokens"] += tokens
        acc["model"] = model
    return text


# The tier call in flight on this context (its cost/tokens/model accumulate here), and the ledger
# row still waiting for its caller's `decided()`. ContextVars, like `ui._WID`: activities share
# the worker's threads and loop, so a global would hand one run's row to another's decision.
_CALL = contextvars.ContextVar("otto_tier_call", default=None)
_PENDING = contextvars.ContextVar("otto_tier_row", default=None)


def _count_out(n):
    """Book generated tokens on the tier call in flight (bench's tokens/s). No-op outside one."""
    acc = _CALL.get()
    if acc is not None and n:
        acc["out_tokens"] += int(n)


def _ledgered(task, fn):
    """Run one tier call and write its `ledger` row — ok or raised. Never the prompt or reply."""
    acc = {"cost": 0, "tokens": 0, "model": None, "local": None, "out_tokens": 0}
    token = _CALL.set(acc)
    t0 = time.monotonic()
    ok, err = True, None
    try:
        return fn(acc)
    except BaseException as e:
        # The type only: a tier error embeds the reply's tail, which this table must never hold.
        ok, err = False, type(e).__name__
        raise
    finally:
        _CALL.reset(token)
        try:
            model = model_id(acc["model"] or acc["local"])
        except Exception:  # noqa: BLE001 - a label is better than no row
            model = acc["model"] or acc["local"]
        row = ledger.record(wid=ui.current_run(), tier=task, model=model,
                            duration_ms=(time.monotonic() - t0) * 1000, cost_usd=acc["cost"],
                            tokens=acc["tokens"], ok=ok, error=err, out_tokens=acc["out_tokens"],
                            fell_back=bool(acc["local"] and acc["model"]))
        _PENDING.set((task, row) if ok else None)


def book_claude(task, model, run):
    """Run a tool-using Claude turn that isn't a `complete()`, booking its cost as a `task` call."""
    def fn(acc):
        acc["model"] = model
        out = run()
        acc["cost"] = out.get("total_cost_usd") or 0
        u = out.get("usage") or {}
        acc["tokens"] = sum(int(u.get(k) or 0) for k in (
            "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        _count_out(u.get("output_tokens"))
        if acc["cost"]:
            _bump_cost(task, acc["cost"])
        return out
    return _ledgered(task, fn)


def decided(task, value):
    """Attach the caller's PARSED outcome (a cap name, PASS/FAIL, WRITE/READ) to the ledger row of
    its last `complete(task, …)` on this context. A no-op when nothing is pending for `task`, so a
    test double standing in for `complete` needs no change."""
    pending = _PENDING.get()
    if pending and pending[0] == task:
        _PENDING.set(None)
        ledger.decide(pending[1], value)


def complete(task, prompt):
    """Run a SIMPLE task (routing/clarify) on its assigned model; return text."""
    return _ledgered(task, lambda acc: _complete(task, prompt, acc))


def _complete(task, prompt, acc):
    m = _model_for(task)
    if is_local(m):
        acc["local"] = m["name"]
    # Degraded-mode memo: a local model that just failed is skipped for LOCAL_SKIP_S —
    # straight to the Claude fallback — so a dead endpoint costs one timeout, not one per call.
    if is_local(m) and _local_down_until.get(m["name"], 0) > time.time():
        if not config.local_fallback_allowed(task):
            _strict_stop(task, m, "the model is marked down after an earlier failure "
                                          f"(skipped for {config.LOCAL_SKIP_S:.0f}s)", unreached=True)
        trace("GATEWAY", f"{task}: {m['name']} marked down; going straight to Claude")
        _LAST[task] = {"model": m["name"] + " → claude (down, skipped)", "fell_back": True,
                       "unreached": True}
        _bump(task, fell_back=True)
        return _claude_tier(task, prompt, _default_claude())
    trace("GATEWAY", f"{task} -> {m['name']} ({m.get('provider')}:{m.get('model','')})")
    try:
        if not is_local(m):
            text = _claude_tier(task, prompt, m["model"] if is_claude(m) else _default_claude())
        else:
            text = _openai_complete(m, prompt)
            if not text.strip():
                # The local model produced nothing usable (reasoning-only even after the
                # nudge). An empty reply is NOT an answer: the write-intent classifier
                # defaults it to WRITE (observed: read caps gating on every run), clarify
                # treats it as "clear", verify as FAIL. Fall back to Claude for a REAL
                # verdict — but don't mark the model down: the endpoint is healthy, the
                # answer just flopped, and a down-mark would exile it for LOCAL_SKIP_S.
                if not config.local_fallback_allowed(task):
                    _strict_stop(task, m, "the model returned no usable answer "
                                                  "(reasoning-only even after the nudge)")
                trace("GATEWAY", f"{m['name']} gave no usable answer; falling back to Claude")
                _LAST[task] = {"model": m["name"] + " → claude (empty reply)", "fell_back": True}
                # Health, like the down-mark, stays CLEAN here: the endpoint answered, so it is
                # reachable and correctly configured — flagging it would point the operator at
                # an infrastructure problem that isn't there.
                _bump(task, fell_back=True, health=(m["name"], True))
                return _claude_tier(task, prompt, _default_claude())
        _LAST[task] = {"model": m["name"], "fell_back": False}
        _bump(task, fell_back=False, health=(m["name"], True))
        return text or ""
    except LocalFallbackDisabled:
        # The empty-reply strict stop above is raised INSIDE this try — never let the generic
        # handler below turn it back into the Claude fallback it exists to prevent.
        raise
    except Exception as e:  # noqa: BLE001 - any failure -> graceful fallback to Claude
        down_model = down_until = None
        if is_local(m):
            down_until = time.time() + config.LOCAL_SKIP_S
            _local_down_until[m["name"]] = down_until
            down_model = m["name"]
        # Health is recorded for a failing CLAUDE tier too, unlike the down-mark: the mark is
        # about not re-hitting a dead endpoint (pointless for Claude, which is the fallback),
        # while health is about TELLING somebody. A tier that silently retries Claude-to-Claude
        # on every call is exactly the failure this badge exists to make visible.
        bad = (m["name"], False, f"the {task} call failed: {e}")
        if down_model and not config.local_fallback_allowed(task):
            # `down_model` is set only for a LOCAL entry — a failing CLAUDE tier still retries on
            # the default Claude below (strict mode is about not masking LOCAL failures, and has
            # no opinion on Claude-to-Claude recovery). Mark-down still applies (it's about not
            # re-hitting a dead endpoint), but nothing substitutes for the call.
            _bump(task, fell_back=False, down_model=down_model, down_until=down_until, health=bad)
            _strict_stop(task, m, f"the call failed: {str(e)[:200]}", unreached=True)
        trace("GATEWAY", f"{m['name']} failed ({e}); falling back to Claude")
        _LAST[task] = {"model": m["name"] + " → claude (fallback)", "fell_back": True,
                       "unreached": True}
        _bump(task, fell_back=True, down_model=down_model, down_until=down_until, health=bad)
        return _claude_tier(task, prompt, _default_claude())


def complete_tools(task, prompt, *, tools, cwd=None):
    """`complete`, but the model may READ with `tools` before it answers — the verify judge
    checking a claim against the files it is about. Same tier model, Claude fallback and ledger."""
    return _ledgered(task, lambda acc: _complete_tools(task, prompt, tools, cwd, acc))


def _complete_tools(task, prompt, tools, cwd, acc):
    m = _model_for(task)
    timeout = config.JUDGE_TOOL_TIMEOUT_S
    if is_local(m) and _local_down_until.get(m["name"], 0) <= time.time():
        import local_runtime  # imports gateway at module load
        acc["local"] = m["name"]
        trace("GATEWAY", f"{task} (tools) -> {m['name']}")
        try:
            out = local_runtime.run_json(prompt, allowed_tools=tools, model_entry=m, cwd=cwd,
                                         timeout=timeout)
            text = "" if out.get("is_error") else (out.get("result") or "")
            _count_out((out.get("usage") or {}).get("output_tokens"))
            if text.strip():
                _LAST[task] = {"model": m["name"], "fell_back": False}
                _bump(task, fell_back=False, health=(m["name"], True))
                return text
            reason, unreached = f"no usable answer: {str(out.get('result'))[:120]}", False
        except LocalFallbackDisabled:
            raise
        except Exception as e:  # noqa: BLE001 - any failure -> the Claude fallback below
            reason, unreached = str(e)[:200], True
        if not config.local_fallback_allowed(task):
            _strict_stop(task, m, reason, unreached=unreached)
        trace("GATEWAY", f"{task} (tools): {m['name']} failed ({reason}); falling back to Claude")
        _LAST[task] = {"model": m["name"] + " → claude (fallback)", "fell_back": True,
                       "unreached": unreached}
        _bump(task, fell_back=True)
        model = _default_claude()
    else:
        model = m["model"] if is_claude(m) else _default_claude()
        # a local entry lands here only while marked down: it was never asked
        _LAST[task] = {"model": model, "fell_back": not is_claude(m), "unreached": is_local(m)}
    out = claude_cli.run_json(prompt, allowed_tools=tools, model=model, timeout=timeout, cwd=cwd,
                              disallowed_tools=[t for t in config.ALL_BUILTIN_TOOLS
                                                if t not in tools],
                              setting_sources="", strict_mcp=True)
    if out.get("is_error"):
        raise RuntimeError(f"claude tier call failed: {str(out.get('result'))[:120]}")
    cost = out.get("total_cost_usd", 0) or 0
    if cost:
        _bump_cost(task, cost)
    u = out.get("usage") or {}
    acc["cost"] += cost
    acc["tokens"] += sum(u.get(k, 0) or 0 for k in ("input_tokens", "output_tokens",
                                                    "cache_read_input_tokens",
                                                    "cache_creation_input_tokens"))
    _count_out(u.get("output_tokens"))
    acc["model"] = model
    return out.get("result", "") or ""


def plan_complete(prompt):
    """The STRONG planner call for plan-then-execute mode (engine.plan_steps). Pinned to the
    strongest Claude in the pool regardless of the 'plan' tier's configured model: that tier is
    local-eligible and drives the cheap swarm-decompose decision, but the whole premise of
    plan-then-execute is that a CAPABLE model writes the atomic-step plan a weak local executor
    then follows. Distinct from complete('plan', …) on purpose. Raises on Claude failure (the
    caller degrades to no-plan / single-turn execution)."""
    text = _ledgered("plan_strong",
                     lambda acc: _claude_tier("plan_strong", prompt, escalation_model_id()))
    _LAST["plan_strong"] = {"model": escalation_model_id(), "fell_back": False}
    return text or ""


def codex_config(m, cfg=None):
    """The `-c key=value` overrides that point `codex exec` at this entry's model, as a dict
    for `codex_cli.build_cmd`.

    With no endpoint this is just the model id: the CLI authenticates to OpenAI itself
    (`codex login`), which is what keeps this backend inside the "never require an API key"
    rule. WITH one, the same endpoint record that serves a local entry is translated into a
    custom provider — so an operator configures a host once and both backends can use it.

    `wire_api` is always "responses": codex-cli 0.155.0 removed `wire_api = "chat"`, so a
    `/chat/completions` server cannot serve this backend at all (which is why it is a third
    runtime and not a mode of the local one)."""
    out = {}
    if m.get("model"):
        out["model"] = m["model"]
    base = (m.get("base_url") or "").strip()
    if base:
        name = re.sub(r"[^a-z0-9_]+", "_", (m.get("endpoint") or "otto").lower()).strip("_")
        provider = {"name": m.get("endpoint") or "otto", "base_url": base,
                    "wire_api": "responses"}
        # The key rides as an ENV VAR NAME, never a literal: `codex_env()` passes the operator's
        # environment through, and a literal here would be argv — visible in `ps` to every
        # process on the box, and copied into the transcript's meta line.
        #
        # `api_key()` exists because operators DO paste literals into that field, and on the
        # local path that works. Here it cannot, so the endpoint goes out with no credential and
        # the run dies on a 401 — a wall, a re-dispatch to Claude, and nothing anywhere saying
        # why. Said out loud instead; `doctor.check_codex` reports the same thing before a run
        # ever pays for it.
        key = (m.get("api_key_env") or "").strip()
        if key.isidentifier():
            provider["env_key"] = key
        elif key:
            trace("GATEWAY", f"{m.get('name')}: this endpoint's api_key holds a literal key, "
                             f"which the Codex backend cannot carry — set it as an env var and "
                             f"name the variable here, or the endpoint will refuse the run")
        out[f"model_providers.{name}"] = provider
        out["model_provider"] = name
    return out


def api_key(m):
    """The bearer key for a local model entry. `api_key_env` names an ENV VAR, but users
    paste the literal key into that field often enough (observed: a vllm_… key stored
    verbatim, silently 401-ing every call) that we accept both: env var value when the
    var exists, else the field's own value as the key.
      config.secret puts the OTTO_SECRET_COMMAND helper between those two, so an endpoint key
    can stay in the password manager instead of being pasted into data/models.json. It only
    consults the helper for something SHAPED like a var name, so a pasted literal is never
    handed to the helper's argv."""
    ref = m.get("api_key_env") or ""
    return config.secret(ref) or ref


def request_headers(m, content_json=True):
    """EVERY header a call to this model's endpoint must carry: JSON content type, the bearer
    key, and the endpoint's own optional headers. The ONE implementation — a call site that
    builds its own dict silently drops the extra headers, and a vLLM behind a proxy that
    requires them answers 401/404 on that path only.

    Values resolve exactly like `api_key` (env var > OTTO_SECRET_COMMAND > the literal), so a
    header carrying a credential stays out of data/models.json. The endpoint's headers are
    applied LAST and win: an operator who typed `Authorization: …` meant that one."""
    headers = {"Content-Type": "application/json"} if content_json else {}
    if m.get("api_key_env"):
        headers["Authorization"] = "Bearer " + api_key(m)
    for k, v in _norm_headers(m.get("headers")).items():
        headers[k] = config.secret(v) or v
    return headers


# --- per-model parameter dialects (issue #10) ------------------------------------------
# A pool entry may carry `quirks: [...]` — the parameter dialect its endpoint speaks. Otto's
# bodies have always sent `max_tokens` and `temperature: 0`; OpenAI's newer models reject both
# (see error_classifier's QUIRK_* notes), and every one of Otto's four body-building sites had
# the names hardcoded, so an OpenAI endpoint 400'd on the first call from any of them.
#
# The quirk is LEARNED from the server's own 400 rather than set by hand: the operator would
# otherwise have to know the flag exists, and the reported model ("chatgpt 6 astra") is not a
# name any lookup table here could have anticipated. `quirks` on the entry is the override for
# an operator who does know — it is merged with, never replaced by, what the endpoint teaches.
#
# Learned quirks are memoised per (endpoint, model) AND persisted onto the entry, because the
# alternative is re-paying a wasted round trip on the first call of every worker lifetime, and
# because a fact discovered about a model belongs where the operator can see it (Admin → LLM
# models writes the same file).
#
# Which models actually work, and the one thing this mechanism CANNOT fix (the newest
# OpenAI generation refuses function tools on /chat/completions outright):
# docs/openai-models.md, refreshed by probe_endpoint.py.
_LEARNED_QUIRKS = {}


def _quirk_key(m):
    return ((m.get("base_url") or "").rstrip("/"), m.get("model") or "")


def quirks(m):
    """Every parameter quirk known for this entry: the operator's own list plus everything an
    endpoint has taught us. A set, so callers test membership and never index."""
    known = set(error_classifier.QUIRKS)
    return ((set(m.get("quirks") or []) | _LEARNED_QUIRKS.get(_quirk_key(m), set()))
            & known)


def token_key(m):
    """The name THIS model's endpoint wants its output-token budget under. The one reader —
    `local_runtime`'s overflow recovery halves that budget in place, and reading a hardcoded
    `max_tokens` off a body that carries `max_completion_tokens` would both lose the halving
    and re-add the rejected parameter."""
    return (error_classifier.QUIRK_MAX_COMPLETION_TOKENS
            if error_classifier.QUIRK_MAX_COMPLETION_TOKENS in quirks(m) else "max_tokens")


def chat_body(m, messages, max_tokens, **extra):
    """The /chat/completions body for this model, in its endpoint's dialect. THE ONE builder —
    `_chat`, the local runtime's per-turn body and doctor's tool-call probe all go through it,
    or a dialect learned on one path leaves the others 400-ing.

    `extra` keys whose value is None are dropped, so a caller can pass an optional parameter
    unconditionally (`tools=tools or None`) instead of building the dict conditionally."""
    q = quirks(m)
    body = {"model": m["model"], "messages": messages}
    # temperature 0 is Otto's determinism setting, not a requirement — a model that only
    # accepts its default gets no temperature at all rather than a rejected one.
    if error_classifier.QUIRK_DEFAULT_TEMPERATURE not in q:
        body["temperature"] = 0
    if max_tokens is not None:
        body[token_key(m)] = max_tokens
    body.update({k: v for k, v in extra.items() if v is not None})
    # Dropped, never downgraded to a literal: gpt-6-astra rejects the `'none'` its own error
    # message recommends. Two quirks because there are two facts — a model that has no such
    # parameter at all (gpt-4o: "Unrecognized request argument") loses it always, while one that
    # refuses it only ALONGSIDE tools (gpt-5.5) keeps the operator's effort on tool-free calls,
    # rather than being downgraded endpoint-wide to the cheapest reasoning it has.
    if error_classifier.QUIRK_TOOL_REASONING_NONE in q and body.get("tools"):
        # Third fact, third handling: this endpoint applies an effort of its own unless told
        # otherwise, so the field must be SET, not dropped. Checked first — a model that has
        # learned this one may also carry the drop quirk from the round that tried dropping.
        body["reasoning_effort"] = "none"
    elif (error_classifier.QUIRK_NO_REASONING_EFFORT in q
            or (error_classifier.QUIRK_NO_TOOL_REASONING in q and body.get("tools"))):
        body.pop("reasoning_effort", None)
    return body


def effective_effort(m, effort, tools=None):
    """The `reasoning_effort` this endpoint will ACTUALLY be sent — which is not always the one
    the operator picked, and used to be the difference nothing reported.

    gpt-5.6-terra refuses tools alongside any effort, so `QUIRK_TOOL_REASONING_NONE` pins
    "none" on every tool-carrying turn: an operator who chose a reasoning model at `high` gets
    all of its agentic work, the approval plan included, at the model's weakest setting with no
    tell anywhere. Same failure shape as `--effort`'s unvalidated level, which ran at the default
    while every layer reported the pick honoured.

    Built by asking `chat_body` rather than restating its rules, so the two cannot drift."""
    return chat_body(m, [], None, reasoning_effort=effort, tools=tools).get("reasoning_effort")


def adapt_body(body, quirk):
    """Rewrite a body for a quirk the server just named, or None when it changes nothing.

    None is what BOUNDS the retry: a server that keeps returning the same complaint against an
    already-adapted body would otherwise loop until its caller's round budget ran out, and the
    real error would never reach the ladder.

    Which is why every adaptation here must be MONOTONE — each only ever renames or removes,
    never restores what an earlier round took out. A two-directional one cannot be bounded by
    this function at all: `reasoning_effort` first obeyed the server's own advice ("set
    reasoning_effort to 'none'"), which gpt-6-astra then rejects too ("Supported values are:
    'low', 'medium', 'high', and 'xhigh'"), so the body oscillated none -> absent -> none until
    the rounds ran out and the run died reporting a context overflow that never happened."""
    out = dict(body)
    if quirk == error_classifier.QUIRK_MAX_COMPLETION_TOKENS:
        if "max_tokens" in out:
            out[error_classifier.QUIRK_MAX_COMPLETION_TOKENS] = out.pop("max_tokens")
    elif quirk == error_classifier.QUIRK_DEFAULT_TEMPERATURE:
        out.pop("temperature", None)
    elif quirk == error_classifier.QUIRK_TOOL_REASONING_NONE:
        out["reasoning_effort"] = "none"
    elif quirk in (error_classifier.QUIRK_NO_REASONING_EFFORT,
                   error_classifier.QUIRK_NO_TOOL_REASONING):
        out.pop("reasoning_effort", None)
    else:
        return None
    return out if out != body else None


def learn_quirk(m, quirk):
    """Remember that this model's endpoint speaks `quirk`. Best-effort on the persistence half:
    the in-process memo is what makes the current run correct, and a read-only data dir must
    never turn a recovered call into a failed one."""
    if quirk not in error_classifier.QUIRKS:
        return
    if quirk in quirks(m):
        return
    _LEARNED_QUIRKS.setdefault(_quirk_key(m), set()).add(quirk)
    trace("GATEWAY", f"{m.get('name') or m.get('model')}: endpoint wants '{quirk}' — adapting")
    try:
        def _set(cfg):
            for e in cfg.get("pool", []):
                if e.get("name") == m.get("name"):
                    e["quirks"] = sorted(set(e.get("quirks") or []) | {quirk})
        _mutate(_set)
    except Exception:  # noqa: BLE001 - the memo above already fixed this process
        pass


def _chat(m, messages, max_tokens, timeout):
    """One raw /chat/completions call against a local model's endpoint; returns the parsed
    response dict. The single HTTP seam shared by the cheap-tier _openai_complete and the
    execution-grade local_execute (and the one tests patch).

    A 400 naming an unsupported parameter is not surfaced: it is the endpoint declaring its
    dialect, so the body is rewritten and re-sent (bounded — `adapt_body` returns None once it
    has nothing left to change, which ends the loop). Anything else is raised carrying the
    SERVER'S own words: `str(HTTPError)` is the fixed "HTTP Error 400: Bad Request", which is
    exactly how issue #10's real message ("use 'max_completion_tokens' instead") stayed
    invisible on this path."""
    body = chat_body(m, messages, max_tokens)
    url = m["base_url"].rstrip("/") + "/chat/completions"
    for _ in range(len(error_classifier.QUIRKS) + 2):
        req = urllib.request.Request(url, method="POST", headers=request_headers(m),
                                     data=json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read())
            _count_out((data.get("usage") or {}).get("completion_tokens"))
            return data
        except urllib.error.HTTPError as e:
            detail = _http_detail(e)
            adapted = adapt_for(m, e.code, detail, body) or clamp_output(m, detail, body)
            if adapted is None:
                raise RuntimeError(f"HTTP {e.code}: {detail or e.reason}") from None
            body = adapted
    raise RuntimeError("the endpoint rejected every request-parameter dialect we know")


def clamp_output(m, detail, body):
    """The body with its output budget lowered to the ceiling a 400 named, or None. Only ever
    lowers, so a loop re-applying it terminates."""
    cap = error_classifier.output_cap(detail)
    key = token_key(m)
    if cap and int(body.get(key) or 0) > cap:
        return {**body, key: cap}
    return None


def _http_detail(err):
    """The response BODY of a failed request, or ''. Readable exactly once, so every caller
    that wants both the detail and a classification must read it here first."""
    try:
        return err.read().decode("utf-8", errors="replace")[:400]
    except Exception:  # noqa: BLE001
        return ""


def adapt_for(m, status, detail, body):
    """A 400 in, the rewritten body out — or None when this failure is not a dialect mismatch.
    The shared step for every caller that owns its own HTTP loop (`_chat`, the local runtime's
    `_chat_step`, doctor's probe), so a quirk learned on one path is known to all three."""
    v = error_classifier.classify(status, detail)
    if v.action is not error_classifier.Action.adapt:
        return None
    quirk = resolve_quirk(body, v.quirk)
    if quirk is None:
        return None
    adapted = adapt_body(body, quirk)
    if adapted is None:
        return None
    learn_quirk(m, quirk)
    return adapted


def resolve_quirk(body, quirk):
    """Which quirk actually applies to THIS body — the state machine `adapt_body` cannot own,
    because a quirk name alone does not say how far this body has already been adapted.

    `reasoning_effort` + tools is refused by two endpoints with a byte-identical message and
    needs opposite fixes, so the message can never tell them apart: only the body can. One
    strictly advancing sequence, each state entered at most once, which is what keeps the retry
    monotone and bounded:

        has an effort  -> drop it        (gpt-5.5 stops here)
        absent         -> set "none"     (gpt-5.6-terra stops here)
        already "none" -> None -> wall   (gpt-6-astra, which rejects "none" too)

    The last step is the important one: obeying the server's "set reasoning_effort to 'none'"
    advice unconditionally is what made the body oscillate none -> absent -> none until the round
    budget died, reporting a context overflow that never happened (`adapt_body`'s docstring).

    "none" is terminal whichever message refused it: gpt-6-astra answers it with "does not
    support 'none'", which reads as a plain drop and restarted the cycle (#178)."""
    reasoning = (error_classifier.QUIRK_NO_TOOL_REASONING, error_classifier.QUIRK_NO_REASONING_EFFORT)
    if quirk in reasoning and body.get("tools") and body.get("reasoning_effort") == "none":
        return None
    if quirk == error_classifier.QUIRK_NO_TOOL_REASONING and body.get("tools"):
        effort = body.get("reasoning_effort")
        if effort is None:
            return error_classifier.QUIRK_TOOL_REASONING_NONE
        if effort == "none":
            return None
    return quirk


def message_text(msg):
    """The CONTENT of an OpenAI-shaped assistant message, ALWAYS a str (`content: null` is
    legitimate server output and crashed the router when passed through — run web-f73ccc45).
    Deliberately content-ONLY: a reasoning model's think-stream (qwen `reasoning_content`,
    gemma-4/vLLM `reasoning`) is never a usable answer — falling back to it delivered walls
    of meta-commentary as results and fake clarifying questions. reasoning_text() exposes
    the thinking for callers that want to NUDGE the model into answering."""
    if not isinstance(msg, dict):
        return ""
    return str(msg.get("content") or "")


def reasoning_text(msg):
    """A reasoning model's think-stream for this message, or '' — the signal that the model
    thought but never answered (content empty), which callers convert into ONE 'answer now'
    nudge. Field name varies by server: qwen-style `reasoning_content`, gemma-4/vLLM
    `reasoning`."""
    if not isinstance(msg, dict):
        return ""
    return str(msg.get("reasoning_content") or msg.get("reasoning") or "")


_NUDGE = ("Now reply with ONLY your final answer to the original instruction — "
          "no reasoning, no commentary.")


def looks_like_thinking(text):
    """True when assistant CONTENT is actually a leaked think-stream. Some serving stacks
    only split reasoning into its own field sometimes — observed live: gemma-4 on vLLM
    emitting content whose first line is the literal word 'thought' followed by pages of
    deliberation (with the real answer buried at the tail). Deliberately precise — a first
    line of exactly 'thought'/'thinking' or an opening think-tag — so a genuine answer that
    merely starts with 'Thoughtful…' never matches. Also a first line of exactly 'Thinking
    Process:' (qwen4 on litert-lm, observed live, sometimes bolded or as a heading)."""
    t = (text or "").lstrip()
    first = t.split("\n", 1)[0].strip().strip("*#_ ").lower()
    return first in ("thought", "thinking", "thought:", "thinking:",
                     "thinking process", "thinking process:") or \
        t.lower().startswith(("<think>", "<thought>"))


_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def _strip_reasoning(text):
    """Remove a think-stream a server left INLINE in content. Handles a complete
    `<think>…</think>` pair AND the common half-leak where the server ate the opening `<think>`
    into its reasoning field but left a stray closing `</think>` behind (qwen3 on vLLM with no
    reasoning parser) — everything up to that first `</think>` is reasoning. Lives here (not
    only in local_runtime) so the cheap-tier completion path and the verdict parsers can reuse
    it; local_runtime re-exports it."""
    if not text:
        return text
    text = _THINK_RE.sub("", text)
    low = text.lower()
    if "</think>" in low and "<think>" not in low:
        text = text[low.index("</think>") + len("</think>"):]
    return text.strip()


# Unfenced chain-of-thought a server left in `content` because no reasoning parser split it
# out (qwen3.6 on vLLM). looks_like_thinking() only catches a literal 'thought'/'thinking'
# opener or a <think> tag; this catches the FAR commoner case of first-person deliberation with
# NO fence — the tell is repeated self-correction. Report: a 27KB "result" (web-ccbb5378) that
# was pure deliberation ("But wait… I need to reconsider…") with the answer only in the tail.
_DELIBERATION_RE = re.compile(
    r"\b(but wait|wait[,.:]? (?:no|actually)|let me reconsider|i (?:need|have) to reconsider|"
    r"i(?:'ve| have) been overthinking|on second thought|let me (?:re)?(?:think|check|verify)|"
    r"actually[,.:]? (?:no|wait)|hold on[,.:]|hmm[,.:])", re.IGNORECASE)


def _is_reasoning_stream(text):
    """True when `content` is an unfenced think-stream, not a deliverable. Conservative (needs
    ≥2 self-correction markers) so a genuine answer that reflects ONCE never trips it — and even
    a false positive only costs one extra nudge turn (the model is re-asked for the bare answer),
    never a truncated deliverable."""
    return bool(text) and len(_DELIBERATION_RE.findall(text)) >= 2


def _answer_and_thinking(msg):
    """Split a local model's message into (answer, thinking). A fenced think-stream left inline
    in content is STRIPPED, so a verdict/answer that lands after a `</think>` (or a complete
    `<think>…</think>` pair) is returned CLEAN — the failure that scored a genuine verify PASS as
    FAIL and delivered raw reasoning to routing/clarify. When the turn is nothing but reasoning
    — an unfenced deliberation stream, a leaked think opener, or empty content with the thinking
    split into a reasoning field — answer is '' and thinking carries the material for the
    caller's one 'answer now' nudge."""
    raw = message_text(msg)
    answer = _strip_reasoning(raw)
    if answer and not looks_like_thinking(answer) and not _is_reasoning_stream(answer):
        return answer, ""
    # Reasoning-only: prefer the split reasoning field, else the stripped/raw think-stream.
    return "", (reasoning_text(msg) or answer or raw)


def _openai_complete(m, prompt, timeout=None):
    timeout = config.LOCAL_TIMEOUT_S if timeout is None else timeout
    messages = [{"role": "user", "content": prompt}]
    data = _chat(m, messages, config.LOCAL_COMPLETE_MAX_TOKENS, timeout)
    msg = (data.get("choices") or [{}])[0].get("message") or {}
    text, thinking = _answer_and_thinking(msg)
    if thinking and not text:
        # Reasoning-only turn (the cheap-tier twin of the runtime's nudge): the model thought
        # but never surfaced a bare answer — whether split into a reasoning field, fenced, or an
        # unfenced deliberation leak. Feed its own thinking back and ask for the bare answer.
        messages += [{"role": "assistant", "content": thinking[-2000:]},
                     {"role": "user", "content": _NUDGE}]
        data = _chat(m, messages, config.LOCAL_COMPLETE_MAX_TOKENS, timeout)
        text, _ = _answer_and_thinking((data.get("choices") or [{}])[0].get("message") or {})
    return text


def embed(texts, model_name=None):
    """Embed texts via an OpenAI-compatible /embeddings endpoint (issue #67). `model_name` is a
    pool entry. Returns a list of vectors aligned with `texts`, or None when no usable LOCAL
    embedding model is configured or the call fails — the caller (knowledge.py) then falls back
    to keyword matching. Never uses Claude: Claude has no embeddings API, and grounding stays off
    the Claude-only execution path."""
    texts = list(texts or [])
    if not texts or not model_name:
        return None
    cfg = load()
    m = next((x for x in cfg.get("pool", []) if x["name"] == model_name), None)
    if not m or not is_local(m) or not m.get("base_url"):
        return None
    try:
        body = {"model": m["model"], "input": texts}
        req = urllib.request.Request(
            m["base_url"].rstrip("/") + "/embeddings",
            method="POST", headers=request_headers(m), data=json.dumps(body).encode())
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read())
        vecs = [d["embedding"] for d in data.get("data", [])]
        return vecs if len(vecs) == len(texts) else None
    except Exception as e:  # noqa: BLE001 - any failure -> keyword fallback in knowledge.py
        trace("GATEWAY", f"embed via {model_name} failed ({e}); knowledge falls back to keyword match")
        return None


def _probe(m, timeout=None):
    """Reachability verdict `(ok, detail)` for a RESOLVED pool entry. Writes nothing.

    Split from `test_model` so an entry that is NOT in the pool yet can be probed too — the
    Add-model form checks a typed id before it saves (`probe_candidate`), and a candidate has no
    name to record health against.

    For local models we hit GET /models (lists available models) instead of running
    inference - that's instant and avoids a cold model load timing out."""
    def done(ok, detail):
        return (ok, detail)
    try:
        if is_claude(m):
            # Through `_claude_complete`, so the probe inherits the tool-free flags and the
            # CLAUDE_TIER_TIMEOUT_S budget. A bare `run_json` was a full agentic pass with the
            # 900s execution default -- in the request thread serving /api/models, where a
            # stalled tier call would hold the Admin page open for the whole quarter hour.
            try:
                text, cost, _ = _claude_complete("Reply with exactly: OK", m["model"])
            except Exception as e:  # noqa: BLE001 - the probe reports a verdict, never raises
                err = str(e)
                return done(False, err if len(err) <= 300 else err[:300] + " …[clipped]")
            if cost:
                # Judge-side spend is booked by the gateway or it reaches no ledger at all: a
                # probe is a real Claude turn, and a bare `_claude_complete` is invisible spend.
                _bump_cost("probe", cost)
            return done(True, (text or "")[:40] or "no reply from claude -p")
        if backend_of(m) == "codex" and not m.get("base_url"):
            # A Codex entry with no endpoint is the NORMAL shape — `codex exec` reaches OpenAI
            # through the CLI's own login — so the missing-endpoint verdict below is wrong for
            # it. What can be checked is that the CLI runs at all; the model id is the CLI's to
            # reject, and it has no list command to ask first.
            ok, said = codex_cli.available()
            return done(ok, (f"codex exec runnable · {said}" if ok else said) or "codex exec")
        if not m.get("base_url"):
            # A model pointing at an endpoint that no longer exists: name the endpoint, or the
            # operator sees a urlopen error against an empty URL and has nothing to go fix.
            return done(False, f"no endpoint: '{m.get('endpoint') or '(none)'}' is not configured")
        # local: list models (fast, no inference / no model load)
        req = urllib.request.Request(m["base_url"].rstrip("/") + "/models",
                                     headers=request_headers(m, content_json=False))
        with urllib.request.urlopen(req, timeout=timeout or 8) as r:
            data = json.loads(r.read())
        ids = [x.get("id") for x in data.get("data", [])]
        if m["model"] in ids:
            return done(True, f"reachable · {len(ids)} models · '{m['model']}' available")
        return done(False, f"server up but '{m['model']}' not found — pull it or fix the id "
                           f"({len(ids)} available)")
    except Exception as e:  # noqa: BLE001
        # Name the endpoint, never its class: a bare "<urlopen error timed out>" in the Admin
        # banner says nothing about WHICH host to go and start, and "local" is wrong for a
        # vendor API.
        where = (f"cannot reach {m.get('base_url')}: "
                 if is_local(m) and m.get("base_url") else "")
        return done(False, (where + str(e))[:180])


def test_model(name, cfg=None, timeout=None):
    """Check a POOL model is reachable so the UI can show OK / not. Returns {ok, ms, detail}.

    Every outcome is recorded into the model-health store (via="probe"), so this is the single
    probe seam behind both the per-row "test" button and probe_models()'s refresh — a failed
    test lights the Admin-tab badge, and a passing one clears it."""
    cfg = cfg or load()
    m = next((x for x in cfg.get("pool", []) if x["name"] == name), None)
    if not m:
        return {"ok": False, "detail": "unknown model"}
    t0 = time.time()
    ok, detail = _probe(m, timeout)
    record_health(name, ok, detail, via="probe")
    return {"ok": ok, "ms": int((time.time() - t0) * 1000), "detail": detail}


def probe_candidate(entry, cfg=None, timeout=None):
    """Probe an entry the operator is about to ADD. Returns {ok, detail}; stores nothing.

    Adding used to validate shape only — a non-empty name and id — so a typo'd model id saved
    with a green "saved ✓" and sat in the pool with a BLANK health pill: Claude, Codex and
    hosted entries are only probed on demand (each is a real billed call), so nothing
    contradicted it until someone pressed `test`. This is that press, moved to the moment the
    operator can still fix the id.

    Connection fields resolve through the saved endpoints exactly as a stored entry's do, so a
    candidate naming an existing endpoint needs no URL or key of its own — and one carrying its
    own (the form's "+ new endpoint" path, not saved yet) is probed on those."""
    cfg = cfg or load()
    resolved = _hydrate({"pool": [dict(entry or {})],
                         "endpoints": cfg.get("endpoints") or []})["pool"][0]
    ok, detail = _probe(resolved, timeout)
    return {"ok": ok, "detail": detail}
