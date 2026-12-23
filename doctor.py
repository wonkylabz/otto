"""First-run / environment doctor — answers "why is this install less capable than my main one?"

A fresh Otto install degrades SILENTLY: an empty ~/.claude leaves only the stock caps (so
routing lands on the general fallbacks), an unregistered repo disables repo-mode/auto-engage,
an unauthenticated `gh` breaks the board/PR features, an unreachable local model dead-ends
local execution — none of which errors at startup. The doctor makes each gap loud and
actionable. Pure environment INSPECTION — it never mutates anything.

Surfaces: `python3 doctor.py` (CLI, exit 1 on any FAIL), `GET /api/doctor` (server), and the
end of `./install.sh` (best-effort, informational).

Statuses: ok (working) | warn (feature silently degraded — the fresh-install trap) |
fail (core function broken).
"""
import os
import shutil
import socket
import subprocess

import codex_cli
import config
import file_safety
import policy
import registry


def _check(name, status, detail, hint=""):
    return {"name": name, "status": status, "detail": detail, "hint": hint}


# --- individual checks (catalogue-based ones take `caps` injected, for tests) ----------------

def check_claude_cli():
    path = shutil.which("claude")
    if not path:
        return _check("claude CLI", "fail", "`claude` not found on PATH",
                      "install Claude Code and run `claude` once to log in — Otto executes "
                      "everything through `claude -p`")
    return _check("claude CLI", "ok", path)


def check_gh():
    if not shutil.which("gh"):
        return _check("gh CLI", "warn", "`gh` not found on PATH",
                      "install GitHub CLI + `gh auth login` — the board queue, repo-mode PRs, "
                      "and ticket-reading capabilities all use it")
    try:
        r = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True, timeout=15)
        if r.returncode == 0:
            return _check("gh CLI", "ok", "authenticated")
        return _check("gh CLI", "warn", "installed but not authenticated",
                      "`gh auth login` — board queue / repo-mode PRs / ticket reads need it")
    except Exception as e:  # noqa: BLE001
        return _check("gh CLI", "warn", f"auth check errored: {e}", "`gh auth status` by hand")


def check_temporal():
    try:
        import temporalio  # noqa: F401
    except ImportError:
        return _check("Temporal", "fail", "`temporalio` not importable from this interpreter",
                      "re-run ./install.sh — Otto does not start without it")
    # install.sh puts the CLI here and run.sh starts exactly this one; PATH is not consulted.
    if os.access(os.path.expanduser("~/.temporalio/bin/temporal"), os.X_OK):
        return _check("Temporal", "ok", "CLI + python SDK present")
    if _temporal_answers():
        return _check("Temporal", "warn", "using a Temporal server Otto did not start",
                      "fine while it runs; ./install.sh adds the one Otto can start itself")
    return _check("Temporal", "fail", "no `temporal` CLI at ~/.temporalio/bin",
                  "re-run ./install.sh — Otto does not start without it")


def _temporal_answers():
    """Same test as run.sh, which skips starting its own server when this port answers."""
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", 7233)) == 0


def check_catalogue(caps):
    enabled = [c for c in caps if c.enabled]
    if not enabled:
        return _check("capability catalogue", "fail", "no enabled capabilities",
                      "check data/policy.json — even the stock caps are disabled")
    real = [c for c in enabled
            if c.source not in ("stock",) and not getattr(c, "general", False)]
    if not real:
        return _check(
            "capability catalogue", "warn",
            f"only the {len(enabled)} stock/built-in caps — no user agents, skills, plugins, or "
            "project caps discovered",
            "routing will land on the general fallbacks for everything: sync your ~/.claude "
            "(agents/skills), install plugins, or register project repos in the Admin tab")
    return _check("capability catalogue", "ok",
                  f"{len(enabled)} enabled ({len(real)} beyond the stock set)")


def _resolve(name, caps):
    c = next((c for c in caps if c.name == name), None)
    if c is None and ":" in name:                       # tolerate a kind:name config value
        bare = name.split(":", 1)[1]
        c = next((c for c in caps if c.name == bare), None)
    return c


