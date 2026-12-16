"""Turn bench rows into the ONE report dict that the CLI and (later) the UI both render.

Pure: rows in, dict out — no I/O, clock or env, so it is testable without a model and the UI
never re-derives a number.

A verdict needs evidence. With ~a dozen cases per area one flipped case is noise, so BETTER/WORSE
needs a net of `MIN_NET` cases (cases whose pass share moved by >= 0.5) and an area under
`LOW_SAMPLE` cases is flagged, never silently trusted.
"""
MIN_NET = 2
LOW_SAMPLE = 8
SAME, BETTER, WORSE = "SAME", "BETTER", "WORSE"


def _pct(sorted_vals, q):
    if not sorted_vals:
        return 0
    return sorted_vals[min(len(sorted_vals) - 1, int(q * len(sorted_vals)))]


def measured(rows):
    """Rows the candidate actually answered. An unmeasured case (it was unreachable) says nothing
    about its quality, so it is counted apart and never scored as a fail."""
    return [r for r in rows if not r.get("unmeasured")]


def summarize(rows, usd_per_hour=0.0):
    """One model's run. `rate` is over attempts (a case repeated N times counts N), measured only.

    Cost is what running THIS model cost: the API spend it was billed, plus the time its node was
    busy answering it at `usd_per_hour` (a self-hosted model has no per-call price, only a node).
    What a Claude fallback spent answering for it is reported apart and never counted against it."""
    unmeasured = len(rows) - len(measured(rows))
    cost_rows, rows = rows, measured(rows)
    n = sum(r["n"] for r in rows)
    passes = sum(r["passes"] for r in rows)
    per_call = sorted(r["ms"] / r["n"] for r in rows if r["n"] and r.get("ms") is not None)
    out_tokens = sum(r.get("out_tokens") or 0 for r in rows)
    busy_ms = sum(r.get("node_ms") or 0 for r in rows if r.get("out_tokens"))
    api = sum(r.get("cost_usd") or 0 for r in cost_rows)
    node_ms = sum(r.get("node_ms") or 0 for r in cost_rows)
    node_usd = node_ms / 3_600_000 * (usd_per_hour or 0)
    areas = {}
    for r in rows:
        a = areas.setdefault(r["area"], {"n": 0, "passes": 0, "cases": 0, "cost_usd": 0.0})
        a["n"] += r["n"]
        a["passes"] += r["passes"]
        a["cases"] += 1
        a["cost_usd"] += r.get("cost_usd") or 0
    for a in areas.values():
        a["rate"] = a["passes"] / a["n"] if a["n"] else 0.0
        a["low_sample"] = a["cases"] < LOW_SAMPLE
    return {
        "cases": len(rows), "n": n, "passes": passes, "unmeasured": unmeasured,
        "rate": passes / n if n else 0.0,
        "flaky": sum(1 for r in rows if 0 < r["passes"] < r["n"]),
        "fell_back": sum(1 for r in rows if r.get("fell_back")),
        "api_usd": api, "node_ms": node_ms, "node_usd": node_usd, "usd_per_hour": usd_per_hour,
        "fallback_usd": sum(r.get("fallback_usd") or 0 for r in cost_rows),
        "cost_usd": api + node_usd,
        "ms_p50": round(_pct(per_call, 0.5)), "ms_p95": round(_pct(per_call, 0.95)),
        # end to end: generated tokens over the time the model was busy answering, prefill included
        "out_tokens": out_tokens,
        "tok_s": round(out_tokens / (busy_ms / 1000)) if out_tokens and busy_ms else None,
        "areas": areas,
    }


def _share(r):
    return r["passes"] / r["n"] if r["n"] else 0.0


def _times(base, cand, lower_is_better, words):
    """('same'|'N× word'|'N% word', tone) for a metric where `cand` / `base` is the ratio."""
    if base == cand:
        return "about the same", "flat"
    if not base or not cand:
        better = (cand < base) if lower_is_better else (cand > base)
        return (words[0] if better else words[1]), ("good" if better else "bad")
    r = base / cand if lower_is_better else cand / base      # >1 = the candidate wins
    if 0.85 <= r <= 1.18:
        return "about the same", "flat"
    big = max(r, 1 / r)
    amount = f"{big:.0f}×" if big >= 2 else f"{abs(big - 1) * 100:.0f}%"
    return f"{amount} {words[0] if r > 1 else words[1]}", ("good" if r > 1 else "bad")


def unpriced(s):
    """A self-hosted model that was busy but has no node price: its cost is UNKNOWN, not zero."""
    return s["node_ms"] > 0 and not s["usd_per_hour"] and not s["api_usd"]


