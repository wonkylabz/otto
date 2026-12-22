"""One ticket's whole story: every run it spawned, in order, with the cause first.

A repo-mode ticket is not one run id. Its reviews, QA rounds, fix rounds, delegates and re-runs
each get their own (`-rev0`, `-qa1`, `-revfix0`, `-d1`, `-r1`…), so reading one id shows a
"verify pass" and hides the round that actually failed. This joins them back together from the
audit trail and the transcripts on disk: no Temporal, no worker, no LLM.

The debug drawer renders `story()`; `./run.sh why <ticket or run id>` is its CLI twin.
"""
import argparse
import datetime
import json
import os
import re
import sys

import audit
import claude_cli
import factory
import ledger

_GEN_RE = re.compile(r"^r\d+$")
_TRANSCRIPT_RE = re.compile(r"^(?P<wid>.+)-(?:a(?P<attempt>\d+)|plan)\.jsonl$")
_ISSUE_URL_RE = re.compile(r"github\.com/([^/\s]+)/([^/\s]+)/issues/(\d+)")
_KINDS = {"rev": "review", "revre": "re-review", "qa": "QA", "qare": "QA re-check",
          "revfix": "review fix", "fix": "QA fix", "chkrev": "repo checks",
          "chkqa": "repo checks", "learn": "learning", "d": "delegate", "s": "part"}
# Bookkeeping beside an attempt, not a step of its own.
_NOTES = ("supervisor_shadow", "supervisor_steer")
_CLOSING = ("needs_human", "human_accepted", "denied")


def _is_suffix(rest):
    """`rest` is a chain of Otto's own id suffixes, `-r<N>` generations included."""
    loops = [p for p in rest.split("-") if not _GEN_RE.match(p)]
    return not loops or bool(factory._LOOP_RE.match("-".join(loops)))


def _transcripts():
    """{wid: {attempt}} for every transcript on disk; a plan preview adds no attempt."""
    found = {}
    try:
        names = os.listdir(claude_cli.TRANSCRIPTS)
    except OSError:
        return found
    for name in names:
        m = _TRANSCRIPT_RE.match(name)
        if m:
            atts = found.setdefault(m["wid"], set())
            if m["attempt"]:
                atts.add(int(m["attempt"]))
    return found


def _known(prefix, disk):
    return set(audit.wids_under(prefix)) | {w for w in disk
                                            if w == prefix or w.startswith(prefix + "-")}


def root_of(wid, disk=None):
    """The run `wid` belongs to. A suffix comes off only when what is left is itself a known run:
    ids carry repo names and `factory-<ts>-s3` sprints, so the shape alone would over-strip."""
    disk = _transcripts() if disk is None else disk
    parts = wid.split("-")
    for i in range(1, len(parts)):
        head = "-".join(parts[:i])
        if _is_suffix("-".join(parts[i:])) and head in _known(head, disk):
            return head
    return wid


def family(wid, disk=None):
    """(root, every wid of that ticket)."""
    disk = _transcripts() if disk is None else disk
    root = root_of(wid, disk)
    return root, sorted(w for w in _known(root, disk)
                        if w == root or _is_suffix(w[len(root) + 1:]))


def label(root, wid):
    """What a run was, in the reader's words: `re-run 1 · QA 2`."""
    if wid == root:
        return "run"
    out = []
    for part in wid[len(root) + 1:].split("-"):
        kind, n = re.fullmatch(r"([a-z]+)(\d*)", part).groups()
        if kind == "r":
            out.append(f"re-run {n}")
        elif kind in ("d", "s", "learn"):       # minted from 1; the post-PR rounds from 0
            out.append(f"{_KINDS[kind]} {n}")
        elif kind == "play":
            out.append("playtest")
        else:
            out.append(f"{_KINDS.get(kind, kind)} {int(n) + 1}")
    return " · ".join(out)