def check_config_caps(caps):
    """The loop/fallback caps named in config must resolve in THIS install's catalogue —
    a missing one makes the QA/review loop silently report 'unavailable' on every run."""
    problems = []
    for label, name in (("QA_CAP", config.QA_CAP), ("REVIEW_CAP", config.REVIEW_CAP),
                        ("WORKER_CAP", config.WORKER_CAP)):
        c = _resolve(name, caps)
        if c is None:
            problems.append(f"{label}='{name}' not in the catalogue")
        elif not c.enabled:
            problems.append(f"{label}='{name}' is disabled")
    if problems:
        return _check("configured caps", "warn", "; ".join(problems),
                      "set OTTO_QA_CAP / OTTO_REVIEW_CAP to caps that exist here, or "
                      "re-enable them in the Admin tab — the QA/review loops silently skip "
                      "otherwise")
    return _check("configured caps", "ok",
                  f"QA={config.QA_CAP}, review={config.REVIEW_CAP}, worker={config.WORKER_CAP}")


def check_project_repos():
    repos = registry.projects()
    if not repos:
        return _check("project repos", "warn", "no repos registered",
                      "register repos in Admin → Project repos — repo-mode (isolated clone + "
                      "draft PR), auto-engage, and per-project memory only work on registered "
                      "repos")
    return _check("project repos", "ok", f"{len(repos)} registered")


def check_models(gateway):
    """Execution backend + reachability of any local model that a phase or override uses.
    `gateway` is passed in (not imported at module top) so tests can stub it."""
    cfg = gateway.load()
    entry = gateway.exec_model_entry(cfg=cfg)
    used = set((cfg.get("assign") or {}).values()) | set((cfg.get("cap_local_exec") or {}).values())
    checks = []
    for m in cfg.get("pool", []):
        if not gateway.is_local(m) or m["name"] not in used:
            continue
        probe = gateway.test_model(m["name"])
        if not probe.get("ok"):
            kind = "hosted" if m.get("kind") == "hosted" else "local"
            checks.append(f"{kind} model '{m['name']}' unreachable ({probe.get('detail', '')[:80]})")
    runtime = {"claude": "claude -p", "local": "local runtime",
               "codex": "codex exec"}[gateway.backend_of(entry)]
    backend = f"execution backend: {entry['name']} ({runtime})"
    if checks:
        return _check("models", "warn", "; ".join(checks) + f" — {backend}",
                      "start the local server or reassign those phases to a reachable model "
                      "(Admin → LLM models); cheap tiers fall back to Claude, but local "
                      "EXECUTION stays local by design and will dead-end")
    return _check("models", "ok", backend)


def _probe_tool_calls(m, gateway):
    """Can this local server accept the `tools` parameter? One tiny chat completion with a
    dummy tool. Returns (ok, detail): True / False (rejected — the local agent runtime can never
    run on it) / None (couldn't tell; reachability reports that separately).

    The budget is small but NOT 1: a reasoning model spends tokens thinking before it emits
    anything, so a 1-token ceiling 400s on our own budget and the probe reported "unverified"
    for a model that accepts tools perfectly well (measured on gpt-5.5). For the same reason a
    budget-exhausted reply counts as acceptance — the server took the tools and started work."""
    import json
    import urllib.error
    import urllib.request

    import error_classifier
    tool = {"type": "function", "function": {
        "name": "noop", "description": "capability probe",
        "parameters": {"type": "object", "properties": {}}}}
    # gateway.chat_body, not a literal: an endpoint speaking a different parameter dialect
    # (issue #10) 400s on the probe itself, and that 400 says nothing about tool support — so
    # this check would report "unverified" for a model that accepts tools perfectly well. The
    # retry below adapts to whatever dialect the server names, exactly like the run paths.
    body = gateway.chat_body(m, [{"role": "user", "content": "hi"}], 256, tools=[tool])
    for _ in range(len(error_classifier.QUIRKS) + 1):
        req = urllib.request.Request(m["base_url"].rstrip("/") + "/chat/completions",
                                     data=json.dumps(body).encode(),
                                     headers=gateway.request_headers(m))
        try:
            with urllib.request.urlopen(req, timeout=15):
                return True, ""
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode("utf-8", errors="replace")[:200]
            except Exception:  # noqa: BLE001
                detail = ""
            adapted = gateway.adapt_for(m, e.code, detail, body)
            if adapted is not None:
                body = adapted
                continue
            low = detail.lower()
            # It answered and hit OUR ceiling: the tools were accepted, which is the question.
            if "output limit" in low or ("max_tokens" in low and "higher" in low):
                return True, ""
            refused = error_classifier.classify(e.code, detail, adaptable=False).reason
            if e.code == 400 and ("--enable-auto-tool-choice" in detail or "tool" in low
                                  or refused is error_classifier.Reason.tools_unsupported):
                return False, detail
            return None, detail
        except Exception as e:  # noqa: BLE001
            return None, str(e)[:120]
    return None, "the endpoint rejected every request-parameter dialect we know"


