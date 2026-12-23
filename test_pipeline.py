"""Otto unit tests — plan gate, ladder, verify and supervisor.

Shared fixtures and the reason this suite is split by layer: test_support.py.
"""
import ast
import contextlib
import glob
import inspect
import io
import itertools
import json
import subprocess
import os
import re
import shutil
import tempfile
import time
import unittest
from unittest import mock
import unittest.mock
import claude_cli
import config
import conventions
import engine
import gateway
import judging
import ladder
import local_runtime
import plans
import registry
import server
import workspace
import storage
import supervisor

try:                                       # the Temporal layer — absent under a bare python3
    import activities
    import workflows
    _HAS_TEMPORAL = True
except Exception:  # noqa: BLE001
    _HAS_TEMPORAL = False

import test_support
from test_support import setUpModule  # noqa: F401 - unittest calls it per module
from test_support import server_src, _SRV_MODULES
from test_support import (_Cap, _FAKE_MCP_SERVER, _cap_stub, _fake_embed, _patched_registry_dirs, _storage_hammer, ui_src, workflow_src)  # noqa: F401


class PlanPreviewAuditTests(unittest.TestCase):
    """The pre-approval preview is a full CLAUDE agentic pass with no local path — its spend
    must land in the audit trail (it was invisible: 'phases are local, where do my Claude
    credits go?')."""

    def test_preview_writes_a_plan_preview_audit_row(self):
        tmp = tempfile.mkdtemp(prefix="otto-prev-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        saved = (engine._DB, engine._claude)
        engine._DB = os.path.join(tmp, "otto.db")
        engine._claude = lambda *a, **k: {
            "result": "1. read the ticket\n2. edit server.py", "total_cost_usd": 0.42,
            "usage": {"input_tokens": 5, "output_tokens": 100, "cache_read_input_tokens": 9000}}
        try:
            cap = registry.Capability("custom", "worker", "implements tasks")
            preview = engine.plan_preview("fix the bug", cap, wid="web-test1")
            self.assertTrue(preview["plan"].startswith("1."))
            self.assertEqual(preview["cost"], 0.42)
            self.assertEqual(preview["tokens"]["output"], 100)
            rows = list(engine.iter_audit_entries())
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["outcome"], "plan_preview")
            self.assertEqual(rows[0]["workflow"], "web-test1")
            self.assertEqual(rows[0]["cost_usd"], 0.42)
            self.assertEqual(rows[0]["tokens"]["output"], 100)
        finally:
            engine._DB, engine._claude = saved


class PlanParseTests(unittest.TestCase):
    """Pure parse of the swarm planner's reply (no LLM) — issue #4."""

    def test_single_means_no_fanout(self):
        self.assertEqual(engine._parse_plan("SINGLE", 5), [])
        self.assertEqual(engine._parse_plan("", 5), [])

    def test_parses_numbered_subtasks(self):
        plan = engine._parse_plan("2: check the failing build\n5: open a ticket for it", 6)
        self.assertEqual(plan, [{"index": 2, "subtask": "check the failing build"},
                                {"index": 5, "subtask": "open a ticket for it"}])

    def test_tolerates_punctuation_and_brackets(self):
        plan = engine._parse_plan("[0] do A\n1) do B\n3 - do C", 4)
        self.assertEqual([p["index"] for p in plan], [0, 1, 3])
        self.assertEqual(plan[0]["subtask"], "do A")

    def test_drops_out_of_range_and_garbage_lines(self):
        plan = engine._parse_plan("9: out of range\nnot a task line\n1: keep me", 3)
        self.assertEqual(plan, [{"index": 1, "subtask": "keep me"}])


class StepParseTests(unittest.TestCase):
    """The pure plan-then-execute parser (engine._parse_steps / _toposort): normalize the
    strong planner's JSON into an ordered, dependency-sane step chain, or [] when unusable."""

    def _steps(self, objs):
        return engine._parse_steps(json.dumps(objs))

    def test_parses_and_normalizes_minimal_steps(self):
        steps = self._steps([{"id": "s1", "goal": "read the file"},
                             {"id": "s2", "goal": "edit the file", "needs": ["s1"]}])
        self.assertEqual([s["id"] for s in steps], ["s1", "s2"])
        self.assertEqual(steps[0]["needs"], [])
        self.assertEqual(steps[1]["needs"], ["s1"])
        self.assertEqual(steps[0]["produces"], "s1")   # defaults to the id

    def test_unparseable_or_empty_yields_no_plan(self):
        self.assertEqual(engine._parse_steps("not json at all"), [])
        self.assertEqual(engine._parse_steps(""), [])
        self.assertEqual(engine._parse_steps("[]"), [])

    def test_tolerates_json_fence_and_surrounding_prose(self):
        text = "Sure, here is the plan:\n```json\n[{\"goal\":\"do A\"},{\"goal\":\"do B\"}]\n```\nHope that helps."
        steps = engine._parse_steps(text)
        self.assertEqual([s["goal"] for s in steps], ["do A", "do B"])
        self.assertEqual([s["id"] for s in steps], ["s1", "s2"])   # ids synthesized when absent

    def test_accepts_steps_object_wrapper(self):
        steps = engine._parse_steps('{"steps":[{"goal":"a"},{"goal":"b"}]}')
        self.assertEqual([s["goal"] for s in steps], ["a", "b"])

    def test_strips_leaked_reasoning_before_json(self):
        text = "<think>let me plan this carefully</think>[{\"goal\":\"a\"},{\"goal\":\"b\"}]"
        self.assertEqual([s["goal"] for s in engine._parse_steps(text)], ["a", "b"])

    def test_drops_goalless_and_nondict_items(self):
        steps = self._steps([{"id": "s1", "goal": "keep"}, {"id": "s2", "goal": ""},
                             "garbage", {"id": "s3", "goal": "also keep"}])
        self.assertEqual([s["id"] for s in steps], ["s1", "s3"])

    def test_drops_dangling_and_self_needs(self):
        steps = self._steps([{"id": "s1", "goal": "a", "needs": ["s1", "nope"]},
                             {"id": "s2", "goal": "b", "needs": ["s1"]}])
        self.assertEqual(steps[0]["needs"], [])       # self + unknown dropped
        self.assertEqual(steps[1]["needs"], ["s1"])

    def test_reorders_into_dependency_order(self):
        # Declared out of order: s2 depends on s1 but comes first.
        steps = self._steps([{"id": "s2", "goal": "b", "needs": ["s1"]},
                             {"id": "s1", "goal": "a"}])
        self.assertEqual([s["id"] for s in steps], ["s1", "s2"])

    def test_cycle_yields_no_plan(self):
        steps = self._steps([{"id": "s1", "goal": "a", "needs": ["s2"]},
                             {"id": "s2", "goal": "b", "needs": ["s1"]}])
        self.assertEqual(steps, [])

    def test_duplicate_ids_dropped(self):
        steps = self._steps([{"id": "s1", "goal": "a"}, {"id": "s1", "goal": "dup"},
                             {"id": "s2", "goal": "b"}])
        self.assertEqual([s["id"] for s in steps], ["s1", "s2"])
        self.assertEqual(steps[0]["goal"], "a")

    def test_capped_at_max_steps(self):
        steps = engine._parse_steps(
            json.dumps([{"goal": f"g{i}"} for i in range(50)]), max_steps=5)
        self.assertEqual(len(steps), 5)

    def test_available_ids_are_valid_needs_targets(self):
        # A re-plan tail may reference an ALREADY-COMPLETED step id in `needs` (kept, not dropped).
        steps = engine._parse_steps(
            '[{"id":"r1","goal":"reuse done work","needs":["s1"]}]', available={"s1"})
        self.assertEqual(steps[0]["needs"], ["s1"])

    def test_new_step_shadowing_a_completed_id_is_dropped(self):
        steps = engine._parse_steps(
            '[{"id":"s1","goal":"shadow"},{"id":"r1","goal":"keep"}]', available={"s1"})
        self.assertEqual([s["id"] for s in steps], ["r1"])


class PlanStepsTests(unittest.TestCase):
    """engine.plan_steps end-to-end with the strong planner call stubbed: pins to Claude,
    returns the ordered chain, and falls through ([]) on a single-step / failed plan."""

    def setUp(self):
        self._orig = engine.gateway.plan_complete
        self._trace = engine.trace
        engine.trace = lambda *a, **k: None

    def tearDown(self):
        engine.gateway.plan_complete = self._orig
        engine.trace = self._trace

    def _cap(self):
        cap = registry.Capability("agent", "worker", "general implementer")
        cap.risk = "write"
        return cap

    def test_uses_strong_planner_and_returns_chain(self):
        seen = {}
        def fake(prompt):
            seen["prompt"] = prompt
            return '[{"id":"s1","goal":"read"},{"id":"s2","goal":"edit","needs":["s1"]}]'
        engine.gateway.plan_complete = fake
        steps = engine.plan_steps("refactor the module", self._cap())
        self.assertEqual([s["id"] for s in steps], ["s1", "s2"])
        self.assertIn("worker", seen["prompt"])        # executor described to the planner
        self.assertIn("Edit", seen["prompt"])          # write cap -> WRITE_TOOLS listed

    def test_single_step_plan_falls_through(self):
        engine.gateway.plan_complete = lambda prompt: '[{"goal":"one shot"}]'
        self.assertEqual(engine.plan_steps("tiny task", self._cap()), [])

    def test_planner_failure_falls_through(self):
        def boom(prompt):
            raise RuntimeError("claude down")
        engine.gateway.plan_complete = boom
        self.assertEqual(engine.plan_steps("x", self._cap()), [])

    def test_replan_returns_repaired_tail_referencing_done_work(self):
        seen = {}
        def fake(prompt):
            seen["prompt"] = prompt
            return '[{"id":"r1","goal":"smaller piece","needs":["s1"]}]'
        engine.gateway.plan_complete = fake
        done = [{"step": {"id": "s1", "goal": "did this"}, "result": "OUT1"}]
        failed = {"id": "s2", "goal": "too big"}
        tail = engine.replan_steps("task", self._cap(), done, failed, "it was too big", [])
        self.assertEqual([s["id"] for s in tail], ["r1"])
        self.assertEqual(tail[0]["needs"], ["s1"])          # completed id survived as a valid need
        self.assertIn("it was too big", seen["prompt"])     # critique threaded to the planner
        self.assertIn("OUT1", seen["prompt"])               # completed output available to reference

    def test_replan_failure_returns_empty(self):
        def boom(prompt):
            raise RuntimeError("down")
        engine.gateway.plan_complete = boom
        self.assertEqual(
            engine.replan_steps("t", self._cap(), [], {"id": "s1", "goal": "g"}, "c", []), [])


class StepPromptTests(unittest.TestCase):
    """Dependency-scoped injection (design decision #1): a step sees the goal header, its own
    goal/context, and ONLY the outputs of the steps it declared in `needs` — bounded."""

    def test_injects_only_declared_needs(self):
        step = {"id": "s3", "goal": "combine", "context": "be terse",
                "needs": ["s1"], "produces": "combo", "done_when": "one file written"}
        store = {"s1": "OUTPUT-ONE", "s2": "OUTPUT-TWO-unrelated"}
        p = engine._step_prompt("the big task", step, store)
        self.assertIn("the big task", p)            # goal header always present
        self.assertIn("combine", p)                 # this step's goal
        self.assertIn("be terse", p)                # context
        self.assertIn("one file written", p)        # done_when
        self.assertIn("OUTPUT-ONE", p)              # declared need injected
        self.assertNotIn("OUTPUT-TWO", p)           # undeclared prior output NOT injected

    def test_injected_artifact_is_truncated(self):
        big = "X" * 5000
        p = engine._step_prompt("t", {"id": "s2", "goal": "g", "context": "", "needs": ["s1"],
                                      "produces": "s2", "done_when": ""}, {"s1": big})
        self.assertLessEqual(p.count("X"), config.PLAN_ARTIFACT_CHARS)


class StepInputTruncationTests(unittest.TestCase):
    """An unmarked cut in a prompt that FEEDS work manufactures the defect it is then failed for.

    The rule already existed for prompts that JUDGE (`plans._clipped`), but the three places that
    hand a model prior work — a step's declared `needs`, the re-plan digest, the final synthesis —
    were bare slices. A step told "Output of prior step s4 (use this)" received a Helm release
    table cut mid-row with nothing saying so, so it either published a confident total over the
    rows it could see or refused the step outright; verify then failed it, and the retry could not
    fix a truncation Otto itself introduced. Marked cuts + a bound that clears a real artifact."""

    STEP = {"id": "s2", "goal": "g", "context": "", "needs": ["s1"], "produces": "s2",
            "done_when": ""}

    def test_a_cut_step_input_is_marked_as_cut(self):
        p = engine._step_prompt("t", self.STEP, {"s1": "ROW\n" * 4000})
        self.assertIn("CUT at", p, "a bare slice reads as the prior step's whole output")
        self.assertIn(str(config.PLAN_ARTIFACT_CHARS), p)

    def test_the_marker_forbids_building_a_total_on_the_hole(self):
        # The opposite instruction to the judge's marker: a judge must ignore what it cannot see,
        # an executor must NOT quietly compute over it. Both failure modes were observed.
        p = engine._step_prompt("t", self.STEP, {"s1": "ROW\n" * 4000})
        self.assertRegex(p, r"do not present a total, a diff or a complete list")
        self.assertIn("UNKNOWN, not absent", p)

    def test_an_uncut_step_input_carries_no_marker(self):
        # Marker noise on every step would train the model to ignore it.
        p = engine._step_prompt("t", self.STEP, {"s1": "short output"})
        self.assertIn("short output", p)
        self.assertNotIn("CUT at", p)

    def test_the_bound_clears_a_realistic_inventory_artifact(self):
        # 1500 chars did not fit one Helm release table, which is precisely the artifact plan-mode
        # fans out to produce. Rows are sized as the real ones were — fully-qualified release and
        # namespace plus chart version, status and timestamp — because a toy 40-char row fits the
        # OLD bound too and would prove nothing.
        table = "".join(
            f"| webapp-helm-signalling-service-{i:02d} | webapp-{i:02d} | signalling-service-1.14.{i} "
            f"| deployed | 2026-08-01 12:03:41 |\n" for i in range(20))
        self.assertGreater(len(table), 1500, "the fixture must exceed the bound this fixes")
        p = engine._step_prompt("t", self.STEP, {"s1": table})
        self.assertIn("signalling-service-19", p,
                      "a normal inventory step's deliverable must not be cut")
        self.assertNotIn("CUT at", p)

    def test_a_cut_replan_digest_is_marked(self):
        line = engine._step_digest({"id": "s1", "goal": "g"}, result="Y" * 40000)
        self.assertIn("CUT at", line)

    def test_a_percent_sign_in_a_step_survives_the_synthesis(self):
        # Threading the clipped body in via %-formatting looked equivalent and was not: a step
        # goal or output legitimately contains "%" ("cut spend by 20%"), and %-formatting a
        # string that has already interpolated it raises. Caught pre-merge, pinned here.
        import plans
        orig = plans.gateway.complete
        plans.gateway.complete = lambda tier, prompt, **kw: "merged"
        try:
            out = plans._synthesize_plan("t", [
                {"step": {"id": "s1", "goal": "cut GPU spend by 20% in prod-a"},
                 "result": "saved 15% (%s of budget)", "passed": True},
                {"step": {"id": "s2", "goal": "b"}, "result": "ok", "passed": True}])
        finally:
            plans.gateway.complete = orig
        self.assertEqual(out, "merged")

    def test_a_cut_step_output_is_marked_in_the_final_synthesis(self):
        # A silently-cut step output drops real outcomes (IDs, links, statuses) out of the answer
        # the user reads, with nothing to say the synthesis was working from a fragment.
        import plans
        seen = {}
        orig = plans.gateway.complete
        plans.gateway.complete = lambda tier, prompt, **kw: seen.setdefault("p", prompt) or "merged"
        try:
            plans._synthesize_plan("t", [
                {"step": {"id": "s1", "goal": "a"}, "result": "A" * 40000, "passed": True},
                {"step": {"id": "s2", "goal": "b"}, "result": "short", "passed": True}])
        finally:
            plans.gateway.complete = orig
        self.assertIn("CUT at", seen["p"])


class PlanModeGateTests(unittest.TestCase):
    """config.PLAN_MODE gating of plan_mode_active."""

    def setUp(self):
        self._mode = config.PLAN_MODE
        self._entry = engine.gateway.exec_model_entry

    def tearDown(self):
        config.PLAN_MODE = self._mode
        engine.gateway.exec_model_entry = self._entry

    def _cap(self):
        return registry.Capability("agent", "worker", "impl")

    def _set_executor(self, provider):
        engine.gateway.exec_model_entry = lambda name=None, cfg=None: {"provider": provider, "name": "m"}

    def test_off_never_engages(self):
        config.PLAN_MODE = "off"
        self._set_executor("local")
        self.assertFalse(engine.plan_mode_active(self._cap(), requested=True))

    def test_opt_in_only_when_requested(self):
        config.PLAN_MODE = "opt-in"
        self._set_executor("local")
        self.assertTrue(engine.plan_mode_active(self._cap(), requested=True))
        self.assertFalse(engine.plan_mode_active(self._cap(), requested=False))

    def test_auto_local_engages_on_local_executor(self):
        config.PLAN_MODE = "auto-local"
        self._set_executor("local")
        self.assertTrue(engine.plan_mode_active(self._cap()))
        self._set_executor("claude")
        self.assertFalse(engine.plan_mode_active(self._cap()))   # invisible on a Claude executor


class ConventionsTests(unittest.TestCase):
    """Repo-conventions digest (PR #251 post-mortem): the judged phases automatically see
    the target repo's own CLAUDE.md hard rules — always on, zero-config — with precedence
    over the request itself. Distillation is cached on the source file's mtime+size."""

    def setUp(self):
        import conventions
        self.conventions = conventions
        self.tmp = tempfile.mkdtemp(prefix="otto-conv-")
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, ".claude"))
        self._store = conventions._STORE
        conventions._STORE = os.path.join(self.tmp, "conventions.json")
        self._complete = gateway.complete
        self._trace = engine.trace
        engine.trace = lambda *a, **k: None

    def tearDown(self):
        self.conventions._STORE = self._store
        gateway.complete = self._complete
        engine.trace = self._trace
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_claude_md(self, text):
        with open(os.path.join(self.repo, ".claude", "CLAUDE.md"), "w") as f:
            f.write(text)

    def test_heuristic_extracts_constraint_lines(self):
        rules = self.conventions._heuristic_rules(
            "# Guide\nThe stack uses Terraform.\n"
            "Never declare random_password in a module.\n"
            "- Always run the tests before opening a PR.\n"
            "Never declare random_password in a module.\n")
        self.assertEqual(rules, ["Never declare random_password in a module.",
                                 "Always run the tests before opening a PR."])

    def test_digest_distills_once_and_caches_on_mtime(self):
        self._write_claude_md("Secrets doc.\nNever generate credentials in Terraform.\n")
        calls = []
        gateway.complete = lambda task, prompt: (calls.append(task),
                                                 "Never generate credentials in Terraform")[1]
        self.assertEqual(self.conventions.digest(self.repo),
                         ["Never generate credentials in Terraform"])
        self.assertEqual(self.conventions.digest(self.repo),
                         ["Never generate credentials in Terraform"])
        self.assertEqual(len(calls), 1, "second digest() must come from the cache")
        # Changing the file (size changes too) invalidates the cache.
        self._write_claude_md("Secrets doc, revised.\nNever generate credentials in Terraform.\n")
        self.conventions.digest(self.repo)
        self.assertEqual(len(calls), 2)

    def test_repo_without_claude_md_yields_nothing_and_no_calls(self):
        gateway.complete = lambda task, prompt: self.fail("must not call the model")
        self.assertEqual(self.conventions.digest(self.repo), [])
        self.assertIsNone(self.conventions.judge_block(self.repo))

    def test_gateway_failure_falls_back_to_heuristic(self):
        self._write_claude_md("Never push directly to main.\nSome prose.\n")

        def _boom(task, prompt):
            raise RuntimeError("gateway down")
        gateway.complete = _boom
        self.assertEqual(self.conventions.digest(self.repo), ["Never push directly to main."])

    def test_verify_injects_conventions_with_precedence(self):
        self._write_claude_md("Never generate credentials in Terraform.\n")
        prompts = {}

        def _fake(task, prompt):
            prompts.setdefault(task, []).append(prompt)
            return ("Never generate credentials in Terraform" if task == "memory" else "PASS")
        gateway.complete = _fake
        cap = registry.Capability("agent", "sre-minion", "implements issues")
        verdict = engine.verify("do the ticket", cap, "done", project=self.repo)
        self.assertTrue(verdict["passed"])
        prompt = prompts["verify"][0]
        self.assertIn("REPO CONVENTIONS", prompt)
        self.assertIn("Never generate credentials in Terraform", prompt)
        self.assertIn("OVERRIDE the request", prompt)
        # QA judge gets the same block.
        engine.judge_qa("do the ticket", "qa transcript", project=self.repo)
        self.assertIn("REPO CONVENTIONS", prompts["verify"][1])


class ConventionsDigestBudgetTests(unittest.TestCase):
    """How much of a repo's rule corpus reaches ONE judging prompt.

    The bound was a fixed 2_000 chars, chosen when the cheap tier might be a small local
    model. Measured on this repo's own 224 extracted rules it admitted 20 of them, and the
    survivors were whatever ranked top for the request rather than what the change touched:
    the judge failed a COMPLIANT result on 4 runs in 5, each time citing a rule that result
    could not have violated, while the real violation in a second candidate went unnamed on
    5 of 5. At a budget fitting the whole corpus the same judge was right 10 times out of 10.

    So the bound belongs to the CORPUS, not the model — the judge tier here serves a 1M-token
    window, and 24_000 chars is well under a percent of it. It is a runtime setting because
    the corpus grows: a repo outgrowing the default is an Admin edit, not a deploy, and a
    genuinely small-context judge is the case for lowering it."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="otto-digestbudget-")
        self._path = config._SETTINGS_PATH
        config._SETTINGS_PATH = os.path.join(self.tmp, "settings.json")

    def tearDown(self):
        config._SETTINGS_PATH = self._path
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _corpus(self, n=224, width=87):
        """This repo's own measured shape: 224 rules averaging ~87 chars after distillation."""
        return [(f"Rule {i:03d}: never write module_{i} state without going through the helper."
                 .ljust(width))[:width] for i in range(n)]

    def test_the_default_budget_fits_a_corpus_the_size_of_this_repos_own(self):
        rules = self._corpus()
        kept, dropped = conventions.select_rules(rules, "change how module_7 writes state")
        self.assertGreaterEqual(
            len(kept), int(len(rules) * 0.95),
            "the default budget must carry a corpus this repo's own size; at the old 2_000 it "
            "carried 20 of 224 and the judge cited whatever ranked top instead of the violation")
        self.assertEqual(dropped, len(rules) - len(kept))

    def test_the_budget_is_a_runtime_setting_not_a_constant(self):
        rules = self._corpus()
        config.save_settings({"conventions_digest_chars": 2000})
        narrow, _ = conventions.select_rules(rules, "change how module_7 writes state")
        config.save_settings({"conventions_digest_chars": 24000})
        wide, _ = conventions.select_rules(rules, "change how module_7 writes state")
        self.assertLess(len(narrow), len(wide),
                        "select_rules must read the live setting, not a frozen constant")

    def test_an_explicit_budget_argument_still_wins(self):
        # The callers that pass one (tests, and any future per-model ceiling) must not be
        # silently overridden by the store.
        kept, _ = conventions.select_rules(self._corpus(), "module_7", budget=200)
        self.assertLess(len(kept), 5)


