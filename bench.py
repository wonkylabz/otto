#!/usr/bin/env python3
"""Benchmark a model on the kind of work Otto does, then compare it to the incumbent.

    ./.venv/bin/python bench.py models                          # pool labels you can bench
    ./.venv/bin/python bench.py run --model <a> --model <b> [-n 2]   # one run, every cheap tier pinned to each
    ./.venv/bin/python bench.py report [--run ID] [--vs <label>]   # table + bars, newest run

The cases ARE `regress_cases.CASES` (cheap) plus the judge-stability fixtures — each pins an
incident Otto actually had, with a known right answer — so the score is "does it still obey what we
learned", not a generic leaderboard. Run the incumbent and the candidate under one `--run`, then
`report` compares them. It spends real tokens; nothing is saved to the gateway config.
"""
import argparse
import os
import sys
import time

import bench_report
import bench_store
import ledger
import regress
import regress_cases
import test_support

# Every tier a cheap case can reach. `execution`/`fallback` are what a run DOES, not a judgement
# call, and stay on the operator's pick.
PINNED = ("routing", "plan", "preview", "clarify", "memory", "verify", "supervise", "memory_gc")
BAR = 20
# Consecutive unreachable cases after which the endpoint is taken as dead: the rest are not asked.
DEAD_AFTER = 3


def area_of(case_id):
    return case_id.split("-")[0]


def _cases(only=""):
    """(id, area, runner) where runner() -> (ok, detail). Stability fixtures with a known answer
    become cases too: ok = the judge reached the verdict the fixture expects."""
    out = [(c["id"], area_of(c["id"]), c) for c in regress_cases.CASES
           if c["tier"] == "cheap" and c["id"].startswith(only)]
    for f in regress_cases.STABILITY:
        if f["expect"] is not None and f"judge-{f['id']}".startswith(only):
            out.append((f"judge-{f['id']}", "judge", {
                "what": f["what"], "run": f["run"], "check": (lambda o, e=f["expect"]: (bool(o["passed"]) is e,
                                                                       f"verdict={o['passed']}"))}))
    return out


def _served(label):
    import gateway
    got = {(gateway._LAST.get(t) or {}).get("model") for t in PINNED if gateway._LAST.get(t)}
    return bool(got - {label}), sorted(x for x in got if x)


def _unreached():
    """What the candidate never ANSWERED (call failed, or marked down) — an outage, not a verdict."""
    import gateway
    return sorted(v["model"] for v in gateway._LAST.values() if v.get("unreached"))


def _attempt(case, label, repeats):
    import gateway
    # a fresh shot per case: one blip's down-mark (LOCAL_SKIP_S) must not fail every case after it
    gateway._local_down_until.pop(label, None)
    gateway._LAST.clear()
    mark, t0 = ledger.last_id(), time.time()
    passes, total, lines = regress._run_one(case, repeats)
    return passes, total, lines, (time.time() - t0) * 1000, ledger.since(mark)


def run(labels, repeats, only, run_id):
    """Bench each label in turn under ONE run id, so `report` can compare them."""
    import gateway
    cfg = gateway.load()
    pool = {m["name"]: m for m in cfg.get("pool") or []}
    bad = [lb for lb in labels if lb not in pool]
    if bad:
        print(f"{bad[0]!r} is not a pool label — see `bench.py models`")
        return 1
    # A local candidate that fails must FAIL, not be silently answered by Claude: strict mode
    # (verify is exempt by design, so a fallback there is zeroed below instead).
    prior = os.environ.get("OTTO_LOCAL_FALLBACK")
    os.environ["OTTO_LOCAL_FALLBACK"] = "0"
    cases = _cases(only)
    if not bench_store.begin(run_id, labels[0], len(cases) * len(labels), os.getpid()):
        if prior is None:
            os.environ.pop("OTTO_LOCAL_FALLBACK", None)
        print("another bench is already running")
        return 1
    try:
        for k, label in enumerate(labels):
            regress._pin_judge(label, PINNED)
            model = gateway.model_id(label, cfg)
            print(f"bench {run_id}: {label} ({model}) · {len(cases)} cases x{repeats}")
            bench_store.progress(k * len(cases), label)
            _run_cases(cases, label, model, repeats, run_id, k * len(cases))
    except BaseException as e:   # noqa: BLE001 - a dead bench must say so, not read as running
        bench_store.finish("failed", f"{type(e).__name__}: {e}")
        raise
    finally:   # in-process callers (the tests) must not inherit strict mode
        if prior is None:
            os.environ.pop("OTTO_LOCAL_FALLBACK", None)
        else:
            os.environ["OTTO_LOCAL_FALLBACK"] = prior
    bench_store.finish("done")
    return 0