def check_codex(gateway):
    """A configured CODEX entry needs two things the other backends don't, and both fail at RUN
    time otherwise — which is the expensive place to find out.

    Silent when nothing in the pool selects Codex: an install that never uses this backend must
    not be told to fix it. When something does, the two checks are the two measured traps — a
    version-manager shim resolves from the CURRENT DIRECTORY and Otto runs every capability from
    a cwd of its own, and Codex's own sandbox cannot deny a READ at all, so without `bwrap` the
    backend refuses to run rather than expose `data/models.json`."""
    cfg = gateway.load()
    picks = set((cfg.get("assign") or {}).values()) | set((cfg.get("cap_exec") or {}).values())
    used = [m for m in cfg.get("pool", [])
            if gateway.backend_of(m) == "codex" and m.get("name") in picks]
    if not used:
        return _check("codex backend", "ok", "not in use")
    names = ", ".join(sorted(m["name"] for m in used))
    ok, said = codex_cli.available()
    if not ok:
        return _check("codex backend", "fail", f"{names} selected but `codex` will not run: {said}",
                      "Install it (`npm i -g @openai/codex`), or set OTTO_CODEX_BIN to its "
                      "absolute path — a shim (asdf/mise/nvm) resolves from the current "
                      "directory and fails from every workspace Otto creates.")
    if not file_safety.sandbox_available():
        return _check("codex backend", "fail",
                      f"{names} selected, `codex` is {said}, but there is no usable bwrap — "
                      f"every run will refuse rather than expose Otto's key store",
                      "Install bubblewrap and enable unprivileged user namespaces, or pick a "
                      "different execution model. OTTO_CODEX_ALLOW_UNGUARDED=1 overrides, at "
                      "the cost of the read deny-set.")
    literal = [m["name"] for m in used
               if (m.get("api_key_env") or "").strip()
               and not (m.get("api_key_env") or "").strip().isidentifier()]
    if literal:
        # The local path accepts a pasted key; this one cannot put it on the command line, so
        # the endpoint goes out with no credential at all. Unsaid, that is a 401 -> a wall -> a
        # silent re-dispatch to Claude, and nothing naming the cause.
        return _check("codex backend", "warn",
                      f"{', '.join(literal)}: the endpoint's api_key holds a literal key, which "
                      f"this backend cannot carry — every run will 401 and fall back to Claude",
                      "Put the key in an environment variable and name that variable in the "
                      "endpoint's API key field instead.")
    return _check("codex backend", "ok", f"{names} via {said}, read guard: bwrap")


def check_api_token_mask():
    """The API token (#217) is only out of a `claude -p` run's reach under a kernel mask:
    `permissions.deny` matches command text, so `python3 -c open()` reads it. Without bwrap
    every run proceeds unmasked — said here, since nothing at run time does."""
    if file_safety.sandbox_available():
        return _check("api token mask", "ok", "bwrap masks the API token in every claude run")
    return _check("api token mask", "warn",
                  "no usable bwrap — a claude run can read data/.api/token and drive the API "
                  "as you, gate approvals included",
                  "Install bubblewrap and enable unprivileged user namespaces.")