class ConventionsNoiseTests(unittest.TestCase):
    """A repo's CLAUDE.md states operator instructions as hard imperatives ("restart the
    worker after changing any module it imports"), and the old extraction took them as rules.

    The judge sees only the run's final text output, so no diff can ever satisfy one — it is
    a defect the judge invents and then fails compliant work for, and the critique it writes
    steers the retry at nothing. Measured on this repo before the fix: that single rule was
    top-ranked for an unrelated request and produced FAIL on 4 of 5 runs, violating and
    compliant alike, citing it every time; the real violation in the same output was never
    named. Same failure `verify`'s tool-grant block exists to prevent (`JudgeToolGrantTests`),
    reached through a different input.

    The prompt does the semantic sort, because phrasing varies too much for a pattern. The
    DROP is `_judgeable`, in code, so these assert the exclusion without a model in the loop."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="otto-convnoise-")
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, ".claude"))
        self._store = conventions._STORE
        conventions._STORE = os.path.join(self.tmp, "conventions.json")
        self._complete = gateway.complete
        with open(os.path.join(self.repo, ".claude", "CLAUDE.md"), "w") as f:
            f.write("- **Never write a store with open()** - use storage.mutate_json.\n"
                    "- **Restart the worker after changing any module it imports.**\n")

    def tearDown(self):
        conventions._STORE = self._store
        gateway.complete = self._complete
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _reply(self, text):
        gateway.complete = lambda task, prompt: text

    def test_an_operator_labelled_rule_never_reaches_the_digest(self):
        self._reply("CODE: JSON writes must go through storage.mutate_json\n"
                    "OPERATOR: restart the worker after changing any module it imports")
        rules = conventions.digest(self.repo)
        self.assertTrue(any("mutate_json" in r for r in rules),
                        "the code-checkable rule must survive")
        self.assertFalse(any("restart the worker" in r.lower() for r in rules),
                         "an operator instruction cannot be satisfied by any result and "
                         "must never reach a judging prompt")

    def test_the_kind_label_is_stripped_from_a_kept_rule(self):
        # A judge shown "CODE: never do X" reads the label as part of the convention.
        self._reply("CODE: JSON writes must go through storage.mutate_json")
        rules = conventions.digest(self.repo)
        self.assertEqual(rules, ["JSON writes must go through storage.mutate_json"])

    def test_an_unlabelled_line_is_kept_not_dropped(self):
        # The model ignoring the format is a formatting failure, not a verdict that every
        # rule is operator-only. This module's contract is that the digest degrades rather
        # than disappears, so a format wobble must not cost the repo its enforcement.
        self._reply("JSON writes must go through storage.mutate_json\n"
                    "Never commit anything under data/")
        rules = conventions.digest(self.repo)
        self.assertEqual(len(rules), 2, "unlabelled lines are kept, not dropped")

    def test_the_operator_label_is_matched_however_the_model_dresses_it(self):
        for line in ("OPERATOR: run the suite", "operator: run the suite",
                     "**OPERATOR**: run the suite", "Operator : run the suite"):
            self.assertEqual(conventions._judgeable(line), "", f"not dropped: {line!r}")


class ConventionsBudgetTests(unittest.TestCase):
    """When a repo has more hard rules than fit one judging prompt, WHICH ones reach the judge
    must follow the request. It used to follow document order, silently: what got enforced was
    decided by where a section sat in CLAUDE.md, and reordering the file swapped the enforced
    set out from under it (measured on this repo: ~100 rules extracted, 26 kept, 1 surviving a
    pure documentation edit). Ranked against the request now, and the trim is declared — same
    contract as `mcp_client.Pool.trimmed`.

    Trimming is no longer the steady state (`ConventionsDigestBudgetTests` sizes the budget to
    hold a corpus this repo's own size whole), so these force it: it is what a bigger repo, or
    a smaller judge model, still degrades into."""

    def setUp(self):
        import conventions
        self.conventions = conventions
        self.tmp = tempfile.mkdtemp(prefix="otto-convbudget-")
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, ".claude"))
        self._store = conventions._STORE
        conventions._STORE = os.path.join(self.tmp, "conventions.json")
        self._complete = gateway.complete
        self._settings = config._SETTINGS_PATH
        config._SETTINGS_PATH = os.path.join(self.tmp, "settings.json")

    def tearDown(self):
        self.conventions._STORE = self._store
        gateway.complete = self._complete
        config._SETTINGS_PATH = self._settings
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_claude_md(self, text):
        with open(os.path.join(self.repo, ".claude", "CLAUDE.md"), "w") as f:
            f.write(text)

    def _many_rules(self, n=200):
        return [f"Never use the deprecated pattern number {i} anywhere in this repository."
                for i in range(n)]

    def test_the_budget_keeps_what_the_request_is_about_not_what_came_first(self):
        # The relevant rule is LAST in the document — under document-order trimming it could
        # never reach the judge, which is exactly how "never leak credentials" fell out.
        rules = [f"Never use pattern {i} in the module." for i in range(40)]
        rules.append("Never generate credentials with random_password in Terraform.")
        kept, dropped = self.conventions.select_rules(
            rules, "add a terraform module that needs credentials", budget=200)
        self.assertGreater(dropped, 0, "the budget must actually bind for this to prove anything")
        self.assertIn("Never generate credentials with random_password in Terraform.", kept)

    def test_the_cache_holds_the_whole_extraction_not_a_trimmed_view(self):
        # Trimming at extraction time bakes one arbitrary subset into the cache forever; the
        # request that decides which rules matter isn't known until a run happens.
        self._write_claude_md("\n".join(self._many_rules()))
        gateway.complete = lambda task, prompt: (_ for _ in ()).throw(RuntimeError("gateway down"))
        rules = self.conventions.digest(self.repo)
        self.assertGreater(len(rules), 100,
                           "digest() must cache every extracted rule, not 2k chars' worth")

    def test_a_trimmed_block_declares_the_trim(self):
        # The default budget now holds a corpus this repo's size whole, so a trim has to be
        # FORCED to test it. It stays reachable — a bigger repo, or a smaller judge model —
        # and a trim that doesn't declare itself is the same lie it always was.
        self._write_claude_md("\n".join(self._many_rules()))
        gateway.complete = lambda task, prompt: (_ for _ in ()).throw(RuntimeError("gateway down"))
        config.save_settings({"conventions_digest_chars": 2000})
        block = self.conventions.judge_block(self.repo, "pattern 7")
        self.assertIn("NOT shown", block)
        self.assertIn("never infer from a rule's absence", block.lower())
        self.assertIn("OVERRIDE the request", block)

    def test_an_untrimmed_block_says_nothing_about_dropping(self):
        # Every clean run must not grow a caveat, or the caveat stops being read.
        self._write_claude_md("Never push directly to main.\n")
        gateway.complete = lambda task, prompt: (_ for _ in ()).throw(RuntimeError("gateway down"))
        block = self.conventions.judge_block(self.repo, "ship the feature")
        self.assertIn("Never push directly to main.", block)
        self.assertNotIn("NOT shown", block)

    def test_selection_is_stable_for_the_same_request(self):
        rules = self._many_rules(100)
        first, _ = self.conventions.select_rules(rules, "pattern 42 deprecated", budget=300)
        second, _ = self.conventions.select_rules(rules, "pattern 42 deprecated", budget=300)
        self.assertEqual(first, second, "two runs of one request must enforce the same rules")

    def test_a_pre_fix_cache_entry_is_re_derived_rather_than_served(self):
        # A v1 entry holds the old truncated digest under a fingerprint that still matches, so
        # without a version check the fix would never take effect on an existing install.
        self._write_claude_md("Never generate credentials in Terraform.\n")
        calls = []
        gateway.complete = lambda task, prompt: (
            calls.append(task), "Never generate credentials in Terraform")[1]
        self.conventions.digest(self.repo)
        self.assertEqual(len(calls), 1)

        def _downgrade(store):
            store[self.repo].pop("v", None)
            store[self.repo]["rules"] = ["stale truncated rule"]
            return store
        storage.mutate_json(self.conventions._STORE, _downgrade, {})
        self.assertEqual(self.conventions.digest(self.repo),
                         ["Never generate credentials in Terraform"])
        self.assertEqual(len(calls), 2, "a v1 entry must be re-derived, not served")

    def test_status_never_derives(self):
        # status() backs an Admin fetch inside loadAdmin's Promise.all, so a model call here
        # would become the panel's load time — once per repo, on every open.
        self._write_claude_md("Never push directly to main.\n")
        gateway.complete = lambda task, prompt: self.fail("status() must not derive")
        s = self.conventions.status(self.repo)
        self.assertEqual(s["state"], "none")
        self.assertEqual(s["count"], 0)

    def test_status_reports_absent_none_fresh_and_stale(self):
        self.assertEqual(self.conventions.status(self.repo)["state"], "absent")
        self._write_claude_md("Never push directly to main.\n")
        self.assertEqual(self.conventions.status(self.repo)["state"], "none")
        gateway.complete = lambda task, prompt: "Never push directly to main."
        self.conventions.digest(self.repo)
        s = self.conventions.status(self.repo)
        self.assertEqual(s["state"], "fresh")
        self.assertEqual(s["count"], 1)
        self._write_claude_md("Never push directly to main.\nNever force-push a shared branch.\n")
        self.assertEqual(self.conventions.status(self.repo)["state"], "stale")

    def test_the_stat_only_fingerprint_matches_the_one_derivation_records(self):
        # They are computed in two places; if they drift, every status() reads "stale" forever
        # and the UI cries wolf on repos that are perfectly current.
        self._write_claude_md("Never push directly to main.\n")
        _, recorded = self.conventions._read_sources(self.repo)
        self.assertEqual(self.conventions._fingerprint(self.repo), recorded)

    def test_refresh_re_derives_even_when_the_cache_is_fresh(self):
        self._write_claude_md("Never push directly to main.\n")
        calls = []
        gateway.complete = lambda task, prompt: (calls.append(task), "Never push directly to main.")[1]
        self.conventions.digest(self.repo)
        self.assertEqual(len(calls), 1)
        self.conventions.digest(self.repo)
        self.assertEqual(len(calls), 1, "unchanged file must stay cached")
        s = self.conventions.refresh(self.repo)
        self.assertEqual(len(calls), 2, "refresh must ignore a fresh cache")
        self.assertEqual(s["state"], "fresh")

    def test_every_judge_passes_the_request_so_ranking_has_something_to_rank_on(self):
        # judge_block(project) with no request silently reverts to document order — the bug.
        import judging
        import plans
        for mod in (judging, plans):
            src = inspect.getsource(mod)
            self.assertNotIn("judge_block(project)", src,
                             f"{mod.__name__} must pass the request into judge_block")

    def test_verify_without_project_is_unchanged(self):
        def _fake(task, prompt):
            self.assertNotEqual(task, "memory", "no project -> no distillation call")
            self.assertNotIn("REPO CONVENTIONS", prompt)
            return "PASS"
        gateway.complete = _fake
        cap = registry.Capability("agent", "sre-minion", "implements issues")
        self.assertTrue(engine.verify("do the ticket", cap, "done")["passed"])


class VerifyLocalAttemptTests(unittest.TestCase):
    """The verifier must know a LOCAL attempt had no tools — the standard prompt vouches for
    real tool access, which would launder tool-shaped output a local model fabricated."""

    def setUp(self):
        self._complete = gateway.complete
        self.prompts = []
        gateway.complete = lambda task, prompt: (self.prompts.append(prompt), "PASS")[1]
        self.cap = registry.Capability("custom", "summarize", "summarize text")
        self.cap.risk = "read"

    def tearDown(self):
        gateway.complete = self._complete

    def test_local_attempt_judged_as_no_tool(self):
        engine.verify("summarize this", self.cap, "a summary", local=True)
        self.assertIn("NO tool access", self.prompts[0])
        self.assertNotIn("real tool access", self.prompts[0])

    def test_claude_attempt_keeps_the_tool_grant(self):
        engine.verify("summarize this", self.cap, "a summary")
        self.assertIn("real tool access", self.prompts[0])

    def test_judge_told_reasoning_is_not_a_result(self):
        # Defence-in-depth (run web-ccbb5378): the judge must FAIL a chain-of-thought blob even
        # if the runtime's own reasoning guard let it through.
        engine.verify("do x", self.cap, "some output")
        self.assertIn("chain-of-thought", self.prompts[0])
        self.assertIn("finished RESULT is required", self.prompts[0])


class VerifyUnattendedTests(unittest.TestCase):
    """An unattended run's judge must FAIL a report whose bottom line is a question to the
    user — nobody is present to answer it (the daily-summary blocked-Write dead-end,
    2026-07-28: "Want me to retry, or should I skip it?" was delivered as the result and
    verify passed it)."""

    def setUp(self):
        self._complete = gateway.complete
        self.prompts = []
        gateway.complete = lambda task, prompt: (self.prompts.append(prompt), "PASS")[1]
        self.cap = registry.Capability("custom", "summarize", "summarize text")
        self.cap.risk = "read"

    def tearDown(self):
        gateway.complete = self._complete

    def test_unattended_judge_gets_the_dead_end_rule(self):
        engine.verify("daily summary", self.cap, "Want me to retry?", unattended=True)
        self.assertIn("UNATTENDED", self.prompts[0])
        self.assertIn("dead end", self.prompts[0])

    def test_interactive_judge_does_not(self):
        # A question in an interactive run is legit — the session continues.
        engine.verify("daily summary", self.cap, "a summary")
        self.assertNotIn("UNATTENDED", self.prompts[0])

    def test_slack_audience_replaces_the_dead_end_rule(self):
        """The dead-end rule's premise is false on Slack: the reader is present and a thread reply
        resumes the session, so a short question back is a complete answer. Without this carve-out
        the two 2026-07-31 fixes fight — "Dammit" and "nope" each burned 2-3 attempts and an Opus
        escalation because every attempt ended by asking and the judge failed it for asking."""
        engine.verify("a slack message", self.cap, "Hey — what's up?",
                      unattended=True, audience="conversation")
        p = self.prompts[0]
        self.assertIn("VERBATIM", p)
        self.assertIn("question back to them PASSES", p)
        self.assertNotIn("dead end by construction", p)     # the unattended rule is REPLACED
        # …and it judges the failure that actually happened instead: leaked scaffolding.
        self.assertIn("here's the reply to send", p.lower())


class QaUnobservableCriterionTests(unittest.TestCase):
    """A QA agent validates a PR before it merges, so "passes in CI" (or a deploy, or production
    behaviour) is something it can never observe. Read as unproven, it made the judge INCONCLUSIVE
    on a PR whose QA ran CI's own commands locally, all green, and ended on PASS — the PR dead-ended
    for a human (regress: `qa-ci-unobservable-is-not-unproven`, 0/5 -> 5/5). The control keeps a
    check QA could run locally and didn't adverse (`qa-local-blocked-stays-adverse`)."""

    def setUp(self):
        self._complete = gateway.complete
        self.prompts = []
        gateway.complete = lambda task, prompt: (self.prompts.append(prompt), "PASS")[1]
        self.addCleanup(setattr, gateway, "complete", self._complete)

    def test_the_qa_judge_is_told_post_merge_criteria_are_not_its_to_prove(self):
        judging.judge_qa("ticket: make test passes in CI", "make test: 95 passed\n\nPASS")
        prompt = self.prompts[0]
        self.assertIn("not QA's to prove", prompt)
        self.assertIn("Anything QA COULD check locally and didn't is still unproven", prompt)

    def test_both_judges_read_a_long_report_whole_and_a_cut_is_marked(self):
        # A bare 6000-char clip ate the report's tail and its verdict, and the judge failed the
        # PR for "cut off mid-sentence": 3 of 7 re-judged runs flip to PASS read whole (gcp#186).
        tail = "criterion 9: met\n\nPASS"
        for judge in (judging.judge_qa, judging.judge_review):
            self.prompts.clear()
            judge("a request", "x" * 9000 + tail)
            self.assertIn(tail, self.prompts[0])
            self.assertNotIn("CUT FOR REVIEW", self.prompts[0])
            judge("a request", "x" * (judging._VERIFY_RESULT_CHARS + 500) + "\n\nFAIL: criterion 10")
            self.assertIn("CUT FOR REVIEW", self.prompts[1])
            self.assertIn("FAIL: criterion 10", self.prompts[1])

    def test_the_review_judge_is_not_given_the_qa_clause(self):
        judging.judge_review("a request", "no findings\n\nPASS")
        self.assertNotIn("not QA's to prove", self.prompts[0])


class ReviewJudgeCoverageTests(unittest.TestCase):
    """The review judge classifies the REVIEWER's findings, never its own. On a clean review
    ending "Approve / PASS" it FAILed 7/10 single samples, upgrading nitpicks or faulting what
    the review "did not run"; the fix round had nothing to commit and the PR dead-ended
    (web-8f0cd6cc-d1). 0/10 after; the must-fix control held 10/10 (regress:
    `review-coverage-is-not-a-finding`, `review-must-fix-stays-fail`)."""

    def setUp(self):
        self._complete = gateway.complete
        self.prompts = []
        gateway.complete = lambda task, prompt: (self.prompts.append(prompt), "PASS")[1]
        self.addCleanup(setattr, gateway, "complete", self._complete)

    def test_the_review_judge_classifies_only_what_the_reviewer_raised(self):
        judging.judge_review("a request", "I did not run the tests.\n\nApprove\n\nPASS")
        p = self.prompts[0]
        self.assertIn("never add a finding of your own, never upgrade a nitpick", p)
        self.assertIn("a gap in the review's coverage is not a defect in the PR", p)
        self.assertIn("the review itself raised must-fix", p)

    def test_repo_conventions_stay_enforceable_under_the_no_new_findings_rule(self):
        with unittest.mock.patch.object(judging.conventions, "judge_block", return_value="RULES: no sleeps"):
            judging.judge_review("a request", "Approve\n\nPASS", project="/repo")
        judging.judge_review("a request", "Approve\n\nPASS")
        self.assertIn(judging._REVIEW_CONVENTIONS, self.prompts[0])
        self.assertNotIn(judging._REVIEW_CONVENTIONS, self.prompts[1])

    def test_the_qa_judge_keeps_its_own_rules(self):
        judging.judge_qa("a request", "make test: 3 passed\n\nPASS")
        self.assertNotIn("never upgrade a nitpick", self.prompts[0])


class ReviewCapVerdictVocabularyTests(unittest.TestCase):
    """A review cap with its own closing line was also told to end on PASS/CHANGES, and wrote
    both: "Approve with suggestions" then "CHANGES" over two plain [suggestion]s. The judge read
    that as contradictory, INCONCLUSIVE 3/4, and the PR dead-ended (web-a9ac0745-d1). 4/4 PASS
    after; [suggestion][bug] FAILs 10/12 at the judge, the rest by `bug_findings` (regress:
    `review-plain-suggestions-pass`, `review-bug-suggestion-fails`)."""

    REVIEW = ("**[suggestion] Rename the title**\n`a.tf:1`\nx\n\n"
              "**[suggestion][bug] The query never fires on no data**\n`a.tf:2`\ny\n\n"
              "**[praise][bug] Good fix of the old bug**\n\nApprove with suggestions")

    def setUp(self):
        self._complete = gateway.complete
        self.prompts, self.reply = [], "PASS"
        gateway.complete = lambda task, prompt: (self.prompts.append(prompt), self.reply)[1]
        self.addCleanup(setattr, gateway, "complete", self._complete)

    def test_the_judge_is_told_how_the_tag_vocabulary_maps(self):
        judging.judge_review("a request", "Approve")
        self.assertIn("'Approve with suggestions' is PASS unless a finding carries [bug]",
                      self.prompts[0])
        self.assertIn("a disagreement is never INCONCLUSIVE", self.prompts[0])

    def test_a_judge_pass_over_a_bug_tagged_finding_is_a_fail(self):
        v = judging.judge_review("a request", self.REVIEW)
        self.assertEqual(v["verdict"], "fail")
        self.assertIn("[suggestion][bug] The query never fires", v["critique"])
        self.assertNotIn("[praise]", v["critique"])

    def test_plain_suggestions_stay_a_pass(self):
        v = judging.judge_review("a request", self.REVIEW.replace("[suggestion][bug]", "[suggestion]"))
        self.assertEqual(v["verdict"], "pass")

    def test_a_bug_left_under_follow_ups_does_not_fail_the_pr(self):
        r = "**[suggestion] x**\n\n## Follow-ups\n- [suggestion][bug] later\n\nApprove with suggestions"
        self.assertEqual(judging.bug_findings(r), [])
        self.assertEqual(judging.judge_review("a request", r)["verdict"], "pass")

    def test_a_follow_up_round_reporting_a_bug_resolved_does_not_fail_the_pr(self):
        # A follow-up review re-lists earlier findings with their tags and marks each resolved;
        # the floor read those as open, so the fix round had nothing to do (gcp#9, gcp#10).
        r = ("- **[blocking][bug] R29 test never runs** — resolved. `SPEC.md:259` now names it.\n"
             "- **[suggestion][bug] `plan.yml:15-21` (no fail-fast in guard)** — resolved.\n"
             "- [bug] cache key - fixed in 3f2a.\n"
             "1. **[blocking][bug] Autopilot guard unreachable** — ✅ Resolved. The variable is gone.\n\nPASS")
        self.assertEqual(judging.bug_findings(r), [])
        still = ("- **[blocking][bug] R29 test never runs** — not resolved: the target is unchanged.\n"
                 "- [bug] the retry is unresolved\n- **[bug] resolved flag is never cleared**\n"
                 "- [bug] cache key — ❌ not fixed\n")
        self.assertEqual(len(judging.bug_findings(still)), 4)

    def test_a_finding_resolved_with_no_change_is_closed(self):
        # gcp#176: a false alarm closed by verification read as hedged ("no", "not") and forced
        # a fix round with nothing to push, so the run ended review_inconclusive.
        closed = ("**3. [suggestion][bug] The chart version may not exist — RESOLVED, no change needed.**\n"
                  "**4. [suggestion][bug] Prefix check needs placeholders — RESOLVED on documented "
                  "behavior, not empirically.**\n"
                  "- **[suggestion][bug] Catch-all rewrite** — resolved by verification, not by change.\n"
                  "- [bug] cache key — resolved without a code change.\n"
                  "- [bug] retry — fixed; nothing to change.\n")
        self.assertEqual(judging.bug_findings(closed), [])
        still = ("- [bug] a — resolved, no change needed, but prod is still broken.\n"
                 "- [bug] b — resolved, but no change was made to prod.\n"
                 "- [bug] c — no change needed? Not resolved.\n"
                 "- [bug] d — not resolved; no change needed upstream.\n"
                 "- [bug] e — fixed in dev; no change in prod.\n"
                 "- [bug] f — fixed; it does not fix prod.\n"
                 "- [bug] g — Fixed? No change was made.\n"
                 "- [bug] h — addressed, not a fix.\n"
                 "- [bug] i — fixed, not empirically verified.\n")
        self.assertEqual(len(judging.bug_findings(still)), 9)

    # gh-issue-88: titles re-listed as headings, each status in a numbered list further down.
    SPLIT = ("**[suggestion][bug] `sky_services` defaults to `{}` (round 1 finding 6)**\nA plan would …\n\n"
             "**[suggestion][bug] Wrong image tag for `gemma-2` (round 1 finding 7)**\nThe tag …\n\n---\n\n"
             "**Round 1 findings resolution:**\n\n"
             "6. **`sky_services` defaults to `{}`** — **Fixed.** The default is removed.\n"
             "7. **Wrong image tag for `gemma-2`** — %s\n\nApprove with suggestions")

    def test_a_status_in_a_separate_list_closes_the_finding(self):
        self.assertEqual(judging.bug_findings(self.SPLIT % "**Fixed.** Now 0.27."), [])
        self.assertEqual(judging.bug_findings(self.SPLIT % "fixed: the tag is no longer hardcoded."), [])
        for status in ("**Not addressed** in this diff.", "not fixed", "Unresolved.",
                       "**Partially fixed.**", "**Resolved, but the fix is incomplete.** It still exits 0.",
                       "fixed in dev only; prod is broken", "Fixed? No, it is unchanged", "addressed partially",
                       "fixed in dev; prod is still broken", "**Fixed.** But prod pulls the old tag.",
                       "**Fixed** in `a.tf`. However, `b.tf` still has it.", "fixed; not verified.",
                       "fixed in round 1, regressed in 3f2a", "addressed in a follow-up PR"):
            self.assertEqual(judging.bug_findings(self.SPLIT % status),
                             ["**[suggestion][bug] Wrong image tag for `gemma-2` (round 1 finding 7)**"],
                             status)

    def test_two_statuses_that_disagree_leave_the_finding_open(self):
        r = self.SPLIT % "**Fixed.**" 
        for other in ("— not fixed in prod", ": not fixed in prod", "is still wrong in prod"):
            self.assertEqual(len(judging.bug_findings(f"{r}\n- Wrong image tag for `gemma-2` {other}\n")),
                             1, other)

    def test_a_status_never_closes_a_different_finding_of_the_same_title(self):
        new = "**[suggestion][bug] Missing timeout**\n`b.py:40` new client.\n"
        for old in ("- **[suggestion][bug] Missing timeout** — resolved, `a.py:3`.\n\n",
                    "**[suggestion][bug] Missing timeout**\n`a.py:3`\n\n1. Missing timeout — fixed.\n\n",
                    "**Round 1 findings:**\n- Missing timeout — fixed in `a.py`.\n\n"):
            self.assertIn("**[suggestion][bug] Missing timeout**", judging.bug_findings(old + new), old)
        self.assertEqual(len(judging.bug_findings("[bug] Guard uses `a[y]`\n\n1. Guard uses `a[x]` — fixed\n")), 1)

    def test_a_finding_closes_on_its_own_last_sentence_never_on_the_heading(self):
        # gh-issue-88-r1 rev2: "Resolved." ends each item, after what the fix changed.
        r = ("**Round-2 findings — all resolved**\n\n"
             "- **[blocking][bug] token never minted** — `main.tf:377` now sets it. %s\n"
             "- **[suggestion][bug] temp file left behind** — wrapped in try/finally. Resolved.\n")
        self.assertEqual(judging.bug_findings(r % "Resolved."), [])
        for status in ("", "Not resolved.", "It remains open.", "Resolved?", "Only half resolved."):
            self.assertEqual(len(judging.bug_findings(r % status)), 1, status)

    def test_a_status_line_under_the_title_decides(self):
        r = "**[suggestion][bug] No timeout**\n%s\nThe client does not wait forever now.\n\nApprove"
        for status in ("Status: RESOLVED", "**Status:** RESOLVED", "- Status: resolved.", "`Status: RESOLVED`",
                       "\nStatus: \u2705 RESOLVED"):
            self.assertEqual(judging.bug_findings(r % status), [], status)
        for where in ("`a.py:12-14`", "a.py:12-14", "**`a.py:12`**", "`a.py:12` and `b/c.py:3`", "File: `a.py`"):
            self.assertEqual(judging.bug_findings(r % f"{where}\nStatus: RESOLVED"), [], where)
        for status in ("OPEN", "OPEN \u2014 fixed for create, update hangs.", "not resolved", "RESOLVED?",
                       "partially resolved \u2014 fixed in a.py only.", "RESOLVED, but only in dev",
                       "RESOLVED (create path); update hangs", "resolved/open", "RESOLVED | OPEN",
                       "resolved in a.py, b.py is unchanged.", "RESOLVED\nStatus: OPEN",
                       "RESOLVED\nBut prod still hangs."):
            self.assertEqual(len(judging.bug_findings(r % f"Status: {status}")), 1, status)
        self.assertEqual(len(judging.bug_findings("[bug] a \u2014 fixed.\nStatus: OPEN\n")), 1)

    def test_nothing_but_its_own_status_line_closes_a_finding(self):
        # Each closed an open bug in an earlier draft that read statuses out of nearby prose.
        for text in ("It hangs.\n- b\nStatus: RESOLVED", "It hangs.\n[suggestion] b\nStatus: RESOLVED",
                     "**`fetch()` has no timeout**\nStatus: RESOLVED", "   - b\n     Status: RESOLVED",
                     "Round 1 finding 2: b\nStatus: RESOLVED", "**Resolved:**\n- old", "- **Resolved.** Finding 2.",
                     "Fixed-size buffer overflows.", "Resolved, unlike rejected, promises leak.",
                     "**Fixed.** The fix introduces a new race."):
            self.assertIn("[bug] a", judging.bug_findings(f"[bug] a\n{text}\n"), text)
        self.assertEqual(len(judging.bug_findings("[bug] Asked for a timeout. **Fixed.** The retry now loops.\n")), 1)
        self.assertEqual(judging.bug_findings("[bug] a\n[bug] b\nStatus: RESOLVED\n"), ["[bug] a"])

    def test_only_a_follow_up_review_is_asked_for_status_lines(self):
        prior = [{"findings": "[bug] a", "fix": "done"}]
        self.assertIn("exactly `Status: RESOLVED` or `Status: OPEN`", judging.prior_rounds_note("review", prior))
        self.assertNotIn("Status:", judging.prior_rounds_note("QA", prior))
        self.assertNotIn("Status:", judging.review_request("https://x/pull/1", "r", "a request"))

    def test_a_qualified_status_on_the_findings_own_line_is_still_open(self):
        self.assertEqual(len(judging.bug_findings(
            "1. **[blocking][bug] swallowed errors** — **Resolved, but the fix is incomplete.** Exits 0.")), 1)

    def test_a_numbered_bug_finding_is_found_too(self):
        self.assertEqual(judging.bug_findings("1. **[suggestion][bug] y**\n2) [bug] z\n3. plain"),
                         ["1. **[suggestion][bug] y**", "2) [bug] z"])

    def test_the_reviewer_keeps_only_its_own_closing_line(self):
        p = judging.review_request("https://x/pull/1", "r", "a request")
        self.assertIn("end with THAT line only and add no second verdict", p)

    def test_the_caps_closing_line_is_not_a_follow_up(self):
        self.assertEqual(judging.follow_ups("## Follow-ups\n- a\n\nApprove with suggestions"), "- a")
        self.assertEqual(judging.follow_ups("## Follow-ups\n- a\n\nRequest changes"), "- a")


class JudgeConfirmationTests(unittest.TestCase):
    """`claude -p` exposes no temperature/top-p/seed (65 flags, none for sampling), so a judge on
    the Claude backend is sampled and cannot be pinned the way the OpenAI-compatible path already
    is. Measured on ONE fixed, complete, CORRECT output: 12 PASS / 8 FAIL over 20 judgements, while
    a clearly-bad output failed 0/5 — the instability sits on GOOD results, where a wrong verdict
    is most expensive. A false FAIL is not free: it burns a retry, and on a write cap the retry is
    what widens blast radius. So an adverse verdict must reproduce before it is acted on — measured
    A/B on that input, false FAIL 5/10 → 2/10 for 2.20 judge calls per verdict instead of 1.00. It
    reduces the flip, it does not remove it: at p≈0.5 unanimity-of-3 still lets ~12% through."""

    def setUp(self):
        self._complete = gateway.complete
        self.replies = []
        self.calls = []
        gateway.complete = lambda task, prompt: (self.calls.append(task),
                                                 self.replies.pop(0))[1]
        self.cap = registry.Capability("custom", "summarize", "summarize text")
        self.cap.risk = "read"
        os.environ["OTTO_JUDGE_CONFIRMATIONS"] = "3"
        self.addCleanup(os.environ.pop, "OTTO_JUDGE_CONFIRMATIONS", None)

    def tearDown(self):
        gateway.complete = self._complete

    def test_a_pass_costs_exactly_one_sample(self):
        # The common case must pay nothing extra, or confirmation is a tax on every good run.
        self.replies = ["PASS"]
        self.assertTrue(engine.verify("do it", self.cap, "done")["passed"])
        self.assertEqual(len(self.calls), 1)

    def test_a_fail_that_does_not_reproduce_is_not_acted_on(self):
        # The measured failure mode: one unlucky sample condemning a correct run.
        self.replies = ["FAIL\nnot thorough enough", "PASS"]
        v = engine.verify("do it", self.cap, "done")
        self.assertTrue(v["passed"], "a FAIL contradicted on re-sampling must not stand")
        self.assertEqual(len(self.calls), 2, "and it must stop as soon as it is contradicted")

    def test_a_fail_that_reproduces_stands_with_its_critique(self):
        self.replies = ["FAIL\nmissing the numbers", "FAIL\nstill missing them", "FAIL\nno numbers"]
        v = engine.verify("do it", self.cap, "done")
        self.assertFalse(v["passed"])
        self.assertIn("missing the numbers", v["critique"],
                      "the retry is steered by the FIRST critique, as before")
        self.assertEqual(len(self.calls), 3)

    def test_a_flip_is_traced_under_the_judge_that_flipped(self):
        self.replies = ["RETRY\nx", "CONTINUE"]
        with unittest.mock.patch.object(judging, "trace") as tr:
            judging.confirm_adverse("supervise", "p", lambda r: r.split()[0],
                                    lambda v: v == "RETRY")
        self.assertEqual([c.args[0] for c in tr.call_args_list], ["SUPERVISE"])

    def test_the_late_contradiction_still_wins(self):
        self.replies = ["FAIL\na", "PASS"]
        self.assertTrue(engine.verify("do it", self.cap, "done")["passed"])

    def test_setting_one_restores_single_sample_judging(self):
        os.environ["OTTO_JUDGE_CONFIRMATIONS"] = "1"
        self.replies = ["FAIL\nnope"]
        self.assertFalse(engine.verify("do it", self.cap, "done")["passed"])
        self.assertEqual(len(self.calls), 1)

    def test_a_corrupt_setting_falls_back_to_the_code_default(self):
        # config._coerce rejects the junk value, so the CODE default (3) applies — a corrupt
        # store entry must not silently switch judging back to one sample.
        os.environ["OTTO_JUDGE_CONFIRMATIONS"] = "not-a-number"
        self.replies = ["FAIL\na", "FAIL\nb", "FAIL\nc"]
        self.assertFalse(engine.verify("do it", self.cap, "done")["passed"])
        self.assertEqual(len(self.calls), 3)

    def test_a_junk_tries_argument_degrades_to_one_sample(self):
        self.replies = ["FAIL\nnope"]
        v = judging.confirm_adverse("verify", "p", judging._parse_verdict,
                                    lambda x: not x["passed"], tries="junk")
        self.assertFalse(v["passed"])
        self.assertEqual(len(self.calls), 1)

    def test_the_supervisor_kill_must_reproduce_too(self):
        # A RETRY kills a run mid-flight from a PARTIAL transcript — strictly worse placed than
        # verify, so it gets the same contract.
        sup = supervisor.Supervisor("w", 1, "do it", "summarize", "summarize text")
        self.replies = ["RETRY: it is off course", "CONTINUE"]
        self.assertEqual(sup._judge("prompt")["verdict"], "continue")
        self.replies = ["RETRY: off course", "RETRY: still off", "RETRY: off"]
        self.assertEqual(sup._judge("prompt")["verdict"], "retry")

    def test_a_supervisor_continue_costs_one_sample(self):
        sup = supervisor.Supervisor("w", 1, "do it", "summarize", "summarize text")
        self.replies = ["CONTINUE"]
        self.assertEqual(sup._judge("prompt")["verdict"], "continue")
        self.assertEqual(len(self.calls), 1)


class JudgeToolsTests(unittest.TestCase):
    """A tool-free judge asked about a read run's repo-grounded claims wrote a Grep call instead of
    a verdict: 0/5 PASS on a fully correct answer, every reply parsed as FAIL. Told it had no
    tools, it passed a 0%-correct answer 5/5. So a READ run's judge gets read-only tools."""

    def setUp(self):
        os.environ["OTTO_JUDGE_TOOLS"] = "on"
        self.addCleanup(os.environ.__setitem__, "OTTO_JUDGE_TOOLS", "off")
        self.text, self.tools = [], []
        for name, fake in (("complete", lambda task, prompt: (self.text.append(prompt), "PASS")[1]),
                           ("complete_tools", self._tools_judge)):
            patcher = unittest.mock.patch.object(gateway, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.reply = "PASS"
        self.cap = registry.Capability("custom", "assistant", "general read-only Q&A")
        self.cap.risk = "read"

    def _tools_judge(self, task, prompt, *, tools, cwd=None):
        self.tools.append((prompt, tools, cwd))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def test_a_read_run_is_judged_with_read_only_tools(self):
        engine.verify("count the defs in slack.py", self.cap, "slack.py: 27",
                      project="/repo", backend="local")
        self.assertEqual(len(self.tools), 1, "a read run's judge must be able to check its claims")
        prompt, tools, cwd = self.tools[0]
        self.assertEqual(tools, ["Read", "Grep", "Glob"])
        self.assertEqual(cwd, "/repo")
        self.assertIn("You may use Read, Grep and Glob", prompt)
        self.assertEqual(self.text, [])

    def test_a_write_run_is_never_judged_with_tools(self):
        # Its edits live in a clone the judge cannot see; the live tree would refute them.
        self.cap.risk = "write"
        engine.verify("add a flag", self.cap, "Added --dry-run.")
        self.assertEqual(self.tools, [])
        self.assertIn("never write a tool call", self.text[0])

    def test_a_tool_free_or_fast_lane_attempt_gets_the_text_judge(self):
        engine.verify("q", self.cap, "a", local=True)
        engine.verify("q", self.cap, "a", fast_lane=["mcp__x__y"])
        self.assertEqual(self.tools, [])
        self.assertEqual(len(self.text), 2)

    def test_a_dead_tool_judge_degrades_to_text_and_stays_degraded(self):
        self.reply = RuntimeError("tool call could not be parsed")
        self.text_replies = iter(["FAIL\nmissing", "FAIL\nmissing", "FAIL\nmissing"])
        with unittest.mock.patch.object(gateway, "complete",
                               lambda task, prompt: (self.text.append(prompt),
                                                     next(self.text_replies))[1]), \
                unittest.mock.patch.dict(os.environ, {"OTTO_JUDGE_CONFIRMATIONS": "3"}):
            v = engine.verify("q", self.cap, "a")
        self.assertFalse(v["passed"])
        self.assertEqual(len(self.tools), 1, "a failed tool judge must not be retried per sample")
        self.assertEqual(len(self.text), 3)
        self.assertNotIn("You may use Read", self.text[0])
        self.assertIn("never write a tool call", self.text[0])

    def test_the_switch_turns_it_off(self):
        os.environ["OTTO_JUDGE_TOOLS"] = "off"
        engine.verify("q", self.cap, "a")
        self.assertEqual(self.tools, [])


class JudgeToolGrantTests(unittest.TestCase):
    """The judge sees no transcript, so `verify` names the tool grant to stop it inferring "no
    tool access". It named `config.READ_TOOLS` as if that were the whole set — but it is only the
    `--allowedTools` floor: an `agent` cap's own `tools:` frontmatter and every inherited MCP
    server sit on top of it. Reading the floor as exhaustive, the judge failed two correct runs
    for fabrication (sched-mosaic-9e5e5681 2026-08-19, runbook-mosaic-3f7943f2 2026-08-14) whose
    transcripts contain the successful `mcp__claude_ai_Google_Calendar__list_events`,
    `mcp__claude_ai_Gmail__search_threads`, `mcp__claude_ai_Slack__*` and `mcp__claude_ai_Notion__*`
    calls it declared impossible."""

    CONNECTOR_TOOLS = ["mcp__claude_ai_Google_Calendar__list_events",
                       "mcp__claude_ai_Gmail__search_threads",
                       "mcp__claude_ai_Slack__slack_search_public_and_private"]

    def setUp(self):
        self._complete = gateway.complete
        self.prompts = []
        gateway.complete = lambda task, prompt: (self.prompts.append(prompt), "PASS")[1]
        self.cap = registry.Capability("agent", "sre-secretary", "morning briefing agent")
        self.cap.risk = "read"

    def tearDown(self):
        gateway.complete = self._complete

    def test_a_tool_the_attempt_actually_called_is_named_in_the_grant(self):
        engine.verify("catch me up", self.cap, "Calendar: standup 09:05.",
                      tools_used=self.CONNECTOR_TOOLS)
        p = self.prompts[0]
        for tool in self.CONNECTOR_TOOLS:
            self.assertIn(tool, p,
                          "the judge called this exact tool's real output fabricated because the "
                          "grant it was shown did not mention it")

    def test_the_grant_is_never_presented_as_the_complete_set(self):
        # Naming a closed list is what licenses "that source had no tool path" — the unsound
        # inference. Even with nothing observed, the floor must read as a floor.
        engine.verify("catch me up", self.cap, "A briefing.")
        p = self.prompts[0]
        self.assertIn("at least", p)
        self.assertIn("is a FLOOR", p)
        self.assertIn("NEVER reason that a source could not have been reached", p)

    def test_the_floor_is_kept_even_when_nothing_observed_used_it(self):
        # A tool granted and never called is still a tool the attempt had.
        engine.verify("catch me up", self.cap, "A briefing.", tools_used=["Bash"])
        for tool in config.READ_TOOLS:
            self.assertIn(tool, self.prompts[0])

    def test_a_write_cap_keeps_its_write_floor(self):
        self.cap.risk = "write"
        engine.verify("do it", self.cap, "done", tools_used=["mcp__grafana__query_prometheus"])
        p = self.prompts[0]
        self.assertIn("Edit", p)
        self.assertIn("mcp__grafana__query_prometheus", p)

    def test_the_local_tool_free_framing_is_untouched(self):
        # The inverse case: a local attempt genuinely had NO tools, and crediting tool-shaped
        # output there is the bug this must not undo.
        engine.verify("catch me up", self.cap, "A briefing.", local=True)
        p = self.prompts[0]
        self.assertIn("NO tool access at all", p)
        self.assertNotIn("is a FLOOR", p)

    def test_a_tool_that_only_ever_failed_is_reported_as_refused(self):
        """The mirror error. An ungranted claude.ai connector answers "you haven't granted it
        yet", so the source really was unreachable — but naming the tool in the grant made the
        judge read a truthful "blocked" as an invented excuse and FAIL 3/3 (probe-e2e-0001)."""
        engine.verify("catch me up", self.cap, "Gmail source unavailable.",
                      tools_used=["Bash"],
                      tools_failed=["mcp__claude_ai_Gmail__search_threads"])
        p = self.prompts[0]
        self.assertIn("returned nothing usable", p)
        self.assertIn("mcp__claude_ai_Gmail__search_threads", p)
        self.assertIn("telling the TRUTH", p)
        # ...and it must not also license claimed data from a tool that never answered.
        self.assertIn("do not credit any data it claims to have gotten FROM them", p)

    def test_a_tool_that_worked_once_is_never_called_refused(self):
        # One success proves availability; a later transient error must not retract it.
        engine.verify("catch me up", self.cap, "A briefing.",
                      tools_used=["mcp__claude_ai_Gmail__search_threads"],
                      tools_failed=["mcp__claude_ai_Gmail__search_threads"])
        self.assertNotIn("returned nothing usable", self.prompts[0])

    def test_no_refusals_adds_no_note(self):
        engine.verify("catch me up", self.cap, "A briefing.", tools_used=["Bash"])
        self.assertNotIn("returned nothing usable", self.prompts[0])

    def test_a_local_run_is_not_credited_with_tools_the_local_runtime_lacks(self):
        # A local run truthfully said "no web search" and the judge, told the claude -p floor,
        # FAILed it for lying. The grant must be what the runtime that ran it implements.
        local = judging._grant_list(self.cap, None, backend="local")
        self.assertNotIn("WebSearch", local)
        self.assertIn("WebFetch", local)
        self.assertIn("WebSearch", judging._grant_list(self.cap, None, backend="claude"))
        # A tool the attempt was SEEN calling is still credited (an MCP search, say).
        self.assertIn("mcp__brave__search",
                      judging._grant_list(self.cap, ["mcp__brave__search"], backend="local"))

    def test_grant_list_degrades_on_junk(self):
        self.assertEqual(judging._grant_list(self.cap, None), sorted(set(config.READ_TOOLS)))
        self.assertEqual(judging._grant_list(self.cap, [None, ""]),
                         sorted(set(config.READ_TOOLS)))


class StockReviewCapContractTests(unittest.TestCase):
    """The stock `code-reviewer` must fit `_CAP_CONTRACT_CHARS` whole.

    `cap_contract_block` does not error when a cap overruns the judge budget — it RANKS the
    sections against the request, keeps what fits, and states how many it dropped. So an
    over-budget review cap means the judge enforces a different subset of the reviewer's
    contract for every PR, and the rule that happens not to fit is invisible. This one is the
    review loop's default, its contract is shown to the judge as supreme, and it is the only
    bundled cap that fits (product-manager, qa-tester and sre-pm are all deliberately over and
    accept per-request ranking). Adding to it is fine; adding without trimming is not."""

    PATH = "capabilities/bundled/code-reviewer.md"

    class _Cap:
        kind, name, risk = "skill", "code-reviewer", "read"
        prompt = None
        path = "capabilities/bundled/code-reviewer.md"

    def test_the_whole_contract_reaches_every_judge(self):
        body = judging._cap_text(self._Cap())
        self.assertLessEqual(
            len(body), judging._CAP_CONTRACT_CHARS,
            f"{self.PATH} is {len(body)} chars against a {judging._CAP_CONTRACT_CHARS}-char "
            "judge budget. Nothing raises — the judge just silently stops seeing some of the "
            "reviewer's own rules, differently per PR. Trim the cap, don't raise the budget "
            "(every OTHER cap's judge prompt pays for that too).")
        for request in ("review this pull request", "a terraform IAM change", None):
            block = judging.cap_contract_block(self._Cap(), request)
            self.assertNotIn("not shown here", block,
                             f"a section was dropped for request={request!r}")

    def test_the_read_only_and_diff_source_rules_survive_any_edit(self):
        # The two rules that are not recoverable from the code: the loop pre-authorizes this cap
        # (nothing gates it), and `judging.review_request` forbids reading a local checkout — a
        # cap telling the reviewer to open local files contradicts the platform instruction it is
        # handed alongside, and the cap's contract is what the judge treats as supreme.
        body = judging._cap_text(self._Cap()).lower()
        self.assertIn("read-only, always", body)
        self.assertIn("only when the diff itself is local", body)

    def test_the_verdict_sentinels_match_what_the_loop_asks_for(self):
        # `review_request` asks for exactly PASS / CHANGES / INCONCLUSIVE and `judge_review`
        # parses that vocabulary. A cap ending on its own words (an "Approve / Request changes"
        # verdict, say) leaves the judge inferring one from prose.
        body = judging._cap_text(self._Cap())
        asked = judging.review_request("https://x/pull/1", "r", "do it")
        for sentinel in ("PASS", "CHANGES", "INCONCLUSIVE"):
            self.assertIn(sentinel, asked)
            self.assertIn(f"`{sentinel}`", body)


class JudgeCapContractTests(unittest.TestCase):
    """The judge sees a capability through `name (description[:160])` alone, which cannot tell a
    rule the cap is REQUIRED to follow from one the output invented — so it judged the raw request
    as the whole contract. Measured (sched-mosaic-b643e7fd, 2026-08-18): product-manager refines
    Ready tickets "assigned to the authenticated user"; the judge failed a correct zero-write run
    for narrowing scope "without any evidence this assignee restriction is an actual documented
    rule of the capability", and told the retry to refine every ticket "regardless of assignee".
    The retry obeyed and wrote to 13 tickets belonging to other people."""

    CONTRACT = ("You are a ticket refiner.\nNever open pull requests.\n\n"
                "# Capability 1: Epics\nCreate epics and wire sub-issues. Label inheritance is "
                "mandatory for every child issue created under a parent epic on the board.\n\n"
                "# Capability 2: Rollover\nSwap the cycle label each quarter, preserving Status "
                "on every board item so columns never move during a rollover.\n\n"
                "# Capability 3: Refine\nRefine every board ticket in the Ready column and "
                "assigned to the authenticated user, filtering on assignee == $ME.\n")

    def setUp(self):
        self._complete = gateway.complete
        self.prompts = []
        gateway.complete = lambda task, prompt: (self.prompts.append(prompt), "PASS")[1]
        self.cap = registry.Capability("custom", "product-manager", "manages a GitHub board")
        self.cap.risk = "write"
        self.cap.prompt = self.CONTRACT

    def tearDown(self):
        gateway.complete = self._complete

    def test_the_judge_is_shown_the_rule_it_used_to_invent(self):
        engine.verify("Refine the tickets in Ready", self.cap, "Refined my Ready tickets.")
        p = self.prompts[0]
        self.assertIn("CAPABILITY CONTRACT", p)
        self.assertIn("assignee == $ME", p,
                      "the judge must see the scope rule, or it fails the run for obeying it")

    def test_the_block_forbids_overriding_the_contract_in_a_critique(self):
        # A contract with no precedence rule is just more context — the judge has to be told the
        # limit is correct AND that it must not order the retry to widen the blast radius.
        block = judging.cap_contract_block(self.cap, "refine")
        self.assertIn("is CORRECT even where", block)
        self.assertIn("never tell the next attempt to override", block)
        self.assertIn("widen the set of things it changes", block)

    def test_sections_are_ranked_against_the_request_not_taken_in_document_order(self):
        # Capability 3 is LAST; a document-order trim keeps 1 and 2 and drops exactly the section
        # the run is about — which is how a reordered file silently changes what is enforced.
        budget = len(self.CONTRACT.split("# Capability")[0]) + 260
        block = judging.cap_contract_block(self.cap, "refine ready tickets by assignee", budget)
        self.assertIn("assignee == $ME", block)
        self.assertNotIn("Swap the cycle label", block)

    def test_the_preamble_is_always_kept(self):
        # A cap's global "always holds" rules sit above every section, so they are never the part
        # that loses the ranking.
        block = judging.cap_contract_block(self.cap, "roll the quarter over", 400)
        self.assertIn("Never open pull requests.", block)

    def test_a_trim_states_what_it_dropped(self):
        block = judging.cap_contract_block(self.cap, "refine ready tickets", 400)
        self.assertIn("not shown here", block)
        self.assertIn("absence is not permission", block,
                      "silently trimming reads as 'that was the whole contract' — the exact "
                      "inference behind the incident")

    def test_a_cap_with_no_readable_contract_degrades_to_nothing(self):
        bare = registry.Capability("agent", "ghost", "a cap whose file moved")
        bare.path = "/nonexistent/ghost.md"
        # No CAPABILITY CONTRACT fence — nothing was readable. The write-gate note still shows:
        # it's Otto's own annotation, independent of whether the cap's own file could be read.
        block = judging.cap_contract_block(bare, "anything")
        self.assertNotIn("CAPABILITY CONTRACT", block)
        self.assertIn("WRITE ALREADY AUTHORIZED", block)
        engine.verify("do a thing", bare, "did the thing")     # must not raise
        self.assertNotIn("CAPABILITY CONTRACT", self.prompts[0])

    def test_frontmatter_is_stripped_from_a_path_read_cap(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "a.md")
        with open(path, "w") as f:
            f.write("---\nname: a\ndescription: x\n---\n\n# Rules\nNever touch prod.\n")
        cap = registry.Capability("agent", "a", "x")
        cap.path = path
        block = judging.cap_contract_block(cap, "prod")
        self.assertIn("Never touch prod.", block)
        self.assertNotIn("description: x", block)


class LadderJudgeContextTests(unittest.TestCase):
    """Both synchronous ladders must hand the judge the SAME context the workflow does.

    They were written as two copies of one loop and had already drifted at exactly this call:
    `execute` passed `local=` without `project=`, `_run_ladder` passed `project=` without
    `local=`. The second half was a live defect — `_run_ladder` runs every plan-mode step, and
    with `local` defaulting to False the judge was told "this capability actually ran with real
    tool access ... do NOT assume tool-shaped output is fabricated" about a tool-free local
    attempt, which is the inverse of the truth and laundered fabricated command output straight
    through verify. Both now share one body (`engine._ladder_core`); this pins the contract so a
    future edit to either adapter can't quietly drop an argument again."""

    def setUp(self):
        self.seen = []
        self._verify, self._record = engine.verify, engine.record_attempt
        self._attempt, self._resolve = engine.run_attempt, engine._resolve_project
        engine.verify = lambda req, cap, res, **kw: (self.seen.append(kw) or
                                                     {"passed": True, "critique": None})
        engine.record_attempt = lambda *a, **k: None
        engine._resolve_project = lambda cap, repo=None: "/repos/infra"
        engine.run_attempt = lambda *a, **k: {
            "workflow": "w1", "result": "done", "cost": 0.0, "session_id": "s1", "attempt": 1,
            "is_error": False, "tokens": {"output": 1}, "model": "m", "local": True,
            "write_local": False}
        self.cap = registry.Capability("agent", "c", "d")
        self.cap.risk = "write"

    def tearDown(self):
        engine.verify, engine.record_attempt = self._verify, self._record
        engine.run_attempt, engine._resolve_project = self._attempt, self._resolve

    def test_execute_tells_the_judge_both_the_repo_and_the_backend(self):
        engine.execute("go", self.cap)
        self.assertEqual(self.seen[0].get("project"), "/repos/infra")
        self.assertIs(self.seen[0].get("local"), True)

    def test_plan_step_ladder_tells_the_judge_both_too(self):
        # The live half: without `local`, a fabricating local model passes laundered.
        engine._run_ladder("go", self.cap, "w1", project="/repos/infra")
        self.assertEqual(self.seen[0].get("project"), "/repos/infra")
        self.assertIs(self.seen[0].get("local"), True)

    def test_a_claude_backed_attempt_is_not_mislabelled_local(self):
        # The flag must track the attempt, not be hardcoded on: mislabelling a real tool-using
        # run as tool-free makes the judge reject genuine command output as fabricated.
        engine.run_attempt = lambda *a, **k: {
            "workflow": "w1", "result": "done", "cost": 0.0, "session_id": "s1", "attempt": 1,
            "is_error": False, "tokens": {"output": 1}, "model": "m", "local": False,
            "write_local": False}
        engine.execute("go", self.cap)
        engine._run_ladder("go", self.cap, "w1", project="/repos/infra")
        self.assertEqual([kw.get("local") for kw in self.seen], [False, False])


class HarnessDeathLadderTests(unittest.TestCase):
    """A HARNESS death (timeout, worker crash, activity failure) is not a judgement — no judge
    read any output — so it must not spend a rung of `max_attempts`.

    It used to: the loop was `for attempt in range(1, n + 1)`, so one timeout both shortened the
    real ladder to two judged shots AND dragged the final-rung model escalation forward onto an
    attempt that had produced nothing to escalate about. Measured over the trail, 21% of recorded
    verify failures were harness deaths. They now draw on their own bounded budget
    (`max_harness_retries`). A SUPERVISOR kill is deliberately NOT free: enforce-mode is an
    intentional intervention that `MAX_VERIFY_ATTEMPTS` is documented to bound.

    Mirrors `OttoWorkflow._verify_ladder` — see `test_integration.WorkflowHarnessDeathTests`."""

    ERR = "(execution activity failed — worker died or attempt timed out)"
    KILL = "(aborted by supervisor: went off-course)"

    def setUp(self):
        self.escalate, self.judged, self.script = [], [], []
        self._verify, self._record = engine.verify, engine.record_attempt
        self._attempt, self._resolve = engine.run_attempt, engine._resolve_project
        self._setting, self._sup = config.setting, config.SUPERVISE
        config.SUPERVISE = False
        engine.trace = engine.say = lambda *a, **k: None
        engine.record_attempt = lambda *a, **k: None
        engine._resolve_project = lambda cap, repo=None: None
        self.knobs = {"max_attempts": 3, "max_harness_retries": 2}
        config.setting = lambda name: self.knobs.get(name, self._setting(name))

        def fake_attempt(request, cap, **kw):
            self.escalate.append(kw.get("escalate"))
            res = self.script[len(self.escalate) - 1] if len(self.escalate) <= len(self.script) \
                else "real output"
            return {"workflow": "w1", "result": res, "cost": 0.0, "session_id": "s1",
                    "attempt": kw.get("attempt"), "is_error": res in (self.ERR, self.KILL),
                    "tokens": {"output": 1}, "model": "m", "local": False, "write_local": False}

        def fake_verify(request, cap, result, **kw):
            self.judged.append(result)
            return {"passed": False, "source": "judge", "critique": "not good enough"}
        engine.run_attempt, engine.verify = fake_attempt, fake_verify
        self.cap = registry.Capability("agent", "c", "d")
        self.cap.risk = "read"

    def tearDown(self):
        engine.verify, engine.record_attempt = self._verify, self._record
        engine.run_attempt, engine._resolve_project = self._attempt, self._resolve
        config.setting, config.SUPERVISE = self._setting, self._sup

    def test_a_harness_death_does_not_spend_a_judged_rung(self):
        # One timeout, then three attempts a judge actually reads. max_attempts=3 must still buy
        # THREE judged shots, so the run takes four physical attempts.
        self.script = [self.ERR]
        out = engine._ladder_core("go", self.cap, "w1", recall=False, project=None)
        self.assertEqual(len(self.escalate), 4, "the timeout ate one of the three judged rungs")
        self.assertEqual(len(self.judged), 3, "a judge must still get three shots")
        self.assertFalse(out["harness_stop"])

    def test_a_harness_death_does_not_pull_the_model_escalation_forward(self):
        # `escalate=True` is the expensive top-tier rung. It belongs on the last JUDGED attempt,
        # never on the one that merely follows a timeout — escalating cannot fix a crash.
        self.script = [self.ERR]
        engine._ladder_core("go", self.cap, "w1", recall=False, project=None)
        self.assertEqual(self.escalate, [False, False, False, True])

    def test_harness_retries_are_bounded_so_a_hanging_cap_cannot_loop_forever(self):
        # Every attempt dies in the harness: 1 + max_harness_retries physical attempts, no more,
        # and nothing is ever judged. The budget is deliberately NOT equal to max_attempts here —
        # at 2-and-3 the old and new loops run the same number of attempts and the assertion
        # would pass either way, proving nothing.
        self.knobs["max_harness_retries"] = 1
        self.script = [self.ERR] * 20
        out = engine._ladder_core("go", self.cap, "w1", recall=False, project=None)
        self.assertEqual(len(self.escalate), 2, "a hanging cap must stop at 1 + the budget")
        self.assertEqual(self.judged, [], "a harness death must never reach the judge")
        self.assertTrue(out["harness_stop"])

    def test_a_run_killed_only_by_the_harness_is_labelled_as_such_not_verify_exhausted(self):
        # "verify_exhausted" on a run no judge ever saw is the mislabel that makes Otto's own
        # failures read as the capability's on the needs-you dashboard.
        self.script = [self.ERR] * 20
        out = engine.execute("go", self.cap)
        self.assertEqual(out["needs_human"], {"reason": "harness_exhausted"})

    def test_a_supervisor_kill_still_spends_a_judged_rung(self):
        # Asymmetric on purpose: a kill is Otto deciding to stop and restart with steering, which
        # MAX_VERIFY_ATTEMPTS bounds by design. Free kills would let enforce-mode run unbounded.
        self.knobs["max_harness_retries"] = 9    # a free kill would run 10+ attempts
        self.script = [self.KILL] * 20
        out = engine._ladder_core("go", self.cap, "w1", recall=False, project=None)
        self.assertEqual(len(self.escalate), 3)
        self.assertFalse(out.get("harness_stop"))

    def test_an_ordinary_judged_ladder_is_unchanged(self):
        # Control: with no harness death the loop must behave exactly as before — three attempts,
        # escalation on the last.
        out = engine._ladder_core("go", self.cap, "w1", recall=False, project=None)
        self.assertEqual(len(self.escalate), 3)
        self.assertEqual(self.escalate, [False, False, True])
        self.assertEqual(len(self.judged), 3)
        self.assertFalse(out["passed"])


class PlanPreviewPermissionTests(unittest.TestCase):
    """The read-only PLAN preview must run under `--permission-mode plan`: without it, its
    SCOPED Bash allows (Bash(gh issue view:*) …) trip Claude Code's command classifier, which
    gates any NETWORK command to an interactive approval a headless `claude -p` can't satisfy —
    so `gh issue view` died and the planner fell back to 'I could not read issue #N'. Plan mode
    lets the scoped read-only network commands run while forbidding every mutation."""

    def setUp(self):
        import tempfile
        self._claude, self._exec_id = engine._claude, gateway.exec_model_id
        engine.trace = engine.say = lambda *a, **k: None
        gateway.exec_model_id = lambda cap_name=None: "claude-test"
        self._tmp = tempfile.mkdtemp(prefix="otto-planprev-")
        self._audit_db, engine._DB = engine._DB, os.path.join(self._tmp, "otto.db")
        self.kw = {}

        def fake_claude(prompt, **kw):
            self.kw = kw
            return {"result": "1. gh issue view 272\n2. edit the module", "total_cost_usd": 0}
        engine._claude = fake_claude
        self.cap = registry.Capability("agent", "sre-minion", "implements a ticket")
        self.cap.risk = "write"

    def tearDown(self):
        engine._claude, gateway.exec_model_id = self._claude, self._exec_id
        engine._DB = self._audit_db
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_a_failed_pass_yields_no_plan_rather_than_its_error_sentinel(self):
        # claude_cli reports a timeout/crash/abort as is_error plus a sentinel result. Those used
        # to reach the gate rendered under "Planned operations", where "(timed out)" reads as a
        # plan rather than as a preview that never happened. Observed on a real 480s-budget infra
        # preview. "" is the documented fallback: the gate shows the invocation instead.
        for sentinel in ("(timed out)", "(aborted by supervisor: off-course)", "auth error\ntail"):
            engine._claude = lambda p, **kw: {"result": sentinel, "is_error": True,
                                              "total_cost_usd": 0}
            self.assertEqual(engine.plan_preview("work on issue #272", self.cap)["plan"], "",
                             f"{sentinel!r} leaked to the gate as a plan")

    def test_preview_runs_in_plan_mode_with_scoped_gh_reads(self):
        plan = engine.plan_preview("work on issue #272", self.cap)["plan"]
        self.assertTrue(plan)
        self.assertEqual(self.kw.get("permission_mode"), "plan")
        # Still the tight read-only allowlist — scoped gh reads, no unscoped Bash/Edit/Write.
        self.assertEqual(self.kw.get("allowed_tools"), config.PLAN_TOOLS)
        self.assertIn("Bash(gh issue view:*)", config.PLAN_TOOLS)
        self.assertNotIn("Bash", config.PLAN_TOOLS)
        self.assertNotIn("Write", config.PLAN_TOOLS)

    def test_preview_can_not_delegate_to_a_subagent(self):
        # web-b346531f: the preview spawned sre-minion, which ran its whole workflow unaware it was
        # planning, hit the 900s wall, and the gate got no plan. The toolset is the guard.
        engine.plan_preview("work on issue #272", self.cap)
        self.assertIn("Task", self.kw.get("disallowed_tools") or [])
        self.assertNotIn("Task", config.DISALLOWED_TOOLS, "execution must still dispatch agents")

    def test_an_agent_cap_is_inlined_not_delegated(self):
        tmp = os.path.join(self._tmp, "sre-minion.md")
        with open(tmp, "w") as f:
            f.write("---\nname: sre-minion\n---\nPhase 0: refine the ticket first.\n")
        self.cap.path = tmp
        prompts = []
        engine._claude = lambda p, **kw: prompts.append(p) or {"result": "1. x", "total_cost_usd": 0}
        engine.plan_preview("work on issue #272", self.cap)
        self.assertNotIn("subagent to handle", prompts[0])
        self.assertIn("Phase 0: refine the ticket first.", prompts[0])
        self.assertNotIn("name: sre-minion", prompts[0])

    def test_an_over_long_agent_body_is_cut_with_a_marker(self):
        import contracts
        tmp = os.path.join(self._tmp, "big.md")
        with open(tmp, "w") as f:
            f.write("x" * (contracts._LOCAL_CAP_CHARS + 50))
        self.cap.path = tmp
        body = contracts._cap_body(self.cap)
        self.assertIn(f"[CUT at {contracts._LOCAL_CAP_CHARS} of {contracts._LOCAL_CAP_CHARS + 50}", body)


class PlanSummaryGenerationTests(unittest.TestCase):
    """A 4000-5000 character plan is not what a human reads before clicking approve, so the gate
    leads with a short outline.

    Otto GENERATES it rather than asking the planner for it, and the measurement is the reason.
    Folding the request into `_PLAN_INSTRUCTION` and running 5 real previews: 3/5 produced the
    section at all, none kept the bullet budget (9, 13, 14), and two ran the whole plan under the
    heading so there was no detail left to split off. Formatting discipline is the thing that
    fails here — the same failure that lost a plan to a trailing note.

    It is prepended INTO the plan so there is one artefact: what the human reads, what
    `_approved_plan_note` binds into execution, and what `verify(approved_plan=)` judges are the
    same string. A summary in a second field can say what the steps do not."""

    _PLAN = "1. Widen the allowlist.\n2. Add the alert.\n\n## Risks\nThe stream may lag."

    def setUp(self):
        self._complete = gateway.complete

    def tearDown(self):
        gateway.complete = self._complete

    def _answer(self, text):
        gateway.complete = lambda *a, **k: text

    def test_the_summary_is_prepended_into_the_plan(self):
        self._answer("- Widen the allowlist.\n- Add one alert.\n**Touches:** infra, dev, staging.")
        out = plans.summarize_plan(self._PLAN)
        self.assertTrue(out.startswith("## In short"))
        self.assertIn("**Touches:** infra, dev, staging.", out)
        # The planner's own text survives BELOW the rule, byte for byte.
        self.assertEqual(plans.strip_summary(out), self._PLAN)

    def test_an_unusable_answer_leaves_the_plan_alone(self):
        """Fails OPEN, like the critic. A summary is a convenience; the plan is the thing, and a
        heading over one line (or over nothing) is worse than no heading."""
        for bad in ("", "NONE", "Sure! Here is a summary of the plan:", "- only one bullet"):
            self._answer(bad)
            self.assertEqual(plans.summarize_plan(self._PLAN), self._PLAN, f"{bad!r} got through")

    def test_a_raising_gateway_never_breaks_the_gate(self):
        def boom(*a, **k):
            raise RuntimeError("endpoint down")
        gateway.complete = boom
        self.assertEqual(plans.summarize_plan(self._PLAN), self._PLAN)

    def test_prose_around_the_bullets_is_dropped_not_rendered(self):
        # Local models leak a preamble; it would render as the first thing the human reads.
        self._answer("Here is the summary:\n- Widen the allowlist.\n- Add one alert.\n"
                     "Let me know if you want more detail.")
        out = plans.summarize_plan(self._PLAN)
        self.assertNotIn("Here is the summary", out)
        self.assertNotIn("Let me know", out)
        self.assertIn("- Widen the allowlist.", out)

    def test_summarising_twice_does_not_stack_headings(self):
        # Every revision round re-summarises; without the strip the card grows a heading a round.
        self._answer("- a\n- b\n**Touches:** infra.")
        once = plans.summarize_plan(self._PLAN)
        twice = plans.summarize_plan(once)
        self.assertEqual(once, twice)
        self.assertEqual(twice.count("## In short"), 1)

    def test_an_empty_plan_stays_empty(self):
        # A failed preview must still render the honest "no preview" note, not a summary of "".
        self._answer("- a\n- b")
        self.assertEqual(plans.summarize_plan(""), "")

    def test_the_activity_critiques_the_PLAN_then_summarises(self):
        # The critic must read the planner's steps, not a digest of them — and a summary is not
        # a thing to find concerns in.
        src = open("activities.py", encoding="utf-8").read()
        self.assertLess(src.index("crit = engine.critique_plan"),
                        src.index("plan = engine.summarize_plan"))
        # And a revision round edits the PLANNER's text, never Otto's topped copy.
        self.assertIn('engine.strip_summary(payload.get("prior_plan"))', src)


class PlanSummarySplitTests(unittest.TestCase):
    """`splitPlanSummary` is the client half. It only FINDS the section; it never writes one."""

    _JS = None

    @classmethod
    def setUpClass(cls):
        src = ui_src()
        start = src.index("function splitPlanSummary(text){")
        cls._JS = src[start:src.index("\n}", start) + 2]

    def _split(self, text):
        out = subprocess.run(
            ["node", "-e", self._JS + "\nconsole.log(JSON.stringify("
             "splitPlanSummary(process.argv[1])));", text],
            capture_output=True, text=True, check=True)
        return json.loads(out.stdout)

    _PLAN = ("## In short\n- Widen the metric allowlist.\n- Add one alert.\n"
             "**Touches:** the infra repo, dev and staging.\n\n"
             "## P1 — stream the metric\nEdit the tfvars.\n\n"
             "## Risks & assumptions\nThe stream may lag.")

    def test_it_splits_the_summary_from_the_detail(self):
        r = self._split(self._PLAN)
        self.assertIn("Widen the metric allowlist", r["summary"])
        self.assertIn("**Touches:**", r["summary"])
        self.assertNotIn("Edit the tfvars", r["summary"])
        self.assertIn("## P1", r["detail"])
        self.assertIn("Risks & assumptions", r["detail"])

    def test_a_body_with_NO_HEADINGS_still_splits(self):
        """The bug this replaced. Otto writes the rule itself, so the split must not depend on
        the planner's formatting: live plan `web-5a692338` ran "Here is the plan." and bold
        "**1. …**" steps under the rule, with no markdown heading anywhere. Splitting on "the
        next heading" found nothing, `detail` came out empty, and the card failed open to one
        long view with no toggle."""
        plan = ("## In short\n- Validate the baseline.\n- Add the condition.\n"
                "**Touches:** the infra repo, staging and production.\n\n---\n\n"
                "Here is the plan.\n\n**1. Resolve the load-bearing unknown first.** Run the "
                "backtest before touching any Terraform.\n\n**2. Open a draft PR.**")
        r = self._split(plan)
        self.assertIn("Validate the baseline", r["summary"])
        self.assertIn("**Touches:**", r["summary"])
        self.assertTrue(r["detail"].startswith("Here is the plan."))
        self.assertIn("**2. Open a draft PR.**", r["detail"])
        # The rule itself belongs to neither half — rendered, it is an <hr> under the bullets.
        self.assertNotIn("---", r["summary"])

    def test_a_rule_is_only_trusted_when_OTTO_wrote_the_summary(self):
        # Otto always prepends at position 0. A summary further down is the planner's own, and a
        # `---` in ITS body is just markdown, not a boundary Otto controls.
        plan = ("# Title\n\n## In short\n- One thing.\n\n"
                "## Steps\n1. Do it.\n\n---\n\n## Risks\nNone.")
        r = self._split(plan)
        self.assertEqual(r["summary"], "- One thing.")
        self.assertIn("## Steps", r["detail"])
        self.assertIn("# Title", r["detail"])

    def test_no_summary_shows_the_WHOLE_plan(self):
        """Fails OPEN. An older plan, or a model that didn't comply, must render exactly as
        before — hiding detail behind a summary that does not exist is the one outcome that
        cannot happen at an approval gate."""
        plain = "## Plan\n1. Do the thing.\n\n## Risks & assumptions\nNone."
        r = self._split(plain)
        self.assertEqual(r["summary"], "")
        self.assertEqual(r["detail"], plain)

    def test_a_summary_with_nothing_under_it_is_just_the_plan(self):
        # Otherwise the card is a teaser with an empty drawer behind it.
        r = self._split("## In short\n- Do the thing.")
        self.assertEqual(r["summary"], "")

    def test_the_detail_is_hidden_never_dropped(self):
        # The toggle must only flip visibility: the human has to stay one click from the text
        # the executor is handed.
        src = ui_src()
        block = src[src.index("const {summary, detail} = splitPlanSummary(rest);"):]
        self.assertIn("planEl.innerHTML=renderMD(detail)", block[:400])
        self.assertIn("planEl.hidden=!planDetailOpen", block[:400])
        self.assertNotIn("planEl.remove()", block[:400])

    def test_the_toggle_state_survives_a_revision_repaint(self):
        # paint() runs again after every round; collapsing the detail under someone who opened
        # it reads as the plan having shrunk.
        src = ui_src()
        self.assertIn("let planDetailOpen=false", src)
        self.assertLess(src.index("let planDetailOpen=false"), src.index("function paint("))


class PlanRevisionIsAnEditTests(unittest.TestCase):
    """A "request changes" round must EDIT the plan on screen, not re-plan from the ticket.

    It used to do the latter: the feedback was appended to `request` and the preview re-ran with
    no sight of what it had just produced, so every ordering decision, file path and command was
    re-derived each round. Measured on `web-027671e7` (2026-09-21) — the critic's concern count
    went 5 -> 3 -> 1 -> 3 across four rounds, round 4 correcting what round 3 got wrong and
    breaking two things round 3 had right, at a multi-minute agentic pass per bounce. A rewrite
    that can undo itself does not converge."""

    _PRIOR = ("1. Read the module locals.tf.\n2. Widen metric_names in the dev tfvars.\n"
              "3. Add the alert condition.\n\n## Risks & assumptions\nThe stream may lag.")

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="otto-planrev-")
        self._claude, self._exec_id = engine._claude, gateway.exec_model_id
        gateway.exec_model_id = lambda *a, **k: "claude-sonnet-5"
        self._audit_db, engine._DB = engine._DB, os.path.join(self._tmp, "otto.db")
        self.seen = {}

        def fake_claude(prompt, **kw):
            self.seen["prompt"] = prompt
            return {"result": "1. revised\n\n## What changed\n- step 2", "total_cost_usd": 0}
        engine._claude = fake_claude
        self.cap = registry.Capability("agent", "sre-minion", "implements a ticket")
        self.cap.risk = "write"

    def tearDown(self):
        engine._claude, gateway.exec_model_id = self._claude, self._exec_id
        engine._DB = self._audit_db
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_the_round_is_handed_the_plan_it_is_revising(self):
        engine.plan_preview("work on #657", self.cap, prior_plan=self._PRIOR,
                            feedback="use the per-env alerts module, not the shared one")
        p = self.seen["prompt"]
        self.assertIn(self._PRIOR, p, "the reviser cannot edit a plan it was never shown")
        self.assertIn("use the per-env alerts module", p)
        # The job has to READ as an edit. "Write a plan, and also consider this" is the bug.
        self.assertIn("EDIT this plan, not to write a new one", p)
        self.assertIn("word for word", p)
        # And the human needs to see what the round touched without re-reading 4000 characters.
        self.assertIn("What changed", p)

    def test_a_first_round_is_unchanged(self):
        # No base, no revision block — a fresh preview must not be told it is editing something.
        engine.plan_preview("work on #657", self.cap)
        self.assertNotIn("REVISION ROUND", self.seen["prompt"])

    def test_the_edit_instruction_comes_after_the_plan_instruction(self):
        # `_PLAN_INSTRUCTION` says "write a numbered plan"; the revision block narrows that to
        # "edit this one". Last word wins, so the narrower job has to be last.
        engine.plan_preview("work on #657", self.cap, prior_plan=self._PRIOR, feedback="x")
        p = self.seen["prompt"]
        self.assertLess(p.index("Produce a concrete, numbered plan"), p.index("REVISION ROUND"))

    def test_the_base_is_clipped_WITH_a_marker_never_silently(self):
        # An unmarked cut is read as the plan's own content, and the reviser then "restores" the
        # missing tail by re-deriving it — the exact oscillation this exists to stop.
        huge = "step\n" * 20_000
        engine.plan_preview("work on #657", self.cap, prior_plan=huge, feedback="x")
        self.assertIn("CUT at", self.seen["prompt"])

    def test_the_workflow_hands_over_the_plan_ON_SCREEN(self):
        src = workflow_src()
        self.assertIn('"prior_plan": revise_base, "feedback": revise_feedback', src)
        self.assertIn("revise_base, revise_feedback = self._plan, self._plan_feedback", src)

    def test_the_feedback_still_folds_into_the_request_as_well(self):
        """Not redundant with the base, and dropping it was a real regression caught by
        `PlanRevisionGateTests`: `request` is what binds EXECUTION and the judge, so a correction
        living only in a plan the reviser might drop dies the moment it drops it. The base stops
        the oscillation; the request is what makes the correction durable."""
        self.assertIn("the human reviewing your plan asked for this", workflow_src())
        # And the reviser is told those restatements are already satisfied, or it redoes them.
        self.assertIn("ALREADY applied in the plan below", plans._revision_note("1. a", "b"))

    def test_an_empty_base_falls_back_to_re_planning_not_to_silence(self):
        # A timed-out or walled preview leaves nothing to diff against. The round must still
        # happen off the amended request rather than discarding what the human typed.
        self.assertEqual(plans._revision_note("", "only touch dev"), "")
        self.assertEqual(plans._revision_note(None, "only touch dev"), "")


class PlanCaptureRecoveryTests(unittest.TestCase):
    """`run_json` returns the planner's LAST turn and nothing else, so the plan survived only if
    the model stopped talking after writing it. `_PLAN_INSTRUCTION` asks for that four different
    ways and it is still a coin flip: plan mode's own scaffolding pushes the model to save the
    plan to a file and call `ExitPlanMode`, and when that tool is absent the pass ends on a note
    ABOUT the plan.

    Live case `runbook-rb-e0f48559-11e4cb` (2026-09-21): three previews, two revision rounds, and
    the approval card read "ExitPlanMode isn't available as a tool in this session, so I can't
    call it — the plan above is my final output." The real 3698-char plan was one assistant block
    earlier in the transcript the whole time. The human approves whatever the last turn was, so
    the capture must not depend on the model's discipline."""

    _NOTE = ("ExitPlanMode isn't available as a tool in this session, so I can't call it — the "
             "plan above is my final output. It's also saved to `/home/x/.claude/plans/p.md`. "
             "The numbered plan in my previous message is complete and ready for your review.")
    _PLAN = ("# infra#657 — allow the verify loop to self-requeue\n\n"
             "1. Read locals.tf and confirm the mode names.\n" + "2. Widen metric_names.\n" * 60
             + "\n## Risks & assumptions\nThe stream may lag.")

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="otto-plancap-")
        self._transcripts, claude_cli.TRANSCRIPTS = claude_cli.TRANSCRIPTS, self._tmp
        self._claude, self._exec_id = engine._claude, gateway.exec_model_id
        gateway.exec_model_id = lambda *a, **k: "claude-sonnet-5"
        self._audit_db, engine._DB = engine._DB, os.path.join(self._tmp, "otto.db")
        self.cap = registry.Capability("agent", "sre-minion", "implements a ticket")
        self.cap.risk = "write"

    def tearDown(self):
        claude_cli.TRANSCRIPTS = self._transcripts
        engine._claude, gateway.exec_model_id = self._claude, self._exec_id
        engine._DB = self._audit_db
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _transcript(self, wid, texts):
        with open(claude_cli.plan_transcript_path(wid), "w") as f:
            f.write(json.dumps({"type": "otto-meta", "model": "claude-opus-4-8"}) + "\n")
            for t in texts:
                f.write(json.dumps({"type": "assistant",
                                    "message": {"content": [{"type": "text", "text": t}]}}) + "\n")

    def _preview(self, result, wid="web-cap"):
        engine._claude = lambda p, **kw: {"result": result, "total_cost_usd": 0}
        return engine.plan_preview("work on issue #657", self.cap, wid=wid)["plan"]

    def test_a_trailing_note_does_not_replace_the_plan_it_describes(self):
        # The live failure, end to end: the gate must show the plan, not the note about it.
        self._transcript("web-cap", ["Let me read the module.", self._PLAN, self._NOTE])
        self.assertEqual(self._preview(self._NOTE), self._PLAN)

    def test_an_intact_plan_is_never_second_guessed(self):
        # The model obeyed: the final turn IS the plan. Nothing earlier may displace it, or the
        # recovery becomes its own bug on every well-behaved preview.
        self._transcript("web-cap", ["A long exploration block. " * 80, self._PLAN])
        self.assertEqual(self._preview(self._PLAN), self._PLAN)

    def test_a_question_punt_is_left_alone(self):
        # A preview is allowed to come back with questions instead of steps; the gate renders
        # them in their own box and BLOCKS approval (`splitPlanQuestions`). Swapping a plan in
        # over one hides the question and hands back an approvable card nobody scoped.
        punt = "Which environments should this cover — staging only, or production too?"
        self._transcript("web-cap", [self._PLAN, punt])
        self.assertEqual(self._preview(punt), punt)

    def test_an_earlier_block_must_be_long_enough_to_BE_a_plan(self):
        # Recovering the wrong block is worse than recovering nothing: "" renders the honest
        # "no preview" note, a stray sentence renders as a plan a human then approves.
        self._transcript("web-cap", ["Reading locals.tf now.", self._NOTE])
        self.assertEqual(self._preview(self._NOTE), self._NOTE)

    def test_recovery_survives_a_missing_or_torn_transcript(self):
        # Every caller here is already recovering from something; a reader that raises turns a
        # degraded gate into a dead run.
        self.assertEqual(self._preview(self._NOTE), self._NOTE)      # no file at all
        with open(claude_cli.plan_transcript_path("web-cap"), "w") as f:
            f.write(json.dumps({"type": "assistant",
                                "message": {"content": [{"type": "text", "text": self._PLAN}]}})
                    + "\n" + '{"type": "assist')                     # half-written final line
        self.assertEqual(self._preview(self._NOTE), self._PLAN)

    def test_a_failed_pass_still_yields_no_plan(self):
        # is_error short-circuits BEFORE recovery — a pass that crashed has no plan, and the
        # transcript of a crashed pass is exactly where a half-formed one would be found.
        self._transcript("web-cap", [self._PLAN])
        engine._claude = lambda p, **kw: {"result": "(timed out)", "is_error": True,
                                          "total_cost_usd": 0}
        self.assertEqual(engine.plan_preview("x", self.cap, wid="web-cap")["plan"], "")

    def test_the_reader_serves_both_backends_and_ignores_non_text_blocks(self):
        # `local_runtime._assistant_event` exists to make the shapes identical; one reader or
        # the recovery works on whichever backend happened to serve the preview.
        path = os.path.join(self._tmp, "t.jsonl")
        with open(path, "w") as f:
            for ev in ({"type": "otto-meta", "model": "m"},
                       {"type": "assistant", "message": {"content": [
                           {"type": "tool_use", "name": "Read", "input": {}},
                           {"type": "text", "text": " kept "}]}},
                       {"type": "user", "message": {"content": [{"type": "text", "text": "no"}]}},
                       {"type": "assistant", "message": {"content": [{"type": "text", "text": ""}]}},
                       {"type": "result", "result": "no"}):
                f.write(json.dumps(ev) + "\n")
        self.assertEqual(claude_cli.assistant_texts(path), ["kept"])
        self.assertEqual(claude_cli.assistant_texts(os.path.join(self._tmp, "nope.jsonl")), [])

    def test_the_planner_is_granted_the_tool_plan_mode_ends_on(self):
        # Withholding ExitPlanMode does not keep the pass read-only — plan mode does that. It
        # only denies the model the exit, and 3 of 8 recent previews spent turns hunting for it.
        self.assertIn("ExitPlanMode", config.PLAN_TOOLS)
        # ...without loosening anything that writes.
        self.assertNotIn("Bash", config.PLAN_TOOLS)
        self.assertNotIn("Edit", config.PLAN_TOOLS)
        self.assertNotIn("Write", config.PLAN_TOOLS)
        # The local runtime serves only tools it implements, so the new entry cannot smuggle one
        # in there, and the scoped-Bash rule parse must be unaffected by a bare tool name.
        self.assertEqual(config.scoped_bash_rules(config.PLAN_TOOLS)[0], False)