def _run_cases(cases, label, model, repeats, run_id, offset=0):
    streak = 0
    for i, (cid, area, case) in enumerate(cases, 1):
        if streak >= DEAD_AFTER:   # a dead endpoint costs 2 timeouts a case; stop asking it
            bench_store.add(run_id, label, model, cid, area, n=repeats, passes=0, ms=0, cost_usd=0,
                            fell_back=False, unmeasured=True, what=case.get("what", ""),
                            detail=f"SKIP  not asked: unreachable for {streak} cases in a row")
            print(f"  SKIP {cid:44}  ⚠ not asked, {label} unreachable")
            bench_store.progress(offset + i)
            continue
        passes, total, lines, ms, calls = _attempt(case, label, repeats)
        if _unreached():   # a transient outage gets one retry before the case is written off
            passes, total, lines, ms, calls = _attempt(case, label, repeats)
        down = _unreached()
        streak = streak + 1 if down else 0
        # A row the candidate SERVED carries its own cost and node time; a fell-back row is what
        # Claude spent covering for it — kept, but never counted as the candidate's cost.
        mine = [c for c in calls if not c["fell_back"] and c["model"] == model]
        usd = sum(c["cost_usd"] or 0 for c in mine)
        node_ms = sum(c["duration_ms"] or 0 for c in mine)
        out_tokens = sum(c.get("out_tokens") or 0 for c in mine)
        fb_usd = sum(c["cost_usd"] or 0 for c in calls if c["fell_back"])
        fell, served = _served(label)
        if fell or down:
            passes = 0   # Claude answered, or nobody did: nothing was measured of the candidate
        bench_store.add(run_id, label, model, cid, area, n=total, passes=passes, ms=ms,
                        cost_usd=usd, fell_back=fell and not down, unmeasured=bool(down),
                        detail=lines[-1].strip() if lines else "",
                        what=case.get("what", ""), fallback_usd=fb_usd, node_ms=node_ms,
                        out_tokens=out_tokens)
        tag = "SKIP" if down else "ok  " if passes == total else "FAIL"
        note = (f"  ⚠ unreachable ({', '.join(down)}), not scored" if down
                else f"  ⚠ served by {served}, scored 0" if fell else "")
        print(f"  {tag} {cid:44} {passes}/{total} {ms / 1000:5.1f}s ${usd:.3f}{note}")
        bench_store.progress(offset + i)


def _bar(frac):
    full = round(frac * BAR)
    return "█" * full + "░" * (BAR - full)


def render(rows_by_label, base=None, prices=None):
    """The report as text, from `bench_report.build` — the same dict the UI draws."""
    rep = bench_report.build(rows_by_label, base, prices)
    lines = [f"{'model':28} {'pass':>6}  {'':{BAR}}  {'flaky':>5} {'p50':>6} {'p95':>6} {'tok/s':>6}"
             f" {'$':>7}"]
    for s in rep["models"]:
        warn = (f"  ⚠ {s['fell_back']} case(s) fell back to Claude" if s["fell_back"] else "") + \
            (f"  ⚠ {s['unmeasured']} case(s) unreachable, not scored" if s["unmeasured"] else "")
        star = " ★" if s["frontier"] else ""
        lines.append(f"{s['label']:28} {s['rate']:6.0%}  {_bar(s['rate'])}  {s['flaky']:>5} "
                     f"{s['ms_p50'] / 1000:5.1f}s {s['ms_p95'] / 1000:5.1f}s "
                     f"{s['tok_s'] if s['tok_s'] is not None else '-':>6} {s['cost_usd']:7.3f}"
                     f"{star}{warn}")
    lines.append("★ = no other model is both cheaper-or-equal and at least as accurate")
    for cand, c in rep["compare"].items():
        lines.append(f"\n{cand} vs {rep['base']}  ->  {c['verdict']}  "
                     f"(+{len(c['gained'])} gained, -{len(c['lost'])} lost, {c['shared']} shared"
                     f"{'' if not c['only_base'] + c['only_cand'] else ', some cases not shared'})")
        for area, a in sorted(c["areas"].items()):
            note = "  (few cases)" if a["low_sample"] else ""
            lines.append(f"  {area:12} {a['verdict']:6} +{len(a['gained'])} -{len(a['lost'])} "
                         f"of {a['cases']}{note}")
        for cid in c["lost"]:
            lines.append(f"    lost: {cid}")
    return "\n".join(lines)


def report(run_id, vs):
    if not run_id:
        known = bench_store.runs(1)
        if not known:
            print("no bench runs yet — `bench.py run --model <label>`")
            return 1
        run_id = known[0]["run_id"]
    rows = bench_store.rows(run_id=run_id)
    by = {}
    for r in rows:
        by.setdefault(r["label"], []).append(r)
    print(f"run {run_id}\n")
    print(render(by, vs or (next(iter(by)) if len(by) > 1 else None), bench_store.prices()))
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("models")
    r = sub.add_parser("run")
    r.add_argument("--model", required=True, action="append",
                   help="pool label; repeat to bench several under one run")
    r.add_argument("-n", "--repeats", type=int, default=1)
    r.add_argument("--only", default="", help="case id prefix")
    r.add_argument("--run", default="", help="join an existing run id (to compare models)")
    p = sub.add_parser("report")
    p.add_argument("--run", default="")
    p.add_argument("--vs", default="", help="incumbent label to compare against")
    a = ap.parse_args()
    if a.cmd == "models":
        import gateway
        for m in gateway.load().get("pool") or []:
            print(f"  {m['name']:30} {m.get('provider', '')}:{m.get('model', '')}")
        return 0
    if a.cmd == "run":
        test_support.redirect_records()
        return run(a.model, a.repeats, a.only, a.run or bench_store.new_run_id())
    return report(a.run, a.vs)


if __name__ == "__main__":
    sys.exit(main())
