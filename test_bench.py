"""bench.py's pure report, its store, and its pinning. Spends no tokens."""
import json
import os
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

import bench
import bench_report
import bench_store
import server
from test_support import setUpModule  # noqa: F401 - unittest calls it per module


def _row(case, passes, n=1, area="route", ms=1000, cost=0.01, fell=False, node_ms=0, fb=0.0):
    return {"case_id": case, "area": area, "n": n, "passes": passes, "ms": ms,
            "cost_usd": cost, "fell_back": fell, "node_ms": node_ms, "fallback_usd": fb}


class ReportTests(unittest.TestCase):
    def test_summary_counts_attempts_and_flaky_cases(self):
        s = bench_report.summarize([_row("a", 2, 2), _row("b", 1, 2), _row("c", 0, 2)])
        self.assertEqual((s["n"], s["passes"], s["flaky"]), (6, 3, 1))
        self.assertEqual(s["rate"], 0.5)

    def test_one_flipped_case_is_not_a_verdict(self):
        base = [_row("a", 1), _row("b", 1), _row("c", 1)]
        cand = [_row("a", 0), _row("b", 1), _row("c", 1)]
        self.assertEqual(bench_report.compare(base, cand)["verdict"], bench_report.SAME)

    def test_two_net_losses_is_worse_and_names_the_cases(self):
        base = [_row("a", 1), _row("b", 1), _row("c", 1)]
        cand = [_row("a", 0), _row("b", 0), _row("c", 1)]
        c = bench_report.compare(base, cand)
        self.assertEqual((c["verdict"], c["lost"]), (bench_report.WORSE, ["a", "b"]))

    def test_gains_offset_losses(self):
        base = [_row("a", 1), _row("b", 0), _row("c", 0), _row("d", 1)]
        cand = [_row("a", 0), _row("b", 1), _row("c", 1), _row("d", 1)]
        self.assertEqual(bench_report.compare(base, cand)["verdict"], bench_report.SAME)

    def test_only_shared_cases_are_compared(self):
        c = bench_report.compare([_row("a", 1), _row("x", 0)], [_row("a", 1), _row("y", 1)])
        self.assertEqual((c["shared"], c["only_base"], c["only_cand"]), (1, 1, 1))

    def test_small_area_is_flagged_never_trusted(self):
        c = bench_report.compare([_row("a", 1)], [_row("a", 1)])
        self.assertTrue(c["areas"]["route"]["low_sample"])

    def test_empty_input_does_not_divide_by_zero(self):
        s = bench_report.summarize([])
        self.assertEqual((s["rate"], s["ms_p50"]), (0.0, 0))


class UnmeasuredReportTests(unittest.TestCase):
    def test_an_unmeasured_case_is_counted_apart_never_as_a_fail(self):
        rows = [_row("a", 1), _row("b", 0), dict(_row("c", 0), unmeasured=1)]
        s = bench_report.summarize(rows)
        self.assertEqual((s["passes"], s["n"], s["unmeasured"]), (1, 2, 1))
        self.assertEqual(s["rate"], 0.5)

    def test_a_case_unmeasured_on_either_side_is_left_out_of_the_comparison(self):
        base = [_row("a", 1), _row("b", 1), _row("c", 1)]
        cand = [_row("a", 1), dict(_row("b", 0), unmeasured=1), dict(_row("c", 0), unmeasured=1)]
        c = bench_report.compare(base, cand)
        self.assertEqual((c["shared"], c["lost"]), (1, []))