def _oneline(text, limit=300):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _generation(root, wid):
    parts = wid[len(root) + 1:].split("-")
    return int(parts[0][1:]) if _GEN_RE.match(parts[0]) else 0


def _steps(root, wid, attempts):
    content = {}
    for c in audit.content_entries_for(wid):
        content.setdefault((c.get("at"), c.get("attempt")), c)
    steps, seen, steers = [], set(), {}
    base = {"wid": wid, "label": label(root, wid), "generation": _generation(root, wid)}
    for e in audit.audit_entries_for(wid):
        outcome, attempt = e.get("outcome"), e.get("attempt")
        if outcome in _NOTES:
            steers[attempt] = steers.get(attempt, 0) + (outcome == "supervisor_steer")
            continue
        c = content.get((e.get("at"), attempt), {})
        closing = outcome in _CLOSING
        verified = e.get("verified")
        state = (outcome if outcome != "ran" else
                 "pass" if verified is True else "fail" if verified is False else "done")
        detail = (c.get("detail") or c.get("result")) if closing else c.get("critique")
        if attempt is not None:
            seen.add(attempt)
        steps.append({**base, "at": e.get("at"), "attempt": attempt, "state": state,
                      "closing": closing, "reason": e.get("reason"), "detail": _oneline(detail),
                      "model": e.get("model"), "duration_s": e.get("duration_s"),
                      "cost_usd": e.get("cost_usd") or 0, "steers": steers.pop(attempt, 0)})
    # A round can be audited under a later attempt number than its transcript's, so only an
    # attempt past every audited one is unexplained; a closed run has none.
    if not any(s["closing"] for s in steps):
        for a in sorted(x for x in attempts if x > max(seen, default=0)):
            steps.append({**base, "at": _started(wid, a), "attempt": a, "state": "no_result",
                          "closing": False, "reason": None, "model": None, "duration_s": None,
                          "detail": "no result recorded: still running, or it died",
                          "cost_usd": 0, "steers": steers.pop(a, 0)})
    return steps


def _started(wid, attempt):
    try:
        ts = os.path.getmtime(os.path.join(claude_cli.TRANSCRIPTS, f"{wid}-a{attempt}.jsonl"))
    except OSError:
        return ""
    return datetime.datetime.fromtimestamp(ts).isoformat(timespec="seconds")


_NOW = {"pass": "last step passed", "fail": "last step failed", "done": "last step finished",
        "no_result": "no result yet, or it died", "needs_human": "needs a human",
        "human_accepted": "accepted by a human", "denied": "declined"}


def _headline(root, steps):
    """The newest generation speaks for the ticket: its own closing row, else its last step."""
    gen = max(s["generation"] for s in steps)
    now = [s for s in steps if s["generation"] == gen]
    main = root if not gen else f"{root}-r{gen}"
    closing = [s for s in now if s["wid"] == main and s["closing"]]
    last = closing[-1] if closing else now[-1]
    # A chat turn resumed under the same id continues after an earlier turn's closing row.
    if closing and any(s["wid"] == main and (s["at"] or "") > (last["at"] or "") for s in now):
        last = now[-1]
    text = _NOW.get(last["state"], last["state"].replace("_", " "))
    if last["closing"] and last["reason"]:
        text += f": {last['reason'].replace('_', ' ')}"
    return {"text": text, "state": last["state"], "reason": last["reason"], "detail": "" if last["state"] == "pass" else last["detail"],
            "wid": last["wid"], "label": last["label"], "at": last["at"]}


def story(wid):
    """{root, headline, steps, wids, cost_usd} for the ticket `wid` belongs to, or None."""
    disk = _transcripts()
    root, wids = family(wid, disk)
    steps = [s for w in wids for s in _steps(root, w, disk.get(w, ()))]
    if not steps:
        return None
    # A closing row is written in the same second as the verdict that caused it.
    steps.sort(key=lambda s: (s["at"] or "", s["closing"]))
    return {"root": root, "wids": wids, "headline": _headline(root, steps), "steps": steps,
            "cost_usd": round(sum(s["cost_usd"] for s in steps), 4)}