class PlanPreviewLocalSessionTests(unittest.TestCase):
    """A resume is bound to the backend that MINTED the session, and the plan preview was the one
    resume path that never checked. `claude -p --resume local-…` is rejected outright ("is not a
    UUID and does not match any session title"), so a follow-up on a local-backend chat that
    escalated to a write reached its approval gate with NO plan on it — 1.5s, 0 tokens, $0
    (web-ce430e45). The gate is the one artefact with no verify ladder behind it, and an empty
    one reads as "the preview decided there was nothing to do", not as "the preview never ran"."""

    _POOL = [{"name": "local-flash", "provider": "openai", "base_url": "http://x/v1",
              "model": "flash"},
             {"name": "claude-tier", "provider": "claude", "model": "claude-sonnet-5"}]

    def setUp(self):
        import tempfile
        self._tmp = tempfile.mkdtemp(prefix="otto-planlocal-")
        self._saved = {"claude": engine._claude, "run_json": local_runtime.run_json,
                       "sessions": local_runtime.SESSIONS, "load": gateway.load,
                       "resolve": gateway.resolve_model, "exec_id": gateway.exec_model_id,
                       "db": engine._DB, "trace": plans.trace}
        plans.trace = engine.trace = engine.say = lambda *a, **k: None
        engine._DB = os.path.join(self._tmp, "otto.db")
        local_runtime.SESSIONS = os.path.join(self._tmp, "local-sessions")
        gateway.load = lambda: {"pool": [dict(m) for m in self._POOL]}
        gateway.resolve_model = lambda n, cfg=None: next(
            (dict(m) for m in self._POOL if m["name"] == n), None)
        gateway.exec_model_id = lambda cap_name=None: "claude-sonnet-5"
        self.claude_calls, self.local_calls = [], []

        def fake_claude(prompt, **kw):
            self.claude_calls.append(kw)
            return {"result": "1. do the thing", "total_cost_usd": 0}

        def fake_local(prompt, **kw):
            # Snapshot what the fork held AT CALL TIME — the real run_json would append this
            # turn and save it back, which is exactly what must not touch the real session.
            sid = kw.get("resume_session")
            self.local_calls.append({**kw, "fork_history": local_runtime._load_session(sid),
                                     "fork_existed": os.path.exists(
                                         local_runtime.session_path(sid)) if sid else False})
            if sid:
                local_runtime._save_session(sid, [{"role": "user", "content": "plan pass"}])
            return {"result": "1. do the thing locally", "is_error": False,
                    "total_cost_usd": 0, "session_id": sid,
                    "usage": {"input_tokens": 7, "output_tokens": 3}}

        engine._claude, local_runtime.run_json = fake_claude, fake_local
        self.cap = registry.Capability("agent", "sre-minion", "implements a ticket")
        self.cap.risk = "write"
        self.sid = "local-deadbeef1234"
        local_runtime._save_session(self.sid, [{"role": "user", "content": "the original ask"}],
                                    "local-flash")

    def tearDown(self):
        engine._claude, local_runtime.run_json = self._saved["claude"], self._saved["run_json"]
        local_runtime.SESSIONS, gateway.load = self._saved["sessions"], self._saved["load"]
        gateway.resolve_model, gateway.exec_model_id = self._saved["resolve"], self._saved["exec_id"]
        engine._DB, plans.trace = self._saved["db"], self._saved["trace"]
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_a_local_session_is_previewed_on_the_local_backend(self):
        out = engine.plan_preview("apply the review comments", self.cap, resume_session=self.sid)
        self.assertEqual(self.claude_calls, [],
                         "a `local-` session id was handed to `claude -p --resume`, which "
                         "rejects it — the gate renders with no plan")
        self.assertEqual(len(self.local_calls), 1)
        self.assertEqual(out["plan"], "1. do the thing locally")

    def test_the_preview_runs_the_model_that_minted_the_session(self):
        engine.plan_preview("apply the review comments", self.cap, resume_session=self.sid)
        self.assertEqual(self.local_calls[0]["model_entry"]["name"], "local-flash")

    def test_a_claude_session_still_previews_on_claude(self):
        # The control: the fix must not divert the path that was always correct.
        out = engine.plan_preview("apply the review comments", self.cap,
                                  resume_session="8f14e45f-ceea-467a-9d2f-2b0a1c9d0e11")
        self.assertEqual(self.local_calls, [])
        self.assertEqual(len(self.claude_calls), 1)
        self.assertEqual(self.claude_calls[0].get("permission_mode"), "plan")
        self.assertEqual(out["plan"], "1. do the thing")

    def test_the_preview_reads_the_conversation_but_never_writes_into_it(self):
        # print-mode `--resume` COPIES a session forward, so plan mode costs the Claude backend
        # nothing. This runtime resumes IN PLACE, so without a fork the plan instruction and the
        # plan itself end up in the history the approved run resumes next.
        before = local_runtime._load_session(self.sid)
        engine.plan_preview("apply the review comments", self.cap, resume_session=self.sid)
        call = self.local_calls[0]
        self.assertNotEqual(call["resume_session"], self.sid,
                            "the preview resumed the REAL session — its turn is saved back into "
                            "the history the approved run then resumes")
        self.assertTrue(call["fork_existed"])
        self.assertEqual(call["fork_history"], before,
                         "the fork did not carry the conversation, so the preview plans blind")
        self.assertEqual(local_runtime._load_session(self.sid), before,
                         "the real session was mutated by the preview")

    def test_the_spent_fork_is_deleted(self):
        engine.plan_preview("apply the review comments", self.cap, resume_session=self.sid)
        fork = self.local_calls[0]["resume_session"]
        self.assertFalse(os.path.exists(local_runtime.session_path(fork)),
                         "every gated follow-up leaks a session file")

    def test_the_local_preview_can_mutate_nothing(self):
        """`--permission-mode plan` has no local equivalent, so read-only is the tool set plus
        one of the two layers in `local_runtime`. The FULL PLAN_TOOLS goes through — narrowing to
        Read/Grep/Glob (what this did before those layers existed) is what left a ticket-driven
        request planned by a model that could not read its ticket."""
        engine.plan_preview("apply the review comments", self.cap, resume_session=self.sid)
        self.assertEqual(self.local_calls[0]["allowed_tools"], config.PLAN_TOOLS)
        offered = {t["function"]["name"]
                   for t in local_runtime._offered_tools(config.PLAN_TOOLS)}
        self.assertTrue(offered, "the local preview was handed no tools at all")
        self.assertEqual(offered - {"Read", "Grep", "Glob", "Bash", "Skill"}, set(),
                         "the local plan preview can act before the human approves anything")
        self.assertIn("Bash", offered,
                      "the scoped gh reads were dropped — a ticket-driven task plans blind")
        # …and whichever layer serves it refuses a write.
        rules = config.plan_bash_rules()
        for cmd in ("gh pr create -t x", "rm -rf /tmp/x", "sed -i s/a/b/ f.py"):
            self.assertIsNotNone(local_runtime.bash_refusal(cmd, rules), cmd)
        self.assertIsNone(local_runtime.bash_refusal("gh issue view 12 --json body", rules))

    def test_a_FRESH_preview_follows_the_TIER_not_the_session(self):
        """The other half of the same seam: with no session to inherit, the preview dispatches on
        the `preview` tier's TRANSPORT, exactly as execution dispatches on `exec_model_entry`.
        This is what makes the Admin PLAN radio a real setting rather than a label — it used to
        be repointed to sonnet in the store and disabled in the UI."""
        gateway.load = lambda: {"pool": [dict(m) for m in self._POOL],
                                "assign": {"preview": "local-flash"}}
        out = engine.plan_preview("add a retry to the poller", self.cap)
        self.assertEqual(self.claude_calls, [], "the tier pick was ignored and sonnet ran")
        self.assertEqual(len(self.local_calls), 1)
        self.assertEqual(self.local_calls[0]["model_entry"]["name"], "local-flash")
        self.assertIsNone(self.local_calls[0]["resume_session"],
                          "a fresh preview must not resume anything")
        self.assertEqual(out["plan"], "1. do the thing locally")

    def test_a_CLAUDE_tier_pick_still_runs_plan_mode(self):
        """The control: opening the radio must not divert the path that was always correct."""
        gateway.load = lambda: {"pool": [dict(m) for m in self._POOL],
                                "assign": {"preview": "claude-tier"}}
        engine.plan_preview("add a retry to the poller", self.cap)
        self.assertEqual(self.local_calls, [])
        self.assertEqual(self.claude_calls[0].get("permission_mode"), "plan")
        self.assertEqual(self.claude_calls[0].get("allowed_tools"), config.PLAN_TOOLS)

    def test_a_fresh_local_preview_leaves_no_session_behind(self):
        """Nothing resumes a plan, and the runtime saves every turn it takes. A preview that
        keeps its session leaks one file per gated run — and worse, invites a later resume of a
        history whose only content is the plan instruction."""
        gateway.load = lambda: {"pool": [dict(m) for m in self._POOL],
                                "assign": {"preview": "local-flash"}}
        real_save = local_runtime._save_session

        def fake_local(prompt, **kw):
            sid = kw.get("resume_session") or "local-freshpreview1"
            self.local_calls.append({**kw, "fork_history": None, "fork_existed": False})
            real_save(sid, [{"role": "user", "content": "plan pass"}])
            return {"result": "1. plan", "is_error": False, "total_cost_usd": 0,
                    "session_id": sid, "usage": {"input_tokens": 1, "output_tokens": 1}}

        local_runtime.run_json = fake_local
        engine.plan_preview("add a retry to the poller", self.cap)
        self.assertFalse(os.path.exists(local_runtime.session_path("local-freshpreview1")),
                         "the fresh local preview leaked its session")

    def test_the_local_preview_writes_a_transcript_too(self):
        """The board resolves a run's model chip BY reading the transcript, so a preview that
        writes none leaves the chip blank for the whole (up to 15-minute) phase — and which
        backend served it must not decide whether the board works."""
        gateway.load = lambda: {"pool": [dict(m) for m in self._POOL],
                                "assign": {"preview": "local-flash"}}
        engine.plan_preview("add a retry", self.cap, wid="web-planlocal")
        self.assertEqual(self.local_calls[0]["transcript"],
                         claude_cli.plan_transcript_path("web-planlocal"))

    def _walling_local(self, **flags):
        def fake_local(prompt, **kw):
            self.local_calls.append({**kw, "fork_history": None, "fork_existed": False})
            return {"result": "", "is_error": True, "total_cost_usd": 0,
                    "session_id": kw.get("resume_session"), "usage": {}, **flags}
        local_runtime.run_json = fake_local

    def test_a_WALLED_local_preview_re_previews_on_claude(self):
        """`engine.run_attempt` re-dispatches an execution attempt that hit a deterministic local
        wall; the preview had no such path, so a model whose endpoint refuses function tools left
        `plan=""` and the human got an approval card with NO PLAN on it and no diagnosis — the
        `web-ce430e45` symptom, walked back in through the tier."""
        gateway.load = lambda: {"pool": [dict(m) for m in self._POOL],
                                "assign": {"preview": "local-flash"}}
        self._walling_local(tools_unsupported=True)
        out = engine.plan_preview("add a retry to the poller", self.cap)
        self.assertEqual(len(self.claude_calls), 1, "a walled preview delivered no plan")
        self.assertEqual(self.claude_calls[0].get("permission_mode"), "plan")
        self.assertEqual(out["plan"], "1. do the thing")

    def test_the_walled_transcript_is_KEPT_not_overwritten(self):
        """Both writers open the same path `w`, so the recovery erased its own evidence: run
        detail showed a clean sonnet-written plan and nothing said the tier pick had failed."""
        import claude_cli
        gateway.load = lambda: {"pool": [dict(m) for m in self._POOL],
                                "assign": {"preview": "local-flash"}}
        canonical = claude_cli.plan_transcript_path("web-walled")
        os.makedirs(os.path.dirname(canonical), exist_ok=True)
        with open(canonical, "w") as f:
            f.write('{"type": "otto-meta", "runtime": "local"}\n')
        try:
            self._walling_local(tools_unsupported=True)
            engine.plan_preview("add a retry", self.cap, wid="web-walled")
            kept = canonical.replace(".jsonl", "-walled-tools_unsupported.jsonl")
            self.assertTrue(os.path.exists(kept), "the local wall's transcript was erased")
            self.assertIn("local", open(kept).read())
            self.assertEqual(len(self.claude_calls), 1)
            # The CANONICAL path stays the pass whose plan the human approves — the board
            # resolves a run's model by reading it.
            self.assertEqual(self.claude_calls[0]["transcript"], canonical)
        finally:
            for p in (canonical, canonical.replace(".jsonl",
                                                   "-walled-tools_unsupported.jsonl")):
                if os.path.exists(p):
                    os.unlink(p)

    def test_every_wall_signal_the_ladder_reads_is_read_here_too(self):
        """Which layer noticed a dead endpoint must not change what it is called, or the preview
        recovers from one shape of wall and silently not from another."""
        for flags in ({"tools_unsupported": True}, {"unavailable": True},
                      {"wall_reason": "auth"}):
            with self.subTest(**flags):
                gateway.load = lambda: {"pool": [dict(m) for m in self._POOL],
                                        "assign": {"preview": "local-flash"}}
                self.claude_calls, self.local_calls = [], []
                self._walling_local(**flags)
                engine.plan_preview("add a retry", self.cap)
                self.assertEqual(len(self.claude_calls), 1, flags)

    def test_a_plain_failure_does_NOT_re_preview(self):
        """Same taxonomy as the ladder's: a turn-budget death or a timeout is the model working
        and not finishing, and re-running a 15-minute preview on Claude to reach the same ceiling
        doubles the wait for the same nothing."""
        gateway.load = lambda: {"pool": [dict(m) for m in self._POOL],
                                "assign": {"preview": "local-flash"}}
        self._walling_local()
        out = engine.plan_preview("add a retry", self.cap)
        self.assertEqual(self.claude_calls, [])
        self.assertEqual(out["plan"], "")

    def test_a_walled_local_RESUME_never_falls_back(self):
        """The one case where "falling back to Claude" IS the original bug: `claude -p --resume
        local-…` is rejected outright, which is the failure the local-resume branch exists for."""
        self._walling_local(tools_unsupported=True)
        out = engine.plan_preview("apply the review comments", self.cap, resume_session=self.sid)
        self.assertEqual(self.claude_calls, [])
        self.assertEqual(out["plan"], "")

    def test_strict_mode_refuses_the_fallback(self):
        """`LOCAL_FALLBACK=0` makes covering a local death with Claude illegal, and the preview
        is not one of the exempt tiers."""
        gateway.load = lambda: {"pool": [dict(m) for m in self._POOL],
                                "assign": {"preview": "local-flash"}}
        self._walling_local(tools_unsupported=True)
        saved = config.setting
        config.setting = lambda n: False if n == "local_fallback" else saved(n)
        try:
            out = engine.plan_preview("add a retry", self.cap)
        finally:
            config.setting = saved
        self.assertEqual(self.claude_calls, [])
        self.assertEqual(out["plan"], "")

    def test_no_local_model_left_yields_no_plan_rather_than_a_doomed_claude_resume(self):
        gateway.load = lambda: {"pool": [{"name": "claude-tier", "provider": "claude",
                                          "model": "claude-sonnet-5"}]}
        gateway.resolve_model = lambda n, cfg=None: None
        out = engine.plan_preview("apply the review comments", self.cap, resume_session=self.sid)
        self.assertEqual(out["plan"], "")
        self.assertEqual(self.claude_calls, [],
                         "falling back to Claude re-runs the exact failure this branch exists "
                         "to stop")

    def test_the_audit_row_names_the_backend_that_served_the_preview(self):
        # A bad local preview and a bad Claude one otherwise leave identical rows.
        engine.plan_preview("apply the review comments", self.cap, resume_session=self.sid,
                            wid="w-local-1")
        row = next(e for e in engine.iter_audit_entries() if e["workflow"] == "w-local-1")
        self.assertEqual(row["outcome"], "plan_preview")
        self.assertEqual(row["backend"], "local")
        # The canonical id the server serves, with the operator's pool LABEL beside it — the
        # local paths hand `_audit` the label, and left raw it put a second namespace in the
        # column `scorecard` groups by (`ModelIdNamespaceTests`).
        self.assertEqual(row["model"], "flash")
        self.assertEqual(row["model_entry"], "local-flash")
        self.assertEqual(row["tokens"]["output"], 3)