def metrics(base, cand):
    """The three things a person weighs, candidate against incumbent, in plain words.
    `base`/`cand` are `summarize` dicts. `tone` is good|bad|flat from the candidate's side."""
    d = cand["rate"] - base["rate"]
    if abs(d) < 0.02:
        acc, tone = "as accurate", "flat"
    else:
        acc, tone = f"{abs(d) * 100:.0f} points {'more' if d > 0 else 'less'} accurate", \
            ("good" if d > 0 else "bad")
    cost, ctone = _times(base["cost_usd"], cand["cost_usd"], True, ("cheaper", "costlier"))
    if cand["cost_usd"] == 0 < base["cost_usd"]:
        cost = "free"
    if unpriced(base) or unpriced(cand):
        cost, ctone = "cost unknown: set the node price", "flat"
    speed, stone = _times(base["ms_p50"], cand["ms_p50"], True, ("faster", "slower"))
    if base.get("tok_s") and cand.get("tok_s"):
        tput, ttone = _times(base["tok_s"], cand["tok_s"], False, ("faster output", "slower output"))
    else:   # an old run, or a model whose endpoint reports no usage
        tput, ttone = "not measured", "flat"
    return [
        {"key": "accuracy", "label": "Accuracy", "cand": cand["rate"], "base": base["rate"],
         "text": acc, "tone": tone},
        {"key": "cost", "label": "Cost of the run", "cand": cand["cost_usd"], "base": base["cost_usd"],
         "text": cost, "tone": ctone},
        {"key": "speed", "label": "Speed per call", "cand": cand["ms_p50"], "base": base["ms_p50"],
         "text": speed, "tone": stone},
        {"key": "throughput", "label": "Output tokens/s", "cand": cand.get("tok_s"), "base": base.get("tok_s"),
         "text": tput, "tone": ttone},
    ]


def compare(base_rows, cand_rows, base_price=0.0, cand_price=0.0):
    """Candidate vs incumbent, per area and overall, over the cases BOTH answered."""
    base = {r["case_id"]: r for r in measured(base_rows)}
    cand = {r["case_id"]: r for r in measured(cand_rows)}
    shared = sorted(base.keys() & cand.keys())
    gained, lost = [], []
    by_area = {}
    for cid in shared:
        d = _share(cand[cid]) - _share(base[cid])
        a = by_area.setdefault(cand[cid]["area"], {"gained": [], "lost": [], "cases": 0})
        a["cases"] += 1
        if d >= 0.5:
            gained.append(cid)
            a["gained"].append(cid)
        elif d <= -0.5:
            lost.append(cid)
            a["lost"].append(cid)

    def verdict(g, l_):
        net = len(g) - len(l_)
        return BETTER if net >= MIN_NET else WORSE if net <= -MIN_NET else SAME

    for a in by_area.values():
        a["verdict"] = verdict(a["gained"], a["lost"])
        a["low_sample"] = a["cases"] < LOW_SAMPLE
    out = {
        "shared": len(shared), "only_base": len(base.keys() - cand.keys()),
        "only_cand": len(cand.keys() - base.keys()),
        "verdict": verdict(gained, lost), "gained": gained, "lost": lost, "areas": by_area,
        "base": summarize([base[c] for c in shared], base_price),
        "cand": summarize([cand[c] for c in shared], cand_price),
    }
    out["metrics"] = metrics(out["base"], out["cand"])
    return out


def frontier(points):
    """Labels no other model beats on BOTH axes (>= pass rate AND <= cost, one strictly). A local
    model costing 0 is on it by definition, so a free-but-bad point is shown, never crowned."""
    out = set()
    for a in points:
        dominated = any(b is not a and b["rate"] >= a["rate"] and b["cost_usd"] <= a["cost_usd"]
                        and (b["rate"] > a["rate"] or b["cost_usd"] < a["cost_usd"])
                        for b in points)
        if not dominated:
            out.add(a["label"])
    return out


def build(rows_by_label, base=None, prices=None):
    """The ONE report both the CLI and the UI render: a summary per model, the pareto frontier,
    and each non-incumbent compared to `base` (None = no comparison)."""
    prices = prices or {}
    models = [{"label": k, **summarize(v, prices.get(k, 0.0))} for k, v in rows_by_label.items()]
    models.sort(key=lambda m: (-m["rate"], m["cost_usd"]))
    best = frontier(models)
    for m in models:
        m["frontier"] = m["label"] in best
    compare_to = {}
    if base in rows_by_label:
        for k, v in rows_by_label.items():
            if k != base:
                compare_to[k] = compare(rows_by_label[base], v, prices.get(base, 0.0),
                                        prices.get(k, 0.0))
    return {"base": base if base in rows_by_label else None, "models": models,
            "compare": compare_to}