def check_exec_tool_calls(gateway):
    """A LOCAL execution model must accept tool calls or the local agent runtime can never run
    — every execution silently re-dispatches to Claude (`local_incapable`), which reads as
    'phases are local, where do my Claude credits go?' (observed: Mistral 24b on vLLM without
    the tool-call flags — weeks of invisible Claude spend). Probed here so it's loud on day one.
    Under OTTO_LOCAL_FALLBACK=0 the same misconfiguration STOPS runs instead of overspending —
    see check_local_fallback."""
    entry = gateway.exec_model_entry(cfg=gateway.load())
    if not gateway.is_local(entry) or not entry.get("base_url"):
        return _check("exec tool calls", "ok",
                      f"execution on '{entry.get('name')}' via claude -p (tools inherent)")
    ok, detail = _probe_tool_calls(entry, gateway)
    if ok is False:
        # The hint comes from what the server SAID, not from a fixed sentence: "start vLLM with
        # --enable-auto-tool-choice" is unactionable for a hosted model whose newest generation
        # simply cannot take function tools on /chat/completions (OpenAI moved those to
        # /v1/responses). A day-one check naming the wrong remedy is worse than none.
        import error_classifier
        return _check("exec tool calls", "warn",
                      f"execution model '{entry['name']}' REJECTS tool calls — every execution "
                      "silently re-dispatches to Claude (local_incapable)",
                      error_classifier.tools_refused_message(detail))
    if ok is None:
        return _check("exec tool calls", "ok",
                      f"'{entry['name']}': tool support unverified ({detail or 'no response'})")
    return _check("exec tool calls", "ok", f"'{entry['name']}' accepts tool calls")


def check_data_dir():
    d = config.DATA_DIR
    if not os.path.isdir(d):
        try:
            os.makedirs(d, exist_ok=True)
        except OSError as e:
            return _check("data dir", "fail", f"{d} missing and uncreatable: {e}", "fix permissions")
    if not os.access(d, os.W_OK):
        return _check("data dir", "fail", f"{d} not writable", "fix permissions")
    return _check("data dir", "ok", d)


def check_estop():
    """Is the global pause engaged? The doctor's question is "why is this install doing less than
    I expect", and an engaged stop is the most total answer there is — every ingress refuses, and
    nothing else in the output would hint at why.

    Deliberately NOT a setup_wizard step, unlike other fixable gaps: a pause is a value a human
    set on purpose, and the wizard's own rule is that it never overwrites one."""
    import estop
    st = estop.status()
    if not st["engaged"]:
        return _check("estop", "ok", "not paused")
    reason = st.get("reason") or "no reason given"
    return _check("estop", "warn", f"PAUSED — no new work will start ({reason})",
                  f"release with: rm {st['path']}")


def check_local_fallback(gateway):
    """Which way the Claude-fallback flag is set, and whether it can actually bite. Reported
    because the two modes fail in OPPOSITE ways and the symptom is otherwise mystifying: with
    fallback ON a broken local endpoint spends Claude credits while every run looks fine (see
    check_exec_tool_calls); with it OFF the same endpoint stops runs dead. Knowing which mode you
    are in is the first question either symptom raises."""
    entry = gateway.exec_model_entry(cfg=gateway.load())
    local_exec = gateway.is_local(entry) and entry.get("base_url")
    if config.LOCAL_FALLBACK:
        return _check("local fallback", "ok",
                      "OTTO_LOCAL_FALLBACK=1 — a failing local model is covered by Claude "
                      "(work lands; local failures are quiet)",
                      "set OTTO_LOCAL_FALLBACK=0 to make local failures stop the run instead")
    return _check("local fallback", "ok",
                  "OTTO_LOCAL_FALLBACK=0 (strict) — a failing local model STOPS the run with a "
                  f"loud reason; `verify` still falls back{'' if local_exec else '. Note: execution is on Claude anyway, so strict mode only affects the local-assigned tiers'}",
                  "" if local_exec else "assign a local execution model in Admin for strict mode "
                                        "to cover execution too")