class PlanInstructionTests(unittest.TestCase):
    """The plan preview is asked for a list of OPERATIONS, and it faithfully delivers one — which
    is exactly how a plan lands enforcement before the callers it enforces on are ready. The
    instruction has to ask for execution ORDER, blast radius, and the unknown resolved first, or
    those never appear; and the old '~8 steps / output ONLY the plan' framing actively suppressed
    them (a phased rollout costs steps, and stating an assumption is a closing remark)."""

    def test_instruction_demands_ordering_blast_radius_and_assumptions(self):
        t = engine._PLAN_INSTRUCTION.lower()
        for want in ("blast radius", "acceptance criteria", "rollback",
                     "risks & assumptions", "must be TRUE".lower()):
            self.assertIn(want, t, f"plan instruction no longer asks for: {want}")
        # Enforcement is ordered after what makes it safe, and the unknown comes first.
        self.assertIn("observe first", t)
        self.assertIn("load-bearing", t)
        # The two constraints that used to crowd all of the above out.
        self.assertNotIn("at most ~8 steps", t)

    def test_instruction_bounds_observation_to_what_code_cannot_show(self):
        # A TLS deny on a bucket whose policy names its one caller got a 3-7 day window
        # and a second PR, because "observe first" had no counterweight.
        t = engine._PLAN_INSTRUCTION.lower()
        self.assertIn("observe only what you cannot read", t)
        self.assertIn("genuinely unknowable", t)

    def test_instruction_demands_the_plan_inline_in_the_reply(self):
        # The gate renders the reply verbatim and nothing else. A cap whose own prompt writes a
        # plan document (sre-minion) will otherwise return "the plan is written to <path>" plus a
        # summary — measured on the real platform#342 dry run — leaving the human approving prose
        # about a plan they cannot see, and the critic judging the summary instead of the plan.
        t = engine._PLAN_INSTRUCTION.lower()
        self.assertIn("in your reply", t)
        self.assertIn("do not save the plan to a file", t)
        self.assertIn("the reply is the plan", t)


class GateStateForwardingTests(unittest.TestCase):
    """`server._wf_state`'s awaiting_approval branch is a WHITELIST over OttoWorkflow.status, so a
    new workflow field reaches the gate only if it is named there too. Measured failure: the plan
    critic ran and the workflow held its findings, but the browser got a gate with no warning
    block, because the field was added to the workflow and the UI and not to the whitelist —
    invisible, since a missing key renders exactly like "no concerns". Same shape as the
    delivery.AUDIENCE grep test: catch the forgotten registration, not the logic."""

    def _gate_branch(self):
        src = server_src()
        i = src.index('"state": "awaiting_approval"')
        return src[i:src.index("}", i)]

    def test_every_field_the_gate_ui_reads_is_forwarded(self):
        html = ui_src()
        call = re.search(r"await gate\(content, cap, (st\..*?)\);", html)
        self.assertIsNotNone(call, "the chat's gate() call moved — re-point this test")
        fields = [f.strip().removeprefix("st.") for f in call.group(1).split(",")]
        # `gateWid` (the run holding the gate, used to signal revise_plan) and `onReplan`
        # (the callback gate() repaints the pipeline through) are not OttoWorkflow.status fields, so
        # they have nothing to be forwarded FROM.
        fields = [f for f in fields if f not in ("gateWid", "onReplan")]
        branch = self._gate_branch()
        for f in fields:
            self.assertIn(f'"{f}"', branch,
                          f"the gate UI reads st.{f} but _wf_state never forwards it")

    def test_plan_concerns_defaults_to_a_list_not_null(self):
        # The UI does (concerns||[]).filter(...), but a null here would also mean "no concerns"
        # for any future consumer that trusts the shape. Keep it a list.
        self.assertIn('"plan_concerns": st.get("plan_concerns") or []', self._gate_branch())


class PlanRevisionFeedbackTests(unittest.TestCase):
    """"Request changes" re-previews the plan, which takes MINUTES — so the only thing on screen
    meanwhile is the gate's note, and clearing it early is indistinguishable from the feedback
    having been dropped. `plan_revisions` bumps the moment the signal lands, so the poll must gate
    on `replanning` (in-flight) and never on the counter alone."""

    def _revision_poll(self):
        html = ui_src()
        m = re.search(r"async function awaitRevision\(.*?\n      }", html, re.S)
        self.assertIsNotNone(m, "the gate's revision poll moved — re-point this test")
        return m.group(0)

    def test_the_poll_waits_out_the_re_preview_instead_of_the_counter(self):
        poll = self._revision_poll()
        self.assertIn("st.replanning", poll,
                      "the poll ignores replanning — it repaints the PREVIOUS plan ~1.5s in")
        # It must also survive a signal not yet processed (nothing bumped, nothing replanning) —
        # otherwise the very first tick repaints the old plan before the workflow has moved.
        self.assertIn("working", poll)

    def test_the_in_progress_state_is_only_cleared_once_the_new_plan_is_painted(self):
        # The banner (formerly the note) is the ONLY thing standing in for a multi-minute wait,
        # so a card that clears it before the repaint has a moment showing neither — which is
        # indistinguishable from the feedback having been dropped.
        poll = self._revision_poll()
        paint, clear = poll.index("paint(st.plan"), poll.index("stopReplan();\n          return")
        self.assertLess(paint, clear, "the banner must outlive the repaint, not precede it")

    def test_a_sent_round_is_ACKNOWLEDGED_not_just_greyed_out(self):
        """A round is a full agentic pass — minutes. The only acknowledgement was `.revisenote`,
        one 12.5px accent line BELOW the buttons, under a plan long enough to need scrolling: the
        stale plan stayed rendered as current, the buttons went grey, and nothing said the
        feedback had been received. Measured on the live gate: the card read as frozen.

        The banner is the "gotcha" — top of the modal body, where the eye lands."""
        html = ui_src()
        self.assertIn('class="replanbar"', html)
        # It must sit ABOVE the plan, not under the actions where the old note was.
        self.assertLess(html.index('class="replanbar"'), html.index('class="planwrap"'),
                        "the acknowledgement is below the plan again — unreachable without "
                        "scrolling, which is the bug")
        self.assertIn("re-planning with your feedback", html)
        # The compact chat card mirrors it, or closing the modal loses the state entirely.
        self.assertIn('gateStatusEl.textContent="Re-planning with your feedback', html)

    def test_the_round_reads_back_what_was_actually_sent(self):
        # Without the echo the only evidence the feedback left the browser is the box having
        # closed — which is exactly what a dropped revision looks like.
        html = ui_src()
        self.assertIn("await awaitRevision(fb)", html)
        self.assertIn("rpSaid.textContent", html)
        # A reload mid-round never saw what was typed; it must hide the quote, not echo "".
        self.assertIn("rpSaid.hidden=true", html)

    def test_the_superseded_plan_is_visibly_superseded(self):
        # Left undimmed, the plan being REPLACED reads as the current one, which is most of why
        # a multi-minute round looked like nothing had happened.
        html, css = ui_src(), open(os.path.join("web", "css", "app.css"), encoding="utf-8").read()
        self.assertIn('planWrap.classList.add("stale")', html)
        self.assertIn('planWrap.classList.remove("stale")', html)
        self.assertIn(".gate .planwrap.stale", css)

    def test_the_wait_has_a_clock_and_a_live_tail(self):
        """A static label on a multi-minute wait reads as a hang. The clock ticks regardless of
        the network; the tail is the preview's own transcript, and nothing else is polling it
        while the run loop is parked inside the gate."""
        html = ui_src()
        self.assertIn("rpTick=setInterval(paintClock,1000)", html)
        self.assertIn("/api/progress?id=", html[html.index("async function replanDetail"):])
        self.assertIn("pg.part===PLAN_PART", html[html.index("async function replanDetail"):])

    def test_every_exit_from_a_round_tears_the_banner_down(self):
        """A banner that outlives its round is worse than none: it says Otto is still working on
        a gate that is waiting for a decision. Three ways out — the new plan lands, the run moved
        on, the poll gave up — and all three must stop the clock."""
        poll = self._revision_poll()
        self.assertEqual(poll.count("stopReplan()"), 3,
                         "an exit path from the revision round leaves the banner (and its "
                         "1s interval) running")

    def test_opening_the_box_scrolls_it_into_view(self):
        """The box sits BELOW the actions inside a scrolling `.modalBody`, so on a short window
        "Request changes" moves the textarea and "Send & re-plan" into the overflow and reads as
        a button that did nothing. Measured on the live gate at 1185x516: body scrollHeight 347
        against clientHeight 289 — 58px of it unreachable without scrolling. focus() is not the
        guarantee; the scroll is."""
        html = ui_src()
        m = re.search(r'reviseBtn\.addEventListener\("click".*?\}\);', html, re.S)
        self.assertIsNotNone(m, "the revise button's handler moved — re-point this test")
        self.assertIn("scrollIntoView", m.group(0))
        # The same box is auto-opened from paint() when the plan came back as questions, and that
        # path is the one the human never clicked — it has to land on screen too.
        auto = html[html.index("if(rb && rb.hidden)"):]
        self.assertIn("scrollIntoView", auto[:240])

    def test_the_pipeline_diagram_moves_off_the_gate_while_re_planning(self):
        # The run-loop is parked inside gate() for the whole round, so the diagram is frozen on
        # "waiting for your approval" — blaming the human for a wait that is Otto re-planning. The
        # poll has to drive the two stages it is standing in for.
        self.assertIn("onReplan", self._revision_poll(),
                      "the revision poll never repaints the pipeline — it reads as gate-held")
        html = ui_src()
        painter = re.search(r"const onReplan=\(phase,t\)=>\{.*?\n        \};", html, re.S)
        self.assertIsNotNone(painter, "the pipeline painter moved — re-point this test")
        painter = painter.group(0)
        self.assertIn("if(!alive()) return;", painter,
                      "an un-guarded painter repaints whatever pipe is on screen after a chat switch")
        # PLAN and GATE each run TWICE across a revision, so both re-anchor or their timers report
        # the sum of both passes.
        self.assertEqual(painter.count("restart:true"), 2)


class PlanCritiqueTests(unittest.TestCase):
    """The plan was the one artefact nothing judged — attempts get verify/retry, PRs get review
    and QA. critique_plan is its judge, and it is ADVISORY: it must never block or break the gate,
    so every failure path returns no concerns rather than raising."""

    def setUp(self):
        self._complete = gateway.complete
        engine.trace = engine.say = lambda *a, **k: None
        self.cap = registry.Capability("agent", "sre-minion", "implements a ticket")
        self.cap.risk = "write"

    def tearDown(self):
        gateway.complete = self._complete

    def _reply(self, text):
        self.prompt = ""

        def fake(tier, prompt, **kw):
            self.tier, self.prompt = tier, prompt
            return text
        gateway.complete = fake

    def test_concerns_are_returned_most_serious_first(self):
        self._reply("- Step 2 lands the DENY before any caller sends the header — 403s live "
                    "traffic. Log first, enforce once New Relic shows every caller emitting it.\n"
                    "- The router policy is unscoped, so it also denies the :8000 metrics scrape.")
        out = engine.critique_plan("add header attribution", self.cap, "1. edit tf\n2. deploy")
        self.assertEqual(len(out["concerns"]), 2)
        self.assertIn("403s live traffic", out["concerns"][0])
        self.assertEqual(self.tier, "verify")

    def test_the_critic_is_told_the_planner_could_not_reach_live_systems(self):
        # Otherwise it reports "you didn't check production" — true, unfixable, and it drowns the
        # findings that ARE actionable. config.PLAN_TOOLS has no cluster/cloud access at all.
        self._reply("NONE")
        engine.critique_plan("add header attribution", self.cap, "1. edit tf")
        self.assertIn("no access to live systems", self.prompt)

    def test_a_real_length_plan_is_not_truncated(self):
        # The first live plan under the new instruction was 9358 chars against a 6000 cap, and the
        # critic reported the cut ("the plan text cuts off mid-step 9") as a defect of the PLAN —
        # true of its input, false of the plan. Findings must never be manufactured by clipping.
        self._reply("NONE")
        plan = "\n".join(f"{i}. a genuine planning step with real detail" for i in range(200))
        self.assertGreater(len(plan), 9000)
        engine.critique_plan("do the thing", self.cap, plan)
        self.assertIn(plan, self.prompt, "a realistic plan was clipped out of the critic prompt")
        self.assertNotIn("TRUNCATED FOR REVIEW", self.prompt)

    def test_a_truncated_plan_says_so_and_forbids_reporting_the_cut(self):
        self._reply("NONE")
        engine.critique_plan("r", self.cap, "x" * (engine._PLAN_CRITIQUE_CHARS + 500))
        self.assertIn("TRUNCATED FOR REVIEW", self.prompt)
        self.assertIn("Do NOT report the cut-off", self.prompt)

    def test_none_and_empty_plan_yield_no_concerns(self):
        self._reply("NONE")
        self.assertEqual(engine.critique_plan("r", self.cap, "1. edit tf")["concerns"], [])
        self._reply("- a real concern that is long enough to keep")
        self.assertEqual(engine.critique_plan("r", self.cap, "   ")["concerns"], [])

    def test_a_dead_gateway_costs_the_warning_and_nothing_else(self):
        def boom(*a, **k):
            raise RuntimeError("gateway down")
        gateway.complete = boom
        self.assertEqual(engine.critique_plan("r", self.cap, "1. edit tf")["concerns"], [])

    def test_parse_ignores_prose_and_caps_the_list(self):
        p = engine._parse_plan_concerns
        # Prose around a clean verdict must not become a fake concern — the block is a warning on
        # the approval gate, and a fabricated one teaches the human to skip the real ones.
        self.assertEqual(p("I reviewed the plan.\nNONE\nLooks reasonable overall."), [])
        self.assertEqual(p("Here are my findings:\n- the first real concern goes here"),
                         ["the first real concern goes here"])
        self.assertEqual(p(""), [])
        self.assertEqual(p("<think>hmm</think>\nNONE"), [])
        self.assertEqual(len(p("\n".join(f"- concern number {i} spelled out" for i in range(12)))),
                         engine._PLAN_CONCERN_CAP)
        # Bullet dialects the prompt didn't ask for, plus a too-short line dropped as noise.
        self.assertEqual(p("1. numbered concern spelled out\n* starred concern spelled out\n- ok"),
                         ["numbered concern spelled out", "starred concern spelled out"])


class VerifyTests(unittest.TestCase):
    def test_pass(self):
        v = engine._parse_verdict("PASS")
        self.assertTrue(v["passed"])
        self.assertEqual(v["critique"], "")

    def test_pass_case_insensitive_with_trailing(self):
        v = engine._parse_verdict("pass — looks complete")
        self.assertTrue(v["passed"])

    def test_fail_with_critique(self):
        v = engine._parse_verdict("FAIL\nThe PR number is missing from the summary.")
        self.assertFalse(v["passed"])
        self.assertIn("PR number", v["critique"])

    def _judge_prompt(self, result):
        """Run verify against a stub judge and return the prompt it was actually shown."""
        import gateway
        cap = registry.Capability("skill", "daily-summary", "writes the daily summary")
        orig, seen = gateway.complete, []
        gateway.complete = lambda task, prompt: seen.append(prompt) or "PASS"
        try:
            engine.verify("daily-summary", cap, result)
        finally:
            gateway.complete = orig
        return seen[0]

    def test_a_clipped_result_is_marked_so_the_cut_is_not_read_as_a_defect(self):
        # The bug this guards: `result[:4000]` with no marker MANUFACTURED the defect it then
        # failed the run for. Live evidence — a complete 4668-char daily-summary was cut at
        # character 4000, mid-"Signed AWS C", and the judge's critique quoted that exact string
        # back as "the output is truncated mid-sentence". Two attempts, $5.07, nothing wrong
        # with the work. Same failure the plan critic already had (`_PLAN_CRITIQUE_CHARS`).
        tail = "THE-REAL-ENDING"
        long_result = ("x" * (judging._VERIFY_RESULT_CHARS + 500)) + tail
        prompt = self._judge_prompt(long_result)
        self.assertIn("TRUNCATED FOR REVIEW", prompt)
        self.assertIn("Do NOT report the cut-off", prompt)
        self.assertNotIn(tail, prompt)            # it really was cut — the marker isn't cosmetic

    def test_a_result_that_fits_is_passed_whole_with_no_marker(self):
        # The marker must not appear on output that wasn't cut, or every judge starts excusing
        # incompleteness it should be failing.
        prompt = self._judge_prompt("Done. Full summary below.\n- one\n- two")
        self.assertNotIn("TRUNCATED FOR REVIEW", prompt)
        self.assertIn("Full summary below", prompt)

    def test_the_judge_reads_far_more_than_the_old_4k_cap(self):
        # 4k cut 4.6% of results measured over the live trail, and the long ones are exactly the
        # substantial deliverables (PR reviews, summaries) — the cases where judging half the
        # work is worst.
        body = "y" * 9000 + "CONCLUSION-LINE"
        self.assertIn("CONCLUSION-LINE", self._judge_prompt(body))