class ThroughputReportTests(unittest.TestCase):
    def test_tokens_per_second_is_generated_tokens_over_busy_time(self):
        rows = [dict(_row("a", 1, node_ms=2000), out_tokens=100),
                dict(_row("b", 1, node_ms=3000), out_tokens=200)]
        self.assertEqual(bench_report.summarize(rows)["tok_s"], 60)

    def test_busy_time_with_no_usage_reported_is_left_out_not_counted_as_zero(self):
        rows = [dict(_row("a", 1, node_ms=2000), out_tokens=100), _row("b", 1, node_ms=8000)]
        self.assertEqual(bench_report.summarize(rows)["tok_s"], 50)

    def test_an_old_run_without_token_counts_reads_not_measured(self):
        s = bench_report.summarize([_row("a", 1, node_ms=2000)])
        self.assertIsNone(s["tok_s"])
        m = {x["key"]: x for x in bench_report.metrics(s, s)}["throughput"]
        self.assertEqual((m["text"], m["tone"]), ("not measured", "flat"))

    def test_higher_throughput_is_good_for_the_candidate(self):
        base = bench_report.summarize([dict(_row("a", 1, node_ms=1000), out_tokens=20)])
        cand = bench_report.summarize([dict(_row("a", 1, node_ms=1000), out_tokens=60)])
        m = {x["key"]: x for x in bench_report.metrics(base, cand)}["throughput"]
        self.assertEqual((m["text"], m["tone"]), ("3× faster output", "good"))


class StoreTests(unittest.TestCase):
    def test_round_trip_and_run_summary(self):
        rid = "t-" + bench_store.new_run_id()
        for cid, p in (("route-a", 1), ("route-b", 0)):
            bench_store.add(rid, "m1", "model-1", cid, "route", n=1, passes=p, ms=1500,
                            cost_usd=0.02, fell_back=False, detail="x")
        got = bench_store.rows(run_id=rid)
        self.assertEqual([r["case_id"] for r in got], ["route-a", "route-b"])
        top = [r for r in bench_store.runs() if r["run_id"] == rid][0]
        self.assertEqual((top["cases"], top["passes"], top["n"]), (2, 1, 2))


class BenchWiringTests(unittest.TestCase):
    def test_area_is_the_case_id_prefix(self):
        self.assertEqual(bench.area_of("route-user-cap-beats-bundled"), "route")

    def test_known_answer_stability_fixtures_become_cases_and_borderline_do_not(self):
        ids = [c[0] for c in bench._cases()]
        self.assertIn("judge-bad-promise-no-work", ids)
        self.assertNotIn("judge-borderline-unverified-prod-row", ids)

    def test_every_pinned_tier_is_a_gateway_task(self):
        import gateway
        self.assertTrue(set(bench.PINNED) <= set(gateway.TASKS))

    def test_render_names_the_verdict_and_lost_cases(self):
        out = bench.render({"old": [_row("a", 1), _row("b", 1)],
                            "new": [_row("a", 0), _row("b", 0)]}, base="old")
        self.assertIn("new vs old  ->  WORSE", out)
        self.assertIn("lost: a", out)


class FrontierAndBuildTests(unittest.TestCase):
    def _m(self, label, rate, cost):
        return {"label": label, "rate": rate, "cost_usd": cost}

    def test_a_model_beaten_on_both_axes_is_off_the_frontier(self):
        pts = [self._m("a", .9, .02), self._m("b", .9, .50), self._m("c", .3, 0.0)]
        self.assertEqual(bench_report.frontier(pts), {"a", "c"})

    def test_equal_points_do_not_knock_each_other_off(self):
        pts = [self._m("a", .8, .1), self._m("b", .8, .1)]
        self.assertEqual(bench_report.frontier(pts), {"a", "b"})

    def test_build_sorts_best_first_and_compares_every_other_to_the_base(self):
        rep = bench_report.build({"old": [_row("a", 1), _row("b", 1)],
                                  "new": [_row("a", 0), _row("b", 0)]}, "old")
        self.assertEqual([m["label"] for m in rep["models"]], ["old", "new"])
        self.assertEqual(list(rep["compare"]), ["new"])
        self.assertEqual(rep["compare"]["new"]["verdict"], bench_report.WORSE)

    def test_an_unknown_base_compares_nothing_rather_than_raising(self):
        rep = bench_report.build({"x": [_row("a", 1)]}, "nope")
        self.assertEqual((rep["base"], rep["compare"]), (None, {}))