def resolve(query):
    """Root run ids for what a person types: a run id, `159`, `#159`, or an issue URL."""
    q = query.strip()
    disk = _transcripts()
    url = _ISSUE_URL_RE.search(q)
    if url:
        import board
        q = board.run_id(int(url[3]), repo=f"{url[1]}/{url[2]}")
    elif re.fullmatch(r"#?\d+", q):
        q = f"gh-issue-{q.lstrip('#')}"
        return sorted({root_of(w, disk) for w in _known(q, disk)})
    root, wids = family(q, disk)
    return [root] if wids else []


_MARK = {"pass": "✓", "fail": "✗", "needs_human": "!", "denied": "!", "no_result": "?"}


def _took(s):
    return f"{int(s // 60)}m{int(s % 60):02d}s" if s and s >= 60 else f"{s:.0f}s" if s else ""


def render_text(st):
    h = st["headline"]
    lines = [f"{st['root']}  ({len(st['wids'])} run{'s' if len(st['wids']) > 1 else ''}, ${st['cost_usd']:.2f})", "",
             f"NOW: {h['text']}  [{h['label']}, {(h['at'] or '')[:16].replace('T', ' ')}]"]
    if h["detail"]:
        lines.append(f"     {h['detail']}")
    lines.append("")
    prev = None
    for s in st["steps"]:
        what = (s["reason"] or s["state"]) if s["closing"] else s["state"].replace("_", " ")
        extra = [x for x in (f"attempt {s['attempt']}" if (s["attempt"] or 1) > 1
                             and re.fullmatch(r"run|re-run \d+", s["label"]) else "",
                             _took(s["duration_s"]), s["model"],
                             f"steered {s['steers']}×" if s["steers"] else "") if x]
        lines.append(f"{(s['at'] or '')[:16].replace('T', ' ')}  {_MARK.get(s['state'], '·')} "
                     f"{s['label']}: {what}{'  (' + ', '.join(extra) + ')' if extra else ''}")
        if s["detail"] and s["state"] != "pass" and s["detail"] != prev:
            lines.append(f"{'':20}{_oneline(s['detail'], 200)}")
        prev = s["detail"]
    lines += ["", f"transcripts: {claude_cli.TRANSCRIPTS}/{st['root']}*.jsonl",
              f"trace log:   grep -h '\\[{st['root']}' data/logs/*.log"]
    return "\n".join(lines)


def _render_calls(st):
    lines = ["", "Cheap-tier calls (routing, clarify, judges):"]
    for w in st["wids"]:
        for c in reversed(ledger.calls(wid=w)):
            bad = "" if c.get("ok") else f"  FAILED {_oneline(c.get('error'), 120)}"
            lines.append(f"{str(c.get('at'))[:19]}  {label(st['root'], w)} · {c.get('tier')} "
                         f"({c.get('model')}): {c.get('decision') or '-'}{bad}")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="./run.sh why",
                                 description="What happened to a ticket, across all its runs.")
    ap.add_argument("what", help="a run id, an issue number (159 or #159), or an issue URL")
    ap.add_argument("--calls", action="store_true", help="also list routing and judge calls")
    ap.add_argument("--json", action="store_true", help="the full story as JSON")
    a = ap.parse_args(argv)
    roots = resolve(a.what)
    if len(roots) > 1:
        sys.stderr.write(f"{a.what} matches several tickets, pick one:\n  "
                         + "\n  ".join(roots) + "\n")
        return 2
    st = story(roots[0]) if roots else None
    if not st:
        sys.stderr.write(f"No run found for {a.what!r}.\n")
        return 1
    text = json.dumps(st, indent=2) if a.json else render_text(st)
    if a.calls and not a.json:
        text += "\n" + _render_calls(st)
    sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