class VerifyParseTailTests(unittest.TestCase):
    """Continuation of VerifyTests (split by FollowupHandoffTests above)."""

    def test_fail_without_second_line_keeps_reason(self):
        v = engine._parse_verdict("FAIL")
        self.assertFalse(v["passed"])
        self.assertTrue(v["critique"])   # never empty so the retry has something to act on

    def test_fail_reasoning_on_first_line(self):
        v = engine._parse_verdict("This did not address the request at all.")
        self.assertFalse(v["passed"])
        self.assertIn("did not address", v["critique"])

    def test_leaked_reasoning_with_stray_close_tag_reads_trailing_pass(self):
        # Observed: a local reasoning model (qwen3.6) leaked its chain-of-thought into content
        # with a stray </think>, the real PASS only at the tail. First-line-only parse scored
        # this FAIL, laundering a genuine PASS into needs-review.
        leaked = ("The request is to review a PR. The capability is github-pr-review.\n"
                  "I need to check if the output fulfils the request. It looks plausible.\n"
                  "Therefore the result should be PASS. I will output PASS on the first line.\n"
                  "</think>\n\nPASS")
        v = engine._parse_verdict(leaked)
        self.assertTrue(v["passed"])

    def test_unfenced_leak_recovers_standalone_tail_verdict(self):
        # No tag at all — recover a bare PASS/FAIL on its own line at the tail.
        v = engine._parse_verdict("Let me think about whether this is complete.\nLooks good.\nPASS")
        self.assertTrue(v["passed"])
        v = engine._parse_verdict("Weighing the output against the request.\nMissing the URL.\nFAIL")
        self.assertFalse(v["passed"])

    def test_reasoning_with_the_word_pass_in_prose_stays_fail(self):
        # "pass" buried in a sentence is NOT a standalone verdict — must not launder to PASS.
        v = engine._parse_verdict("The reviewer noted this would pass if the import were removed.")
        self.assertFalse(v["passed"])

    def test_prompt_states_the_capabilitys_real_tool_grant(self):
        # A judge that sees only the final text (never the tool-call transcript) can otherwise
        # infer "no tool access" from a capability's description alone and wrongly dismiss a
        # genuinely tool-verified investigation as fabricated — tell it the real grant up front.
        orig_complete = gateway.complete
        seen = {}
        try:
            def fake(task, prompt):
                seen["prompt"] = prompt
                return "PASS"
            gateway.complete = fake
            cap = registry.Capability("custom", "assistant", "General assistant, read-only.")
            cap.risk = "read"
            engine.verify("check something", cap, "some tool-verified output")
        finally:
            gateway.complete = orig_complete
        self.assertIn("Bash", seen["prompt"])
        self.assertIn("Do NOT assume", seen["prompt"])

    def test_write_capability_prompt_states_write_tools(self):
        orig_complete = gateway.complete
        seen = {}
        try:
            def fake(task, prompt):
                seen["prompt"] = prompt
                return "PASS"
            gateway.complete = fake
            cap = registry.Capability("agent", "sre-minion", "implements issues")
            cap.risk = "write"
            engine.verify("do the ticket", cap, "done")
        finally:
            gateway.complete = orig_complete
        self.assertIn("Edit", seen["prompt"])
        self.assertIn("Write", seen["prompt"])


class WorkerRegistrationTests(unittest.TestCase):
    """Guard against the silent-hang bug: if worker.py forgets to register an
    activity the workflow calls, Temporal retries it forever and the run sits at
    "executing…" with no way to tell it's stuck. Every @activity.defn in
    activities.py must appear in worker.ACTIVITIES."""

    def test_worker_registers_every_activity(self):
        try:
            import worker  # imports temporalio; skip when not installed
        except ImportError:
            self.skipTest("temporalio not installed")
        import activities
        defined = {
            name for name, fn in vars(activities).items()
            if hasattr(fn, "__temporal_activity_definition")
        }
        registered = {fn.__name__ for fn in worker.ACTIVITIES}
        missing = defined - registered
        self.assertEqual(missing, set(),
                         f"activities defined but not registered in worker.py: {missing}")


class PlanArtifactForwardingTests(unittest.TestCase):
    """The approved plan reaches the PR only if it survives two hops: the workflow's
    finalize_workspace payload, and the activity's call into workspace.finalize. Either hop
    dropping it is silent — the PR just quietly lacks the spec file."""

    def test_activity_forwards_the_plan_to_workspace_finalize(self):
        try:
            import activities  # imports temporalio; skip when not installed
        except ImportError:
            self.skipTest("temporalio not installed")
        seen = {}
        orig_fin, orig_copy = workspace.finalize, engine.pr_copy
        workspace.finalize = lambda run_id, **kw: seen.update(kw) or {"pushed": True}
        engine.pr_copy = lambda *a, **k: {"title": "t", "body": "b"}
        try:
            activities.finalize_workspace(
                {"run_id": "web-1", "title": "do a thing", "head": "abc",
                 "plan": "1. step one", "request": "do a thing", "cap": "general worker",
                 "concerns": ["no rollback"]})
        finally:
            workspace.finalize, engine.pr_copy = orig_fin, orig_copy
        self.assertEqual(seen.get("plan"), "1. step one")
        self.assertEqual(seen.get("cap"), "general worker")
        self.assertEqual(seen.get("request"), "do a thing")
        self.assertEqual(seen.get("concerns"), ["no rollback"])

    def test_repo_mode_finalize_call_site_passes_the_plan(self):
        """The fresh repo-mode finalize is the one that opens the PR — if its payload omits
        `plan`, every other piece of this feature is dead code."""
        src = workflow_src()
        # Anchored on the call, not its indentation — the payload is what matters, and
        # pinning leading spaces re-breaks this on any extraction that moves the block.
        i = re.search(r"finalize_workspace,\s*\{\"run_id\": workflow\.info\(\)\.workflow_id", src)
        self.assertIsNotNone(i, "the finalize_workspace call site moved or changed shape")
        payload = src[i.start():i.start() + 1400]
        self.assertIn('"plan": self._plan', payload)
        self.assertIn('"concerns": self._plan_concerns', payload)


class CapResolutionTests(unittest.TestCase):
    """activities._cap must resolve a config default like "agent:sre-qa" even though catalogue
    cap names are BARE (the frontmatter name). Regression: QA/review silently reported the cap
    "unavailable" because "agent:sre-qa" != "sre-qa"."""

    def setUp(self):
        try:
            import activities  # imports temporalio; skip when not installed
        except ImportError:
            self.skipTest("temporalio not installed")
        self.activities = activities
        self._saved = activities._caps
        # Inject the config defaults BY NAME so this test tracks them and can't drift when a
        # default changes (e.g. QA_CAP moved from sre-qa -> the bundled stock cap qa-tester).
        activities._caps = [registry.Capability("agent", "sre-qa", "validates a change"),
                            registry.Capability("skill", "github-pr-review", "reviews a PR"),
                            registry.Capability("custom", config.QA_CAP, "validates a change"),
                            registry.Capability("custom", config.REVIEW_CAP, "reviews a PR")]

    def tearDown(self):
        self.activities._caps = self._saved

    def test_bare_name_resolves(self):
        self.assertIsNotNone(self.activities._cap("sre-qa"))

    def test_kind_prefixed_name_resolves_to_bare(self):
        self.assertEqual(self.activities._cap("agent:sre-qa").name, "sre-qa")
        self.assertEqual(self.activities._cap("skill:github-pr-review").name, "github-pr-review")

    def test_unknown_name_is_none(self):
        self.assertIsNone(self.activities._cap("agent:does-not-exist"))
        self.assertIsNone(self.activities._cap("nope"))

    def test_config_defaults_resolve(self):
        # The shipped defaults must map onto the (bare) catalogue names.
        self.assertIsNotNone(self.activities._cap(config.QA_CAP))
        self.assertIsNotNone(self.activities._cap(config.REVIEW_CAP))


class ProjectCapHomeRepoTests(unittest.TestCase):
    """`Capability.ref`'s `home`: a project cap's own git repo rides on every trusted cap dict, so
    the workflow can clone it without guessing — attended or not."""

    def _cap(self, root, source="project"):
        c = registry.Capability("skill", "infra:eks-upgrade", "upgrade a cluster")
        c.source, c.cwd = source, root
        return c

    def test_a_project_cap_names_its_own_repo(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.path.join(d, "infra")
            os.makedirs(os.path.join(root, ".git"))
            self.assertEqual(self._cap(root + "/").ref(),
                             {"name": "infra:eks-upgrade", "kind": "skill",
                              "risk": self._cap(root).risk, "home": "infra"})

    def test_no_home_without_a_git_repo_or_for_any_other_cap(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertNotIn("home", self._cap(d).ref())
            os.makedirs(os.path.join(d, ".git"))
            self.assertNotIn("home", self._cap(d, source="builtin").ref())

    def test_every_trusted_cap_dict_is_built_by_ref(self):
        import re
        hand = re.compile(r'"risk": \w+\.risk\}')
        for f in ("activities.py", "runbooks.py", "server.py", *_SRV_MODULES):
            with open(f) as fh:
                self.assertEqual(hand.findall(fh.read()), [], f"{f} hand-builds a cap dict")


class SupervisorVerdictTests(unittest.TestCase):
    """Shadow supervisor (issue #143): the verdict parser is a STRICT enum that defaults to
    CONTINUE on anything unparseable — the supervisor reads untrusted transcript data, so an
    unrecognized reply must never count as a kill vote (mirror of _parse_qa_verdict's
    default-INCONCLUSIVE)."""

    def test_continue(self):
        self.assertEqual(supervisor.parse_verdict("CONTINUE")["verdict"], "continue")
        self.assertEqual(supervisor.parse_verdict("continue")["verdict"], "continue")
        self.assertEqual(supervisor.parse_verdict("Continue — looks fine")["verdict"], "continue")

    def test_retry_with_critique(self):
        v = supervisor.parse_verdict("RETRY: querying the US account; the alert is in EU")
        self.assertEqual(v["verdict"], "retry")
        self.assertIn("EU", v["critique"])

    def test_retry_multiline_critique_folds_in(self):
        v = supervisor.parse_verdict("RETRY: wrong repo\nIt cloned infra but the ticket names deployer.")
        self.assertEqual(v["verdict"], "retry")
        self.assertIn("deployer", v["critique"])

    def test_bare_retry_gets_default_critique(self):
        v = supervisor.parse_verdict("retry")
        self.assertEqual(v["verdict"], "retry")
        self.assertTrue(v["critique"])

    def test_everything_else_is_continue(self):
        for text in ("", None, "FAIL", "PASS", "KILL IT", "The agent seems lost, maybe stop?",
                     "I think you should RETRY"):   # RETRY not at line start -> not a verdict
            self.assertEqual(supervisor.parse_verdict(text)["verdict"], "continue",
                             f"{text!r} must default to continue")


class SupervisorRetryCritiqueTests(unittest.TestCase):
    """A retry is steered by the VERIFIER's critique while the supervisor judges against the
    ORIGINAL request — so the critique must reach the supervisor prompt, or it kills the agent
    for obeying the other judge (web-7ff7e792: verify said "split #259 into a follow-up issue",
    the agent did, the supervisor killed it for "decomposing instead of implementing")."""

    def _sup(self, critique=None):
        return supervisor.Supervisor("w1", 3, "Work on issue #259", "sre-minion", "does issues",
                                     critique=critique)

    def test_prompt_carries_the_critique_and_says_it_amends_the_task(self):
        p = self._sup("split #259 into a tracked follow-up issue")._prompt("assistant: x")
        self.assertIn("split #259 into a tracked follow-up issue", p)
        self.assertIn("This is a RETRY", p)
        self.assertIn("AS AMENDED", p)

    def test_first_attempt_prompt_is_unchanged(self):
        p = self._sup()._prompt("assistant: x")
        self.assertNotIn("This is a RETRY", p)
        self.assertIn("Work on issue #259", p)

    def test_start_passes_the_critique_to_the_supervisor(self):
        knob, config.SUPERVISE = config.SUPERVISE, True
        self.addCleanup(setattr, config, "SUPERVISE", knob)
        cap = registry.Capability("skill", "demo", "a demo capability")
        sup = supervisor.start("w1", 2, "do it", cap, critique="use the EU account")
        self.assertEqual(sup.critique, "use the EU account")


class SupervisorCompactTests(unittest.TestCase):
    """Stream events -> short transcript lines; anything without activity signal (init,
    result, unknown future types, malformed) yields None."""

    def test_assistant_text_and_tool_use(self):
        line = supervisor.compact_event({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "Checking the   dashboard now"},
            {"type": "tool_use", "name": "Bash", "input": {"command": "gh pr list"}}]}})
        self.assertIn("assistant: Checking the dashboard now", line)
        self.assertIn("tool_use Bash", line)
        self.assertIn("gh pr list", line)

    def test_tool_result_string_and_parts(self):
        line = supervisor.compact_event({"type": "user", "message": {"content": [
            {"type": "tool_result", "content": "exit 0"}]}})
        self.assertEqual(line, "tool_result: exit 0")
        line = supervisor.compact_event({"type": "user", "message": {"content": [
            {"type": "tool_result", "content": [{"type": "text", "text": "42 pods"}]}]}})
        self.assertEqual(line, "tool_result: 42 pods")

    def test_no_signal_types_yield_none(self):
        for evt in ({"type": "system", "subtype": "init"}, {"type": "result", "result": "done"},
                    {"type": "rate_limit_event"}, "not-a-dict", None,
                    {"type": "assistant", "message": None}):
            self.assertIsNone(supervisor.compact_event(evt))

    def test_thinking_is_emitted_only_when_asked_and_only_if_non_empty(self):
        """#164: the drawer asks for thinking; the supervisor must not — its prompt would change.
        `claude -p` without `--thinking-display` sends thinking EMPTY; that is not a line."""
        evt = {"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "", "signature": "abc"},
            {"type": "thinking", "thinking": "The 12th   prime is 37."},
            {"type": "text", "text": "1554"}]}}
        self.assertEqual(supervisor.compact_event(evt, thinking=True).splitlines(),
                         ["thinking: The 12th prime is 37.", "assistant: 1554"])
        self.assertEqual(supervisor.compact_event(evt), "assistant: 1554")
        self.assertIsNone(supervisor.compact_event({"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "  ", "signature": "abc"}]}}, thinking=True))

    def test_a_secret_in_thinking_is_redacted(self):
        key = "sk-ant-api03-AbCdEf0123456789GhIjKlMnOpQrStUvWxYz-AA"
        line = supervisor.compact_event({"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": f"I'll export ANTHROPIC_API_KEY={key} first"}]}},
            thinking=True)
        self.assertEqual(line, "thinking: I'll export ANTHROPIC_API_KEY=[redacted] first")


class SupervisorCadenceTests(unittest.TestCase):
    """Checkpoints fire on time AND activity (so short runs cost nothing), one in flight at
    a time, bounded by MAX_CHECKS. Clock and spawn are injected for determinism."""

    def setUp(self):
        self._knobs = {k: getattr(config, k) for k in
                       ("SUPERVISOR_EVERY_S", "SUPERVISOR_MIN_EVENTS", "SUPERVISOR_MAX_CHECKS")}
        config.SUPERVISOR_EVERY_S, config.SUPERVISOR_MIN_EVENTS, config.SUPERVISOR_MAX_CHECKS = 60, 2, 2
        self.now = 0.0
        self.checks = []
        self._complete, self._trace = gateway.complete, supervisor.trace
        gateway.complete = lambda task, prompt: self.checks.append(task) or "CONTINUE"
        supervisor.trace = lambda *a, **k: None
        self.sup = supervisor.Supervisor("w1", 1, "req", "democap",
                                         clock=lambda: self.now,
                                         spawn=lambda fn: (fn(), None)[1])   # synchronous

    def tearDown(self):
        gateway.complete, supervisor.trace = self._complete, self._trace
        for k, v in self._knobs.items():
            setattr(config, k, v)

    def _evt(self, n):
        return {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": f"step {n}"}}]}}

    def test_short_run_never_checkpoints(self):
        for i in range(10):                       # plenty of events, no time elapsed
            self.sup.note(self._evt(i))
        self.assertEqual(self.checks, [])
        self.assertIsNone(self.sup.finish())      # no checkpoints -> nothing to report

    def test_needs_both_time_and_activity(self):
        self.now = 61                             # interval elapsed, but only 1 new event
        self.sup.note(self._evt(0))
        self.assertEqual(self.checks, [])
        self.sup.note(self._evt(1))               # 2nd event -> due
        self.assertEqual(self.checks, ["supervise"])

    def test_window_resets_and_max_checks_bounds(self):
        for tick in (61, 122, 183, 244):          # 4 windows' worth of activity...
            self.now = tick
            self.sup.note(self._evt(tick))
            self.sup.note(self._evt(tick + 0.5))
        self.assertEqual(len(self.checks), 2)     # ...but MAX_CHECKS=2 caps it
        summary = self.sup.finish()
        self.assertEqual(summary["checkpoints"], 2)
        self.assertEqual(summary["would_retry"], 0)

    def test_retry_verdicts_counted(self):
        gateway.complete = lambda task, prompt: "RETRY: chasing the wrong service"
        self.now = 61
        self.sup.note(self._evt(0))
        self.sup.note(self._evt(1))
        summary = self.sup.finish()
        self.assertEqual(summary["would_retry"], 1)
        self.assertTrue(summary["shadow"])
        self.assertEqual(summary["verdicts"][0]["verdict"], "retry")

    def test_the_live_checkpoint_says_whether_the_supervisor_acted(self):
        """The chat reads this line; it used to claim shadow mode whatever had happened."""
        gateway.complete = lambda task, prompt: "RETRY: chasing the wrong service"
        for abort, acted in ((None, False), (supervisor.Abort(), True)):
            with self.subTest(acted=acted), tempfile.NamedTemporaryFile("r", suffix=".jsonl") as f:
                self.now = 0.0
                sup = supervisor.Supervisor("w1", 1, "req", "democap", clock=lambda: self.now,
                                            spawn=lambda fn: (fn(), None)[1],
                                            transcript=f.name, abort=abort)
                self.now = 61
                sup.note(self._evt(0))
                sup.note(self._evt(1))
                line = json.loads(f.read().splitlines()[-1])
                self.assertEqual((line["verdict"], line["acted"]), ("retry", acted))

    def test_a_delivered_correction_is_recorded_as_acted(self):
        gateway.complete = lambda task, prompt: "STEER: read the EU dashboard"
        for steer, acted in ((None, False), (supervisor.Steer(budget=1), True)):
            with self.subTest(acted=acted), tempfile.NamedTemporaryFile("r", suffix=".jsonl") as f:
                sup = supervisor.Supervisor("w1", 1, "req", "democap", transcript=f.name,
                                            spawn=lambda fn: (fn(), None)[1], steer=steer)
                with unittest.mock.patch.object(supervisor, "parse_verdict", return_value={
                        "verdict": "steer", "critique": "read the EU dashboard"}):
                    sup._checkpoint([])
                line = json.loads(f.read().splitlines()[-1])
                self.assertEqual((line["verdict"], line["acted"]), ("steer", acted))

    def test_a_failed_checkpoint_is_traced_not_silent(self):
        with unittest.mock.patch.object(self.sup, "_judge", side_effect=RuntimeError("tier down")), \
                unittest.mock.patch.object(supervisor, "trace") as traced:
            self.sup._checkpoint([])
        self.assertIn("tier down", traced.call_args[0][1])
        self.assertFalse(self.sup._busy)

    def test_prompt_fences_transcript_and_states_task(self):
        prompts = []
        gateway.complete = lambda task, prompt: prompts.append(prompt) or "CONTINUE"
        self.now = 61
        self.sup.note(self._evt(0))
        self.sup.note(self._evt(1))
        self.assertIn('"""', prompts[0])              # transcript fenced as data
        self.assertIn("req", prompts[0])              # the task
        self.assertIn("step 0", prompts[0])           # the activity
        self.assertIn("CONTINUE", prompts[0])         # the enum contract

    def test_gateway_failure_is_swallowed(self):
        def boom(task, prompt):
            raise OSError("supervise tier down")
        gateway.complete = boom
        self.now = 61
        self.sup.note(self._evt(0))
        self.sup.note(self._evt(1))                   # must not raise
        self.assertIsNone(self.sup.finish())          # no verdict recorded, run unharmed


class SupervisorWiringTests(unittest.TestCase):
    """engine.run_attempt wires the supervisor through the _claude seam (shadow only): a
    supervised attempt returns the summary and writes ONE supervisor_shadow audit row; a
    resumed session and a disabled supervisor pay zero overhead."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="otto-suptest-")
        self._audit_db, engine._DB = engine._DB, os.path.join(self._tmp, "otto.db")
        self._knobs = {k: getattr(config, k) for k in
                       ("SUPERVISE", "SUPERVISE_MODE", "SUPERVISOR_EVERY_S",
                        "SUPERVISOR_MIN_EVENTS", "SUPERVISOR_MAX_CHECKS")}
        config.SUPERVISE, config.SUPERVISOR_EVERY_S = True, 0
        config.SUPERVISOR_MIN_EVENTS, config.SUPERVISOR_MAX_CHECKS = 1, 1
        config.SUPERVISE_MODE = "shadow"   # the shadow tests below; enforce has its own
        self._claude, self._exec_id = engine._claude, gateway.exec_model_id
        self._complete, self._traces = gateway.complete, (engine.trace, engine.say, supervisor.trace)
        engine.trace = engine.say = supervisor.trace = lambda *a, **k: None
        gateway.exec_model_id = lambda cap_name=None: "claude-test"
        # Pin the BACKEND choice too: exec_model_entry reads the developer's real
        # data/models.json, and a live local execution pick there would reroute this mocked
        # run at the real local runtime instead of the fake engine._claude below.
        self._exec_entry = gateway.exec_model_entry
        gateway.exec_model_entry = lambda cap_name=None, cfg=None: {
            "name": "claude-test", "provider": "claude", "model": "claude-test"}
        gateway.complete = lambda task, prompt: "RETRY: fetched the US dashboard; the task is EU"
        self.on_events = []

        def fake_claude(prompt, on_event=None, **kw):
            self.on_events.append(on_event)
            if on_event:                               # simulate the live stream
                on_event({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Bash", "input": {"command": "x"}}]}})
            return {"result": "done", "total_cost_usd": 0.01, "session_id": "s1",
                    "usage": {"output_tokens": 5}}
        engine._claude = fake_claude
        self.cap = registry.Capability("skill", "demo", "a demo capability")
        self.cap.risk = "read"

    def tearDown(self):
        engine._claude, gateway.exec_model_id, gateway.complete = \
            self._claude, self._exec_id, self._complete
        gateway.exec_model_entry = self._exec_entry
        engine.trace, engine.say, supervisor.trace = self._traces
        for k, v in self._knobs.items():
            setattr(config, k, v)
        engine._DB = self._audit_db
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _audit_rows(self):
        return list(engine.iter_audit_entries())

    def _content_rows(self):
        return list(engine.iter_content_entries())

    def test_supervised_attempt_returns_summary_and_audits_shadow_row(self):
        att = engine.run_attempt("check the EU dashboard", self.cap, wid="w-sup")
        self.assertEqual(att["result"], "done")            # the run itself is untouched
        self.assertEqual(att["supervision"]["would_retry"], 1)
        rows = [r for r in self._audit_rows() if r.get("outcome") == "supervisor_shadow"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reason"], "supervisor_would_retry")
        content = [r for r in self._content_rows() if r.get("workflow") == "w-sup"]
        self.assertTrue(any("[supervisor shadow]" in r.get("result", "") for r in content))

    def test_a_failed_supervisor_row_keeps_the_finished_attempt(self):
        import sqlite3
        with mock.patch.object(engine, "_audit", side_effect=sqlite3.OperationalError("locked")):
            att = engine.run_attempt("check the EU dashboard", self.cap, wid="w-lost-row")
        self.assertEqual(att["result"], "done")
        self.assertTrue(att["supervision"])

    def test_retry_critique_reaches_the_supervisor_prompt(self):
        prompts = []
        gateway.complete = lambda task, prompt: prompts.append(prompt) or "CONTINUE"
        engine.run_attempt("check the EU dashboard", self.cap, attempt=2,
                           critique="split it into a tracked follow-up issue", wid="w-crit")
        self.assertTrue(any("split it into a tracked follow-up issue" in p for p in prompts),
                        "the verifier's critique must reach the supervisor's prompt")

    def test_resume_skips_supervision(self):
        att = engine.run_attempt("follow-up", self.cap, resume_session="sess-1", wid="w-res")
        self.assertIsNone(att["supervision"])
        self.assertEqual(self.on_events, [None])           # no watcher handed to the stream

    def test_disabled_supervisor_is_free(self):
        config.SUPERVISE = False
        att = engine.run_attempt("check things", self.cap, wid="w-off")
        self.assertIsNone(att["supervision"])
        self.assertEqual(self.on_events, [None])
        self.assertEqual([r for r in self._audit_rows()
                          if r.get("outcome") == "supervisor_shadow"], [])

    def test_enforce_mode_kills_the_attempt_and_steers_the_retry(self):
        # The supervisor's RETRY verdict arms the abort switch; the backend stops the
        # attempt; the killed attempt is a FAILED attempt whose critique steers the next
        # verify-ladder rung. (User ask: the supervisor should DO something, not just watch.)
        config.SUPERVISE_MODE = "enforce"
        killed = []

        def fake_claude(prompt, on_event=None, abort=None, **kw):
            self.on_events.append(on_event)
            if on_event:
                on_event({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Bash", "input": {"command": "x"}}]}})
            # emulate claude_cli's abort semantics: the kill switch fires mid-attempt
            if abort is not None and abort.wait(5):
                killed.append(abort.reason)
                return {"result": f"(aborted by supervisor: {abort.reason})",
                        "is_error": True, "total_cost_usd": 0, "aborted": True}
            return {"result": "done", "total_cost_usd": 0.01, "session_id": "s1",
                    "usage": {"output_tokens": 5}}
        engine._claude = fake_claude
        att = engine.run_attempt("check the EU dashboard", self.cap, wid="w-kill")
        self.assertTrue(att["is_error"])
        self.assertIn("aborted by supervisor", att["result"])
        self.assertTrue(killed and "US dashboard" in killed[0])
        self.assertTrue(att["supervision"]["killed"])
        rows = [r for r in self._audit_rows() if r.get("outcome") == "supervisor_kill"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reason"], "supervisor_retry")
        # ...and the ladder's synthetic verdict carries the supervisor's steering.
        v = engine.error_verdict(att["result"])
        self.assertFalse(v["passed"])
        self.assertIn("US dashboard", v["critique"])
        self.assertIn("different approach", v["critique"])


class SupervisorKillBudgetTests(unittest.TestCase):
    """The kill switch is armed by the LADDER, not by run_attempt alone — the only layer that
    knows whether a rung remains for the critique to steer and how many kills this run has spent.

    Measured over every enforce kill in the trail: 1 kill -> 9/17 runs eventually passed, 2 kills
    -> 2/7, 3 kills -> 0/6, and a 2nd-or-later kill was followed by a pass in 2 of 13 runs. A
    plain judge-failed attempt allowed to FINISH is rescued 49% of the time, so the 2nd kill
    onward trades a good rung for a worse one. Killing the FINAL rung is worse still: the critique
    has nowhere to go, and the run ends holding an aborted partial instead of whatever that
    attempt would have produced (`web-7ff7e792` delivered `(aborted by supervisor: …)` over an
    attempt 2 that had already opened a clean draft PR).

    Both ladders must agree — `engine._ladder_core` and `OttoWorkflow._verify_ladder` are
    deliberate mirrors (`LadderJudgeContextTests`)."""

    def setUp(self):
        self.armed = []          # supervise_enforce as each rung saw it
        self._orig = {n: getattr(engine, n) for n in ("run_attempt", "verify", "record_attempt")}
        self._knob = config.MAX_SUPERVISOR_KILLS
        self._settings = config.setting

        def fake_run_attempt(request, cap, *, attempt=1, supervise_enforce=True, **kw):
            self.armed.append(supervise_enforce)
            # Every rung is "killed" when armed, so an unbounded implementation kills all three.
            killed = bool(supervise_enforce)
            return {"workflow": kw.get("wid") or "w-kb", "attempt": attempt,
                    "result": "(aborted by supervisor: off-course)" if killed else "a real answer",
                    "cost": 0.0, "tokens": {"output": 1}, "model": "m", "session_id": "s",
                    "is_error": killed,
                    "supervision": {"killed": killed, "would_retry": 1, "checkpoints": 1,
                                    "shadow": False, "verdicts": []}}
        engine.run_attempt = fake_run_attempt
        engine.verify = lambda *a, **k: {"passed": False, "critique": "no"}
        engine.record_attempt = lambda *a, **k: None

    def tearDown(self):
        for n, fn in self._orig.items():
            setattr(engine, n, fn)
        config.MAX_SUPERVISOR_KILLS = self._knob

    def test_the_final_rung_is_never_armed_and_kills_are_bounded(self):
        engine._ladder_core("do it", registry.Capability("skill", "demo", "d"), "w-kb",
                            recall=False, project=None, remember=False)
        # Three rungs: the first may kill, the second must not (budget spent), the third is
        # final and must not be armed whatever the budget says.
        self.assertEqual(self.armed, [True, False, False])

    def test_zero_makes_enforce_observe_only(self):
        config.MAX_SUPERVISOR_KILLS = 0
        engine._ladder_core("do it", registry.Capability("skill", "demo", "d"), "w-kb0",
                            recall=False, project=None, remember=False)
        self.assertEqual(self.armed, [False, False, False])

    def test_run_attempt_honours_the_disarm(self):
        # Attribution: the flag must reach the Abort() construction, not just be accepted.
        seen = {}
        real = self._orig["run_attempt"]
        engine.run_attempt = real
        knobs = {k: getattr(config, k) for k in ("SUPERVISE", "SUPERVISE_MODE")}
        config.SUPERVISE, config.SUPERVISE_MODE = True, "enforce"
        orig_start = supervisor.start
        supervisor.start = lambda wid, attempt, request, cap, **kw: seen.setdefault(
            "abort", kw.get("abort")) and None
        orig_claude, orig_exec = engine._claude, gateway.exec_model_entry
        gateway.exec_model_entry = lambda cap_name=None, cfg=None: {
            "name": "c", "provider": "claude", "model": "c"}
        engine._claude = lambda *a, **k: {"result": "ok", "total_cost_usd": 0}
        try:
            cap = registry.Capability("skill", "demo", "d")
            cap.risk = "read"
            engine.run_attempt("x", cap, wid="w-d", supervise_enforce=False)
            self.assertIsNone(seen.get("abort"), "disarmed, yet an Abort() was still handed over")
            seen.clear()
            engine.run_attempt("x", cap, wid="w-a", supervise_enforce=True)
            self.assertIsNotNone(seen.get("abort"))
        finally:
            supervisor.start = orig_start
            engine._claude, gateway.exec_model_entry = orig_claude, orig_exec
            for k, v in knobs.items():
                setattr(config, k, v)


class SteerLadderArmingTests(unittest.TestCase):
    """WHO arms steering, and why it is not the flag that arms the kill switch.

    `supervise_enforce` is the LADDER's permission to KILL, and it is off on the final rung
    (a kill leaves no rung for the critique to steer) and off past the kill budget (a second kill
    rescues worse than letting the attempt finish). Neither reason transfers to a steer: it
    spends no rung and discards no work, so the final rung is where it is worth the most — it is
    the last chance to fix the run at all. Steering therefore travels its own setting and its own
    budget, and an operator collecting steer data must not have to arm kills to do it."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="otto-steerarm-")
        self._audit_db, engine._DB = engine._DB, os.path.join(self._tmp, "otto.db")
        self._knobs = {k: getattr(config, k) for k in
                       ("SUPERVISE", "SUPERVISE_MODE", "SUPERVISE_STEER",
                        "MAX_SUPERVISOR_STEERS", "SUPERVISOR_EVERY_S",
                        "SUPERVISOR_MIN_EVENTS", "SUPERVISOR_MAX_CHECKS")}
        config.SUPERVISE, config.SUPERVISE_MODE = True, "shadow"
        config.SUPERVISE_STEER, config.MAX_SUPERVISOR_STEERS = "enforce", 2
        config.SUPERVISOR_EVERY_S, config.SUPERVISOR_MIN_EVENTS = 0, 1
        config.SUPERVISOR_MAX_CHECKS = 1
        self._claude, self._exec_id = engine._claude, gateway.exec_model_id
        self._complete = gateway.complete
        self._traces = (engine.trace, engine.say, supervisor.trace)
        engine.trace = engine.say = supervisor.trace = lambda *a, **k: None
        gateway.exec_model_id = lambda cap_name=None: "claude-test"
        self._exec_entry = gateway.exec_model_entry
        gateway.exec_model_entry = lambda cap_name=None, cfg=None: {
            "name": "claude-test", "provider": "claude", "model": "claude-test"}
        gateway.complete = lambda task, prompt: "STEER: read the EU dashboard, not the US one"
        self.steers = []

        def fake_claude(prompt, on_event=None, steer=None, **kw):
            self.steers.append(steer)
            if on_event:
                on_event({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Bash", "input": {"command": "x"}}]}})
            # Stand in for the backend's own drain (claude_cli's steer-watch thread /
            # local_runtime's turn boundary). Nothing counts as steered until a backend TAKES
            # it — a queued instruction the attempt ended before consuming must read as
            # undelivered, not as one the agent ignored. The checkpoint runs on its own thread,
            # so wait for it the way a real backend does by simply still being alive.
            if steer is not None:
                deadline = time.time() + 5
                while not steer.offered and time.time() < deadline:
                    time.sleep(0.01)
            self.taken = steer.take() if steer is not None else []
            return {"result": "done", "total_cost_usd": 0.01, "session_id": "s1", "usage": {}}
        engine._claude = fake_claude
        self.cap = registry.Capability("skill", "demo", "a demo capability")
        self.cap.risk = "read"

    def tearDown(self):
        engine._claude, gateway.exec_model_id = self._claude, self._exec_id
        gateway.complete, gateway.exec_model_entry = self._complete, self._exec_entry
        engine.trace, engine.say, supervisor.trace = self._traces
        for k, v in self._knobs.items():
            setattr(config, k, v)
        engine._DB = self._audit_db
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_the_final_rung_can_still_be_steered(self):
        att = engine.run_attempt("check the EU dashboard", self.cap, wid="w-st",
                                 supervise_enforce=False)   # the ladder has forbidden a KILL
        self.assertIsNotNone(self.steers[0], "a steer needs no rung to spend")
        self.assertEqual(att["steers"], ["read the EU dashboard, not the US one"])

    def test_shadow_records_without_arming_the_backend(self):
        config.SUPERVISE_STEER = "shadow"
        att = engine.run_attempt("check the EU dashboard", self.cap, wid="w-st2")
        self.assertIsNone(self.steers[0], "shadow mode must not reach the backend")
        self.assertEqual(att["steers"], [])
        self.assertEqual(att["supervision"]["would_steer"], 1)

    def test_off_is_the_pre_steering_behaviour(self):
        config.SUPERVISE_STEER = "off"
        att = engine.run_attempt("check the EU dashboard", self.cap, wid="w-st3")
        self.assertIsNone(self.steers[0])
        self.assertEqual(att["supervision"]["would_steer"], 0,
                         "the verdict is never offered, so it is never reached")

    def test_a_resumed_session_is_never_steered(self):
        # Same rule the supervisor already follows: a resume is a mid-conversation reply, not a
        # task attempt in the verify ladder.
        engine.run_attempt("and the US one?", self.cap, wid="w-st4", resume_session="sess-1")
        self.assertIsNone(self.steers[0])

    def test_a_delivered_steer_writes_its_own_audit_row(self):
        engine.run_attempt("check the EU dashboard", self.cap, wid="w-st5")
        rows = [r for r in engine.iter_audit_entries()
                if r.get("outcome") == "supervisor_steer"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reason"], "supervisor_steer")


class SteeredRunVerifyTests(unittest.TestCase):
    """A steer amends the task mid-run, so the verifier has to be told — otherwise Otto's two
    judges fight: the supervisor narrows the job at minute 4, the agent obeys, and verify fails
    the attempt for delivering less than the request asked for. Exactly the collision
    `supervisor._prompt`'s retry_note prevents between the verifier and the supervisor, one
    layer further on."""

    def setUp(self):
        self._complete = gateway.complete
        self.prompts = []
        gateway.complete = lambda task, prompt: (self.prompts.append(prompt), "PASS")[1]
        self.cap = registry.Capability("custom", "sre", "investigates alerts")
        self.cap.risk = "read"

    def tearDown(self):
        gateway.complete = self._complete

    def test_the_judge_is_told_what_the_supervisor_changed(self):
        engine.verify("investigate every alert", self.cap, "Investigated the EU alert.",
                      steers=["look at the EU alert only"])
        p = self.prompts[0]
        self.assertIn("look at the EU alert only", p)
        self.assertIn("STEERED", p)
        self.assertIn("AS AMENDED", p)

    def test_an_unsteered_run_says_nothing_about_steering(self):
        engine.verify("investigate every alert", self.cap, "Investigated them.")
        self.assertNotIn("STEERED", self.prompts[0],
                         "a rule about an amendment that never happened is a defect the judge "
                         "can invent against")

    def test_a_concealed_redirection_is_still_judgeable(self):
        # The steer text tells the agent to report that it was redirected (config.STEER_MESSAGE);
        # the judge is what makes that enforceable, on the same principle as an unannounced
        # departure from an approved plan.
        engine.verify("investigate every alert", self.cap, "Investigated the EU alert.",
                      steers=["look at the EU alert only"])
        self.assertIn("conceals a redirection", self.prompts[0])


class SupervisorSteerTests(unittest.TestCase):
    """Mid-run STEERING: the supervisor's non-destructive intervention. A steer amends the task
    inside the LIVE session instead of killing the attempt, so the properties that matter are
    different from the kill switch's:

      - the STEER verdict exists only where the PROMPT offered it (a model volunteering the word
        must never silently convert a kill into a no-op),
      - the instruction is bounded to one line, because unlike a RETRY critique it is delivered
        verbatim into an agent that will obey it and cannot be told to stop,
      - shadow mode records and delivers nothing, which is the dataset the arming decision needs,
      - a spent budget WITHDRAWS the option rather than leaving the judge voting for an
        intervention that cannot happen.
    """

    def setUp(self):
        self._complete, self._trace = gateway.complete, supervisor.trace
        supervisor.trace = lambda *a, **k: None
        self.now, self.replies = 0.0, ["STEER: read the EU dashboard, not the US one"]
        gateway.complete = lambda task, prompt: (
            self.prompts.append(prompt) or self.replies[min(len(self.prompts) - 1,
                                                            len(self.replies) - 1)])
        self.prompts = []
        self._knobs = {k: getattr(config, k) for k in
                       ("SUPERVISOR_EVERY_S", "SUPERVISOR_MIN_EVENTS", "SUPERVISOR_MAX_CHECKS")}
        config.SUPERVISOR_EVERY_S, config.SUPERVISOR_MIN_EVENTS = 0, 1
        config.SUPERVISOR_MAX_CHECKS = 1

    def tearDown(self):
        gateway.complete, supervisor.trace = self._complete, self._trace
        for k, v in self._knobs.items():
            setattr(config, k, v)

    def _sup(self, **kw):
        return supervisor.Supervisor("w1", 1, "check the EU dashboard", "democap",
                                     clock=lambda: self.now,
                                     spawn=lambda fn: (fn(), None)[1], **kw)

    def _evt(self):
        return {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "x"}}]}}

    # --- the parser -----------------------------------------------------------------
    def test_steer_is_only_recognized_when_the_caller_offered_it(self):
        self.assertEqual(supervisor.parse_verdict("STEER: do X")["verdict"], "continue")
        self.assertEqual(supervisor.parse_verdict("STEER: do X", allow_steer=True)["verdict"],
                         "steer")

    def test_steer_takes_the_first_line_only_and_is_capped(self):
        # A RETRY critique folds the tail in; a steer must not. The `supervise` tier is
        # local-model eligible and a weak model leaks chatter after its verdict line — folded in,
        # that chatter becomes an instruction inside a running agent.
        v = supervisor.parse_verdict("STEER: stop and re-read the ticket\nAlso I think maybe...",
                                     allow_steer=True)
        self.assertEqual(v["critique"], "stop and re-read the ticket")
        long = supervisor.parse_verdict("STEER: " + "x" * 900, allow_steer=True)
        self.assertLessEqual(len(long["critique"]), supervisor._STEER_CHARS)

    def test_empty_steer_is_not_an_intervention(self):
        # Interrupting a working agent to tell it nothing is strictly worse than continuing.
        self.assertEqual(supervisor.parse_verdict("STEER:", allow_steer=True)["verdict"],
                         "continue")

    # --- the channel ----------------------------------------------------------------
    def test_budget_is_spent_at_offer_and_take_drains_once(self):
        ch = supervisor.Steer(budget=2)
        self.assertTrue(ch.offer("one"))
        self.assertTrue(ch.offer("two"))
        self.assertFalse(ch.offer("three"), "budget is consumed at offer, not at delivery")
        self.assertEqual(ch.take(), ["one", "two"])
        self.assertEqual(ch.take(), [], "an instruction is delivered exactly once")
        self.assertEqual(ch.delivered, ["one", "two"])
        self.assertFalse(ch.armed())

    # --- the prompt -----------------------------------------------------------------
    def test_prompt_offers_steer_only_when_it_could_be_delivered(self):
        plain = self._sup()
        self.assertNotIn("STEER", plain._prompt("transcript"))
        armed = self._sup(steer=supervisor.Steer(budget=1))
        self.assertIn("STEER:", armed._prompt("transcript"))
        shadow = self._sup(steer_shadow=True)
        self.assertIn("STEER:", shadow._prompt("transcript"),
                      "shadow mode must offer the verdict — recording it is the whole point")

    def test_a_spent_budget_withdraws_the_option(self):
        ch = supervisor.Steer(budget=1)
        ch.offer("already used")
        sup = self._sup(steer=ch)
        self.assertNotIn("STEER", sup._prompt("transcript"),
                         "with the budget gone the judge must fall back to CONTINUE/RETRY, "
                         "not vote for something that silently cannot happen")

    # --- delivery -------------------------------------------------------------------
    def test_enforce_queues_the_instruction_for_the_backend(self):
        ch = supervisor.Steer(budget=2)
        sup = self._sup(steer=ch)
        sup.note(self._evt())
        self.assertEqual(ch.take(), ["read the EU dashboard, not the US one"])
        summary = sup.finish()
        self.assertEqual(summary["would_steer"], 1)
        self.assertEqual(summary["steers"], ["read the EU dashboard, not the US one"])
        self.assertFalse(summary["shadow"])

    def test_shadow_records_the_verdict_and_delivers_nothing(self):
        sup = self._sup(steer_shadow=True)
        sup.note(self._evt())
        summary = sup.finish()
        self.assertEqual(summary["would_steer"], 1)
        self.assertEqual(summary["steers"], [],
                         "shadow mode is the false-steer dataset, not a delivery path")
        self.assertFalse(summary["verdicts"][0]["delivered"])

    def test_a_steer_never_kills_the_attempt(self):
        abort, ch = supervisor.Abort(), supervisor.Steer(budget=1)
        sup = self._sup(abort=abort, steer=ch)
        sup.note(self._evt())
        self.assertFalse(abort.is_set(),
                         "steering is the alternative to killing, never both")

    def test_a_zero_budget_is_indistinguishable_from_steering_off(self):
        # Not "offer it and refuse to deliver": with nothing left to deliver the option is
        # withdrawn up front, so the judge spends its verdict on CONTINUE/RETRY — the choices
        # that can still be acted on — instead of voting for a no-op it is never told about.
        ch = supervisor.Steer(budget=0)
        sup = self._sup(steer=ch)
        self.assertNotIn("STEER", sup._prompt("transcript"))
        sup.note(self._evt())
        summary = sup.finish()
        self.assertEqual(summary["would_steer"], 0)
        self.assertEqual(summary["verdicts"][0]["verdict"], "continue",
                         "an unoffered STEER reply is not an intervention")

    def test_a_delivered_steer_is_visible_in_the_compacted_transcript(self):
        # server._transcript_events compacts through this same function, so without a branch here
        # the debug drawer is the one place a reader cannot see that the task was amended.
        line = supervisor.compact_event({"type": "otto-steer", "text": "look at the EU alert"})
        self.assertIn("look at the EU alert", line)
        self.assertIn("correction", line)

    def test_earlier_steers_are_replayed_to_a_later_checkpoint(self):
        # Same reason the RETRY history is: each checkpoint sees only a bounded TAIL of the
        # transcript, so without this a later one re-diagnoses a problem it already corrected.
        config.SUPERVISOR_MAX_CHECKS = 2
        ch = supervisor.Steer(budget=2)
        sup = self._sup(steer=ch)
        sup.note(self._evt())
        self.now = 1
        sup.note(self._evt())
        self.assertIn("STEER — read the EU dashboard", self.prompts[-1])