class NodeCostTests(unittest.TestCase):
    def test_a_local_run_is_priced_from_the_time_its_node_was_busy(self):
        rows = [_row("a", 1, cost=0, node_ms=1_800_000), _row("b", 1, cost=0, node_ms=1_800_000)]
        s = bench_report.summarize(rows, usd_per_hour=2.0)          # 1h busy at $2/h
        self.assertAlmostEqual(s["cost_usd"], 2.0)
        self.assertAlmostEqual(s["node_usd"], 2.0)

    def test_a_cheaper_node_is_cheaper_even_if_it_is_slower(self):
        big = [_row("a", 1, cost=0, node_ms=600_000)]               # fast, expensive node
        small = [_row("a", 1, cost=0, node_ms=1_200_000)]           # twice as slow, far cheaper node
        c = bench_report.compare(big, small, base_price=8.0, cand_price=1.0)
        self.assertEqual(c["metrics"][1]["tone"], "good")
        self.assertIn("cheaper", c["metrics"][1]["text"])

    def test_what_a_fallback_spent_is_never_the_candidates_cost(self):
        s = bench_report.summarize([_row("a", 0, cost=0, fell=True, fb=0.04)])
        self.assertEqual((s["cost_usd"], s["fallback_usd"]), (0, 0.04))

    def test_a_busy_node_with_no_price_is_unknown_not_free(self):
        local = bench_report.summarize([_row("a", 1, cost=0, node_ms=60_000)])
        self.assertTrue(bench_report.unpriced(local))
        paid = bench_report.summarize([_row("a", 1, cost=0.02)])
        self.assertFalse(bench_report.unpriced(paid))
        m = {x["key"]: x for x in bench_report.metrics(paid, local)}
        self.assertIn("unknown", m["cost"]["text"])

    def test_the_cli_report_prices_the_node_like_the_page(self):
        rows = {"qwen": [_row("a", 1, cost=0, node_ms=3_600_000)]}
        self.assertIn("2.000", bench.render(rows, None, {"qwen": 2.0}))

    def test_the_price_is_applied_at_report_time_so_editing_it_reprices_old_runs(self):
        rows = {"qwen": [_row("a", 1, cost=0, node_ms=3_600_000)]}
        self.assertEqual(bench_report.build(rows, None, {"qwen": 1.5})["models"][0]["cost_usd"], 1.5)
        self.assertEqual(bench_report.build(rows, None, {"qwen": 3.0})["models"][0]["cost_usd"], 3.0)


class MetricsTests(unittest.TestCase):
    def _s(self, rate, cost, ms):
        return {"rate": rate, "cost_usd": cost, "ms_p50": ms, "api_usd": cost, "node_ms": 0,
                "usd_per_hour": 0}

    def _by(self, base, cand):
        return {m["key"]: m for m in bench_report.metrics(base, cand)}

    def test_cheaper_faster_and_equal_accuracy_reads_as_all_good(self):
        m = self._by(self._s(.9, .50, 7000), self._s(.9, .02, 3000))
        self.assertEqual((m["accuracy"]["text"], m["accuracy"]["tone"]), ("as accurate", "flat"))
        self.assertEqual((m["cost"]["text"], m["cost"]["tone"]), ("25× cheaper", "good"))
        self.assertEqual((m["speed"]["text"], m["speed"]["tone"]), ("2× faster", "good"))

    def test_a_free_candidate_against_a_paid_baseline_says_free(self):
        m = self._by(self._s(.9, .50, 7000), self._s(.3, 0, 200))
        self.assertEqual(m["cost"]["text"], "free")
        self.assertEqual((m["accuracy"]["text"], m["accuracy"]["tone"]), ("60 points less accurate", "bad"))

    def test_a_dearer_slower_candidate_is_bad_on_both(self):
        m = self._by(self._s(.8, .02, 1000), self._s(.9, .50, 3000))
        self.assertEqual((m["cost"]["tone"], m["speed"]["tone"], m["accuracy"]["tone"]),
                         ("bad", "bad", "good"))

    def test_within_noise_is_about_the_same_not_a_percentage(self):
        m = self._by(self._s(.9, .100, 5000), self._s(.9, .105, 5200))
        self.assertEqual((m["cost"]["text"], m["speed"]["text"]), ("about the same", "about the same"))

    def test_compare_carries_the_metrics_the_ui_draws(self):
        c = bench_report.compare([_row("a", 1, cost=.5)], [_row("a", 1, cost=.01)])
        keys = [m["key"] for m in c["metrics"]]
        self.assertEqual(keys, ["accuracy", "cost", "speed", "throughput"])
        # a metric with no formatter in benchVal throws while the page renders the card
        import re
        import test_support
        fmt = re.search(r"const benchVal=\{([^}]*)\}", test_support.ui_src()).group(1)
        self.assertEqual(sorted(re.findall(r"(\w+):", fmt)), sorted(keys))


