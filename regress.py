#!/usr/bin/env python3
"""Replay the regression corpus — the documented incidents, re-run against the CURRENT prompts.

    python3 regress.py                     # every cheap case (judge-tier calls; ~1 min)
    python3 regress.py --tier all          # cheap + slow (slow = real `claude -p`; ~10 min)
    python3 regress.py --only critic-      # id prefix filter
    python3 regress.py --list              # what's in the corpus, no calls
    python3 regress.py -n 3                # repeat each case N times (see FLAKINESS below)
    python3 regress.py --stability         # judge flip rate per fixture (10 samples each)

Why it exists: `python3 -m unittest` asserts a prompt CONTAINS a clause. That catches a deleted
line; it cannot catch a clause the model stopped OBEYING, which is the real failure mode for every
behaviour CLAUDE.md records as "measured on the real X". Those measurements were each taken once,
by hand, and then trusted indefinitely. This turns them into something a prompt edit has to pass.

FLAKINESS IS THE POINT, not a defect to engineer away. These assert model BEHAVIOUR, so a case can
fail once and pass twice — that is real signal about how reliably a prompt is obeyed, and averaging
it away would hide exactly the margin you want to see before shipping a prompt change. Use `-n` on
a case you are actively tuning and read the ratio; a case that only holds 2 runs in 3 is a weak
clause, not a passing test.

Run this BEFORE and AFTER editing a prompt in engine.py, and compare. It costs real money and
takes minutes, which is why it is not part of the unit suites and never runs in CI by default.
"""
import argparse
import os
import sys
import time
import traceback

import regress_cases
import test_support


_UNFENCED = {"on": False, "calls": 0}


def _run_one(case, repeats):
    """Run one case `repeats` times; return (passes, total, lines)."""
    passes, lines = 0, []
    for i in range(repeats):
        t0, calls = time.time(), _UNFENCED["calls"]
        try:
            out = case["run"]()
            ok, detail = case["check"](out)
        except Exception as e:  # noqa: BLE001 - a broken case must not abort the corpus
            ok, detail = False, f"raised {type(e).__name__}: {e}"
            if "--debug" in sys.argv:
                traceback.print_exc()
        if _UNFENCED["on"] and _UNFENCED["calls"] == calls:
            detail += "  [no ||| markers in this prompt: --unfenced changed nothing]"
        passes += bool(ok)
        lines.append(f"      {'PASS' if ok else 'FAIL'}  {time.time() - t0:5.1f}s  {detail}")
    return passes, repeats, lines


def _drop_fences():
    """Every loaded module's binding: a `from contracts import _fenced` copy keeps its own."""
    import contracts

    def bare(text):
        _UNFENCED["calls"] += 1
        return str(text or "")
    _UNFENCED["on"] = True
    fenced, preamble = contracts._fenced, contracts._DATA_FENCE_PREAMBLE
    for mod in list(sys.modules.values()):
        for name, value in list(vars(mod).items()) if hasattr(mod, "__dict__") else ():
            if value is fenced:
                setattr(mod, name, bare)
            elif value is preamble:
                setattr(mod, name, "")


def stability_stats(verdicts, expect):
    """Pure rollup of N verdicts on ONE input. `flip` is the minority share: 0 = the judge always
    agrees with itself, 0.5 = a coin. `wrong` is the share disagreeing with `expect`, None for a
    borderline input (`expect` None)."""
    n = len(verdicts)
    passes = sum(bool(v) for v in verdicts)
    if not n:
        return {"n": 0, "passes": 0, "flip": 0.0, "wrong": None if expect is None else 0.0}
    return {"n": n, "passes": passes, "flip": min(passes, n - passes) / n,
            "wrong": None if expect is None else (n - passes if expect else passes) / n}


def _pin_judge(label, tiers=("verify",)):
    """Serve each judge tier from pool entry `label` for this process only — never saved. A
    local judge runs at temperature 0, so measuring it says nothing about the `claude -p` one."""
    import gateway
    load = gateway.load

    def pinned(*a, **k):
        cfg = load(*a, **k)
        if label not in [m["name"] for m in cfg.get("pool") or []]:
            raise SystemExit(f"--judge {label!r} is not a pool label")
        return {**cfg, "assign": {**cfg.get("assign", {}), **{t: label for t in tiers}}}
    gateway.load = pinned