class VerdictModelOnTheTrailTests(unittest.TestCase):
    """WHICH judge reached a verdict, recorded on the audit row.

    The trail already carried `verdict_source` — judge / supervisor / harness — but not the model
    that WAS the judge. Measured over 2026-07-06..2026-08-25, 197 real judge critiques were
    unattributable for exactly this reason: a run that failed verification and a run whose JUDGE
    was wrong leave identical rows, so `scorecard`'s `false_fails` (the signal that points at a
    bad verify prompt rather than a bad capability) cannot be split by judge model. It costs one
    string per row and is the only way to tell the two apart after the fact."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="otto-vmodel-")
        self._db, engine._DB = engine._DB, os.path.join(self._tmp, "otto.db")
        self._last = gateway.last
        self.cap = registry.Capability("agent", "sre-qa", "tests things")
        self.cap.risk = "read"

    def tearDown(self):
        engine._DB = self._db
        gateway.last = self._last
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _rows(self):
        return list(engine.iter_audit_entries())

    def test_a_judged_attempt_records_the_model_that_judged_it(self):
        engine.record_attempt("w-vm1", "do it", self.cap, "done", 0.1, 1,
                              {"passed": False, "source": "judge", "critique": "no",
                               "model": "claude-sonnet-5"})
        row = self._rows()[-1]
        self.assertEqual(row["verdict_model"], "claude-sonnet-5")
        self.assertEqual(row["verdict_source"], "judge")
        self.assertIs(row["verified"], False)

    def test_the_judge_model_is_separate_from_the_model_that_RAN_the_attempt(self):
        # The whole point: `model` is the executor, `verdict_model` the judge. A local execution
        # judged by a Claude tier is the common shape, and collapsing them loses the comparison.
        engine.record_attempt("w-vm2", "do it", self.cap, "done", 0.1, 1,
                              {"passed": True, "source": "judge", "model": "claude-sonnet-5"},
                              model="qwen38-27b", backend="local")
        row = self._rows()[-1]
        self.assertEqual(row["model"], "qwen38-27b")
        self.assertEqual(row["verdict_model"], "claude-sonnet-5")

    def test_an_unjudged_attempt_carries_no_judge_model(self):
        # A supervisor kill and a harness death are not judgements — neither has a judge, so
        # neither may claim one, or the field stops meaning "the model that judged this".
        engine.record_attempt("w-vm3", "do it", self.cap, "(timed out)", 0, 1,
                              {"passed": False, "source": "harness", "critique": "died"})
        self.assertNotIn("verdict_model", self._rows()[-1])
        engine.record_attempt("w-vm4", "do it", self.cap, "x", 0, 1, None)
        self.assertNotIn("verdict_model", self._rows()[-1])

    def test_verify_stamps_the_tier_that_actually_answered(self):
        # gateway.last("verify") reflects the call the verdict came from, INCLUDING a fallback
        # ("qwen → claude"), which is precisely the case worth being able to see afterwards.
        gateway.last = lambda task: ({"model": "qwen3.6 \u2192 claude (fallback)"}
                                     if task == "verify" else None)
        confirm = judging.confirm_adverse
        judging.confirm_adverse = lambda *a, **k: {"passed": False, "critique": "nope"}
        try:
            v = judging.verify("do it", self.cap, "some output")
        finally:
            judging.confirm_adverse = confirm
        self.assertEqual(v["source"], "judge")
        self.assertEqual(v["model"], "qwen3.6 \u2192 claude (fallback)")


class ModelIdNamespaceTests(unittest.TestCase):
    """`model` and `verdict_model` must name the model in ONE namespace.

    A pool entry carries two names: `name`, the operator's freely-editable LABEL, and `model`,
    the id the server serves. Every Claude path recorded the id (`exec_model_id` returns
    `m["model"]`) and every local path plus `gateway.last()` recorded the LABEL (`m["name"]`), so
    the trail held both. Measured on the live trail before the fix: 43 of 58 attributed verdicts
    said `claude-sonnet` while all 297 execution rows for that same model said `claude-sonnet-5`
    — so `verdict_model`, whose entire purpose is letting `scorecard` tell a bad judge from a bad
    capability, could not be joined to the executor column at all."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="otto-mid-")
        self._db, engine._DB = engine._DB, os.path.join(self._tmp, "otto.db")
        self._path, gateway._PATH = gateway._PATH, os.path.join(self._tmp, "models.json")
        gateway.save({"pool": [{"name": "claude-sonnet", "provider": "claude",
                                "model": "claude-sonnet-5"},
                               {"name": "Deepseek Flash", "provider": "openai",
                                "model": "deepseek-v4-flash", "endpoint": "ep"}],
                      "assign": {}, "endpoints": [{"name": "ep", "base_url": "http://x/v1"}]})
        self.cap = registry.Capability("agent", "sre-qa", "tests things")
        self.cap.risk = "read"

    def tearDown(self):
        engine._DB, gateway._PATH = self._db, self._path
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_a_label_resolves_to_the_id_the_server_serves(self):
        self.assertEqual(gateway.model_id("claude-sonnet"), "claude-sonnet-5")
        self.assertEqual(gateway.model_id("Deepseek Flash"), "deepseek-v4-flash")

    def test_an_id_and_an_unknown_label_pass_through_unchanged(self):
        # Fails OPEN. A retired entry's label can no longer be resolved from the pool, and
        # returning None (or a guess) there would erase or fabricate what actually ran — in an
        # audit trail that is immutable by design.
        self.assertEqual(gateway.model_id("claude-sonnet-5"), "claude-sonnet-5")
        self.assertEqual(gateway.model_id("DeepSeek (Tyler)"), "DeepSeek (Tyler)")
        self.assertIsNone(gateway.model_id(None))

    def test_the_judge_and_the_executor_on_one_model_record_ONE_string(self):
        # The invariant the whole change exists for. The executor arrives as an id (Claude
        # dispatch) and the judge as a label (gateway.last) — the same model, two spellings, so
        # any group-by splits it in two.
        engine.record_attempt("w-mid1", "do it", self.cap, "done", 0.1, 1,
                              {"passed": False, "source": "judge", "critique": "no",
                               "model": "claude-sonnet"},
                              model="claude-sonnet-5")
        row = list(engine.iter_audit_entries())[-1]
        self.assertEqual(row["verdict_model"], row["model"])
        self.assertEqual(row["model"], "claude-sonnet-5")

    def test_the_label_is_kept_beside_the_id_when_it_differed(self):
        # Collapsing two labels onto one id is right for model QUALITY but loses what the
        # operator configured — which is the actionable half when an endpoint is the problem.
        engine.record_attempt("w-mid2", "do it", self.cap, "done", 0, 1,
                              {"passed": True, "source": "judge"},
                              model="Deepseek Flash", backend="local")
        row = list(engine.iter_audit_entries())[-1]
        self.assertEqual(row["model"], "deepseek-v4-flash")
        self.assertEqual(row["model_entry"], "Deepseek Flash")

    def test_a_row_whose_model_was_already_canonical_gains_no_label(self):
        engine.record_attempt("w-mid3", "do it", self.cap, "done", 0, 1, None,
                              model="claude-sonnet-5")
        self.assertNotIn("model_entry", list(engine.iter_audit_entries())[-1])


class WorkflowComplexityTests(unittest.TestCase):
    """`_run_impl` is the most expensive function in the repo to let sprawl: it is the single
    convergence point of all five ingresses AND deterministic replay code, so a mid-run edit
    can fail a workflow that is already in flight. It reached 845 lines / 137 branches against
    a median of 3 branches for its own file — 45x — before the phase split.

    `ClaudeMdBudgetTests` ratchets doc bytes and `RuleEnforcementTests` ratchets doc
    enforcement; this ratchets the shape of the code those docs describe. Both numbers are
    ceilings with no headroom: they may only ever be driven DOWN, and lowering one is an
    explicit constant edit that shows up in the diff.

    Extraction here must be PURE — the sequence of activity commands a run issues is its replay
    history, so reordering, adding or dropping one is not a refactor. `_route_or_resume`,
    `_plan_and_gate` and `_finalize_pr` were verified command-for-command against the pre-split
    source before landing."""

    MAX_RUN_IMPL_BRANCHES = 87    # was 137 before the phase split. DOWN only.
    MAX_RUN_IMPL_LINES = 514      # was 845. DOWN only.
    MAX_METHOD_BRANCHES = 87      # no OttoWorkflow method may exceed _run_impl itself

    _BRANCH = (ast.If, ast.For, ast.While, ast.Try, ast.ExceptHandler, ast.With,
               ast.BoolOp, ast.IfExp, ast.comprehension, ast.Assert, ast.Match)

    # OttoWorkflow is one class at runtime and four files on disk (issue #58): the mixins are
    # its methods, so a hotspot that moved into one has to keep counting against this ceiling —
    # otherwise the ratchet is escapable by extraction, which is the opposite of its purpose.
    _WF_CLASSES = ("OttoWorkflow", "RepoFlowMixin", "PostPrMixin", "SwarmMixin")

    def _methods(self):
        tree = ast.parse(workflow_src())
        out = {}
        for cls in [n for n in ast.walk(tree)
                    if isinstance(n, ast.ClassDef) and n.name in self._WF_CLASSES]:
            for m in cls.body:
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    branches = sum(1 for n in ast.walk(m) if isinstance(n, self._BRANCH))
                    out[m.name] = (branches, m.end_lineno - m.lineno + 1)
        return out

    def test_run_impl_stays_within_its_ceiling(self):
        branches, lines = self._methods()["_run_impl"]
        self.assertLessEqual(branches, self.MAX_RUN_IMPL_BRANCHES,
                             "_run_impl grew branches - extract a phase, don't raise this")
        self.assertLessEqual(lines, self.MAX_RUN_IMPL_LINES,
                             "_run_impl grew lines - extract a phase, don't raise this")

    def test_no_workflow_method_out_grows_run_impl(self):
        over = {n: b for n, (b, _l) in self._methods().items()
                if b > self.MAX_METHOD_BRANCHES}
        self.assertEqual({}, over, "a new hotspot formed in OttoWorkflow")

    def test_every_extracted_phase_returns_only_bound_names(self):
        """The split's one real hazard, and the one that bit: inline, `subtask` was left unbound
        on the resume path and simply never read (that path returns first). Lifting the block
        into a method made the return tuple read it on EVERY path - UnboundLocalError, which
        surfaced as the Temporal test worker retrying forever rather than as a failure."""
        tree = ast.parse(workflow_src())
        cls = next(n for n in ast.walk(tree)
                   if isinstance(n, ast.ClassDef) and n.name == "OttoWorkflow")

        def targets(st):
            """Every Name bound by one statement, including tuple/list unpacking."""
            tgts = st.targets if isinstance(st, ast.Assign) else (
                [st.target] if getattr(st, "target", None) is not None else [])
            return {n.id for t in tgts for n in ast.walk(t)
                    if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}

        def binds(body, name):
            for st in body:
                if isinstance(st, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and \
                        name in targets(st):
                    return True
                if isinstance(st, ast.If) and st.orelse:
                    if binds(st.body, name) and binds(st.orelse, name):
                        return True
                if isinstance(st, ast.Try) and binds(st.body, name) and all(
                        binds(h.body, name) for h in st.handlers):
                    return True
            return False

        unbound = []
        for m in cls.body:
            if not isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            rets = [s for s in m.body if isinstance(s, ast.Return) and s.value is not None]
            if not rets:
                continue
            val = rets[-1].value
            elts = val.elts if isinstance(val, ast.Tuple) else [val]
            args = {a.arg for a in m.args.args}
            for e in elts:
                if isinstance(e, ast.Name) and e.id not in args and not binds(m.body, e.id):
                    unbound.append(f"{m.name} returns `{e.id}`")
        self.assertEqual([], unbound)


@unittest.skipUnless(_HAS_TEMPORAL, "the heartbeat seam lives on the Temporal layer")
def _until(pred, timeout=10, tick=0.01):
    """Block until `pred()` holds, or the deadline. Returns the final verdict.

    A heartbeat test must wait for BEATS, never for a wall-clock window. A fixed sleep turns
    "does this beat?" into "does this machine schedule a starved helper thread promptly?", and
    a loaded CI runner answers no: macOS delivered 4 beats where a 0.15s sleep at a 0.01s
    interval expects 15, failing a working implementation. The deadline exists only so a
    genuinely dead heartbeat fails in seconds instead of hanging the suite."""
    end = time.monotonic() + timeout
    while not pred() and time.monotonic() < end:
        time.sleep(tick)
    return pred()


class ExecutionHeartbeatTests(unittest.TestCase):
    """Long execution activities beat on a timer so Temporal learns a WORKER died within
    `_HEARTBEAT` instead of at `start_to_close_timeout`. That is the whole reason the ceiling
    is raisable: it used to double as the stall a worker restart cost, pinning every execution
    to 20 minutes while seven attempts across haiku, sonnet and opus died mid-task on the
    1100s watchdog under it."""

    def _src(self, name):
        with open(os.path.join(os.path.dirname(__file__), name), encoding="utf-8") as f:
            return f.read()

    def test_heartbeating_beats_from_its_own_thread_while_the_work_blocks(self):
        # The beat runs in a bare thread, which does NOT inherit contextvars — and temporalio
        # keeps the activity context in one, so a naive thread makes activity.heartbeat() raise
        # "not in an activity" and nothing ever beats. copy_context() is the fix; this proves it
        # by driving the real helper with the real contextvar seam.
        import contextvars
        from temporalio import activity as tact
        beats = []
        real_in, real_hb = tact.in_activity, tact.heartbeat
        marker = contextvars.ContextVar("otto-test-activity")

        def fake_hb(*details):
            # Resolving the contextvar is the actual assertion: it only succeeds if the beat
            # thread ran inside the copied activity context.
            beats.append((marker.get(), details))
        tact.in_activity, tact.heartbeat = (lambda: True), fake_hb
        self.addCleanup(lambda: setattr(tact, "heartbeat", real_hb))
        self.addCleanup(lambda: setattr(tact, "in_activity", real_in))
        try:
            marker.set("in-activity")
            with activities._heartbeating("run", every_s=0.01):
                _until(lambda: len(beats) >= 3)
        finally:
            pass
        self.assertGreaterEqual(len(beats), 3, f"a 0.01s beat produced none in 10s: {beats}")
        self.assertTrue(all(b[0] == "in-activity" for b in beats),
                        "a beat ran outside the activity context — contextvars were not copied")
        self.assertEqual(beats[0][1][0], "run")               # labelled, so the UI names it
        # And it STOPS DEAD at the boundary: a beat outliving its activity heartbeats a slot
        # that is doing nothing. `stop.set()` alone does not give this — a beat already inside
        # `activity.heartbeat` still lands, which a macOS CI runner hit every run — so the
        # context manager joins the thread and the count is frozen the instant it returns.
        n = len(beats)
        time.sleep(0.08)
        self.assertEqual(len(beats), n, "the beat thread outlived the context manager")

    def test_a_failing_beat_never_stops_the_beating(self):
        # `return` here would be the worst kind of bug this change can introduce: one transient
        # miss stops the heartbeats, and heartbeat_timeout then kills a perfectly healthy
        # attempt three minutes later. A miss must be survivable.
        from temporalio import activity as tact
        calls = []
        real_in, real_hb = tact.in_activity, tact.heartbeat

        def flaky(*details):
            calls.append(1)
            if len(calls) <= 2:
                raise RuntimeError("transient heartbeat failure")
        tact.in_activity, tact.heartbeat = (lambda: True), flaky
        self.addCleanup(lambda: setattr(tact, "heartbeat", real_hb))
        self.addCleanup(lambda: setattr(tact, "in_activity", real_in))
        with activities._heartbeating("run", every_s=0.01):
            _until(lambda: len(calls) > 4)
        self.assertGreater(len(calls), 4, f"beating stopped after the failures: {len(calls)}")

    def test_heartbeating_outside_an_activity_is_a_no_op(self):
        # Every activity is also called directly by tests and the web path; the helper must not
        # need a Temporal context to exist.
        with activities._heartbeating("run", every_s=0.01):
            time.sleep(0.03)

    def test_every_long_execution_activity_declares_a_heartbeat_timeout(self):
        # The bug class is a new long activity (or a new call site of an existing one) added
        # without one: it works, and only a worker death months later shows that the run stalled
        # for the whole ceiling. Parsed, not grepped, so a timeout in a comment can't satisfy it.
        import ast
        tree = ast.parse(workflow_src())
        missing = []
        for n in ast.walk(tree):
            if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr == "execute_activity"):
                continue
            kw = {k.arg: k.value for k in n.keywords}
            sto = kw.get("start_to_close_timeout")
            long_ = (isinstance(sto, ast.Name) and sto.id == "_EXEC_CEILING") or (
                isinstance(sto, ast.Call) and any(
                    k.arg == "minutes" and isinstance(k.value, ast.Constant)
                    and k.value.value >= 10 for k in sto.keywords))
            if long_ and "heartbeat_timeout" not in kw:
                missing.append(n.lineno)
        self.assertEqual(missing, [],
                         f"execute_activity at workflows.py:{missing} runs for >=10min with no "
                         "heartbeat_timeout — a dead worker stalls that run for the whole ceiling")

    def test_every_activity_promised_a_heartbeat_actually_beats(self):
        # The DANGEROUS inverse of the test above, and the reason both exist. Declaring
        # heartbeat_timeout on an activity that never beats does not stall a run — it kills a
        # healthy one after 3 minutes, which is far worse than the 20min stall this change set
        # out to fix. The decorator is what makes the promise true.
        import ast
        wf = ast.parse(workflow_src())
        promised = set()
        for n in ast.walk(wf):
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr == "execute_activity" and n.args
                    and isinstance(n.args[0], ast.Name)
                    and any(k.arg == "heartbeat_timeout" for k in n.keywords)):
                promised.add(n.args[0].id)
        self.assertTrue(promised, "no heartbeat_timeout call sites found — re-point this test")
        beating = set()
        for n in ast.walk(ast.parse(self._src("activities.py"))):
            if not isinstance(n, ast.FunctionDef):
                continue
            for d in n.decorator_list:
                f = d.func if isinstance(d, ast.Call) else d
                if isinstance(f, ast.Name) and f.id == "_heartbeats":
                    beating.add(n.name)
        self.assertEqual(promised - beating, set(),
                         "these activities are given a heartbeat_timeout but never beat — "
                         "Temporal will kill them mid-work")

    def test_the_exec_watchdog_stays_under_the_activity_ceiling(self):
        # Two numbers in two files that must move together: the in-process watchdog has to fire
        # FIRST, or `claude -p` is killed by Temporal with no result, no audit row and no
        # critique for the ladder to retry on.
        ceiling = workflows._EXEC_CEILING.total_seconds()
        self.assertLess(config.EXEC_TIMEOUT_S, ceiling,
                        "EXEC_TIMEOUT_S must fire before Temporal kills the activity")
        self.assertGreaterEqual(ceiling - config.EXEC_TIMEOUT_S, 60,
                                "under a minute of headroom for activity overhead")
        # LOCAL_RUN_TIMEOUT_S defaults to EXEC_TIMEOUT_S, so it inherits the same relationship.
        self.assertLess(config.LOCAL_RUN_TIMEOUT_S, ceiling)
        # And the beat has to be comfortably inside the window it feeds.
        self.assertLess(config.HEARTBEAT_EVERY_S * 3, workflows._HEARTBEAT.total_seconds())

    # Which activity runs under which ceiling, and the inner clock each one must outlive. An
    # activity killed by Temporal before its own watchdog fires loses the work that already
    # happened: no result, no audit row, and (on _RETRY_EXEC) the whole run filed workflow_error.
    _CEILINGS = {
        "run_capability": "_EXEC_CEILING",
        "qa_capability": "_EXEC_CEILING",
        "review_capability": "_EXEC_CEILING",
        "execute_plan": None,             # a whole multi-step plan, its own 90min ceiling
        "plan_capability": "_PLAN_CEILING",
        "verify_capability": "_JUDGE_CEILING",
        "judge_qa": "_JUDGE_CEILING",
        "judge_review": "_JUDGE_CEILING",
    }

    def _ceiling_sites(self):
        """{activity name: [ceiling expression source, ...]} across workflows.py."""
        import ast
        src = workflow_src()
        tree = ast.parse(src)
        out = {}
        for n in ast.walk(tree):
            if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr == "execute_activity" and n.args
                    and isinstance(n.args[0], ast.Name)):
                continue
            t = {k.arg: k.value for k in n.keywords}.get("start_to_close_timeout")
            if t is not None:
                out.setdefault(n.args[0].id, []).append(ast.get_source_segment(src, t))
        return out

    def test_every_judge_and_exec_activity_uses_its_named_ceiling(self):
        # Issue #34/#35: three exec-class activities and all three judges carried a literal
        # `timedelta(...)` at the call site, each one tighter than the clock it wrapped —
        # qa/review at 30min around a 38min EXEC_TIMEOUT_S, the judges at 180s around three
        # confirmation samples. A literal at the call site is invisible to the tests below.
        sites = self._ceiling_sites()
        bad = []
        for name, want in self._CEILINGS.items():
            if want is None:
                continue
            for expr in sites.get(name, []):
                if expr != want:
                    bad.append(f"{name}: {expr} (want {want})")
        self.assertEqual(bad, [], f"activities not on their named ceiling: {bad}")

    def test_the_judge_ceiling_covers_every_confirmation_sample(self):
        # `confirm_adverse` re-samples an adverse verdict judge_confirmations times, each call
        # bounded by LOCAL_TIMEOUT_S + CLAUDE_TIER_TIMEOUT_S, and `verify` derives the repo
        # conventions digest on a cache miss. The ceiling has to cover all of it, or the judge
        # is killed after the attempt it was judging already ran.
        # A read run's tool judge costs JUDGE_TOOL_TIMEOUT_S per backend; once it fails, the
        # first sample also pays the text judge and the rest go text-only (sticky).
        text = config.LOCAL_TIMEOUT_S + config.CLAUDE_TIER_TIMEOUT_S
        tools = 2 * config.JUDGE_TOOL_TIMEOUT_S
        worst = tools + text + (config.JUDGE_CONFIRMATIONS - 1) * max(text, tools)
        ceiling = workflows._JUDGE_CEILING.total_seconds()
        self.assertGreaterEqual(
            ceiling, worst,
            f"_JUDGE_CEILING ({ceiling}s) is under the worst-case confirmation chain ({worst}s) "
            f"— raise it, or lower judge_confirmations / the tier timeouts")
        self.assertGreaterEqual(ceiling - worst, 60,
                                "no budget left for the conventions digest derivation")

    def test_the_plan_ceiling_covers_a_walled_local_preview(self):
        # A LOCAL preview that walls late re-previews on Claude inside the SAME activity, then
        # critiques the result: 900 + 900 + a tier call. 17 minutes covered one pass.
        ceiling = workflows._PLAN_CEILING.total_seconds()
        worst = 2 * config.PLAN_TIMEOUT_S + config.CLAUDE_TIER_TIMEOUT_S
        self.assertGreaterEqual(
            ceiling, worst,
            f"_PLAN_CEILING ({ceiling}s) is under a walled local preview's worst case ({worst}s)")

    def test_no_execution_activity_can_be_replayed_for_duplicate_spend(self):
        # _RETRY_EXEC (max_attempts=1) exists precisely so a lost activity is never silently
        # re-run: duplicate subscription spend, duplicate side effects, no audit row. The resume
        # branch was on _RETRY (max 3) — and unlike the fresh path it has no verify ladder that
        # would notice the duplicate.
        import ast
        tree = ast.parse(workflow_src())
        EXEC = {"run_capability", "qa_capability", "review_capability", "execute_plan",
                "plan_capability"}
        bad = []
        for n in ast.walk(tree):
            if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr == "execute_activity" and n.args
                    and isinstance(n.args[0], ast.Name) and n.args[0].id in EXEC):
                continue
            rp = {k.arg: k.value for k in n.keywords}.get("retry_policy")
            if not (isinstance(rp, ast.Name) and rp.id == "_RETRY_EXEC"):
                bad.append((n.args[0].id, n.lineno))
        self.assertEqual(bad, [], f"execution activities not on _RETRY_EXEC: {bad}")