class StoreMigrationTests(unittest.TestCase):
    def test_a_table_made_before_the_what_column_gains_it_and_keeps_its_rows(self):
        import sqlite3
        conn = sqlite3.connect(":memory:")
        conn.execute("""CREATE TABLE bench_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT,
            at TEXT, label TEXT, model TEXT, case_id TEXT, area TEXT, n INTEGER, passes INTEGER,
            ms INTEGER, cost_usd REAL, fell_back INTEGER, detail TEXT)""")
        conn.execute("INSERT INTO bench_runs (run_id, label, case_id) VALUES ('old','m','c')")
        bench_store.schema(conn)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(bench_runs)")]
        self.assertIn("what", cols)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM bench_runs").fetchone()[0], 1)


class DeleteTests(unittest.TestCase):
    def _seed(self, rid):
        for lbl in ("a", "b"):
            bench_store.add(rid, lbl, lbl, "route-x", "route", n=1, passes=1, ms=1, cost_usd=0,
                            fell_back=False)

    def test_deleting_a_run_leaves_the_others_and_the_prices(self):
        self._seed("d-one"); self._seed("d-two"); bench_store.set_price("a", 1.0)
        self.assertEqual(bench_store.delete_run("d-one"), 2)
        self.assertEqual(bench_store.rows(run_id="d-one"), [])
        self.assertEqual(len(bench_store.rows(run_id="d-two")), 2)
        self.assertEqual(bench_store.prices().get("a"), 1.0)
        bench_store.set_price("a", 0)

    def test_clear_removes_every_result_but_keeps_prices(self):
        self._seed("d-three"); bench_store.set_price("a", 2.0)
        bench_store.clear()
        self.assertEqual(bench_store.rows(), [])
        self.assertEqual(bench_store.prices().get("a"), 2.0)
        bench_store.set_price("a", 0)


class PriceTests(unittest.TestCase):
    def test_set_read_and_clear(self):
        bench_store.set_price("qwen-x", 1.25)
        self.assertEqual(bench_store.prices()["qwen-x"], 1.25)
        bench_store.set_price("qwen-x", 0)
        self.assertNotIn("qwen-x", bench_store.prices())


class StatusTests(unittest.TestCase):
    def setUp(self):
        bench_store.begin("seed", "m", 1, os.getpid())
        bench_store.finish("done")

    def test_a_live_bench_holds_the_single_slot(self):
        self.assertTrue(bench_store.begin("r1", "m", 4, os.getpid()))
        self.assertFalse(bench_store.begin("r2", "m", 4, os.getpid()))
        bench_store.progress(2, "m2")
        st = bench_store.status()
        self.assertEqual((st["done"], st["label"], st["state"]), (2, "m2", "running"))
        bench_store.finish("done")
        self.assertTrue(bench_store.begin("r3", "m", 1, os.getpid()))

    def test_a_crashed_bench_reads_as_died_and_frees_the_slot(self):
        self.assertTrue(bench_store.begin("r4", "m", 4, 2 ** 22 + 12345))   # no such pid
        self.assertEqual(bench_store.status()["state"], "died")
        self.assertTrue(bench_store.begin("r5", "m", 1, os.getpid()))