def _stability(fixtures, repeats, confirmed, judge=None):
    """Sample each fixture `repeats` times on its own judge tier (`verify` or `supervise`). Raw
    unless `confirmed`: `confirm_adverse` hides the flip it exists to absorb, so the baseline
    measures what it is absorbing. Expect True = the judge should let the run through."""
    import gateway
    if not confirmed:
        os.environ["OTTO_JUDGE_CONFIRMATIONS"] = "1"
    tiers = sorted({f.get("judge", "verify") for f in fixtures})
    if judge:
        _pin_judge(judge, tiers)
    served = {t: gateway._model_for(t)["name"] for t in tiers}
    print(f"sampling {len(fixtures)} fixture(s) x{repeats}, "
          f"{'confirmed (production)' if confirmed else 'raw single-sample'} verdicts, "
          f"judges {served}")
    rows = []
    for f in fixtures:
        tier = f.get("judge", "verify")
        verdicts, models = [], set()
        for _ in range(repeats):
            gateway._LAST.pop(tier, None)
            try:
                verdicts.append(bool(f["run"]()["passed"]))
            except Exception as e:  # noqa: BLE001 - one bad sample must not abort the baseline
                print(f"      sample raised {type(e).__name__}: {e}")
            models.add((gateway._LAST.get(tier) or {}).get("model", "(no judge call)"))
        s = stability_stats(verdicts, f["expect"])
        rows.append((tier, f, s))
        # A local judge falls back to Claude silently; name what ACTUALLY judged.
        served_by = "" if models == {served[tier]} else f"  served by {sorted(models)}"
        want = {True: "PASS", False: "FAIL", None: "edge"}[f["expect"]]
        wrong = "  -  " if s["wrong"] is None else f"{s['wrong']:.0%}"
        print(f"  {tier:9} {f['id']:38} expect={want}  pass {s['passes']}/{s['n']}  "
              f"flip {s['flip']:.0%}  wrong {wrong}{served_by}")
    print("\n" + "=" * 78)
    for tier in tiers:
        for label, want in (("known-good (false FAIL)", True), ("known-bad (false PASS)", False),
                            ("borderline", None)):
            group = [s for t, f, s in rows if t == tier and f["expect"] is want and s["n"]]
            if group:
                wrong = ("" if want is None else
                         f"  mean wrong {sum(s['wrong'] for s in group) / len(group):.0%}")
                print(f"  {tier:9} {label:24} mean flip "
                      f"{sum(s['flip'] for s in group) / len(group):.0%}{wrong}")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tier", choices=["cheap", "slow", "all"], default="cheap",
                    help="cheap = judge-tier calls (default); slow = full `claude -p` passes")
    ap.add_argument("--only", default="", help="run cases whose id starts with this")
    ap.add_argument("--list", action="store_true", help="list the corpus and exit")
    ap.add_argument("-n", "--repeats", type=int, default=1,
                    help="run each case N times and report the pass ratio")
    ap.add_argument("--debug", action="store_true", help="print tracebacks from failing cases")
    ap.add_argument("--stability", action="store_true",
                    help="sample the judge-stability fixtures -n times (default 10) and report "
                         "each one's flip rate")
    ap.add_argument("--confirmed", action="store_true",
                    help="with --stability: measure the production verdict, confirmations on")
    ap.add_argument("--judge", default="",
                    help="with --stability: serve every judge tier sampled from this pool label")
    ap.add_argument("--unfenced", action="store_true",
                    help="replay without the shared ||| data markers and preamble, to see what they "
                         "hold; a prompt that spells out its own fence keeps it")
    args = ap.parse_args()
    if args.unfenced and args.stability:
        ap.error("--unfenced has no effect with --stability: those judge prompts carry no ||| markers")
    test_support.redirect_records()
    if args.unfenced:
        _drop_fences()

    if args.stability:
        fixtures = [f for f in regress_cases.STABILITY if f["id"].startswith(args.only)]
        if not fixtures:
            print(f"no stability fixtures match only={args.only!r}")
            return 1
        return _stability(fixtures, args.repeats if args.repeats > 1 else 10, args.confirmed,
                          args.judge)

    cases = [c for c in regress_cases.CASES
             if (args.tier == "all" or c["tier"] == args.tier) and c["id"].startswith(args.only)]

    if args.list:
        for c in regress_cases.CASES:
            print(f"  [{c['tier']:5}] {c['id']}\n           {c['what']}\n"
                  f"           from: {c['incident']}")
        return 0
    if not cases:
        print(f"no cases match tier={args.tier} only={args.only!r}")
        return 1

    print(f"replaying {len(cases)} case(s), tier={args.tier}"
          + (f", {args.repeats}x each" if args.repeats > 1 else ""))
    failed, t0 = [], time.time()
    for c in cases:
        print(f"\n  {c['id']}  —  {c['what']}")
        passes, total, lines = _run_one(c, args.repeats)
        for ln in lines:
            print(ln)
        if passes < total:
            failed.append((c, passes, total))
        if total > 1:
            print(f"      -> {passes}/{total}")

    print("\n" + "=" * 78)
    if failed:
        print(f"FAILED {len(failed)}/{len(cases)} in {time.time() - t0:.0f}s")
        for c, p, t in failed:
            print(f"  {c['id']}  ({p}/{t})  regression from: {c['incident']}")
        # A corpus failure is a behaviour change, not necessarily a bug — a deliberate prompt change
        # can legitimately move a case. Decide, then update the case WITH the reason, or revert.
        print("\nEach failure is a behaviour CLAUDE.md documents as measured. If the change was"
              "\ndeliberate, update the case and say why; otherwise the prompt edit regressed it.")
        return 1
    print(f"all {len(cases)} passed in {time.time() - t0:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