class WorkflowDeterminismGuardTests(unittest.TestCase):
    """Workflow code is passed through the sandbox (`worker.workflow_runner`), so nothing at
    runtime rejects a clock, RNG or env read in it any more; this does, statically."""

    # Imported at all is the violation: banning the IMPORT closes every alias and `from` form.
    _BANNED_MODULES = {"time", "random", "uuid", "os", "secrets", "pathlib", "io"}
    _DATETIME_OK = {"timedelta"}
    # Reached as attributes of modules workflow code legitimately imports.
    _BANNED_ATTRS = {"asyncio": {"wait", "as_completed"}, "datetime": {"now", "utcnow", "today"}}

    def _hits(self, src):
        hits = []
        for n in ast.walk(ast.parse(src)):
            if isinstance(n, ast.Import):
                hits += [f"import {a.name}" for a in n.names
                         if a.name.split(".")[0] in self._BANNED_MODULES | {"datetime"}]
            elif isinstance(n, ast.ImportFrom) and n.module:
                root = n.module.split(".")[0]
                if root in self._BANNED_MODULES:
                    hits.append(f"from {n.module}")
                elif root == "datetime":
                    hits += [f"from datetime import {a.name}" for a in n.names
                             if a.name not in self._DATETIME_OK]
            elif isinstance(n, ast.Attribute):
                v = n.value                             # `datetime.datetime.now` -> datetime
                base = v.id if isinstance(v, ast.Name) else (
                    "datetime" if isinstance(v, ast.Attribute) and v.attr == "datetime"
                    and isinstance(v.value, ast.Name) and v.value.id == "datetime" else None)
                if n.attr in self._BANNED_ATTRS.get(base, ()):
                    hits.append(f"{base}.{n.attr}")
            elif isinstance(n, ast.Call) and getattr(n.func, "id", None) == "open":
                hits.append("open")
        return hits

    def test_workflow_code_reads_no_clock_rng_or_env(self):
        self.assertEqual(self._hits(workflow_src()), [],
                         "use workflow.now()/random()/uuid4(), workflow.wait, or an activity")

    def test_the_guard_catches_what_it_names(self):
        bad = ("import asyncio, time as _t\n"
               "from datetime import datetime as dt, timedelta\n"
               "from random import choice\n"
               "async def f(self):\n"
               "    await asyncio.wait([]); open('x')\n"
               "    return dt.now(), self.random.x, d.date.today(), workflow.now()\n")
        self.assertEqual(sorted(self._hits(bad)),
                         ["asyncio.wait", "from datetime import datetime", "from random",
                          "import time", "open"])


class PipelineSourceReaderTests(unittest.TestCase):
    """`OttoWorkflow` is one class at runtime and four files on disk (issue #58), and ~40 guards
    across this suite read the pipeline by GREPPING or `ast.parse`-ing its source.

    Pointed at `workflows.py` alone, every one of them silently stops covering whatever moved
    into a mixin and keeps passing — the tautological-guard failure mode, at suite scale, and the
    same reason the UI guards all read `ui_src()` instead of `index.html`. So: nothing reads
    `workflows.py` directly except `workflow_src()` itself."""

    ROOT = os.path.dirname(os.path.abspath(__file__))

    def test_no_test_reads_workflows_py_directly(self):
        offenders = []
        for name in sorted(glob.glob(os.path.join(self.ROOT, "test_*.py"))):
            with open(name, encoding="utf-8") as fh:
                src = fh.read()
            tree = ast.parse(src)
            for call in ast.walk(tree):
                if not (isinstance(call, ast.Call) and call.args
                        and (getattr(call.func, "id", None) == "open"
                             or getattr(call.func, "attr", None) in ("read_text", "_src", "_read"))):
                    continue
                arg = ast.get_source_segment(src, call.args[0]) or ""
                if "workflows.py" in arg:
                    offenders.append("%s:%d" % (os.path.basename(name), call.lineno))
        self.assertEqual(offenders, [],
                         "these read workflows.py directly and so miss the mixins; use "
                         "test_support.workflow_src()")

    def test_workflow_src_holds_every_module_the_class_is_built_from(self):
        """If it drifted from what `OttoWorkflow` actually inherits, the guards above would be
        reading a document that is not the pipeline."""
        import workflows
        src = workflow_src()
        bases = [b.__module__ for b in workflows.OttoWorkflow.__mro__[1:] if b is not object]
        self.assertTrue(bases, "OttoWorkflow has no mixins — re-point this test")
        for mod in bases:
            self.assertIn(f"{mod}.py", test_support._WF_MODULES,
                          f"{mod} is mixed into OttoWorkflow but workflow_src() cannot see it")
        # and the concatenation must still be one parseable module, or every ast walker breaks
        ast.parse(src)
        for probe in ("async def _run_impl", "async def _run_fix_loop", "async def _finalize_pr",
                      "async def _run_swarm", "_EXEC_CEILING = timedelta"):
            self.assertIn(probe, src, f"workflow_src() lost {probe!r}")


class DiscussionTurnNarrowingTests(unittest.TestCase):
    """`activities.run_capability` re-resolves the cap by NAME, so the workflow's per-turn risk has
    to travel in the payload. Two things about that channel are load-bearing on their own:

    it must only ever NARROW (a payload cannot widen a read cap into a write one, or the approval
    gate is bypassable by anything that reaches this dict), and it must COPY the capability —
    `_capabilities()` memoizes ONE list for the worker's whole lifetime, so mutating the shared
    object in place would silently re-risk that capability for every later run on that worker,
    long after the discussion turn ended."""

    def setUp(self):
        import activities
        self.activities = activities
        self.write_cap = registry.Capability("agent", "sre-minion", "implements a ticket")
        self.write_cap.risk = "write"
        self.read_cap = registry.Capability("skill", "demo-read", "answers questions")
        self.read_cap.risk = "read"
        self._orig_caps = activities._caps
        activities._caps = [self.write_cap, self.read_cap]
        self.seen = []
        self._orig_attempt = engine.run_attempt
        engine.run_attempt = lambda request, cap, **k: (
            self.seen.append((cap, cap.risk, k.get("discussion"))) or
            {"workflow": "wf-x", "result": "r", "cost": 0.0, "attempt": 1})

    def tearDown(self):
        self.activities._caps = self._orig_caps
        engine.run_attempt = self._orig_attempt

    def _run(self, name, **extra):
        self.activities.run_capability({"request": "q", "name": name, **extra})
        return self.seen[-1]

    def test_a_read_payload_narrows_a_write_cap_and_flags_the_turn(self):
        cap, risk, discussion = self._run("sre-minion", risk="read")
        self.assertEqual(risk, "read")
        self.assertTrue(discussion, "the executor was never told this turn is a conversation")

    def test_it_never_widens_a_read_cap(self):
        # The gate hangs off cap.risk. If a payload could raise read->write it would also be able
        # to lower it back somewhere else; the only safe direction is down.
        _, risk, discussion = self._run("demo-read", risk="write")
        self.assertEqual(risk, "read")
        self.assertFalse(discussion)

    def test_the_narrowed_cap_is_a_copy_not_the_cached_one(self):
        cap, _, _ = self._run("sre-minion", risk="read")
        self.assertIsNot(cap, self.write_cap)
        self.assertEqual(self.write_cap.risk, "write",
                         "a discussion turn permanently de-risked the cached capability")
        # And the very next run on this worker is unaffected.
        _, risk, _ = self._run("sre-minion")
        self.assertEqual(risk, "write")

    def test_no_risk_key_changes_nothing(self):
        _, risk, discussion = self._run("sre-minion")
        self.assertEqual(risk, "write")
        self.assertFalse(discussion)


class PlanVisibilityTests(unittest.TestCase):
    """The plan preview is a full agentic `claude -p` pass that recorded nothing: no transcript,
    so the board's model chip (which resolves the model BY reading one) stayed blank for up to
    15 minutes, reading as "nothing is running", and its tool calls were unreviewable."""

    def test_the_preview_has_its_own_transcript_name(self):
        p = claude_cli.plan_transcript_path("web-1")
        self.assertTrue(p.endswith("web-1-plan.jsonl"))
        # Never `-aN`: nothing that enumerates execution attempts may mistake it for one.
        self.assertNotIn("-a", os.path.basename(p).replace("-plan.jsonl", ""))

    def test_plan_preview_passes_that_transcript(self):
        src = open("plans.py").read()
        self.assertIn("claude_cli.plan_transcript_path(wid) if wid else None", src)

    def test_the_board_chip_falls_back_to_the_plan_transcript(self):
        d = tempfile.mkdtemp(prefix="otto-planchip-")
        orig = claude_cli.TRANSCRIPTS
        claude_cli.TRANSCRIPTS = d
        try:
            wid = "web-chip"
            with open(claude_cli.plan_transcript_path(wid), "w") as f:
                f.write(json.dumps({"type": "otto-meta", "model": "claude-opus-4-8"}) + "\n")
            self.assertEqual(server._run_model(wid)[0], "claude-opus-4-8")
            # An EXECUTION transcript must win once one exists — the chip tracks the newest attempt.
            with open(claude_cli.transcript_path(wid, 1), "w") as f:
                f.write(json.dumps({"type": "otto-meta", "model": "deepseek-v4-flash",
                                    "runtime": "local"}) + "\n")
            self.assertEqual(server._run_model(wid)[0], "deepseek-v4-flash")
        finally:
            claude_cli.TRANSCRIPTS = orig
            shutil.rmtree(d, ignore_errors=True)

    def test_the_chat_tails_the_preview_too_not_only_an_attempt(self):
        """Issue #127: the board's chip was fixed off the preview transcript and the CHAT was
        left blind — it polled /api/progress only under `runActive && state==="running"`, and
        the preview phase has no attempt, so a 900s Opus pass showed a bare "Working…".

        The phase flag must be DERIVED from the workflow's own PLAN timings, never latched: a
        stored boolean stays true after PLAN finishes and paints the preview's dead transcript
        over a live attempt. And the plan branch must be the one that paints PLAN — writing
        RUN off a "Planning" part would report a run as executing before it was approved."""
        ui = ui_src()
        poll = ui[ui.index("/api/progress?id="):]
        self.assertIn("(runActive || planActive)", ui)
        # derived per poll from st.times, not a flag something sets once
        self.assertIn("const planActive", ui)
        self.assertIsNone(re.search(r"planActive\s*=\s*true", ui))
        self.assertIn("times.PLAN.dur==null", ui)
        # the preview's part paints PLAN; only a real attempt paints RUN
        self.assertLess(poll.index("pg.part===PLAN_PART"), poll.index('setNode("RUN","active"'))
        plan_branch = poll[poll.index("pg.part===PLAN_PART"):poll.index('setNode("RUN","active"')]
        self.assertIn('setNode("PLAN","active"', plan_branch)
        self.assertIn("pg.idle_s>120", plan_branch)   # flagged sooner than an attempt's 180s
        # BOTH branches test the part, or the window between approval and the attempt's sink
        # opening (see the server-side test) paints the preview's stale file as a stalled RUN.
        self.assertIn("pg.found && runActive && pg.part!==PLAN_PART", ui)
        # the count is HELD, not written straight into a node repainted 4x more often than polled
        self.assertIn("let planDetail=", ui)
        self.assertIn('setNode("PLAN","active",planDetail', ui)
        # the server has to label it, or the client is inferring a phase the workflow calls
        # "running" — and the two spellings of the label have to be the same string.
        self.assertIn('_PROGRESS_PART_PLAN = "Planning"', server_src())
        self.assertIn('const PLAN_PART="Planning"', ui)

    def test_a_transcript_without_kind_still_reads_as_local(self):
        """The chip's second return value used to be the `runtime == "local"` boolean. Every
        transcript written before the meta line carried `kind` must keep the label it had —
        `local` is the only non-Claude backend those runs could have used — so the rename
        cannot turn a historical card into an unlabelled one."""
        d = tempfile.mkdtemp(prefix="otto-kindcompat-")
        orig = claude_cli.TRANSCRIPTS
        claude_cli.TRANSCRIPTS = d
        try:
            wid = "web-kindcompat"
            with open(claude_cli.transcript_path(wid, 1), "w") as f:
                f.write(json.dumps({"type": "otto-meta", "model": "qwen3-coder-30b",
                                    "runtime": "local"}) + "\n")
            self.assertEqual(server._run_model(wid)[1], "local")
            # A Claude transcript has neither field: kind stays None, i.e. "no prefix".
            with open(claude_cli.transcript_path("web-nokind", 1), "w") as f:
                f.write(json.dumps({"type": "otto-meta", "model": "claude-opus-4-8"}) + "\n")
            self.assertIsNone(server._run_model("web-nokind")[1])
        finally:
            claude_cli.TRANSCRIPTS = orig
            shutil.rmtree(d, ignore_errors=True)

    def test_a_hosted_endpoint_is_reported_as_hosted_not_local(self):
        """Otto's own runtime dispatches a vendor API exactly like a model on this box, so the
        meta line's `runtime: local` says nothing about what answered. The chip read only that
        and prefixed every hosted frontier model "local ·"; the stored `kind` is the fact."""
        d = tempfile.mkdtemp(prefix="otto-kindhosted-")
        orig = claude_cli.TRANSCRIPTS
        claude_cli.TRANSCRIPTS = d
        try:
            wid = "web-hosted"
            with open(claude_cli.transcript_path(wid, 1), "w") as f:
                f.write(json.dumps({"type": "otto-meta", "model": "gpt-6-astra",
                                    "runtime": "local", "kind": "hosted"}) + "\n")
            self.assertEqual(server._run_model(wid)[1], "hosted")
        finally:
            claude_cli.TRANSCRIPTS = orig
            shutil.rmtree(d, ignore_errors=True)


class PlanBranchNoteTests(unittest.TestCase):
    """The preview runs from the repo's LIVE checkout, before anything is provisioned — so for a
    request about an open PR it reads the default branch. `web-a6122d6c` burned the full 909s
    ceiling planning a change to code that is not in that tree."""

    def test_the_note_names_the_branch_and_how_to_read_it(self):
        n = plans._pr_branch_note({"number": 106, "branch": "otto/x"})
        self.assertIn("#106", n)
        self.assertIn("otto/x", n)
        # PLAN_TOOLS already grants this — the note's whole job is to point at it.
        self.assertIn("gh pr diff 106", n)
        self.assertTrue(any("Bash(gh pr diff" in t for t in config.PLAN_TOOLS),
                        "the note tells the planner to run a command it isn't granted")

    def test_it_forbids_the_wrong_conclusion(self):
        """Left to itself the planner concludes the code is missing or already fixed — and plans
        against that, which is worse than not planning."""
        n = plans._pr_branch_note({"number": 1, "branch": "b"}).lower()
        self.assertIn("not in your working directory", n)
        self.assertIn("wrong branch", n)

    def test_no_pr_means_no_note(self):
        self.assertEqual(plans._pr_branch_note(None), "")
        self.assertEqual(plans._pr_branch_note({}), "")

    def test_the_target_is_resolved_before_the_gate_and_reused(self):
        """Resolved once, above the gate (the preview needs it) and read from cache at provision
        — two `gh` round-trips per run would be the obvious wrong way to wire this."""
        src = workflow_src()
        # One activity call site behind `_resolve_pr_target`, reached from the pre-gate resolve
        # (which also carries factory mode's `fresh` flag) and the resume repair tier.
        self.assertEqual(src.count("resolve_pr_target, payload"), 1)
        self.assertEqual(src.count("await self._resolve_pr_target("), 2,
                         "expected exactly the pre-gate resolve and the resume repair tier")
        gate = src.index("# Approval for writes.")
        pre = src.index("self._pr_target = await self._resolve_pr_target(")
        self.assertLess(pre, gate, "the PR target must resolve BEFORE the plan preview runs")
        self.assertIn('"pr": self._pr_target', src)


@unittest.skipUnless(_HAS_TEMPORAL, "temporalio not installed")
class PlanLiveCheckoutNoteTests(unittest.TestCase):
    """A repo-mode preview reads the operator's live checkout, but the run executes in a fresh
    clone. `web-e2c5f562`: `infra` was on a dirty feature branch, so sre-minion's Phase 0 sent the
    planner into the stale sibling `infra3` and the whole plan cited it."""

    def _preview_kwargs(self, payload):
        seen = {}
        cap = _cap_stub()
        with unittest.mock.patch.object(activities, "_cap", return_value=cap), \
             unittest.mock.patch.object(workspace, "resolve", return_value={"path": "/srv/infra"}), \
             unittest.mock.patch.object(workspace, "refresh_repos", side_effect=lambda: seen.setdefault("fetched", True)), \
             unittest.mock.patch.object(engine, "plan_preview",
                                        side_effect=lambda *a, **k: seen.update(k) or {"plan": "", "cost": 0, "tokens": None}), \
             unittest.mock.patch.object(engine, "critique_plan", return_value={"concerns": []}), \
             unittest.mock.patch.object(engine, "summarize_plan", side_effect=lambda p, c: p):
            activities.plan_capability({"request": "work on #1", "name": "sre-minion", **payload})
        return seen

    def test_a_repo_mode_preview_from_the_live_checkout_is_told_so(self):
        seen = self._preview_kwargs({"repo": "infra"})
        self.assertEqual(seen["cwd"], "/srv/infra")
        self.assertTrue(seen["live_checkout"])
        self.assertTrue(seen.get("fetched"), "origin/HEAD is what the note points at; fetch it first")

    def test_a_provisioned_cwd_is_not_the_live_checkout(self):
        seen = self._preview_kwargs({"repo": "infra", "cwd": "/data/workspaces/w1"})
        self.assertFalse(seen["live_checkout"])
        self.assertNotIn("fetched", seen)

    def test_the_note_reaches_the_planner_and_forbids_siblings(self):
        sent = {}
        with unittest.mock.patch.object(engine, "_claude",
                                        side_effect=lambda prompt, **k: sent.setdefault("p", prompt) and {"result": ""}):
            try:
                plans.plan_preview("work on #1", _cap_stub(), cwd="/srv/infra",
                                   live_checkout=True)
            except Exception:  # noqa: BLE001 - only the prompt matters here
                pass
        p = sent.get("p", "")
        self.assertIn("/srv/infra", p)
        self.assertIn("ALREADY DONE", p)
        self.assertIn("sibling clones", p)
        self.assertIn("git show origin/HEAD:", p)
        self.assertEqual(plans._live_checkout_note(None), "")

    def test_with_a_pr_target_it_agrees_with_the_pr_note_on_the_branch(self):
        n = plans._live_checkout_note("/srv/infra", {"number": 106, "branch": "otto/x"})
        self.assertIn("#106", n)
        self.assertIn("gh pr diff 106", n)
        self.assertNotIn("default branch", n, "contradicts _pr_branch_note's 'executes on the PR branch'")


class RunModeFlagTests(unittest.TestCase):
    """A run-mode flag is read ONCE and passed down, never re-read from `params` further on.

    `subtask` was read five times in two spellings — a resolved local returned by
    `_route_or_resume`, and `params.get("subtask")` again at four later sites. They could not
    disagree today (nothing writes the key), but this is the flag whose cross-wiring already
    cost a production bug: `81e1b28`, where the PARENT's interactive flag reached a swarm CHILD
    and disarmed the unattended dead-end rule, passing a child that only asked a question."""

    def test_subtask_has_exactly_one_spelling_after_it_is_resolved(self):
        src = workflow_src()
        resolved = src.index('subtask = params.get("subtask", False)')
        after = src[src.index("done, cap, request, subtask = await self._route_or_resume"):]
        self.assertNotIn('params.get("subtask")', after,
                         "a mode flag re-read from params after it was resolved is a second "
                         "source of truth — pass the local down")
        self.assertGreater(resolved, 0)

    def test_a_swarm_child_is_unattended_whatever_the_parent_was(self):
        """The `81e1b28` regression, pinned at the source: nothing but the merge ever reads a
        child, so a child is unattended BY CONSTRUCTION, not by inheritance."""
        import wf_swarm
        src = inspect.getsource(wf_swarm)
        # ONLY the child-spawn payload. The parent's own `finalize_terminal` call legitimately
        # passes `unattended` — that row is about the parent, which may well be interactive.
        spawn = src[src.index("async def _spawn"):src.index("results = await asyncio.gather")]
        self.assertIn('"unattended": True', spawn,
                      "a child must be spawned unattended outright, never handed the parent's flag")
        self.assertNotIn('"unattended": unattended', spawn)
        self.assertNotIn('params.get("unattended")', spawn)

    def test_the_plan_step_exclusions_stay_seven(self):
        """`_may_plan_steps` ANDs seven mode flags, and the brainstorm one was added only after
        plan-mode silently replaced the whole brainstorm turn. Adding an eighth mode without a
        matching exclusion is how that repeats. The sixth is the fast lane (issue #193), the
        seventh the fronted web chat."""
        import workflows
        self.assertEqual(
            list(inspect.signature(workflows._may_plan_steps).parameters),
            ["authored", "plan_mode", "repo", "subtask", "cap", "fast_lane", "fronted"])
        for kwargs in ({"authored": True}, {"plan_mode": "off"}, {"repo": "r"},
                       {"subtask": True}, {"cap": {"name": "brainstorm", "kind": "skill"}},
                       {"fast_lane": ["mcp__ha__HassTurnOn"]}, {"fronted": True}):
            base = {"authored": False, "plan_mode": "on", "repo": None, "subtask": False,
                    "cap": {"name": "worker", "kind": "skill"}}
            base.update(kwargs)
            with self.subTest(exclusion=next(iter(kwargs))):
                self.assertFalse(workflows._may_plan_steps(**base))
        self.assertTrue(workflows._may_plan_steps(
            authored=False, plan_mode="on", repo=None, subtask=False,
            cap={"name": "worker", "kind": "skill"}))


class PostPrLoopParameterisationTests(unittest.TestCase):
    """The two post-PR loops are ONE body parameterised by `wf_postpr._LOOPS`, and the seam now
    runs down through `activities` and `judging` too.

    Added after mutation testing: breaking the summary fall-through, the rounds suffix, and the
    QA/review prompt selection each left the whole suite green. A parameterised body is only as
    safe as the tests that pin which parameters each caller gets."""

    def _summary(self, kind, outcome):
        import wf_postpr

        class T(wf_postpr.PostPrMixin):
            pass
        return T()._loop_summary(kind, outcome)

    def test_an_unanticipated_state_reads_as_needing_a_human_never_as_silence(self):
        """`state` comes from a judge. A verdict nobody anticipated must fall through to the
        failure line — rendering nothing would silently drop the PR's whole review result."""
        for kind in ("review", "qa"):
            with self.subTest(kind=kind):
                out = self._summary(kind, {"state": "something-new", "rounds": 0})
                self.assertTrue(out.strip(), "an unknown verdict rendered nothing at all")
                self.assertIn("❌", out)
                self.assertIn("human", out.lower())

    def test_every_documented_state_renders_its_own_line(self):
        for kind in ("review", "qa"):
            seen = set()
            for state in ("pass", "inconclusive", "unavailable", "failed"):
                out = self._summary(kind, {"state": state, "rounds": 0})
                with self.subTest(kind=kind, state=state):
                    self.assertTrue(out.strip())
                    self.assertNotIn(out, seen, f"{kind}/{state} duplicates another state's line")
                seen.add(out)

    def test_the_fix_round_count_reaches_the_reader(self):
        """"clean" and "clean after 2 fix rounds" are different facts about a PR."""
        for kind in ("review", "qa"):
            with self.subTest(kind=kind):
                self.assertNotIn("fix round", self._summary(kind, {"state": "pass", "rounds": 0}))
                one = self._summary(kind, {"state": "pass", "rounds": 1})
                self.assertIn("after 1 fix round", one)
                self.assertNotIn("1 fix rounds", one, "singular must not be pluralised")
                self.assertIn("after 2 fix rounds", self._summary(kind, {"state": "pass",
                                                                        "rounds": 2}))

    def test_the_critique_is_carried_and_clipped(self):
        for kind in ("review", "qa"):
            with self.subTest(kind=kind):
                out = self._summary(kind, {"state": "failed", "rounds": 0, "critique": "x" * 900})
                self.assertIn("x" * 800, out)
                self.assertNotIn("x" * 801, out, "the critique must be clipped at 800 chars")

    def test_each_judge_builds_its_own_prompt(self):
        """Both judges share a scaffold and the SAME verdict parser, so handing one the other's
        prose changes what is asked while every downstream assertion still passes."""
        captured = []
        original = judging.confirm_adverse
        judging.confirm_adverse = lambda tier, prompt, *a, **k: (
            captured.append(prompt), {"verdict": "pass", "critique": ""})[1]
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                judging.judge_qa("req", "the QA transcript")
                judging.judge_review("req", "the review transcript")
        finally:
            judging.confirm_adverse = original
        qa_prompt, review_prompt = captured
        self.assertIn("QA/test agent", qa_prompt)
        self.assertIn("QA transcript:", qa_prompt)
        self.assertNotIn("code reviewer", qa_prompt)
        self.assertIn("code reviewer", review_prompt)
        self.assertIn("Review transcript:", review_prompt)
        self.assertNotIn("QA/test agent", review_prompt)
        for prompt in (qa_prompt, review_prompt):      # the shared scaffold is still shared
            self.assertIn("PASS, FAIL, or INCONCLUSIVE on the first line", prompt)

    def test_an_empty_transcript_names_the_capability_that_produced_nothing(self):
        for fn, word in ((judging.judge_qa, "QA"), (judging.judge_review, "review")):
            with self.subTest(fn=fn.__name__):
                v = fn("req", "(no output)")
                self.assertEqual(v["verdict"], "inconclusive")
                self.assertIn(word, v["critique"])


class PublishedAttemptTests(unittest.TestCase):
    """A failed attempt that already PUBLISHED is never retried — the retry publishes again.

    Measured: a scheduled runbook posted its report to a Slack channel on attempt 1, the judge
    FAILed it on a contract point, and attempt 2 posted the whole report a second time. The ladder stops and a human decides instead."""

    SEND = "mcp__claude_ai_Slack__slack_send_message"

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="otto-pub-")

    def _transcript(self, name, events):
        path = os.path.join(self._tmp, name)
        with open(path, "w") as f:
            for ev in events:
                f.write(json.dumps(ev) + "\n")
        return path

    @staticmethod
    def _call(name, inp, tid="t1", error=None):
        evs = [{"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": tid, "name": name, "input": inp}]}}]
        if error is not None:
            evs.append({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": tid, "is_error": error,
                 "content": "x"}]}})
        return evs

    def test_the_real_slack_post_is_a_publish_and_names_its_channel(self):
        path = self._transcript("a1.jsonl", [{"type": "otto-meta"}]
                                + self._call(self.SEND, {"channel_id": "CH6", "message": "hi"},
                                             error=False))
        self.assertEqual(claude_cli.published_actions([path]),
                         [self.SEND + " (channel_id=CH6)"])

    def test_reads_drafts_and_refused_calls_are_not_publishes(self):
        evs = (self._call("mcp__claude_ai_Slack__slack_read_channel", {}, "a", False)
               + self._call("mcp__claude_ai_Slack__slack_send_message_draft", {}, "b", False)
               + self._call("mcp__claude_ai_Notion__notion-get-comments", {}, "c", False)
               + self._call("mcp__claude_ai_Gmail__create_draft", {}, "d", False)
               + self._call(self.SEND, {"channel_id": "C"}, "e", True)
               + self._call("Bash", {"command": "gh pr view 3"}, "f", False))
        self.assertEqual(claude_cli.published_actions([self._transcript("r.jsonl", evs)]), [])

    def test_a_call_with_no_result_counts_it_may_have_landed(self):
        path = self._transcript("k.jsonl", self._call(self.SEND, {"channel_id": "C"}))
        self.assertEqual(len(claude_cli.published_actions([path])), 1)

    def test_every_spelling_of_an_outward_write(self):
        for name in ("mcp__claude_ai_Atlassian__addCommentToJiraIssue",
                     "mcp__claude_ai_Atlassian__createJiraIssue",
                     "mcp__claude_ai_Notion__notion-create-pages", "mcp__Slack__post_message",
                     "mcp__claude_ai_Gmail__reply",
                     "mcp__claude_ai_Notion__notion-create-comment",
                     "mcp__claude_ai_Atlassian__createConfluenceFooterComment"):
            self.assertTrue(claude_cli.is_publish(name, {}), name)
        for cmd in ("gh issue comment 4 --body x", "cd /x && gh pr create --draft",
                    "gh api repos/o/r/issues/1/comments -X POST -f body=x",
                    "curl -d @m.json https://hooks.slack.com/services/T/B/x"):
            self.assertTrue(claude_cli.is_publish("Bash", {"command": cmd}), cmd)
        self.assertFalse(claude_cli.is_publish("Bash", {"command": "gh api repos/o/r/pulls/1"}))
        # The first VERB decides, past any server prefix.
        self.assertFalse(claude_cli.is_publish("mcp__x__slack_get_comment", {}))
        self.assertTrue(claude_cli.is_publish("mcp__x__slack_send_message", {}))

    def test_an_unclassifiable_call_fails_closed(self):
        path = self._transcript("u.jsonl", self._call(self.SEND, {}, "a", False))
        with unittest.mock.patch.object(claude_cli, "is_publish",
                                        side_effect=RuntimeError("boom")):
            self.assertEqual(claude_cli.published_actions([path]),
                             [self.SEND + " (unclassified)"])

    def test_a_malformed_line_hides_nothing_after_it(self):
        bad = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": ["unhashable"], "name": "Read", "input": {}}]}}
        evs = [bad] + self._call(self.SEND, {"channel_id": "C"}, "b", False)
        self.assertEqual(claude_cli.published_actions([self._transcript("h.jsonl", evs)]),
                         [self.SEND + " (channel_id=C)"])

    def test_a_malformed_tool_input_never_breaks_the_attempt(self):
        evs = (self._call("Bash", "gh issue comment 1", "a", False)
               + self._call(self.SEND, ["C"], "b", False))
        self.assertEqual(claude_cli.published_actions([self._transcript("m.jsonl", evs)]),
                         [self.SEND])

    def test_codex_shell_commands_are_read_too(self):
        path = self._transcript("c.jsonl", [
            {"type": "item.completed", "item": {"type": "command_execution",
                                                "command": "gh issue comment 1 -b x", "exit_code": 0}},
            {"type": "item.completed", "item": {"type": "command_execution",
                                                "command": "gh issue comment 2 -b x", "exit_code": 1}}])
        self.assertEqual(claude_cli.published_actions([path]),
                         ["shell: gh issue comment 1 -b x"])

    def test_a_pr_from_otto_s_own_workspace_is_the_deliverable_not_a_publish(self):
        # A retry there amends the same branch; `gh pr create` cannot open a second PR on it.
        ws = os.path.join(self._tmp, "workspaces")
        os.makedirs(os.path.join(ws, "run1"))
        a = self._transcript("w-a1.jsonl", self._call("Bash", {"command": "gh pr create --draft"},
                                                      error=False))
        self._transcript("w-a1-walled-local.jsonl",
                         self._call(self.SEND, {"channel_id": "C"}, "z", False))
        with unittest.mock.patch.object(workspace, "WORKSPACES", ws):
            in_ws = engine._published(a, os.path.join(ws, "run1"))
            outside = engine._published(a, self._tmp)
        # ...and the walled pass beside the canonical transcript is read too.
        self.assertEqual(in_ws, [self.SEND + " (channel_id=C)"])
        self.assertEqual(len(outside), 2)

    def test_the_ladder_stops_on_a_failed_attempt_that_published(self):
        limits = ladder.Limits.of(3, 2, 1)
        state = ladder.start(limits)
        fail = {"passed": False, "source": "judge", "critique": "c"}
        for verdict in (fail, {"passed": False, "source": "harness", "critique": "t"}):
            step = ladder.next_step(state, limits, verdict, published=["x"])
            self.assertEqual((step.stop, step.reason), (True, ladder.PUBLISHED_UNVERIFIED))
        self.assertFalse(ladder.next_step(state, limits, fail, published=[]).stop)
        self.assertEqual(ladder.next_step(state, limits, {"passed": True},
                                          published=["x"]).reason, ladder.PASSED)

    def test_the_sync_ladder_runs_once_and_files_it_for_a_human(self):
        calls = []
        cap = registry.Capability("skill", "c", "d")
        cap.risk = "read"

        def fake_attempt(request, cap, **kw):
            calls.append(kw.get("attempt"))
            return {"workflow": "w1", "result": "report", "cost": 0.0, "session_id": "s",
                    "attempt": kw.get("attempt"), "is_error": False, "tokens": {"output": 1},
                    "model": "m", "published": [self.SEND + " (channel_id=C)"]}
        with unittest.mock.patch.object(engine, "run_attempt", fake_attempt), \
                unittest.mock.patch.object(engine, "verify",
                                           lambda *a, **k: {"passed": False, "critique": "c"}), \
                unittest.mock.patch.object(engine, "record_attempt", lambda *a, **k: None), \
                unittest.mock.patch.object(engine, "_resolve_project", lambda *a, **k: None):
            out = engine.execute("post the report", cap)
        self.assertEqual(calls, [1], "a retry would have posted the report again")
        self.assertEqual(out["needs_human"], {"reason": ladder.PUBLISHED_UNVERIFIED})