class BenchRunTests(unittest.TestCase):
    def test_every_model_is_benched_under_one_run_and_progress_ends_done(self):
        cases = [("route-a", "route", {}), ("route-b", "route", {})]
        pool = {"pool": [{"name": "m1", "provider": "claude", "model": "m1"},
                         {"name": "m2", "provider": "claude", "model": "m2"}], "assign": {}}
        with mock.patch.object(bench, "_cases", return_value=cases), \
                mock.patch("gateway.load", return_value=pool), \
                mock.patch.object(bench.regress, "_pin_judge"), \
                mock.patch.object(bench.regress, "_run_one", return_value=(1, 1, ["PASS"])):
            self.assertEqual(bench.run(["m1", "m2"], 1, "", "t-multi"), 0)
        rows = bench_store.rows(run_id="t-multi")
        self.assertEqual(sorted((r["label"], r["case_id"]) for r in rows),
                         [("m1", "route-a"), ("m1", "route-b"), ("m2", "route-a"), ("m2", "route-b")])
        st = bench_store.status()
        self.assertEqual((st["state"], st["done"], st["total"]), ("done", 4, 4))

    def test_a_crash_mid_run_records_failed_not_running(self):
        pool = {"pool": [{"name": "m1", "provider": "claude", "model": "m1"}], "assign": {}}
        with mock.patch.object(bench, "_cases", return_value=[("route-a", "route", {})]), \
                mock.patch("gateway.load", return_value=pool), \
                mock.patch.object(bench.regress, "_pin_judge"), \
                mock.patch.object(bench.regress, "_run_one", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                bench.run(["m1"], 1, "", "t-crash")
        self.assertEqual(bench_store.status()["state"], "failed")

    def test_the_ledger_splits_what_the_candidate_served_from_what_a_fallback_spent(self):
        pool = {"pool": [{"name": "qwen", "provider": "openai", "model": "qwen"}], "assign": {}}
        calls = [{"model": "qwen", "fell_back": 0, "cost_usd": 0, "duration_ms": 400},
                 {"model": "qwen", "fell_back": 0, "cost_usd": 0, "duration_ms": 600},
                 {"model": "claude-sonnet", "fell_back": 1, "cost_usd": 0.03, "duration_ms": 9000},
                 {"model": "claude-haiku", "fell_back": 0, "cost_usd": 0.5, "duration_ms": 100}]
        with mock.patch.object(bench, "_cases", return_value=[("route-a", "route", {})]), \
                mock.patch("gateway.load", return_value=pool), \
                mock.patch("gateway.model_id", return_value="qwen"), \
                mock.patch("ledger.since", return_value=calls), \
                mock.patch.object(bench.regress, "_pin_judge"), \
                mock.patch.object(bench.regress, "_run_one", return_value=(1, 1, ["PASS"])):
            bench.run(["qwen"], 1, "", "t-split")
        row = bench_store.rows(run_id="t-split")[0]
        self.assertEqual((row["node_ms"], row["cost_usd"], row["fallback_usd"]), (1000, 0, 0.03))

    def test_only_the_tokens_the_candidate_generated_are_its_throughput(self):
        pool = {"pool": [{"name": "qwen", "provider": "openai", "model": "qwen"}], "assign": {}}
        calls = [{"model": "qwen", "fell_back": 0, "cost_usd": 0, "duration_ms": 2000, "out_tokens": 100},
                 {"model": "claude-sonnet", "fell_back": 1, "cost_usd": 0.03, "duration_ms": 900,
                  "out_tokens": 999}]
        with mock.patch.object(bench, "_cases", return_value=[("route-a", "route", {})]), \
                mock.patch("gateway.load", return_value=pool), \
                mock.patch("gateway.model_id", return_value="qwen"), \
                mock.patch("ledger.since", return_value=calls), \
                mock.patch.object(bench.regress, "_pin_judge"), \
                mock.patch.object(bench.regress, "_run_one", return_value=(1, 1, ["PASS"])):
            bench.run(["qwen"], 1, "", "t-tps")
        row = bench_store.rows(run_id="t-tps")[0]
        self.assertEqual(row["out_tokens"], 100)
        self.assertEqual(bench_report.summarize([row])["tok_s"], 50)

    def test_a_case_answered_by_claude_instead_of_the_candidate_scores_zero(self):
        import gateway
        pool = {"pool": [{"name": "qwen", "provider": "openai", "model": "qwen"}], "assign": {}}

        def fell_back(case, repeats):
            gateway._LAST["verify"] = {"model": "qwen → claude (fallback)", "fell_back": True}
            return 1, 1, ["PASS"]

        with mock.patch.object(bench, "_cases", return_value=[("judge-x", "judge", {})]), \
                mock.patch("gateway.load", return_value=pool), \
                mock.patch.object(bench.regress, "_pin_judge"), \
                mock.patch.object(bench.regress, "_run_one", side_effect=fell_back):
            bench.run(["qwen"], 1, "", "t-fell")
        row = bench_store.rows(run_id="t-fell")[0]
        self.assertEqual((row["passes"], row["fell_back"]), (0, 1))

    def _down(self):
        import gateway
        gateway._local_down_until["qwen"] = 9e9
        gateway._LAST["routing"] = {"model": "qwen ⛔ (strict stop)", "fell_back": False,
                                    "unreached": True}
        return 0, 1, ["FAIL    0.0s  raised LocalFallbackDisabled"]

    def _bench(self, run_id, cases, side_effect):
        pool = {"pool": [{"name": "qwen", "provider": "openai", "model": "qwen"}], "assign": {}}
        with mock.patch.object(bench, "_cases", return_value=cases), \
                mock.patch("gateway.load", return_value=pool), \
                mock.patch.object(bench.regress, "_pin_judge"), \
                mock.patch.object(bench.regress, "_run_one", side_effect=side_effect):
            bench.run(["qwen"], 1, "", run_id)
        return {r["case_id"]: r for r in bench_store.rows(run_id=run_id)}

    def test_one_outage_is_not_scored_and_does_not_fail_the_cases_after_it(self):
        # one TLS timeout marked the model down 120s, and 38 later cases failed in 0.0s
        import gateway
        seen = []

        def run_one(case, repeats):
            seen.append(case["id"])
            if case["id"] == "a":
                return self._down()
            self.assertNotIn("qwen", gateway._local_down_until)
            return 1, 1, ["PASS"]

        rows = self._bench("t-outage", [("route-a", "route", {"id": "a"}),
                                        ("route-b", "route", {"id": "b"})], run_one)
        self.assertEqual(seen, ["a", "a", "b"])                          # retried once
        a, b = rows["route-a"], rows["route-b"]
        self.assertEqual((a["passes"], a["unmeasured"], a["fell_back"]), (0, 1, 0))
        self.assertEqual((b["passes"], b["unmeasured"]), (1, 0))

    def test_a_dead_endpoint_stops_being_asked_after_a_streak(self):
        seen = []

        def run_one(case, repeats):
            seen.append(case["id"])
            return self._down()

        ids = [chr(97 + k) for k in range(bench.DEAD_AFTER + 2)]
        rows = self._bench("t-dead", [(f"route-{x}", "route", {"id": x}) for x in ids], run_one)
        self.assertEqual(len(seen), 2 * bench.DEAD_AFTER)       # the rest cost no timeouts
        self.assertTrue(all(r["unmeasured"] and not r["passes"] for r in rows.values()))
        self.assertEqual(len(rows), len(ids))

    def test_a_reached_case_resets_the_dead_streak(self):
        seen = []

        def run_one(case, repeats):
            seen.append(case["id"])
            return (1, 1, ["PASS"]) if case["id"] == "ok" else self._down()

        down = [f"d{k}" for k in range(bench.DEAD_AFTER - 1)]
        ids = down + ["ok"] + down
        self._bench("t-streak", [(f"route-{x}{k}", "route", {"id": x}) for k, x in enumerate(ids)],
                    run_one)
        self.assertEqual(len(seen), 4 * (bench.DEAD_AFTER - 1) + 1)   # nothing skipped

    def test_an_outage_that_clears_on_the_retry_is_measured(self):
        tries = []

        def run_one(case, repeats):
            tries.append(1)
            return self._down() if len(tries) == 1 else (1, 1, ["PASS"])

        row = self._bench("t-flap", [("route-a", "route", {})], run_one)["route-a"]
        self.assertEqual((row["passes"], row["unmeasured"]), (1, 0))

    def test_strict_fallback_is_scoped_to_the_run_not_leaked_to_the_process(self):
        pool = {"pool": [{"name": "m1", "provider": "claude", "model": "m1"}], "assign": {}}
        seen = []
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OTTO_LOCAL_FALLBACK", None)
            with mock.patch.object(bench, "_cases", return_value=[("route-a", "route", {})]), \
                    mock.patch("gateway.load", return_value=pool), \
                    mock.patch.object(bench.regress, "_pin_judge"), \
                    mock.patch.object(bench.regress, "_run_one",
                                      side_effect=lambda c, n: (seen.append(
                                          os.environ.get("OTTO_LOCAL_FALLBACK")), (1, 1, []))[1]):
                bench.run(["m1"], 1, "", "t-env")
            self.assertEqual(seen, ["0"])
            self.assertNotIn("OTTO_LOCAL_FALLBACK", os.environ)

    def test_an_unknown_label_starts_nothing(self):
        with mock.patch("gateway.load", return_value={"pool": [], "assign": {}}):
            self.assertEqual(bench.run(["ghost"], 1, "", "t-none"), 1)
        self.assertEqual(bench_store.rows(run_id="t-none"), [])


class BenchHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.httpd.daemon_threads = True
        cls.base = "http://127.0.0.1:%d" % cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _get(self, path):
        with urllib.request.urlopen(self.base + path) as r:
            return json.loads(r.read())

    def _post(self, path, body):
        req = urllib.request.Request(self.base + path, json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def _pool(self, *names):
        return {"pool": [{"name": n, "provider": "claude", "model": n} for n in names],
                "assign": {"routing": names[0]}}

    def test_models_listing_hides_embedding_models_and_names_the_incumbent(self):
        pool = self._pool("sonnet", "embeddinggemma-2")
        with mock.patch("gateway.load", return_value=pool):
            d = self._get("/api/bench")
        self.assertEqual([m["label"] for m in d["models"]], ["sonnet"])
        self.assertEqual(d["incumbent"], "sonnet")

    def test_the_report_endpoint_is_bench_reports_own_dict(self):
        for lbl, p in (("old", 1), ("new", 0)):
            for cid in ("route-a", "route-b"):
                bench_store.add("t-http", lbl, lbl, cid, "route", n=1, passes=p, ms=10,
                                cost_usd=0.01, fell_back=False)
        bench_store.add("t-http", "old", "old", "route-c", "route", n=1, passes=1, ms=10,
                        cost_usd=0.01, fell_back=False, what="a thing it must do")
        d = self._get("/api/bench/report?run=t-http&vs=old")
        self.assertEqual(d["what"], {"route-c": "a thing it must do"})
        self.assertEqual(d["compare"]["new"]["verdict"], "WORSE")
        self.assertEqual([m["label"] for m in d["models"]], ["old", "new"])

    def test_run_refuses_a_label_outside_the_pool_and_a_hostile_prefix(self):
        with mock.patch("gateway.load", return_value=self._pool("sonnet")), \
                mock.patch("subprocess.Popen") as popen:
            self.assertEqual(self._post("/api/bench/run", {"models": ["../../etc/passwd"]})[0], 400)
            self.assertEqual(self._post("/api/bench/run", {"models": ["sonnet"],
                                                           "only": "x; rm -rf /"})[0], 400)
            self.assertEqual(self._post("/api/bench/run", {"models": []})[0], 400)
        popen.assert_not_called()

    def test_a_node_price_is_validated_and_only_for_pool_models(self):
        with mock.patch("gateway.load", return_value=self._pool("qwen")):
            self.assertEqual(self._post("/api/bench/price", {"model": "ghost", "usd_per_hour": 1})[0], 400)
            self.assertEqual(self._post("/api/bench/price", {"model": "qwen", "usd_per_hour": -3})[0], 400)
            self.assertEqual(self._post("/api/bench/price", {"model": "qwen", "usd_per_hour": "abc"})[0], 400)
            st, out = self._post("/api/bench/price", {"model": "qwen", "usd_per_hour": 2.5})
        self.assertEqual((st, out["prices"]["qwen"]), (200, 2.5))
        with mock.patch("gateway.load", return_value=self._pool("sonnet")):
            self.assertEqual(self._get("/api/bench")["prices"]["qwen"], 2.5)
        bench_store.set_price("qwen", 0)

    def test_delete_drops_a_finished_run_but_never_one_still_running(self):
        bench_store.add("t-del", "m", "m", "route-a", "route", n=1, passes=1, ms=1, cost_usd=0,
                        fell_back=False)
        bench_store.begin("t-live", "m", 2, os.getpid())
        self.assertEqual(self._post("/api/bench/delete", {"run": "t-live"})[0], 409)
        self.assertEqual(self._post("/api/bench/delete", {"all": True})[0], 409)
        self.assertEqual(self._post("/api/bench/delete", {"run": "t-del"}), (200, {"ok": True, "deleted": 1}))
        self.assertEqual(bench_store.rows(run_id="t-del"), [])
        bench_store.finish("done")
        self.assertEqual(self._post("/api/bench/delete", {"all": True})[0], 200)
        self.assertEqual(bench_store.rows(), [])

    def test_delete_refuses_a_hostile_run_id_and_an_empty_body(self):
        self.assertEqual(self._post("/api/bench/delete", {"run": "../../etc"})[0], 400)
        self.assertEqual(self._post("/api/bench/delete", {})[0], 400)

    def test_run_is_refused_under_the_global_pause(self):
        with mock.patch("gateway.load", return_value=self._pool("sonnet")), \
                mock.patch("estop.blocked", return_value=True), \
                mock.patch("subprocess.Popen") as popen:
            self.assertEqual(self._post("/api/bench/run", {"models": ["sonnet"]})[0], 409)
        popen.assert_not_called()

    def test_run_spawns_one_argv_list_per_model_and_a_second_is_refused_while_it_runs(self):
        spawned = []

        def fake_popen(argv, **kw):
            spawned.append(argv)
            bench_store.begin(argv[argv.index("--run") + 1], "sonnet", 4, os.getpid())

        with mock.patch("gateway.load", return_value=self._pool("sonnet", "haiku")), \
                mock.patch("subprocess.Popen", side_effect=fake_popen):
            st, out = self._post("/api/bench/run", {"models": ["sonnet", "haiku"], "repeats": 99})
            st2, _ = self._post("/api/bench/run", {"models": ["sonnet"]})
        self.assertEqual(st, 200)
        argv = spawned[0]
        self.assertIsInstance(argv, list)
        self.assertEqual([argv[i + 1] for i, a in enumerate(argv) if a == "--model"],
                         ["sonnet", "haiku"])
        self.assertEqual(argv[argv.index("-n") + 1], "5")        # clamped, never trusted
        self.assertEqual(st2, 409)
        bench_store.finish("done")


if __name__ == "__main__":
    unittest.main()