def check_optional_env():
    off = []
    if not config.secret("OTTO_EVENT_SECRET"):
        off.append("event/webhook ingress (OTTO_EVENT_SECRET)")
    if not config.secret("OTTO_NTFY_TOPIC"):
        off.append("push notifications (OTTO_NTFY_TOPIC)")
    if off:
        return _check("optional features", "ok", "disabled: " + ", ".join(off),
                      "opt-in via .env when needed")
    return _check("optional features", "ok", "event ingress + push notifications configured")


def check_secret_provider():
    """A configured helper that resolves NOTHING is the failure mode worth naming: the secrets
    stay unset, every feature they gate stays silently off, and the .env looks intentional."""
    st = config.secret_status()
    from_cmd = [n for n, s in st["secrets"].items() if s["source"] == "command"]
    if not st["command"]:
        return _check("secret provider", "ok", "none — secrets read from env/.env",
                      "set OTTO_SECRET_COMMAND in .env to resolve them from a password manager "
                      "instead (e.g. `pass show otto/{name}`)")
    if not from_cmd:
        return _check("secret provider", "warn",
                      f"OTTO_SECRET_COMMAND set ({st['command']}) but it resolved none of "
                      f"{', '.join(config.SECRET_SPECS)}",
                      "run it by hand with a real name substituted for {name} — a non-zero exit, "
                      f"empty output or a prompt past {st['timeout_s']}s all read as 'unset'")
    return _check("secret provider", "ok",
                  f"{st['command']} — resolved {len(from_cmd)}: {', '.join(from_cmd)}")


def check_socket_mode():
    """Socket Mode is the Slack ingress's accelerator, and it fails SILENTLY: `slack_socket`
    soft-imports `websockets` and degrades to the 60s poll with a trace line nobody reads. An
    operator who set OTTO_SLACK_APP_TOKEN then sees poll latency with no diagnosis — measured on
    this install, whose venv had no `websockets` at all despite the pin in requirements.txt."""
    import slack_socket
    if not slack_socket.APP_TOKEN:
        return _check("Slack Socket Mode", "ok", "not configured (OTTO_SLACK_APP_TOKEN unset)",
                      "optional — the Slack poll runs on its schedule without it")
    if not slack_socket.OK:
        return _check("Slack Socket Mode", "warn",
                      "OTTO_SLACK_APP_TOKEN is set but the `websockets` package is not "
                      "importable from this interpreter — falling back to the poll",
                      "install it into the venv Otto runs from: "
                      "`./.venv/bin/pip install -r requirements.txt`")
    return _check("Slack Socket Mode", "ok", "app token + `websockets` present")


def run_checks(caps=None):
    """All checks, catalogue loaded once. Returns [{name, status, detail, hint}]."""
    if caps is None:
        caps = registry.apply_policy(registry.load(), policy.load())
    import gateway
    return [
        check_claude_cli(),
        check_gh(),
        check_temporal(),
        check_data_dir(),
        check_estop(),
        check_catalogue(caps),
        check_config_caps(caps),
        check_project_repos(),
        check_models(gateway),
        check_exec_tool_calls(gateway),
        check_codex(gateway),
        check_api_token_mask(),
        check_local_fallback(gateway),
        check_secret_provider(),
        check_socket_mode(),
        check_optional_env(),
    ]


def summary(checks):
    return {"fails": sum(1 for c in checks if c["status"] == "fail"),
            "warns": sum(1 for c in checks if c["status"] == "warn")}


_ICON = {"ok": "✓", "warn": "⚠", "fail": "✗"}


def main():
    checks = run_checks()
    for c in checks:
        line = f" {_ICON[c['status']]} {c['name']:22} {c['detail']}"
        print(line)
        if c["hint"] and c["status"] != "ok":
            print(f"   ↳ {c['hint']}")
    s = summary(checks)
    print(f"\n{s['fails']} problem(s), {s['warns']} warning(s)")
    return 1 if s["fails"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