class PublishedContentJudgeTests(unittest.TestCase):
    """The judge reads only the final report, so a contract shaping the POST was enforced against
    the report: `runbook-rb-1af9985a-62a01e` posted three messages exactly to its cap's format
    (IMDb line, a 👍 title per pick), was FAILed for a summary not repeating them, and — published,
    so never retried — landed on a human who accepted it. The judge now sees what was sent."""

    SEND = "mcp__Slack__post_message"

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="otto-pubjudge-")
        self._complete = gateway.complete
        self.prompts = []
        gateway.complete = lambda task, prompt: (self.prompts.append(prompt), "PASS")[1]
        self.cap = registry.Capability("agent", "poster", "posts picks")
        self.cap.risk = "write"

    def tearDown(self):
        gateway.complete = self._complete

    def _transcript(self, events):
        path = os.path.join(self._tmp, "a1.jsonl")
        with open(path, "w") as f:
            for ev in events:
                f.write(json.dumps(ev) + "\n")
        return path

    @staticmethod
    def _call(name, inp, tid, error=False):
        return [{"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": tid, "name": name, "input": inp}]}},
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": tid, "is_error": error,
                     "content": "x"}]}}]

    def test_posts_carry_their_content_and_agree_with_the_labels(self):
        path = self._transcript(
            self._call(self.SEND, {"channel": "#movies", "text": "*Dune* IMDb: tt1"}, "a")
            + self._call(self.SEND, {"channel": "#movies", "text": "refused"}, "b", error=True)
            + self._call("mcp__Slack__channel_history", {"channel": "#movies"}, "c")
            + self._call("mcp__x__create_issue", {"repo": "o/r", "title": "T",
                                                  "labels": ["bug"]}, "d"))
        posts = claude_cli.published_posts([path])
        self.assertEqual([p["target"] for p in posts], claude_cli.published_actions([path]))
        self.assertEqual(posts[0]["text"], "text: *Dune* IMDb: tt1")
        # Field-agnostic: whatever the server calls its body fields, they all reach the judge.
        self.assertEqual(posts[1]["text"], 'title: T\nlabels: ["bug"]')

    def test_many_posts_are_bounded_in_total_and_the_rest_counted(self):
        evs = []
        for i in range(10):
            evs += self._call(self.SEND, {"channel": "C", "text": "z" * 9_000}, f"t{i}")
        posts = claude_cli.published_posts([self._transcript(evs)])
        self.assertEqual(len(posts), 4)
        self.assertEqual(posts[-1]["target"], "7 more publish(es)")
        self.assertEqual(len(claude_cli.published_actions([self._transcript(evs)])), 10,
                         "the ladder's stop still sees every publish")

    def test_the_judge_is_told_what_was_published_and_to_judge_post_rules_there(self):
        engine.verify("post 3 picks", self.cap, "Posted 3 picks.",
                      published_posts=[{"target": "#movies", "text": "IMDb: tt0000001"}])
        p = self.prompts[0]
        self.assertIn("IMDb: tt0000001", p)
        self.assertIn("PUBLISHED:", p)
        self.assertIn("never FAIL it for not repeating", p)

    def test_nothing_published_says_nothing(self):
        engine.verify("answer", self.cap, "The answer.", published_posts=[])
        self.assertNotIn("PUBLISHED:", self.prompts[0],
                         "a rule about posts that never happened is a defect the judge can invent")

    def test_an_oversized_post_is_clipped_with_a_marker(self):
        engine.verify("post", self.cap, "Posted.",
                      published_posts=[{"target": "C", "text": "y" * 50_000}])
        self.assertIn("TRUNCATED FOR REVIEW", self.prompts[0])

    def test_both_ladders_hand_the_posts_to_the_judge(self):
        # Sync loop, the workflow ladder, and the activity whitelist between them: one missed
        # door and the judge silently goes back to reading the report alone.
        self.assertIn('published_posts=att.get("published_posts")', inspect.getsource(engine))
        self.assertIn('"published_posts": out.get("published_posts")', workflow_src())
        src = open("activities.py", encoding="utf-8").read()
        self.assertIn('"published_posts": att.get("published_posts")', src)
        self.assertIn('published_posts=payload.get("published_posts")', src)
        self.assertIn('skills_loaded=att.get("skills_loaded")', inspect.getsource(engine))
        self.assertIn('"skills_loaded": out.get("skills_loaded")', workflow_src())
        self.assertIn('"skills_loaded": att.get("skills_loaded")', src)
        self.assertIn('skills_loaded=payload.get("skills_loaded")', src)

    def test_loaded_skills_are_read_off_the_calls_that_returned(self):
        path = self._transcript(
            self._call("Skill", {"skill": "maint-thread", "args": "open"}, "a")
            + self._call("Skill", {"skill": "refused"}, "b", error=True)
            + self._call("Bash", {"command": "cat skills/other/SKILL.md"}, "c")
            + self._call("Skill", {"skill": "maint-thread", "args": "close"}, "d"))
        self.assertEqual(claude_cli.skills_loaded([path]), ["maint-thread"])
        self.assertEqual(claude_cli.skills_loaded(["/nope.jsonl"]), [])

    def test_the_judge_is_told_which_skills_the_posts_came_through(self):
        # `runbook-rb-a03a9016-a65030`: posts made through the skill its contract names were
        # failed as hand-written, because only the plain send tool was visible.
        engine.verify("renew", self.cap, "Renewed.", skills_loaded=["maint-thread"])
        self.assertIn("SKILLS this attempt loaded", self.prompts[0])
        self.assertIn("maint-thread", self.prompts[0])
        self.assertIn("credits ONLY the skills listed", self.prompts[0])
        engine.verify("renew", self.cap, "Renewed.", skills_loaded=[])
        self.assertNotIn("SKILLS this attempt loaded", self.prompts[1])


class LadderStateMachineTests(unittest.TestCase):
    """`ladder.py` is the ladder's control flow, consumed by BOTH runtimes.

    The loop itself is written twice and always will be — `engine._ladder_core` calls
    `run_attempt`/`verify`/`record_attempt` as functions, while `OttoWorkflow._verify_ladder` must
    reach the same three things as Temporal activities, because workflow code is
    replay-deterministic. That boundary is around the SIDE EFFECTS. The DECISIONS were duplicated
    for no such reason, kept in step by a line of prose in CLAUDE.md and by no test at all — after
    the two copies inside `engine.py` had already drifted at the verify call.

    `_ladder_core`'s docstring states the lesson: a duplicated loop does not stay duplicated, it
    becomes two behaviours."""

    LIMITS = ladder.Limits.of(3, 2, 1, True, "escalated")

    def test_a_dead_fix_round_gets_its_claude_rerun_only_when_safe(self):
        dead = {"is_error": True, "backend": "local"}
        self.assertTrue(ladder.fix_backstop(dead, True))
        self.assertTrue(ladder.fix_backstop(dict(dead, backend="codex"), True))
        self.assertFalse(ladder.fix_backstop(dead, False), "strict mode stays local")
        self.assertFalse(ladder.fix_backstop(dict(dead, backend="claude"), True))
        self.assertFalse(ladder.fix_backstop(dict(dead, is_error=False), True))
        self.assertFalse(ladder.fix_backstop(dict(dead, published=["gh pr comment"]), True),
                         "a re-run posts it twice")
        self.assertFalse(ladder.fix_backstop({"is_error": True}, True),
                         "a dead activity: what it published is unknown")

    @staticmethod
    def _v(passed=False, source="judge", critique="c"):
        return {"passed": passed, "source": source, "critique": critique}

    def test_limits_are_clamped_the_way_both_loops_clamped_them(self):
        lim = ladder.Limits.of(0, -5, -1, True, "r")
        self.assertEqual((lim.max_attempts, lim.max_harness_retries, lim.max_supervisor_kills),
                         (1, 0, 0), "at least one attempt, never a negative budget")

    def test_the_physical_index_and_the_judged_count_are_not_the_same_number(self):
        """`attempt` names the transcript file and the audit row, so it must keep climbing even
        across rungs no judge spent a verdict on — or two attempts collide on it."""
        state, limits = ladder.start(self.LIMITS), self.LIMITS
        for expected in (1, 2, 3):
            nxt = ladder.plan_attempt(state, limits)
            self.assertEqual(nxt.attempt, expected)
            state = ladder.record_attempt(state, nxt)
            state = ladder.next_step(state, limits, self._v(source="harness")).state
        self.assertEqual(state.attempt, 3)
        self.assertEqual(state.judged, 0, "no judge read any of those three")

    def test_the_final_rung_escalates_and_disarms_the_kill_switch(self):
        """A kill's only value is the critique it hands the NEXT attempt; on the last rung there
        is none, so the run would just end holding an aborted partial."""
        state, limits = ladder.start(self.LIMITS), self.LIMITS
        seen = []
        for _ in range(limits.max_attempts):
            nxt = ladder.plan_attempt(state, limits)
            seen.append((nxt.final, nxt.supervise_enforce))
            state = ladder.record_attempt(state, nxt)
            state = ladder.next_step(state, limits, self._v()).state
        self.assertEqual([f for f, _ in seen], [False, False, True])
        self.assertFalse(seen[-1][1], "the final rung must never arm the kill switch")

    def test_kills_are_bounded_by_their_own_budget(self):
        limits = ladder.Limits.of(5, 0, 1, True, "r")
        state = ladder.start(limits)
        nxt = ladder.plan_attempt(state, limits)
        self.assertTrue(nxt.supervise_enforce)
        state = ladder.record_attempt(state, nxt, killed=True)
        state = ladder.next_step(state, limits, self._v(source="supervisor")).state
        self.assertFalse(ladder.plan_attempt(state, limits).supervise_enforce,
                         "a second kill rescues worse than letting the attempt finish")

    def test_local_incapable_latches_and_never_unlatches(self):
        state, limits = ladder.start(self.LIMITS), self.LIMITS
        nxt = ladder.plan_attempt(state, limits)
        state = ladder.record_attempt(state, nxt, local_incapable=True)
        self.assertTrue(state.local_disabled)
        state = ladder.record_attempt(state, ladder.plan_attempt(state, limits),
                                      local_incapable=False)
        self.assertTrue(state.local_disabled, "a backend that cannot serve the cap stays off")

    def test_the_three_stop_reasons_are_distinct(self):
        limits = ladder.Limits.of(1, 0, 0, True, "r")
        state = ladder.start(limits)
        self.assertEqual(ladder.next_step(state, limits, self._v(passed=True)).reason,
                         ladder.PASSED)
        self.assertEqual(ladder.next_step(state, limits, self._v()).reason,
                         ladder.VERIFY_EXHAUSTED)
        self.assertEqual(ladder.next_step(state, limits, self._v(source="harness")).reason,
                         ladder.HARNESS_EXHAUSTED)

    def test_it_reproduces_the_arithmetic_both_loops_used_to_carry(self):
        """The differential check. `_old` is the inline logic as `engine._ladder_core` and
        `OttoWorkflow._verify_ladder` both wrote it; every reachable short sequence of outcomes
        must drive it and `ladder` to the same decisions and the same final counters."""
        reason = "escalated"

        def _old(outcomes, n, max_spare, max_kills, local_fallback):
            spare, judged, attempt, kills = max_spare, 0, 0, 0
            local_disabled, local_reason, critique = False, None, None
            trace = []
            for oc in outcomes:
                attempt += 1
                final = judged == n - 1
                trace.append(("attempt", attempt, final,
                              (not final and kills < max_kills)))
                if oc.get("killed"):
                    kills += 1
                local_disabled = local_disabled or oc.get("local_incapable", False)
                v = oc["verdict"]
                if v["passed"]:
                    trace.append(("stop", "passed"))
                    break
                if (local_fallback and not local_disabled and oc.get("write_local")
                        and v.get("source") != "harness"):
                    local_disabled, local_reason = True, reason
                critique = v["critique"]
                if v.get("source") == "harness":
                    spare -= 1
                    if spare < 0:
                        trace.append(("stop", "harness_exhausted"))
                        break
                else:
                    judged += 1
                    if judged >= n:
                        trace.append(("stop", "verify_exhausted"))
                        break
            return trace, (judged, spare, local_disabled, local_reason, critique)

        def _new(outcomes, n, max_spare, max_kills, local_fallback):
            limits = ladder.Limits.of(n, max_spare, max_kills, local_fallback, reason)
            state, trace = ladder.start(limits), []
            for oc in outcomes:
                nxt = ladder.plan_attempt(state, limits)
                trace.append(("attempt", nxt.attempt, nxt.final, nxt.supervise_enforce))
                state = ladder.record_attempt(state, nxt, killed=oc.get("killed", False),
                                              local_incapable=oc.get("local_incapable", False))
                step = ladder.next_step(state, limits, oc["verdict"],
                                        write_local=oc.get("write_local", False))
                state = step.state
                if step.stop:
                    trace.append(("stop", step.reason))
                    break
            return trace, (state.judged, state.spare, state.local_disabled,
                           state.local_disabled_reason, state.critique)

        verdicts = [self._v(passed=True, critique=None), self._v(), self._v(source="harness"),
                    self._v(source="supervisor")]
        flags = [{}, {"killed": True}, {"local_incapable": True}, {"write_local": True},
                 {"write_local": True, "killed": True}]
        cases = [dict(verdict=v, **f) for v in verdicts for f in flags]
        checked = 0
        for n in (1, 2, 3):
            for spare in (0, 1, 2):
                for kills in (0, 1):
                    for local_fallback in (True, False):
                        for combo in itertools.product(cases, repeat=3):
                            checked += 1
                            self.assertEqual(
                                _old(list(combo), n, spare, kills, local_fallback),
                                _new(list(combo), n, spare, kills, local_fallback),
                                f"diverged at n={n} spare={spare} kills={kills} "
                                f"local_fallback={local_fallback} on {combo}")
        self.assertGreater(checked, 100_000)

    def test_error_verdict_has_one_home_and_both_runtimes_reach_it(self):
        """The workflow re-implemented this inline, string parse and all, defending it as "pure
        string work" that deterministic code cannot import. It is pure — which is exactly why it
        can live in `ladder` and be called from both."""
        self.assertEqual(ladder.error_verdict("(timed out)"), judging.error_verdict("(timed out)"))
        killed = ladder.error_verdict("(aborted by supervisor: off building a UI)")
        self.assertEqual(killed["source"], "supervisor")
        self.assertIn("off building a UI", killed["critique"])
        self.assertEqual(ladder.error_verdict("boom")["source"], "harness")
        src = workflow_src()
        self.assertNotIn('"(aborted by supervisor:" in', src,
                         "the workflow parses the kill sentinel again — call ladder.error_verdict")


class HarnessDeathKeepsLocalTests(unittest.TestCase):
    """A harness death is not a judgement, so it must not banish a run from the local backend.

    `web-a056884d`: deepseek emitted 75k output tokens of reasoning and hit
    LOCAL_EXEC_MAX_TOKENS with no final answer. No judge read that attempt — but issue #172's
    write-local escalation fired anyway, latching the rest of the ladder onto Claude for three
    more attempts ending on Opus ($2.60), over a token ceiling an env var raises.

    These used to be GREP guards run over both ladder copies, because the rule was written twice
    and checking one proved nothing about the other. The decision now lives once, in
    `ladder.next_step`, so they assert the BEHAVIOUR instead — which is what they wanted to say."""

    LIMITS = ladder.Limits.of(max_attempts=3, max_harness_retries=2, max_supervisor_kills=1,
                              local_fallback=True, write_local_escalate_reason="escalated")

    @staticmethod
    def _verdict(source):
        return {"passed": False, "critique": "c", "source": source}

    def test_a_harness_death_does_not_banish_the_run_from_local(self):
        step = ladder.next_step(ladder.start(self.LIMITS), self.LIMITS,
                                self._verdict("harness"), write_local=True)
        self.assertFalse(step.state.local_disabled,
                         "no judge read the attempt, so it is not evidence about the model")

    def test_a_judged_local_failure_still_escalates(self):
        """Issue #172's actual purpose — a write cap a JUDGE failed on local moves to Claude."""
        step = ladder.next_step(ladder.start(self.LIMITS), self.LIMITS,
                                self._verdict("judge"), write_local=True)
        self.assertTrue(step.state.local_disabled)
        self.assertEqual(step.state.local_disabled_reason, "escalated")

    def test_a_supervisor_kill_escalates_too(self):
        """A kill is a deliberate intervention, not a harness death — it is evidence."""
        step = ladder.next_step(ladder.start(self.LIMITS), self.LIMITS,
                                self._verdict("supervisor"), write_local=True)
        self.assertTrue(step.state.local_disabled)

    def test_strict_mode_keeps_a_verify_failed_local_run_local(self):
        """`local_fallback=0`: the ladder retries the same local model and lands in needs-human
        rather than being rescued by Claude."""
        strict = ladder.Limits.of(3, 2, 1, local_fallback=False,
                                  write_local_escalate_reason="escalated")
        step = ladder.next_step(ladder.start(strict), strict,
                                self._verdict("judge"), write_local=True)
        self.assertFalse(step.state.local_disabled)

    def test_it_matches_the_rung_rule_beside_it(self):
        """The same function already spares a harness death from spending a judged rung, for the
        same stated reason. The two decisions disagreeing is the bug this class exists for."""
        state = ladder.start(self.LIMITS)
        after_harness = ladder.next_step(state, self.LIMITS, self._verdict("harness")).state
        self.assertEqual(after_harness.judged, 0, "a harness death must not spend a judged rung")
        self.assertEqual(after_harness.spare, self.LIMITS.max_harness_retries - 1)
        after_judge = ladder.next_step(state, self.LIMITS, self._verdict("judge")).state
        self.assertEqual(after_judge.judged, 1)
        self.assertEqual(after_judge.spare, self.LIMITS.max_harness_retries)

    def test_neither_ladder_re_derives_the_rule(self):
        """The grep guard that remains: the decision has ONE home. A copy reappearing in either
        runtime is how the two drifted the first time."""
        for path in ("engine.py", "workflows.py"):
            src = workflow_src() if path == "workflows.py" else _read(path)
            with self.subTest(path=path):
                self.assertNotIn('verdict.get("source") != "harness"', src,
                                 f"{path} re-derives the escalation rule — call ladder.next_step")
                self.assertIn("ladder.", src, f"{path} must consume the shared state machine")


def _read(name):
    """Read a source file for a shape guard, without leaking the handle into the suite."""
    with io.open(name, encoding="utf-8", newline="") as fh:
        return fh.read()


class BrainstormModeTests(unittest.TestCase):
    """Brainstorm is a MODE, not a route: the read-only conversational capability the user opts
    into when they want to think something through rather than hand over a task.

    It exists because a web chat has no `reply_to`, so `delivery.audience_for` never runs and the
    output contract falls all the way back to `_REPORT_FORMAT` — which REQUIRES a "**TLDR** — "
    opening line and forbids ending on a question. Every first turn of every web chat was
    therefore shaped as an operator report about a finished task, including the ones that were
    someone thinking out loud. Four things make the mode work, and each is one edit away from
    silently reverting to that:

      • it must be unreachable by Router #1 (it skips the verify ladder — a route into it by
        mistake drops a real task's only quality check),
      • its output contract must win over whatever the delivery target implies,
      • the RESUME contract must not re-impose the TLDR the mode's own contract forbids, and
      • an unjudged run must not read as a FAILED verify.
    """

    def _caps(self):
        import contracts, routing, workflows            # noqa: F401 — imported for the asserts
        return registry.load()

    # --- unreachable by routing ------------------------------------------------------------
    def test_a_route_hidden_cap_is_never_a_router_candidate(self):
        """The shortlist bounds Router #1 absolutely: what it drops, the model cannot pick."""
        import routing
        caps = self._caps()
        self.assertTrue(any(c.name == "brainstorm" for c in caps),
                        "the brainstorm cap is not being discovered at all")
        # Both paths through _shortlist: the top-N cut (large catalogue, real signal) ...
        picked = routing._shortlist("should we weigh the options and think this through", caps)
        self.assertNotIn("brainstorm", [c.name for c in picked])
        # ... and the no-signal fallback, which returns the WHOLE catalogue and would otherwise
        # hand the router every hidden cap on any request it can't rank.
        self.assertNotIn("brainstorm", [c.name for c in routing._shortlist("", caps)])
        # The general fallbacks are still there — this filter must not have eaten them.
        self.assertIn("assistant", [c.name for c in picked])

    def test_it_is_still_discoverable_so_a_slash_pin_resolves(self):
        """Hidden from ROUTING, not from the registry — `/brainstorm` and the composer toggle
        both resolve the name against the trusted catalogue, never against the client."""
        caps = registry.apply_policy(self._caps(), {})
        c = next(c for c in caps if c.name == "brainstorm")
        self.assertTrue(c.enabled)
        self.assertTrue(c.route_hidden)

    def test_its_risk_is_pinned_not_inferred_from_its_prose(self):
        """`apply_policy` OVERWRITES cap.risk with `classify(name, description)`, so the risk set
        in `_brainstorm()` never survives. Read risk is what keeps the mode out of the approval
        gate; leaving it to a keyword heuristic means an edit to the description ("weighs
        options", "pushes back") can park a conversation behind an approval card."""
        self.assertEqual(registry.classify("brainstorm", "anything at all, any words"), "read")
        self.assertEqual(
            next(c for c in registry.apply_policy(self._caps(), {}) if c.name == "brainstorm").risk,
            "read")

    # --- the contracts ---------------------------------------------------------------------
    def test_the_mode_picks_the_thinking_partner_contract(self):
        import contracts
        self.assertIs(contracts._output_contract(contracts.BRAINSTORM_AUDIENCE),
                      contracts._THINKING_PARTNER_FORMAT)
        # ...and nothing else moved.
        self.assertIs(contracts._output_contract(None), contracts._REPORT_FORMAT)
        self.assertIs(contracts._output_contract(contracts.CONVERSATION_AUDIENCE),
                      contracts._DIRECT_REPLY_FORMAT)

    def test_the_contract_forbids_the_report_shape_it_exists_to_replace(self):
        import contracts
        t = contracts._THINKING_PARTNER_FORMAT
        self.assertIn("**TLDR**", t)                     # named, in order to be forbidden
        self.assertIn("NO report shape", t)
        self.assertIn("ENDING ON A QUESTION IS A COMPLETE ANSWER", t)
        # The one thing it must NOT relax: a short answer is still not a licence to guess.
        self.assertIn("primary source", t)

    def test_the_resume_contract_does_not_re_impose_the_tldr(self):
        """The load-bearing one. `_RESUME_CONTRACT` folds in `_TLDR_SHAPE`, and it is prepended to
        EVERY resumed turn — so turn 2 of a brainstorm would carry "open with **TLDR** —" and
        "no **TLDR** line" in the same system prompt. Turn 1 reads fine and turn 2 reverts, which
        is the hardest version of this bug to notice."""
        import contracts
        self.assertNotIn("**TLDR**", contracts._resume_contract(contracts.BRAINSTORM_AUDIENCE))
        # A Slack DM's turn 2 opened "**TLDR** —" to a colleague (2026-10-02).
        self.assertNotIn("**TLDR**", contracts._resume_contract(contracts.CONVERSATION_AUDIENCE))
        self.assertIn("**TLDR**", contracts._resume_contract(None))
        # Every variant keeps the clause that is true of every resume: it is one-shot.
        for a in (None, contracts.BRAINSTORM_AUDIENCE, contracts.CONVERSATION_AUDIENCE):
            self.assertIn("report back when done", contracts._resume_contract(a))

    def test_engine_picks_the_resume_contract_by_audience(self):
        """`_resume_contract` computed and then not used is the classic shape here."""
        src = _read("engine.py")
        self.assertIn("_resume_contract(audience)", src)
        self.assertNotIn("\n            _RESUME_CONTRACT,", src,
                         "the resume path still hard-codes the report-shaped contract")

    # --- the audience decision -------------------------------------------------------------
    def test_the_capability_outranks_the_delivery_target(self):
        """The mode is a property of what was ASKED FOR, not of where the answer lands — a
        pinned /brainstorm in a Slack thread is still a brainstorm."""
        import contracts, workflows
        slack = {"kind": "slack_thread", "channel": "C1", "thread_ts": "1.1"}
        bs = {"name": "brainstorm", "kind": "custom", "risk": "read"}
        self.assertEqual(workflows._audience_of({"cap": bs}, slack), contracts.BRAINSTORM_AUDIENCE)
        # A web chat has NO reply_to at all — the case the whole mode exists for.
        self.assertEqual(workflows._audience_of({"cap": bs}, None), contracts.BRAINSTORM_AUDIENCE)
        # Everything else is unchanged: the target still decides.
        self.assertEqual(workflows._audience_of({"cap": {"name": "assistant"}}, slack),
                         contracts.CONVERSATION_AUDIENCE)
        self.assertIsNone(workflows._audience_of({"cap": {"name": "assistant"}}, None))
        self.assertIsNone(workflows._audience_of({}, None))

    # --- an unjudged run is not a failed one -----------------------------------------------
    def test_an_unjudged_run_reports_verified_as_none_not_false(self):
        import workflows
        self.assertIsNone(workflows._verified_of(None))
        self.assertTrue(workflows._verified_of({"passed": True}))
        self.assertFalse(workflows._verified_of({"passed": False}))

    def test_needs_human_is_gated_on_a_verdict_existing(self):
        """`passed` is False for a brainstorm (there is no verdict), so without the `verdict is
        not None` guard the deferred verify_exhausted branch fires on the mode's very first reply
        and the chat renders Blocked."""
        src = workflow_src()
        self.assertIn("if verdict is not None and not passed and not self._needs_human:", src)

    # --- the pipeline skips ----------------------------------------------------------------
    def test_the_ladder_short_circuits_before_any_judge(self):
        """One attempt, no verify_capability, no retry — asserted on the AST rather than the
        prose so a judge sneaking back into the brainstorm path is caught."""
        tree = ast.parse(workflow_src())
        cls = next(n for n in ast.walk(tree)
                   if isinstance(n, ast.ClassDef) and n.name == "OttoWorkflow")
        def _method(name):
            return next(m for m in cls.body
                        if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and m.name == name)

        def _activities(node):
            return {n.args[0].id for n in ast.walk(node)
                    if isinstance(n, ast.Call)
                    and getattr(n.func, "attr", None) == "execute_activity"
                    and n.args and isinstance(n.args[0], ast.Name)}
        # The turn runs each attempt through one helper (a fronted turn's retry), so follow it.
        turn = ast.Module(body=[_method("_brainstorm_turn"), _method("_unjudged_attempt")],
                          type_ignores=[])
        called = _activities(turn)
        # The audit write and the memory distillation it triggers live behind one helper (they
        # were a single activity until a stalled memory call started duplicating audit rows), so
        # the scan has to follow it or this guard silently stops seeing what the turn runs.
        helpers = {n.func.attr for n in ast.walk(turn)
                   if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                   and isinstance(n.func.value, ast.Name) and n.func.value.id == "self"}
        self.assertIn("_audit_attempt", helpers, "the turn stopped auditing its attempt")
        called |= _activities(_method("_audit_attempt"))
        self.assertEqual(called, {"run_capability", "record_attempt", "distil_memory"},
                         "the brainstorm turn gained an activity — a judge here defeats the mode")
        # And the ladder itself hands off before spending a rung.
        ladder = next(m for m in cls.body
                      if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
                      and m.name == "_verify_ladder")
        src = ast.get_source_segment(workflow_src(), ladder)
        self.assertLess(src.index("_brainstorm_turn"), src.index("verify_capability"),
                        "the brainstorm hand-off must come before the ladder does any work")

    def test_the_supervisor_is_disarmed_on_the_only_attempt(self):
        """`supervise_enforce` is documented as armed only while a rung remains for its critique
        to steer. There is none here — a kill would discard the only attempt and leave the user's
        message unanswered."""
        tree = ast.parse(workflow_src())
        for n in ast.walk(tree):
            if not (isinstance(n, ast.Call)
                    and getattr(n.func, "attr", None) == "execute_activity"
                    and n.args and getattr(n.args[0], "id", None) == "run_capability"):
                continue
            d = next((a for a in n.args[1:] if isinstance(a, ast.Dict)), None)
            keys = {k.value: v for k, v in zip(d.keys, d.values) if isinstance(k, ast.Constant)}
            if "supervise_enforce" in keys and isinstance(keys["supervise_enforce"], ast.Constant):
                self.assertIs(keys["supervise_enforce"].value, False)
                return
        self.fail("no run_capability call sets supervise_enforce to a literal False")

    def test_clarify_and_the_write_intent_guard_are_both_skipped(self):
        """Clarify is a second LLM round-trip that blocks the first turn on a modal prompt — the
        mode answers its own questions in-band. The write-intent guard is worse than redundant:
        `intent["redirect"]` is skipped for a PINNED cap, so a write-shaped musing would fall
        through to the risk bump and park the conversation behind an approval card."""
        src = workflow_src()
        self.assertIn('clarify_due = (not subtask and not _is_brainstorm(cap)\n', src)
        self.assertIn('and (not self._fronted or workflow.patched("fronted-clarify"))', src)
        self.assertIn('and (not unattended or params.get("clarify")))', src)
        self.assertIn('classify_due = (cap["risk"] == "read" and (not unattended or params.get("delegated"))\n'
                      '                            and not _is_brainstorm(cap))', src)

    def test_a_follow_up_never_re_classifies_out_of_the_mode(self):
        """A bound session has no redirect available, so an up-classify on turn 4 ("so we'd just
        delete the QA loop then?") would gate the CONVERSATION for work nobody asked to start."""
        src = workflow_src()
        i = src.index("downgradeable = cap[\"risk\"] == \"write\" and approval != \"auto\"")
        j = src.index("classify_followup", i)
        self.assertIn("_is_brainstorm(cap)", src[i:j],
                      "the resume path re-classifies a brainstorm follow-up")

    # --- mutually exclusive Run-mode controls ----------------------------------------------
    def test_brainstorm_never_engages_repo_mode(self):
        """Measured before the fix: a pinned brainstorm with a repo picked reached PLAN_PREVIEW
        and never ran the turn — an explicit repo forces `cap.risk` to write in `_route_or_resume`,
        so a read-only conversation bought a plan preview, an approval card, a clone and a PR."""
        import workflows
        bs = {"name": "brainstorm", "kind": "custom", "risk": "read"}
        self.assertIsNone(workflows._repo_of({"cap": bs, "repo": "otto"}))
        # Every other run is untouched — this must not have become a general repo kill switch.
        self.assertEqual(workflows._repo_of({"cap": {"name": "worker"}, "repo": "otto"}), "otto")
        self.assertIsNone(workflows._repo_of({"cap": {"name": "worker"}}))

    def test_brainstorm_never_decomposes_into_steps(self):
        """Plan-then-execute WINS over the ladder outright (`if plan_list:`), so with both
        toggles on the brainstorm turn never ran at all — measured: the musing was replaced by a
        decomposition into atomic steps, each with its own verify ladder."""
        import workflows
        bs = {"name": "brainstorm", "kind": "custom", "risk": "read"}
        other = {"name": "worker", "kind": "custom", "risk": "write"}
        self.assertFalse(workflows._may_plan_steps(False, "on", None, False, bs))
        # The control: identical arguments, ordinary cap — otherwise this passes for any reason.
        self.assertTrue(workflows._may_plan_steps(False, "on", None, False, other))
        # And the three pre-existing exclusions still hold.
        self.assertFalse(workflows._may_plan_steps(True, "on", None, False, other))   # runbook
        self.assertFalse(workflows._may_plan_steps(False, "off", None, False, other))
        self.assertFalse(workflows._may_plan_steps(False, "on", "otto", False, other))  # repo
        self.assertFalse(workflows._may_plan_steps(False, "on", None, True, other))   # sub-task

    def test_the_composer_disables_the_losing_control_rather_than_ignoring_it(self):
        """The workflow resolves every conflict on its own, so the UI is not a safety control —
        it is there because a toggle that silently does nothing is the bug being fixed."""
        html = ui_src()
        self.assertIn("function applyModeExclusions(){", html)
        # Wired to both controls, not just the one that changed last.
        self.assertIn('if(["repopick","bscheck"].includes(e.target.id))', html)
        # ...and re-applied when the session binding changes the brainstorm lock.
        i = html.index("function applyBrainstorm(){")
        self.assertIn("applyModeExclusions();", html[i:i + 900])

    # --- the composer toggle ---------------------------------------------------------------
    def test_the_toggle_is_expressed_as_a_pin_and_an_explicit_slash_wins(self):
        html = ui_src()
        self.assertIn('id="bscheck"', html)
        # The fallback must be guarded on `!pin`, i.e. a typed "/assistant …" outranks a toggle
        # the user set three messages ago.
        self.assertIn("if(!pin && selectedBrainstorm()){", html)
        i = html.index("const slash=parseSlash(text);")
        self.assertLess(i, html.index("if(!pin && selectedBrainstorm()){"),
                        "the toggle must be applied AFTER the slash pin is resolved")
        # `const pin` would make the fallback a TypeError at runtime and the mode dead on arrival.
        self.assertIn("let pin=slash?slash.cap:null", html)
        # A bound session locks it, rather than leaving a live checkbox that does nothing.
        self.assertIn("applyBrainstorm();", html)
        self.assertIn("c.disabled=true;", html)


class StageTimingWiringTests(unittest.TestCase):
    """The workflow half of issue #129: the stage map is computed on every run and, until now,
    reached nothing durable. These read the pipeline source (four files, via
    `test_support.workflow_src()`) because the write is one kwarg on an activity payload — a
    behavioural test would need a full Temporal run per path, and the paths that matter most are
    the terminal ones a happy-path run never takes."""

    def test_every_attempt_audit_carries_the_stage_map(self):
        """`_audit_attempt` is the ONE funnel every attempt row goes through, and the only write
        EVERY run makes — a clean run writes no terminal row at all. Put the map anywhere else
        and the runs that complete normally, which is most of them, record nothing."""
        src = workflow_src()
        i = src.index("record_attempt, {**payload")
        self.assertIn('"times": dict(self._times)', src[i:i + 200],
                      "the attempt audit no longer carries self._times — every clean run's "
                      "stage timings die with its Temporal execution again")

    def test_every_terminal_finalize_carries_the_stage_map(self):
        """A needs-human run's terminal row is the only write made with RUN already closed, so
        it is the richest snapshot the trail ever gets. There are six `finalize_terminal` call
        sites across three files and they are copies of each other — one missed is one whole
        class of failure (a gate timeout, a dead swarm child) recording no timings at all."""
        src = workflow_src()
        sites = [m.start() for m in re.finditer(r"\bfinalize_terminal,\n", src)]
        self.assertGreaterEqual(len(sites), 5, "the call sites moved — re-point this guard")
        for i in sites:
            payload = src[i:i + 500]
            self.assertIn('"times": self._times', payload,
                          "a finalize_terminal payload at offset %d drops the stage map" % i)

    def test_the_map_is_snapshotted_not_handed_over_live(self):
        """`self._times` is mutated for the rest of the run. The attempt payload is built inside
        a dict literal Temporal serializes immediately, but copying says so — and the alternative
        reads as safe right up until someone moves the build above the `execute_activity`."""
        self.assertIn("dict(self._times)", workflow_src())

    def test_the_stage_labels_the_pipeline_opens_are_all_known_to_the_aggregate(self):
        """`audit.STAGE_ORDER` is the display order for the Admin table and the run drawer. A
        label the pipeline opens but the list doesn't know still reports (it sorts last), but it
        reports in the wrong place — so the two must be kept in step deliberately."""
        import audit
        opened = set(re.findall(r'self\._enter\("([A-Z]+)"\)', workflow_src()))
        self.assertTrue(opened, "no _enter calls found — the reader is pointed at the wrong src")
        self.assertEqual(opened - set(audit.STAGE_ORDER), set(),
                         "a pipeline stage is missing from audit.STAGE_ORDER")


class TraceRunAttributionTests(unittest.TestCase):
    """Issue #128's attribution half, at the two places a run's id is DROPPED: a ContextVar does
    not cross a thread, so anything Otto spawns has to carry the context over explicitly or its
    traces land anonymous. Source guards, because both are threads inside an activity and the
    behaviour is pinned in `test_memory.TraceLogTests`."""

    def test_the_supervisor_watcher_thread_carries_the_context(self):
        src = inspect.getsource(supervisor.Supervisor._thread_spawn)
        self.assertIn("copy_context()", src,
                      "the watcher is spawned bare — every [SUPERVISE] line loses its run id")
        self.assertIn("ctx.run", src)

    def test_each_plan_wave_step_gets_its_OWN_context_copy(self):
        """A `Context` cannot be run twice concurrently, so one copy shared across the wave is
        not an option — it has to be per submit."""
        src = inspect.getsource(plans)
        i = src.index("ThreadPoolExecutor(max_workers=len(wave))")
        body = src[i:i + 700]
        self.assertIn("contextvars.copy_context().run", body)
        self.assertIn("for s in wave", body)
