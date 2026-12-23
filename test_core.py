"""Otto unit tests — config, docs ratchets, routing and capabilities.

Shared fixtures and the reason this suite is split by layer: test_support.py.
"""
import ast
import glob
import contextlib
import inspect
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import claude_cli
import config
import conventions
import engine
import gateway
import registry
import workspace
import storage

try:                                       # the Temporal layer — absent under a bare python3
    import activities   # noqa: F401 - the import IS the probe; deleting it strands _HAS_TEMPORAL True
    import workflows    # noqa: F401 - and every Temporal test then fails instead of self-skipping
    _HAS_TEMPORAL = True
except Exception:  # noqa: BLE001
    _HAS_TEMPORAL = False

from test_support import setUpModule  # noqa: F401 - unittest calls it per module
from test_support import server_src
from test_support import (_Cap, _FAKE_MCP_SERVER, _cap_stub, _fake_embed, _patched_registry_dirs, _storage_hammer, ui_src, workflow_src)  # noqa: F401


class TemporalLayerPresentTests(unittest.TestCase):
    """Temporal is the only production path. Without `temporalio` its tests skip or die on
    import, and this is the one failure in that noise that names the fix."""

    def test_temporalio_is_importable(self):
        try:
            import temporalio  # noqa: F401
        except ImportError:
            self.fail("temporalio is not importable, so the Temporal tests in this run skipped or "
                      "errored on import. Run the suite with ./.venv/bin/python -m unittest")


class AuthoredPlanTests(unittest.TestCase):
    """engine.run_plan executing a graph a HUMAN wrote rather than one plan_steps invented."""

    def setUp(self):
        # Stub the synthesis call like RunPlanTests does — otherwise every case here makes a real
        # gateway call to fold the step outputs together.
        self._complete, self._trace = engine.gateway.complete, engine.trace
        engine.gateway.complete = lambda task, prompt: "SYNTH"
        engine.trace = lambda *a, **k: None

    def tearDown(self):
        engine.gateway.complete, engine.trace = self._complete, self._trace

    def _cap(self, name="exec", risk="read"):
        c = registry.Capability("agent", name, "executes")
        c.risk = risk
        return c

    def _steps(self, *specs):
        return [{"id": sid, "goal": f"goal {sid}", "context": "", "needs": list(needs),
                 "produces": sid, "done_when": "", "cap": cap}
                for sid, cap, needs in specs]

    def _ladder(self, record, passed=True):
        def fake(request, cap, wid, **k):
            record.append((wid, cap.name, k.get("write_escalate")))
            return {"result": f"out-{cap.name}", "passed": passed, "critique": "nope",
                    "cost": 0, "tokens_out": 0, "attempts": 1}
        return fake

    def test_each_step_runs_on_its_own_capability(self):
        seen = []
        caps = {"vpn": self._cap("vpn"), "k8s": self._cap("k8s")}
        orig = engine._run_ladder
        engine._run_ladder = self._ladder(seen)
        try:
            engine.run_plan("task", self._cap("default"),
                            self._steps(("s1", "vpn", ()), ("s2", "k8s", ("s1",))),
                            wid="w1", replan=False, resolve_cap=lambda n: caps.get(n))
        finally:
            engine._run_ladder = orig
        self.assertEqual([c for _, c, _ in seen], ["vpn", "k8s"])

    def test_a_step_with_no_cap_of_its_own_runs_on_the_runs_cap(self):
        seen = []
        orig = engine._run_ladder
        engine._run_ladder = self._ladder(seen)
        try:
            engine.run_plan("task", self._cap("default"), self._steps(("s1", "", ())),
                            wid="w1", replan=False, resolve_cap=lambda n: None)
        finally:
            engine._run_ladder = orig
        self.assertEqual([c for _, c, _ in seen], ["default"])

    def test_an_unresolvable_step_cap_aborts_before_anything_runs(self):
        # Failing at step 7 of 8 has already spent the money and half-applied the work.
        seen = []
        orig = engine._run_ladder
        engine._run_ladder = self._ladder(seen)
        try:
            with self.assertRaises(ValueError) as cm:
                engine.run_plan("task", self._cap(),
                                self._steps(("s1", "", ()), ("s2", "ghost", ("s1",))),
                                wid="w1", replan=False, resolve_cap=lambda n: None)
        finally:
            engine._run_ladder = orig
        self.assertIn("ghost", str(cm.exception))
        self.assertEqual(seen, [])                 # nothing ran

    def test_a_plan_past_its_hard_budget_starts_no_further_wave(self):
        seen = []

        def costly(request, cap, wid, **k):
            seen.append(wid)
            return {"result": "out", "passed": True, "critique": "", "cost": 0,
                    "tokens_out": 5000, "attempts": 1}
        orig = engine._run_ladder
        engine._run_ladder = costly
        try:
            out = engine.run_plan("task", self._cap(),
                                  self._steps(("s1", "", ()), ("s2", "", ("s1",))), wid="w1",
                                  settings={"budget_hard_tokens": 1000, "budget_hard_usd": 0})
        finally:
            engine._run_ladder = orig
        self.assertEqual(len(seen), 1, "the second wave ran past the ceiling")
        self.assertTrue(out["budget_stop"])
        self.assertFalse(out["passed"])

    def test_a_human_authored_graph_is_never_rewritten_by_a_replan(self):
        # The steps ARE the intent; substituting LLM-invented ones would deliver something the
        # author never approved.
        replans = []
        orig_ladder, orig_replan = engine._run_ladder, engine.replan_steps
        engine._run_ladder = self._ladder([], passed=False)
        engine.replan_steps = lambda *a, **k: replans.append(a) or []
        try:
            out = engine.run_plan("task", self._cap(), self._steps(("s1", "", ()), ("s2", "", ("s1",))),
                                  wid="w1", replan=False)
        finally:
            engine._run_ladder, engine.replan_steps = orig_ladder, orig_replan
        self.assertEqual(replans, [])              # the planner was never consulted
        self.assertFalse(out["passed"])            # it stops for a human instead
        self.assertEqual(out["replans"], 0)

    def test_an_llm_authored_plan_still_replans(self):
        # The counterpart: the existing behaviour must be untouched when nobody authored it.
        calls = []
        orig_ladder, orig_replan = engine._run_ladder, engine.replan_steps
        engine._run_ladder = self._ladder([], passed=False)
        engine.replan_steps = lambda *a, **k: calls.append(1) or []
        try:
            engine.run_plan("task", self._cap(), self._steps(("s1", "", ()), ("s2", "", ("s1",))),
                            wid="w1")
        finally:
            engine._run_ladder, engine.replan_steps = orig_ladder, orig_replan
        self.assertEqual(len(calls), 1)

    def test_escalation_is_on_exactly_when_replan_is_off(self):
        # With no tail repair coming, escalating the model IS the recovery — and vice versa, an
        # LLM plan keeps its steps local and re-plans instead (issue #172).
        for replan, expected in ((False, True), (True, False)):
            seen = []
            orig = engine._run_ladder
            engine._run_ladder = self._ladder(seen)
            try:
                engine.run_plan("t", self._cap(), self._steps(("s1", "", ())), wid="w1",
                                replan=replan)
            finally:
                engine._run_ladder = orig
            self.assertEqual(seen[0][2], expected, f"replan={replan}")


class RiskTests(unittest.TestCase):
    def test_known_overrides(self):
        self.assertEqual(registry.classify("sre-minion", ""), "write")
        self.assertEqual(registry.classify("board-status", ""), "read")

    def test_write_hint(self):
        self.assertEqual(registry.classify("xyz", "create a new thing"), "write")

    def test_read_hint(self):
        self.assertEqual(registry.classify("xyz", "status overview report"), "read")

    def test_unknown_defaults_to_write(self):
        # neutral, unrecognised -> gated (safe default)
        self.assertEqual(registry.classify("frobnicate", "does a thing"), "write")


class ScoreTests(unittest.TestCase):
    def test_pasted_url_tokens_do_not_inflate_score(self):
        # A pasted build URL's path segments must not be counted as keyword hits, or a
        # topic-matching read cap gets unfairly boosted over the cap that does the action.
        cap = registry.Capability("skill", "terraform-reviewer",
                                  "reviews terraform infrastructure plan changes")
        with_url = ("create a ticket "
                    "https://ci.example.com/buildConfiguration/Deploy_Infrastructure_TerraformPlan")
        without = "create a ticket"
        self.assertEqual(cap.score(with_url), cap.score(without))

    def test_real_words_still_score(self):
        cap = registry.Capability("skill", "x", "terraform infrastructure plan review")
        self.assertGreater(cap.score("review the terraform plan"), 0)


class FrontmatterTests(unittest.TestCase):
    def test_folded_description(self):
        text = "---\nname: foo\ndescription: >\n  hello\n  world\nmodel: sonnet\n---\nbody"
        fm = registry._parse_frontmatter(text)
        self.assertEqual(fm["name"], "foo")
        self.assertIn("hello world", fm["description"])

    def test_no_frontmatter(self):
        self.assertEqual(registry._parse_frontmatter("just text"), {})


class AssistantWriteRedirectTests(unittest.TestCase):
    """The write-intent guard on the general assistant must REDIRECT to the general worker,
    not just bump risk — the assistant's prompt forbids acting, so a gated assistant run would
    still refuse the task (the fresh-install 'asked for permission conversationally' failure)."""

    def _caps(self, worker_enabled=True, doer_enabled=True):
        a, w, d = (registry._general_assistant(), registry._general_worker(),
                   registry._general_doer())
        w.enabled, d.enabled = worker_enabled, doer_enabled
        return a, w, [a, w, d]

    def setUp(self):
        self.routed = []
        self._route = engine.route
        self.pick = config.DOER_CAP
        def fake_route(request, caps, project_root=None, single=False):
            self.assertTrue(single)     # one sample, no keyword fallback (see the next test)
            self.routed.append((request, [c.name for c in caps]))
            return next((c for c in caps if c.name == self.pick), None)
        engine.route = fake_route

    def tearDown(self):
        engine.route = self._route

    def test_the_router_picks_between_the_two_fallbacks(self):
        # A keyword guess missed "issue 641" and "fix auth.py" a review round at a time; the
        # router's FALLBACK clause is where the split is written down and regress-tested.
        a, w, caps = self._caps()
        self.assertIs(engine.assistant_write_redirect(a, caps, "email my landlord"), caps[2])
        self.assertEqual(self.routed, [("email my landlord", ["worker", "doer"])])
        self.pick = config.WORKER_CAP
        self.assertIs(engine.assistant_write_redirect(a, caps, "work on issue 641"), w)

    def test_a_repo_name_alone_does_not_make_it_code_work(self):
        # "email the team the otto release notes" names a repo and is not a code change.
        a, _, caps = self._caps()
        req = "email the team the otto release notes"
        self.assertIs(engine.assistant_write_redirect(a, caps, req), caps[2])
        self.assertEqual(self.routed, [(req, ["worker", "doer"])])

    def test_a_router_that_answers_nothing_keeps_the_worker(self):
        a, w, caps = self._caps()
        self.pick = None
        self.assertIs(engine.assistant_write_redirect(a, caps, "email my landlord"), w)
        def boom(*a_, **k):
            raise RuntimeError("endpoint down")
        engine.route = boom
        self.assertIs(engine.assistant_write_redirect(a, caps, "email my landlord"), w)

    def test_the_other_fallback_stands_in_when_one_is_disabled(self):
        a, w, caps = self._caps(doer_enabled=False)
        self.assertIs(engine.assistant_write_redirect(a, caps, "email my landlord"), w)
        a, _, caps = self._caps(worker_enabled=False)
        self.assertIs(engine.assistant_write_redirect(a, caps, "fix #12"), caps[2])
        self.assertEqual(self.routed, [])

    def test_non_assistant_read_cap_keeps_plain_risk_bump(self):
        _, _, caps = self._caps()
        cli = registry.Capability("skill", "ci-cli", "reads builds")
        self.assertIsNone(engine.assistant_write_redirect(cli, caps))

    def test_no_redirect_when_both_fallbacks_disabled_or_missing(self):
        a, _, caps = self._caps(worker_enabled=False, doer_enabled=False)
        self.assertIsNone(engine.assistant_write_redirect(a, caps))
        self.assertIsNone(engine.assistant_write_redirect(a, [a]))
        self.assertIsNone(engine.assistant_write_redirect(None, caps))


class DoctorTests(unittest.TestCase):
    """Environment doctor (portability): the catalogue/config checks are pure — they must flag
    the silent fresh-install degradations (stock-only catalogue, unresolvable loop caps)."""

    def _cap(self, name, source="builtin", enabled=True, general=False):
        c = registry.Capability("agent", name, "does things")
        c.source, c.enabled, c.general = source, enabled, general
        return c

    def _full(self):
        import doctor
        loops = [self._cap(n, source="stock") for n in
                 (config.QA_CAP, config.REVIEW_CAP, config.WORKER_CAP)]
        return doctor, loops

    def test_temporal_is_looked_for_where_run_sh_starts_it(self):
        doctor, _ = self._full()
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}), \
                mock.patch.object(doctor.shutil, "which", lambda n: "/usr/bin/" + n), \
                mock.patch.object(doctor, "_temporal_answers", lambda: up):
            up = True
            self.assertEqual(doctor.check_temporal()["status"], "warn", "someone else's server")
            up = False
            c = doctor.check_temporal()
            self.assertEqual(c["status"], "fail", "one on PATH is not the one run.sh starts")
            self.assertNotIn("server.py", c["hint"])     # there is no run path without Temporal
            cli = os.path.join(home, ".temporalio", "bin", "temporal")
            os.makedirs(os.path.dirname(cli))
            with open(cli, "w"):
                pass
            os.chmod(cli, 0o755)
            self.assertEqual(doctor.check_temporal()["status"], "ok")

    def test_catalogue_empty_fails_and_stock_only_warns(self):
        doctor, loops = self._full()
        self.assertEqual(doctor.check_catalogue([])["status"], "fail")
        stock_only = loops + [self._cap("assistant", source="stock", general=True)]
        c = doctor.check_catalogue(stock_only)
        self.assertEqual(c["status"], "warn")
        self.assertIn("~/.claude", c["hint"])            # the fix is actionable, not just a flag
        with_user = stock_only + [self._cap("sre-minion")]
        self.assertEqual(doctor.check_catalogue(with_user)["status"], "ok")

    def test_config_caps_resolve_or_warn(self):
        doctor, loops = self._full()
        self.assertEqual(doctor.check_config_caps(loops)["status"], "ok")
        missing = [c for c in loops if c.name != config.REVIEW_CAP]
        c = doctor.check_config_caps(missing)
        self.assertEqual(c["status"], "warn")
        self.assertIn(config.REVIEW_CAP, c["detail"])
        disabled = list(loops)
        disabled[0].enabled = False
        self.assertEqual(doctor.check_config_caps(disabled)["status"], "warn")

    def test_socket_mode_names_the_missing_package(self):
        # Issue #59: slack_socket soft-imports `websockets` and degrades to the 60s poll with a
        # trace line. An operator who set the app token gets poll latency and no diagnosis, and
        # the doctor — the one place that exists to make a silent degradation loud — said nothing.
        import doctor
        import slack_socket
        self.addCleanup(setattr, slack_socket, "APP_TOKEN", slack_socket.APP_TOKEN)
        self.addCleanup(setattr, slack_socket, "OK", slack_socket.OK)

        slack_socket.APP_TOKEN = ""
        self.assertEqual(doctor.check_socket_mode()["status"], "ok")   # not configured: fine

        slack_socket.APP_TOKEN = "xapp-1-A-B-c"
        slack_socket.OK = False
        c = doctor.check_socket_mode()
        self.assertEqual(c["status"], "warn")
        self.assertIn("websockets", c["detail"])
        self.assertIn("requirements.txt", c["hint"])                   # actionable, not a flag

        slack_socket.OK = True
        self.assertEqual(doctor.check_socket_mode()["status"], "ok")

    def test_every_doctor_check_is_wired_into_run_checks(self):
        # A check nobody calls is the same silence it was written to break.
        import ast
        src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "doctor.py")
        with open(src) as fh:
            tree = ast.parse(fh.read())
        defined = {n.name for n in tree.body
                   if isinstance(n, ast.FunctionDef) and n.name.startswith("check_")}
        run = next(n for n in tree.body
                   if isinstance(n, ast.FunctionDef) and n.name == "run_checks")
        called = {n.func.id for n in ast.walk(run)
                  if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        self.assertEqual(defined - called, set(),
                         "doctor checks that run_checks never calls")

    def test_models_check_probes_only_used_local_models(self):
        import doctor
        probed = []

        class FakeGateway:
            backend_of = staticmethod(gateway.backend_of)
            is_local = staticmethod(gateway.is_local)

            @staticmethod
            def load():
                return {"pool": [{"name": "claude-sonnet", "provider": "claude"},
                                 {"name": "qwen", "provider": "openai", "base_url": "http://x"},
                                 {"name": "idle-local", "provider": "openai", "base_url": "http://y"}],
                        "assign": {"routing": "qwen", "execution": "claude-sonnet"},
                        "cap_local_exec": {}}

            @staticmethod
            def exec_model_entry(cap_name=None, cfg=None):
                return {"name": "claude-sonnet", "provider": "claude"}

            @staticmethod
            def test_model(name):
                probed.append(name)
                return {"ok": False, "detail": "connection refused"}
        c = doctor.check_models(FakeGateway)
        self.assertEqual(probed, ["qwen"])               # idle-local isn't assigned anywhere
        self.assertEqual(c["status"], "warn")
        self.assertIn("qwen", c["detail"])

    def test_summary_counts(self):
        import doctor
        checks = [doctor._check("a", "ok", ""), doctor._check("b", "warn", ""),
                  doctor._check("c", "fail", "")]
        self.assertEqual(doctor.summary(checks), {"fails": 1, "warns": 1})

    def test_exec_tool_call_probe_flags_a_rejecting_local_server(self):
        # The Mistral-24b-on-vLLM failure: reachable server, tools param rejected -> every
        # execution silently on Claude. The doctor must say so; a Claude exec never probes.
        import doctor
        probed = []
        orig = doctor._probe_tool_calls
        doctor._probe_tool_calls = lambda m, gw: (probed.append(m["name"]) or
                                                  (False, "--enable-auto-tool-choice missing"))

        class LocalExec:
            is_local = staticmethod(gateway.is_local)

            @staticmethod
            def load():
                return {}

            @staticmethod
            def exec_model_entry(cap_name=None, cfg=None):
                return {"name": "mistral-24b", "provider": "openai", "base_url": "http://x",
                        "model": "mistral"}

        class ClaudeExec(LocalExec):
            @staticmethod
            def exec_model_entry(cap_name=None, cfg=None):
                return {"name": "claude-sonnet", "provider": "claude"}
        try:
            c = doctor.check_exec_tool_calls(LocalExec)
            self.assertEqual(c["status"], "warn")
            self.assertIn("re-dispatches to Claude", c["detail"])
            self.assertIn("--enable-auto-tool-choice", c["hint"])
            self.assertEqual(probed, ["mistral-24b"])
            self.assertEqual(doctor.check_exec_tool_calls(ClaudeExec)["status"], "ok")
            self.assertEqual(probed, ["mistral-24b"])      # claude exec never probes
        finally:
            doctor._probe_tool_calls = orig


class StockCapabilityTests(unittest.TestCase):
    """Capabilities bundled with Otto (capabilities/*.md), loaded as source='stock'."""

    def test_bundled_files_discovered_as_stock_custom_caps(self):
        stock = {name: (desc, body, path, tier)
                 for name, desc, body, path, tier, _k in registry.stock_caps()}
        # The bundled tier must be present with a real body and description.
        for name in ("product-manager", "qa-tester", "code-reviewer", "event-finder"):
            self.assertIn(name, stock, f"{name}.md should ship in capabilities/bundled/")
            desc, body, path, tier = stock[name]
            self.assertEqual(tier, "bundled")
            self.assertTrue(desc.strip(), "description parsed from frontmatter")
            self.assertNotIn("---", body[:4], "frontmatter must be stripped from the body")
            self.assertTrue(body.strip())
        # The optional catalog is discovered too, tagged with its tier.
        for name in ("researcher", "technical-writer", "github-ticket-refiner",
                     "empirical-investigation", "design-doc", "explain-like-a-story"):
            self.assertIn(name, stock, f"{name}.md should ship in capabilities/optional/")
            self.assertEqual(stock[name][3], "optional")

    def test_stock_caps_carry_no_operator_specific_context(self):
        # Stock caps ship to every install; one lifted from a personal skill must not keep its
        # author's paths, org or infra, or it instructs a stranger's run to use them.
        for name, desc, body, _p, _t, _k in registry.stock_caps():
            text = (desc + body).lower()
            for leak in ("uneeq", "matias", "~/repositories", "claude-notes", "ripley", "mosaic"):
                self.assertNotIn(leak, text, f"{name} leaks operator context: {leak}")

    def test_lifted_stock_caps_pin_their_risk(self):
        by_name = {c.name: c for c in registry.load() if c.source == "stock"}
        for name, risk in (("github-ticket-refiner", "write"), ("design-doc", "write"),
                           ("empirical-investigation", "read"), ("explain-like-a-story", "read"),
                           ("event-finder", "read")):
            if name in by_name:   # a same-named user cap shadows the stock copy on this install
                self.assertEqual(by_name[name].risk, risk, name)
            self.assertEqual(registry.classify(name, ""), risk, name)

    def test_load_tags_stock_caps_and_makes_them_gated_custom(self):
        by_name = {c.name: c for c in registry.load()}
        for name in ("product-manager", "qa-tester", "technical-writer"):
            c = by_name[name]
            self.assertEqual(c.source, "stock")
            self.assertEqual(c.kind, "custom")            # runs as an inlined prompt, not a subagent
            self.assertEqual(c.risk, "write")             # all mutate → the approval gate fires
            self.assertIn("{request}", c.prompt or "")    # invocation substitutes the request
            self.assertTrue(c.path)                        # local runtime can inline the source
        self.assertEqual(by_name["code-reviewer"].risk, "read")   # strict read-only reviewer

    def test_product_manager_is_scoped_to_management_not_implementation(self):
        # Both the router-facing description AND the executing prompt must carry the scope
        # boundary — the description steers Router #1, the body stops a misrouted PM from
        # implementing the ticket itself (PR #194/#195).
        stock = {name: (desc, body) for name, desc, body, _p, _t, _k in registry.stock_caps()}
        desc, body = stock["product-manager"]
        self.assertIn("never implements", desc.lower())
        self.assertIn("you never implement them", body.lower())
        self.assertIn("never run `git`", body.lower())

    def test_review_cap_default_resolves_to_a_bundled_cap(self):
        # Portability: the review loop's default must be self-contained on a fresh install,
        # never a user ~/.claude cap (the old github-pr-review default was unresolvable there).
        by_name = {c.name: c for c in registry.load()}
        self.assertIn(config.REVIEW_CAP, by_name)
        self.assertEqual(by_name[config.REVIEW_CAP].source, "stock")
        self.assertEqual(by_name[config.REVIEW_CAP].tier, "bundled")

    def test_optional_tier_defaults_disabled_until_policy_enables(self):
        caps = [c for c in registry.load() if c.source == "stock"]
        registry.apply_policy(caps, {})
        by_name = {c.name: c for c in caps}
        self.assertFalse(by_name["researcher"].enabled)            # opt-in catalog: default OFF
        self.assertTrue(by_name["code-reviewer"].enabled)          # bundled: default ON
        self.assertTrue(by_name["qa-tester"].enabled)
        # A plain `enabled` policy override (the Admin toggle) opts an optional cap in.
        registry.apply_policy(caps, {"capabilities": {"researcher": {"enabled": True}}})
        self.assertTrue(by_name["researcher"].enabled)

    def test_user_home_cap_of_same_name_wins_over_stock(self):
        # Precedence: a user ~/.claude cap shadows the bundled stock copy (first-wins de-dupe).
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        with open(os.path.join(tmp, "qa-tester.md"), "w") as f:
            f.write("---\nname: qa-tester\ndescription: user override\n---\nbody\n")
        empty = os.path.join(tmp, "none")
        with _patched_registry_dirs(agents=tmp, skills=empty, plugins=empty, custom=empty, projects=empty):
            by_name = {c.name: c for c in registry.load()}
        c = by_name["qa-tester"]
        self.assertEqual(c.kind, "agent")                  # the user's agent wins…
        self.assertNotEqual(c.source, "stock")             # …not the bundled stock cap
        # product-manager has no user override, so the stock copy still surfaces.
        self.assertEqual(by_name["product-manager"].source, "stock")


class ClarifyParseTests(unittest.TestCase):
    """Pure parse of the clarify-tier reply (no LLM). Biased toward proceeding so a weak local
    model on the clarify tier doesn't dead-end a clear request in awaiting_clarification."""

    def test_ok_means_no_question(self):
        self.assertIsNone(engine._parse_clarification("OK"))
        self.assertIsNone(engine._parse_clarification("ok, this is clear"))
        self.assertIsNone(engine._parse_clarification(""))
        self.assertIsNone(engine._parse_clarification(None))

    def test_declarative_affirmations_proceed(self):
        # No '?' -> not a real question, even if the model didn't say the literal OK.
        self.assertIsNone(engine._parse_clarification("The request is clear enough to proceed."))
        self.assertIsNone(engine._parse_clarification("No clarification needed."))
        self.assertIsNone(engine._parse_clarification("None."))

    def test_strips_leaked_reasoning(self):
        # qwen/gemma reasoning leak: <think> block then an OK verdict must still proceed.
        self.assertIsNone(engine._parse_clarification(
            "<think>The user gave a PR URL, that's enough.</think>OK"))
        # …and a leaked think block with no real question proceeds too.
        self.assertIsNone(engine._parse_clarification(
            "<think>Hmm, should I ask which files?</think>The request looks complete."))

    def test_real_question_is_kept(self):
        q = engine._parse_clarification("Which environment should I target, dev or staging?")
        self.assertEqual(q, "Which environment should I target, dev or staging?")
        # …even after a reasoning block is stripped.
        self.assertEqual(
            engine._parse_clarification("<think>ambiguous env</think>Which environment?"),
            "Which environment?")

    def test_unwraps_fenced_reply(self):
        self.assertIsNone(engine._parse_clarification("```\nOK\n```"))


class DecomposeTests(unittest.TestCase):
    """The planner end-to-end with the model call stubbed — maps indices back to caps,
    dedupes, and only fans out at 2+ independent sub-tasks."""

    def setUp(self):
        self._orig = engine.gateway.complete
        self._trace = engine.trace
        engine.trace = lambda *a, **k: None

    def tearDown(self):
        engine.gateway.complete = self._orig
        engine.trace = self._trace

    def _caps(self):
        return [registry.Capability("skill", "ci-cli", "read CI builds and logs"),
                registry.Capability("skill", "github-issue", "create a GitHub issue"),
                registry.Capability("skill", "slack-maintenance-thread", "post to Slack")]

    def test_fans_out_into_mapped_caps(self):
        engine.gateway.complete = lambda task, prompt: "0: check the build\n1: open a ticket"
        tasks = engine.decompose("check the build and open a ticket", self._caps())
        self.assertEqual([t["cap"].name for t in tasks], ["ci-cli", "github-issue"])
        self.assertEqual(tasks[0]["request"], "check the build")

    def test_single_task_returns_empty(self):
        engine.gateway.complete = lambda task, prompt: "SINGLE"
        self.assertEqual(engine.decompose("just check the build", self._caps()), [])

    def test_a_lone_subtask_is_not_a_swarm(self):
        # One parseable line isn't a fan-out — fall back to the single-capability path.
        engine.gateway.complete = lambda task, prompt: "1: open a ticket"
        self.assertEqual(engine.decompose("open a ticket", self._caps()), [])

    def test_dedupes_identical_subtasks(self):
        engine.gateway.complete = lambda task, prompt: "1: open a ticket\n1: open a ticket\n2: post to slack"
        tasks = engine.decompose("x", self._caps())
        self.assertEqual([t["cap"].name for t in tasks], ["github-issue", "slack-maintenance-thread"])

    def test_no_fanout_when_catalogue_too_small(self):
        engine.gateway.complete = lambda task, prompt: "0: a\n0: b"
        self.assertEqual(engine.decompose("x", self._caps()[:1]), [])


class BoardTicketFanOutTests(unittest.TestCase):
    """A board ticket's fenced body IS its request, so its wording decides fan-out like any other
    request's — a fence exemption reopened issue #198 for every board-ingress run."""

    def setUp(self):
        self._orig = engine.gateway.complete

    def tearDown(self):
        engine.gateway.complete = self._orig

    def _caps(self):
        return [registry.Capability("skill", "research-web", "research the build"),
                registry.Capability("skill", "slack-message", "post to Slack")]

    def test_a_marker_in_the_ticket_body_suppresses(self):
        import board
        issue = {"number": 7, "title": "Hawkes Bay events",
                 "body": "Check online for events. Post to Slack only if you find something."}
        req = board.issue_to_request(issue, {})["request"]
        engine.gateway.complete = lambda task, prompt: self.fail("plan call spent")
        self.assertEqual(engine.decompose(req, self._caps()), [])

    def test_an_independent_ticket_still_fans_out(self):
        import board
        issue = {"number": 7, "title": "Check the build and post an update", "body": ""}
        req = board.issue_to_request(issue, {})["request"]
        engine.gateway.complete = lambda task, prompt: "0: check the build\n1: post an update"
        self.assertEqual([t["cap"].name for t in engine.decompose(req, self._caps())],
                         ["research-web", "slack-message"])


class MultiRepoDecomposeTests(unittest.TestCase):
    """A change spanning several registered repos splits one part per repo (web-8a2764b8: a
    three-repo issue linked by URL alone ran as ONE vllm run, which rightly refused to ship
    half of it). The planner must read the LINKED content, not the one-line pointer."""

    ISSUE = {"slug": "acme/vllm", "number": 42, "url": "https://github.com/acme/vllm/issues/42",
             "title": "Add authz service",
             "body": "**vllm repo**: new service.\n**infra repo**: provider entry.\n"
                     "**teamcity repo**: image build."}
    REPOS = [{"name": n, "path": f"/r/{n}", "origin": f"git@github.com:acme/{n}.git"}
             for n in ("infra", "teamcity", "vllm", "dhop")]
    REPLY = ("0: [repo=infra] add the provider\n0: [repo=teamcity] add the image build\n"
             "0: [repo=vllm] add the service and policy")

    def setUp(self):
        import routing
        self.routing = routing
        self.prompts = []
        patches = [mock.patch.object(engine.gateway, "complete",
                                     side_effect=lambda t, p: self.prompts.append(p) or self.REPLY),
                   mock.patch.object(workspace, "git_repos", return_value=self.REPOS),
                   mock.patch.object(workspace, "linked_issue", return_value=self.ISSUE),
                   mock.patch.object(routing, "trace", lambda *a, **k: None)]
        for pt in patches:
            pt.start()
            self.addCleanup(pt.stop)

    def _caps(self):
        return [registry.Capability("agent", "sre-minion", "implement a GitHub issue end to end"),
                registry.Capability("skill", "github-issue", "create a GitHub issue")]

    def test_linked_issue_content_reaches_the_planner(self):
        engine.decompose("Work on this https://github.com/acme/vllm/issues/42", self._caps())
        self.assertIn("provider entry", self.prompts[0])
        self.assertRegex(self.prompts[0], r"\|\|\|[^|]*provider entry[^|]*\|\|\|")
        self.assertIn("infra, teamcity, vllm", self.prompts[0])
        self.assertNotIn("dhop", self.prompts[0])

    def test_without_the_fetch_the_planner_sees_only_the_pointer(self):
        with mock.patch.object(workspace, "linked_issue", return_value=None):
            engine.decompose("Work on this https://github.com/acme/vllm/issues/42", self._caps())
        self.assertNotIn("provider entry", self.prompts[0])
        self.assertNotIn("[repo=", self.prompts[0])

    def test_one_part_per_repo_in_merge_order_each_briefed(self):
        tasks = engine.decompose("Work on this https://github.com/acme/vllm/issues/42", self._caps())
        self.assertEqual([t["repo"] for t in tasks], ["infra", "teamcity", "vllm"])
        self.assertTrue(tasks[0]["request"].startswith("add the provider"))
        for t in tasks:
            self.assertIn("Merge order: infra → teamcity → vllm", t["request"])
            self.assertIn(f"Change ONLY `{t['repo']}`", t["request"])
            self.assertIn(self.ISSUE["url"], t["request"])

    def test_a_repeated_repo_is_folded_into_one_part(self):
        self.REPLY = ("0: [repo=infra] add the provider\n0: [repo=infra] add the ECR repo\n"
                      "0: [repo=vllm] add the service")
        tasks = engine.decompose("Work on this https://github.com/acme/vllm/issues/42", self._caps())
        self.assertEqual([t["repo"] for t in tasks], ["infra", "vllm"])
        self.assertIn("add the ECR repo", tasks[0]["request"])

    def test_a_list_marker_before_the_line_is_not_the_cap(self):
        self.REPLY = "1. 0: [repo=infra] add the provider\n2. 0: [repo=vllm] add the service"
        tasks = engine.decompose("Work on this https://github.com/acme/vllm/issues/42", self._caps())
        self.assertEqual([(t["cap"].name, t["repo"]) for t in tasks],
                         [("sre-minion", "infra"), ("sre-minion", "vllm")])

    def test_a_repo_the_content_never_named_is_not_a_target(self):
        self.REPLY = "0: [repo=dhop] do a thing\n1: open a ticket"
        tasks = engine.decompose("Work on this https://github.com/acme/vllm/issues/42", self._caps())
        self.assertEqual([t["repo"] for t in tasks], [None, None])

    def test_a_single_repo_task_gets_no_repo_rule(self):
        with mock.patch.object(workspace, "linked_issue",
                               return_value={**self.ISSUE, "body": "fix the vllm chart"}):
            engine.decompose("Work on this https://github.com/acme/vllm/issues/42", self._caps())
        self.assertNotIn("[repo=", self.prompts[0])

    def test_swarm_child_carries_its_repo_and_the_merge_order_is_stated(self):
        src = workflow_src()
        self.assertIn('**({"repo": sub["repo"]} if sub.get("repo") else {})', src)
        self.assertIn('**Merge order:** " + " → ".join(order)', src)


class SequentialRequestGuardTests(unittest.TestCase):
    """A conditional/sequential request must never fan out — and the gate is CODE, not the
    planner prompt.

    Measured failure: runbook `Entertainment - HB Events` ("check online for events in Hawkes
    Bay … send me a message to Slack ONLY IF you find something") was fanned into a researcher
    and a worker child. `wf_swarm` runs children concurrently under one `asyncio.gather` with no
    dependency wiring (issue #58), so the worker started 16s after the researcher and went off to
    check a calendar instead of waiting for it, while the research child dead-ended at
    `verify_exhausted`. The prompt already forbade splitting deliverables that "do NOT depend on
    each other's output"; the local `plan` tier ignored it, so `routing._sequential_request`
    decides this before any model call.

    The bias is deliberate and tested here: a suppressed fan-out costs LATENCY, a wrong split
    costs a WRONG ANSWER, so the guard is over-eager — but only in the direction of SINGLE."""

    # The incident request, verbatim in shape: the second deliverable consumes the first.
    HB = ("Check online for events in Hawkes Bay over the next month and find anything worth "
          "going to. Send me a message to Slack only if you find something.")

    # The multi-repo fixture: two registered repos named by a linked issue.
    ISSUE = {"slug": "acme/vllm", "number": 42, "url": "https://github.com/acme/vllm/issues/42",
             "title": "Route the policy through infra",
             "body": "**infra repo**: publish the policy.\n**vllm repo**: call it, and then flip "
                     "the default.\nEach half gets its own PR and is a no-op until a policy "
                     "references it."}
    REPOS = [{"name": n, "path": f"/r/{n}", "origin": f"git@github.com:acme/{n}.git"}
             for n in ("infra", "vllm")]
    REPLY = "0: [repo=infra] publish the policy\n0: [repo=vllm] call the policy"

    def setUp(self):
        import routing
        self.routing = routing
        self._complete, self._trace = engine.gateway.complete, routing.trace
        routing.trace = lambda *a, **k: None

    def tearDown(self):
        engine.gateway.complete = self._complete
        self.routing.trace = self._trace

    def _caps(self):
        return [registry.Capability("agent", "research-web", "search the web and report back"),
                registry.Capability("skill", "slack-message", "send a Slack message")]

    def _never_plans(self):
        def boom(task, prompt):
            self.fail(f"the plan model was called for a sequential request (tier={task!r})")
        return boom

    def test_the_incident_request_never_reaches_the_plan_model(self):
        engine.gateway.complete = self._never_plans()
        self.assertEqual(engine.decompose(self.HB, self._caps()), [])

    def test_the_guard_says_which_marker_it_matched(self):
        seen = []
        with mock.patch.object(self.routing, "trace",
                               side_effect=lambda tag, msg: seen.append((tag, msg))):
            engine.gateway.complete = self._never_plans()
            engine.decompose(self.HB, self._caps())
        self.assertEqual(seen[0][0], "PLANNER")
        self.assertIn("'only if'", seen[0][1])
        self.assertIn("no fan-out", seen[0][1])

    def test_each_marker_alone_suppresses_the_fanout(self):
        engine.gateway.complete = self._never_plans()
        for text in ("check the build only if the tests pass",
                     "check the build then open a ticket",
                     "summarize the incident with the results attached",
                     "email me if you find anything odd"):
            with self.subTest(text=text):
                self.assertEqual(engine.decompose(text, self._caps()), [])

    def test_an_unnamed_dependency_still_suppresses(self):
        # #198's request with the conditional dropped: the later half only REFERS BACK to the
        # earlier half's output, which is the same dependency and the same wrong answer.
        engine.gateway.complete = self._never_plans()
        for text in ("find events in Hawkes Bay and send me a Slack message about them",
                     "summarize the logs and post it to Slack",
                     "check the build only when the tests pass",
                     "run the scan and, depending on the output, open a ticket",
                     "research the outage; once you have it, write the postmortem"):
            with self.subTest(text=text):
                self.assertEqual(engine.decompose(text, self._caps()), [])

    def test_the_reported_marker_is_whitespace_normalised(self):
        self.assertEqual(self.routing._sequential_request("page me ONLY\n  IF it fails"), "only if")

    def test_the_markers_are_case_insensitive(self):
        engine.gateway.complete = self._never_plans()
        for text in ("Check the build ONLY IF the tests pass",
                     "check the build THEN open a ticket",
                     "summarize it WITH THE RESULTS attached",
                     "email me IF YOU FIND anything odd"):
            with self.subTest(text=text):
                self.assertEqual(engine.decompose(text, self._caps()), [])

    def test_a_word_that_merely_contains_a_marker_still_fans_out(self):
        # "strengthen"/"authenticate" hold the bare substring `then`; word boundaries are what
        # keep a whole class of legitimate fan-outs alive.
        self.assertIsNone(self.routing._sequential_request("strengthen the auth path"))
        self.assertIsNone(self.routing._sequential_request("thenable"))
        self.assertEqual(self.routing._sequential_request("do a THEN do b"), "then")
        self.assertIsNone(self.routing._sequential_request(""))
        self.assertIsNone(self.routing._sequential_request(None))
        engine.gateway.complete = lambda task, prompt: "0: strengthen the auth path\n1: open a ticket"
        tasks = engine.decompose("strengthen the auth path and open a ticket", self._caps())
        self.assertEqual([t["cap"].name for t in tasks], ["research-web", "slack-message"])

    def test_independent_controls_still_fan_out(self):
        engine.gateway.complete = lambda task, prompt: "0: check the build\n1: open a ticket"
        for text in ("check the build and open a ticket",
                     "check the failing build AND open a ticket AND post an update to Slack"):
            with self.subTest(text=text):
                tasks = engine.decompose(text, self._caps())
                self.assertEqual([t["cap"].name for t in tasks], ["research-web", "slack-message"])

    def test_the_multi_repo_split_survives_the_guard(self):
        """`not repos` is part of the fix, not an optimisation: several repos split one part each
        ON PURPOSE even though the parts depend on each other."""
        with mock.patch.object(workspace, "git_repos", return_value=self.REPOS), \
                mock.patch.object(workspace, "linked_issue", return_value=self.ISSUE):
            engine.gateway.complete = lambda task, prompt: self.REPLY
            tasks = engine.decompose("Fix infra, then vllm. Work on this "
                                     "https://github.com/acme/vllm/issues/42", self._caps())
        self.assertEqual([t["repo"] for t in tasks], ["infra", "vllm"])
        for t in tasks:
            self.assertIn("Merge order: infra → vllm", t["request"])


    def test_a_bare_conditional_suppresses(self):
        # A word list after "if" missed these; a miss is a wrong answer, a match a lost split.
        engine.gateway.complete = self._never_plans()
        for text in ("check the cluster and if a pod is crashlooping, open a ticket",
                     "check the build and post to Slack when the build fails",
                     "check the build and open a ticket unless the build is green"):
            with self.subTest(text=text):
                self.assertEqual(engine.decompose(text, self._caps()), [])

    def test_repo_tags_alone_do_not_exempt_a_conditional_request(self):
        # The tags are the planner's own output — the model that ignored the do-not-depend clause
        # can tag a read step too. Without a linked issue, a conditional request stays SINGLE.
        with mock.patch.object(workspace, "git_repos", return_value=self.REPOS), \
                mock.patch.object(workspace, "linked_issue", return_value=None):
            engine.gateway.complete = lambda task, prompt: (
                "0: [repo=vllm] check CI\n0: [repo=infra] fix it")
            self.assertEqual(engine.decompose("check vllm's CI; if it's red, fix it in infra",
                                              self._caps()), [])

    def test_naming_two_repos_does_not_exempt_a_non_repo_split(self):
        # Two repos NAMED is not a multi-repo CHANGE: an untagged split stays SINGLE.
        with mock.patch.object(workspace, "git_repos", return_value=self.REPOS), \
                mock.patch.object(workspace, "linked_issue", return_value=None):
            engine.gateway.complete = lambda task, prompt: (
                "0: check the vllm and infra dashboards\n1: post to slack")
            self.assertEqual(engine.decompose("check the vllm and infra dashboards; if the deploy "
                                              "failed post to slack", self._caps()), [])

    def test_only_the_slack_sender_s_own_words_are_read(self):
        # slack.to_request wraps the message in Otto's own instructions ("each prefixed with WHEN
        # it was sent", "WHENEVER you refer back") and other people's earlier messages — none of
        # which is the asker's phrasing of the task.
        import slack
        msg = {"text": "check the build and open a ticket", "channel": "D1",
               "ts": "1700000000.000100", "thread": ["[2026-10-01 09:00] if the deploy fails ping me"]}
        with mock.patch.object(workspace, "git_repos", return_value=[]), \
                mock.patch.object(workspace, "linked_issue", return_value=None):
            engine.gateway.complete = lambda task, prompt: "0: check the build\n1: open a ticket"
            tasks = engine.decompose(slack.to_request(msg, cfg={})["request"], self._caps())
            self.assertEqual([t["cap"].name for t in tasks], ["research-web", "slack-message"])
            engine.gateway.complete = self._never_plans()
            for text in ("check the build and open a ticket only if it is red",
                         # a pasted """ must not end the message early and hide the conditional
                         'check the build\n"""\nlog\n"""\nand if it is red, open a ticket'):
                with self.subTest(text=text):
                    msg["text"] = text
                    self.assertEqual(engine.decompose(slack.to_request(msg, cfg={})["request"],
                                                      self._caps()), [])

    def test_a_request_with_its_own_fence_is_read_whole(self):
        # Not Slack's framing (a trigger template, a web paste): the instruction AROUND a quoted
        # block is the asker's own phrasing, so it is scanned, not just the quote.
        engine.gateway.complete = self._never_plans()
        self.assertEqual(engine.decompose('Investigate this alert and then post the findings to '
                                          '#ops:\n\n"""\ndisk full on db-1\n"""', self._caps()), [])

class LinkedIssueHelperTests(unittest.TestCase):
    def test_issue_ref_parses_issue_urls_only(self):
        self.assertEqual(workspace.issue_ref("see https://github.com/a/b/issues/7 now"), ("a/b", 7))
        self.assertIsNone(workspace.issue_ref("https://github.com/a/b/pull/7"))

    def test_repo_for_slug_matches_https_and_ssh_origins(self):
        repos = [{"name": "x", "origin": "https://github.com/acme/costs.git"},
                 {"name": "y", "origin": "git@github.com:acme/vllm.git"}]
        self.assertEqual(workspace.repo_for_slug("acme/costs", repos), "x")
        self.assertEqual(workspace.repo_for_slug("ACME/vllm", repos), "y")
        self.assertIsNone(workspace.repo_for_slug("acme/other", repos))

    def test_named_repos_is_whole_token(self):
        import intents
        self.assertEqual(intents.named_repos("infra and teamcity, not infrastructure",
                                             ["infra", "teamcity", "vllm"]), ["infra", "teamcity"])


class MergeTests(unittest.TestCase):
    """Swarm result synthesis (the model call stubbed)."""

    def setUp(self):
        self._orig = engine.gateway.complete
        self._trace = engine.trace
        engine.trace = lambda *a, **k: None

    def tearDown(self):
        engine.gateway.complete = self._orig
        engine.trace = self._trace

    def test_single_part_passes_through_without_a_call(self):
        engine.gateway.complete = lambda task, prompt: self.fail("should not call the model")
        self.assertEqual(engine.merge("req", [{"cap": "x", "request": "y", "result": "done"}]), "done")

    def test_empty_parts(self):
        self.assertEqual(engine.merge("req", []), "(no sub-task results)")

    def test_synthesizes_multiple_parts(self):
        seen = {}
        def fake(task, prompt):
            seen["task"], seen["prompt"] = task, prompt
            return "combined answer"
        engine.gateway.complete = fake
        out = engine.merge("do A and B", [{"cap": "ca", "request": "A", "result": "ra"},
                                          {"cap": "cb", "request": "B", "result": "rb"}])
        self.assertEqual(out, "combined answer")
        self.assertEqual(seen["task"], "verify")        # merge runs on the verify tier
        self.assertIn("ra", seen["prompt"]); self.assertIn("rb", seen["prompt"])


class RunPlanTests(unittest.TestCase):
    """The sequential plan executor with the per-step ladder, re-plan, and synthesis stubbed:
    runs steps in order, threads each output forward, re-plans a failed step (design #3), and
    stops (incomplete) only when a failure can't be repaired within the re-plan budget."""

    def setUp(self):
        self._ladder = engine._run_ladder
        self._replan = engine.replan_steps
        self._complete = engine.gateway.complete
        self._trace = engine.trace
        self._max = config.PLAN_MAX_REPLANS
        self._par = config.PLAN_MAX_PARALLEL
        engine.trace = lambda *a, **k: None
        engine.gateway.complete = lambda task, prompt: "SYNTH: " + prompt[-40:]

    def tearDown(self):
        engine._run_ladder = self._ladder
        engine.replan_steps = self._replan
        engine.gateway.complete = self._complete
        engine.trace = self._trace
        config.PLAN_MAX_REPLANS = self._max
        config.PLAN_MAX_PARALLEL = self._par

    def _cap(self):
        return registry.Capability("agent", "worker", "impl")

    def _step(self, sid, needs=None):
        return {"id": sid, "goal": f"do {sid}", "context": "", "needs": needs or [],
                "produces": sid, "done_when": ""}

    def _steps(self):
        return [self._step("s1"), self._step("s2", needs=["s1"])]

    def test_runs_in_order_and_threads_output(self):
        seen = []
        def fake_ladder(req, cap, wid, recall=False, project=None, remember=True,
                        write_escalate=True, memory_enabled=True, model_override=None):
            seen.append((wid, req, write_escalate))
            return {"result": f"result-of-{wid}", "passed": True, "critique": None,
                    "cost": 0, "tokens_out": 0, "attempts": 1}
        engine._run_ladder = fake_ladder
        out = engine.run_plan("big task", self._cap(), self._steps(), wid="w1")
        self.assertEqual([w for w, _, _ in seen], ["w1-s1", "w1-s2"])  # in order, step-scoped wids
        self.assertIn("result-of-w1-s1", seen[1][1])                 # s2's prompt carries s1's output
        # Plan-mode steps stay LOCAL (re-plan on exhaustion, not escalate execution) — issue #172.
        self.assertTrue(all(we is False for _, _, we in seen))
        self.assertTrue(out["result"].startswith("SYNTH:"))
        self.assertTrue(out["passed"])                               # both steps passed
        self.assertEqual(out["steps_run"], 2)

    def test_replans_and_recovers_from_a_failed_step(self):
        # s2 fails its ladder; every other step (incl. the repaired r1) passes.
        engine._run_ladder = lambda req, cap, wid, **k: {
            "result": "r", "passed": not wid.endswith("s2"),
            "critique": "too big", "cost": 0, "tokens_out": 0, "attempts": 3}
        replans = {"n": 0}
        def fake_replan(request, cap, done, failed, critique, pending):
            replans["n"] += 1
            return [self._step("r1")]        # a repaired tail that will pass
        engine.replan_steps = fake_replan
        out = engine.run_plan("t", self._cap(), self._steps(), wid="w1")
        self.assertEqual(replans["n"], 1)
        self.assertNotIn("incomplete", out["result"].lower())   # s2 superseded by r1 -> not incomplete
        self.assertTrue(out["passed"])

    def test_stops_incomplete_when_replan_budget_spent(self):
        config.PLAN_MAX_REPLANS = 2
        engine._run_ladder = lambda req, cap, wid, **k: {
            "result": "r", "passed": False, "critique": "nope",
            "cost": 0, "tokens_out": 0, "attempts": 3}      # everything fails
        calls = {"n": 0}
        def fake_replan(*a, **k):
            calls["n"] += 1
            return [self._step(f"r{calls['n']}")]           # always offers a (doomed) repair
        engine.replan_steps = fake_replan
        out = engine.run_plan("t", self._cap(), self._steps(), wid="w1")
        self.assertEqual(calls["n"], 2)                     # re-planned exactly PLAN_MAX_REPLANS times
        self.assertIn("incomplete", out["result"].lower())
        self.assertFalse(out["passed"])

    def test_stops_incomplete_when_replan_cannot_salvage(self):
        engine._run_ladder = lambda req, cap, wid, **k: {
            "result": "r", "passed": wid.endswith("s1"), "critique": "x",
            "cost": 0, "tokens_out": 0, "attempts": 3}
        engine.replan_steps = lambda *a, **k: []            # planner gives up
        out = engine.run_plan("t", self._cap(), self._steps(), wid="w1")
        self.assertIn("incomplete", out["result"].lower())
        self.assertFalse(out["passed"])

    def test_independent_steps_run_concurrently_in_one_wave(self):
        # Two steps with no interdependency form one dependency wave and must run AT THE SAME TIME:
        # a barrier of 2 (short timeout) only clears if both ladders are in-flight together.
        config.PLAN_MAX_PARALLEL = 3
        active, lock, barrier = {"now": 0, "max": 0}, threading.Lock(), threading.Barrier(2, timeout=5)

        def fake_ladder(req, cap, wid, **k):
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
            with lock:
                active["now"] -= 1
            return {"result": f"r-{wid}", "passed": True, "critique": None,
                    "cost": 1, "tokens_out": 2, "attempts": 1}
        engine._run_ladder = fake_ladder
        out = engine.run_plan("t", self._cap(), [self._step("a"), self._step("b")], wid="w1")
        self.assertEqual(active["max"], 2)             # both were in-flight simultaneously
        self.assertTrue(out["passed"])
        self.assertEqual(out["steps_run"], 2)
        self.assertEqual(out["cost"], 2)               # cost/tokens accumulate across the wave
        self.assertEqual(out["tokens"]["output"], 4)

    def test_max_parallel_one_is_fully_sequential(self):
        # PLAN_MAX_PARALLEL=1 collapses every wave to a single step (the old behaviour / escape hatch).
        config.PLAN_MAX_PARALLEL = 1
        order = []
        engine._run_ladder = lambda req, cap, wid, **k: (order.append(wid) or {
            "result": "r", "passed": True, "critique": None, "cost": 0, "tokens_out": 0, "attempts": 1})
        engine.run_plan("t", self._cap(), [self._step("a"), self._step("b")], wid="w1")
        self.assertEqual(order, ["w1-a", "w1-b"])      # one at a time, in plan order

    def test_diamond_threads_both_parents_into_the_join(self):
        # s1 -> {s2, s3} -> s4: the join step must receive BOTH parents' outputs, proving wave
        # selection walks the DAG (not a flat list) and results integrate in plan order.
        config.PLAN_MAX_PARALLEL = 3
        seen = {}
        def fake_ladder(req, cap, wid, **k):
            seen[wid] = req
            return {"result": f"out-{wid.split('-')[-1]}", "passed": True, "critique": None,
                    "cost": 0, "tokens_out": 0, "attempts": 1}
        engine._run_ladder = fake_ladder
        steps = [self._step("s1"), self._step("s2", needs=["s1"]),
                 self._step("s3", needs=["s1"]), self._step("s4", needs=["s2", "s3"])]
        out = engine.run_plan("t", self._cap(), steps, wid="w1")
        self.assertEqual(out["steps_run"], 4)
        self.assertTrue(out["passed"])
        self.assertIn("out-s2", seen["w1-s4"])
        self.assertIn("out-s3", seen["w1-s4"])

    def test_multi_failure_wave_stops_for_a_human(self):
        # Two independent steps failing in the SAME wave is unrepairable-in-parallel -> needs-human,
        # and the single-failure re-plan path must NOT be entered.
        config.PLAN_MAX_PARALLEL = 3
        engine._run_ladder = lambda req, cap, wid, **k: {
            "result": "r", "passed": False, "critique": "no", "cost": 0, "tokens_out": 0, "attempts": 3}
        replans = {"n": 0}
        engine.replan_steps = lambda *a, **k: replans.__setitem__("n", replans["n"] + 1) or [self._step("r1")]
        out = engine.run_plan("t", self._cap(), [self._step("a"), self._step("b")], wid="w1")
        self.assertEqual(replans["n"], 0)              # never re-planned a multi-failure wave
        self.assertFalse(out["passed"])
        self.assertIn("incomplete", out["result"].lower())


class InvocationTests(unittest.TestCase):
    def _cap(self, kind, name, prompt=None):
        c = registry.Capability(kind, name, "desc")
        c.prompt = prompt
        return c

    def test_skill(self):
        self.assertEqual(engine._invocation(self._cap("skill", "board-status"), "hi"),
                         "/board-status hi")

    def test_agent(self):
        inv = engine._invocation(self._cap("agent", "sre-minion"), "do it")
        self.assertIn("sre-minion subagent", inv)
        self.assertIn("do it", inv)

    def test_agent_invocation_forbids_background_framing(self):
        # Regression: the coordinator once reported a finished subagent run as "running in the
        # background … I'll relay when it completes", freezing the chat on a false in-progress
        # status. The single-turn contract must ride along on every agent invocation.
        inv = engine._invocation(self._cap("agent", "sre-minion"), "do it")
        self.assertIn("single-turn", inv)
        self.assertIn("background", inv)
        # Skills are not coordinator-wrapped, so they stay a plain slash invocation.
        self.assertNotIn("single-turn", engine._invocation(self._cap("skill", "board-status"), "hi"))

    def test_custom_template(self):
        inv = engine._invocation(self._cap("custom", "sum", "Summarize:\n{request}"), "PR 1")
        self.assertEqual(inv, "Summarize:\nPR 1")

    def test_custom_append_when_no_placeholder(self):
        inv = engine._invocation(self._cap("custom", "sum", "Summarize this"), "PR 1")
        self.assertIn("Summarize this", inv)
        self.assertIn("PR 1", inv)


class BudgetTests(unittest.TestCase):
    """Per-run cost budget predicate (config.budget_exceeded). 0 knobs disable a meter."""

    def _set(self, **kw):
        for k, v in kw.items():
            setattr(config, k, v)

    def setUp(self):
        self._saved = {k: getattr(config, k) for k in
                       ("BUDGET_SOFT_TOKENS", "BUDGET_HARD_TOKENS", "BUDGET_SOFT_USD", "BUDGET_HARD_USD")}

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(config, k, v)

    def test_disabled_by_default_zero(self):
        self._set(BUDGET_HARD_TOKENS=0, BUDGET_SOFT_TOKENS=0, BUDGET_HARD_USD=0, BUDGET_SOFT_USD=0)
        self.assertFalse(config.budget_exceeded(10**9, 10**9, hard=True))
        self.assertFalse(config.budget_exceeded(10**9, 10**9, hard=False))

    def test_hard_token_ceiling(self):
        self._set(BUDGET_HARD_TOKENS=1000, BUDGET_SOFT_TOKENS=500, BUDGET_HARD_USD=0, BUDGET_SOFT_USD=0)
        self.assertFalse(config.budget_exceeded(999, 0, hard=True))
        self.assertTrue(config.budget_exceeded(1000, 0, hard=True))
        self.assertTrue(config.budget_exceeded(600, 0, hard=False))    # soft threshold

    def test_usd_meter(self):
        self._set(BUDGET_HARD_TOKENS=0, BUDGET_SOFT_TOKENS=0, BUDGET_HARD_USD=5.0, BUDGET_SOFT_USD=0)
        self.assertTrue(config.budget_exceeded(0, 5.0, hard=True))
        self.assertFalse(config.budget_exceeded(0, 4.99, hard=True))


class LocalInvocationTests(unittest.TestCase):
    """_local_invocation: the local runtime can't resolve /skill or subagents, so the cap's
    own markdown is inlined (frontmatter stripped); custom caps keep their prompt."""

    def test_skill_markdown_inlined_without_frontmatter(self):
        tmp = tempfile.mkdtemp(prefix="otto-linv-")
        try:
            path = os.path.join(tmp, "SKILL.md")
            with open(path, "w") as f:
                f.write("---\nname: foo\ndescription: d\n---\nAlways check the board first.")
            cap = registry.Capability("skill", "foo", "d")
            cap.path = path
            inv = engine._local_invocation(cap, "do the thing")
            self.assertIn("Always check the board first.", inv)
            self.assertNotIn("name: foo", inv)                        # frontmatter stripped
            self.assertIn("do the thing", inv)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_custom_cap_uses_its_prompt(self):
        cap = registry.Capability("custom", "sum", "d")
        cap.prompt = "Summarize: {request}"
        self.assertEqual(engine._local_invocation(cap, "x"), "Summarize: x")

    def test_missing_source_falls_back_to_description(self):
        cap = registry.Capability("agent", "ghost", "investigates ghosts")
        cap.path = "/nope/agent.md"
        self.assertIn("investigates ghosts", engine._local_invocation(cap, "boo"))


class LocalSkillPreloadTests(unittest.TestCase):
    """An agent's `skills:` frontmatter is a preload only Claude Code honours; inlined for another
    backend it was dropped, so "invoke the k8s-health skill" sent a local model hand-rolling the
    sweep in raw Bash (evt-s-3b2da11165b3: 98 tool calls against a 40-call timebox)."""

    def test_agent_frontmatter_skills_are_parsed_from_a_yaml_list(self):
        fm = registry._parse_frontmatter(
            "---\nname: a\nskills:\n  - plug:k8s-health\n  - aws-health\ntools: Bash\n---\n")
        self.assertEqual(registry._declared_skills(fm), ["plug:k8s-health", "aws-health"])

    def test_declared_skills_are_listed_with_their_files_and_a_missing_one_is_named(self):
        tmp = tempfile.mkdtemp(prefix="otto-lsp-")
        self.addCleanup(shutil.rmtree, tmp, True)
        agent = os.path.join(tmp, "agent.md")
        with open(agent, "w") as f:
            f.write("---\nname: insp\n---\nInvoke the `k8s-health` skill.")
        cap = registry.Capability("agent", "insp", "d")
        cap.path, cap.declared_skills = agent, ["plug:k8s-health", "plug:gone"]
        sk = registry.Capability("skill", "plug:k8s-health", "cluster sweep")
        sk.path = "/skills/k8s-health/SKILL.md"
        with mock.patch.object(registry, "load", return_value=[sk]):
            inv = engine._local_invocation(cap, "why is stg unhealthy")
        self.assertIn("/skills/k8s-health/SKILL.md", inv)
        self.assertIn("plug:gone: NOT INSTALLED", inv)
        self.assertLess(inv.index("--- SKILLS ---"), inv.index("Request: why is stg unhealthy"))

    def test_bare_name_resolves_only_when_unambiguous(self):
        def skill(n):
            c = registry.Capability("skill", n, "d")
            c.path = f"/{n}/SKILL.md"
            return c
        caps = [skill("a:k8s-health"), skill("a:dup"), skill("b:dup")]
        self.assertEqual(registry.find_skill("k8s-health", caps).name, "a:k8s-health")
        self.assertEqual(registry.find_skill("/a:k8s-health", caps).name, "a:k8s-health")
        self.assertIsNone(registry.find_skill("dup", caps))
        self.assertEqual(registry.find_skill("b:dup", caps).name, "b:dup")


class RuntimeSettingsStoreTests(unittest.TestCase):
    """UI-editable runtime settings (config._SETTING_SPECS): resolution is env > store > code
    default. Env winning is load-bearing — .env/systemd stays the escape hatch, and Admin renders an
    env-pinned knob as locked instead of offering a control whose clicks would be discarded."""

    def setUp(self):
        self._path = config._SETTINGS_PATH
        self._dir = tempfile.mkdtemp(prefix="otto-settings-")
        config._SETTINGS_PATH = os.path.join(self._dir, "settings.json")
        config._store_memo["stamp"] = None

    def tearDown(self):
        config._SETTINGS_PATH = self._path
        config._store_memo["stamp"] = None
        shutil.rmtree(self._dir, ignore_errors=True)
        os.environ.pop("OTTO_MAX_ATTEMPTS", None)

    def test_default_then_store_then_env(self):
        self.assertEqual(config.setting("max_attempts"), config.MAX_VERIFY_ATTEMPTS)
        config.save_settings({"max_attempts": 7})
        self.assertEqual(config.setting("max_attempts"), 7)          # store beats default
        os.environ["OTTO_MAX_ATTEMPTS"] = "2"
        self.assertEqual(config.setting("max_attempts"), 2)          # env beats store

    def test_bool_and_choice_coercion(self):
        config.save_settings({"local_fallback": False, "plan_mode": "auto-local"})
        self.assertIs(config.setting("local_fallback"), False)
        self.assertEqual(config.setting("plan_mode"), "auto-local")

    def test_invalid_values_and_unknown_keys_are_dropped(self):
        config.save_settings({"plan_mode": "bogus", "max_attempts": "abc", "not_a_setting": 1})
        self.assertEqual(config.setting("plan_mode"), config.PLAN_MODE)      # unchanged
        self.assertEqual(config.setting("max_attempts"), config.MAX_VERIFY_ATTEMPTS)
        self.assertEqual(storage.read_json(config._settings_path(), {}), {})

    def test_setting_back_to_the_default_removes_the_key(self):
        # The store is a DIFF against the defaults, so a later default change isn't silently pinned.
        config.save_settings({"max_attempts": 7})
        self.assertIn("max_attempts", storage.read_json(config._settings_path(), {}))
        config.save_settings({"max_attempts": config.MAX_VERIFY_ATTEMPTS})
        self.assertNotIn("max_attempts", storage.read_json(config._settings_path(), {}))

    def test_corrupt_store_degrades_to_defaults(self):
        with open(config._settings_path(), "w") as f:
            f.write("{ not json")
        config._store_memo["stamp"] = None
        self.assertEqual(config.setting("max_attempts"), config.MAX_VERIFY_ATTEMPTS)

    def test_settings_all_reports_provenance(self):
        os.environ["OTTO_MAX_ATTEMPTS"] = "2"
        allv = config.settings_all()
        self.assertTrue(allv["max_attempts"]["env_pinned"])
        self.assertFalse(allv["plan_mode"]["env_pinned"])
        self.assertEqual(allv["max_attempts"]["env"], "OTTO_MAX_ATTEMPTS")

    def test_snapshot_covers_every_spec_key(self):
        # The workflow indexes the snapshot directly (self._settings["max_attempts"]), so a spec
        # entry missing from the snapshot would be a KeyError mid-run.
        self.assertEqual(set(config.settings_snapshot()), set(config._SETTING_SPECS))
        self.assertEqual(set(config.SETTINGS_FALLBACK), set(config._SETTING_SPECS))

    def test_budget_exceeded_prefers_the_snapshot_over_the_live_store(self):
        # Deterministic workflow code passes a snapshot; a later store edit must NOT change the
        # verdict it computes on replay.
        snap = dict(config.SETTINGS_FALLBACK, budget_hard_tokens=100)
        self.assertTrue(config.budget_exceeded(150, 0, hard=True, snapshot=snap))
        config.save_settings({"budget_hard_tokens": 10_000})
        self.assertTrue(config.budget_exceeded(150, 0, hard=True, snapshot=snap))   # snapshot wins
        self.assertFalse(config.budget_exceeded(150, 0, hard=True))                 # live differs


class SettingsSnapshotAccessTests(unittest.TestCase):
    """Reading the per-run settings snapshot must tolerate a MISSING key. The snapshot is the
    snapshot_settings activity's recorded result, replayed verbatim from history, so a run already
    in flight when a new spec key ships has a snapshot without it — bare indexing then KeyErrors on
    every replay forever and no worker restart recovers it (web-95917757 crash-looped on exactly
    this). test_snapshot_covers_every_spec_key above only proves a FRESH snapshot is complete,
    which is structurally unable to catch the in-flight case."""

    def _src(self, name):
        with open(os.path.join(os.path.dirname(__file__), name), encoding="utf-8") as f:
            return f.read()

    def test_workflow_code_never_bare_indexes_the_snapshot(self):
        # The bug class is a NEW setting read added the obvious way. One accessor (_setting) is
        # the root fix; this keeps it the only one.
        # Parsed, not grepped: prose in a comment or docstring naming the anti-pattern must not
        # trip it, and a real read must not hide behind one.
        import ast
        tree = ast.parse(workflow_src())
        reads = [n for n in ast.walk(tree)
                 if isinstance(n, ast.Subscript) and isinstance(n.value, ast.Attribute)
                 and n.value.attr == "_settings"]
        self.assertEqual([n.lineno for n in reads], [],
                         "bare snapshot indexing in workflows.py — use self._setting()")
        # The accessor itself is the ONE sanctioned .get, and it must carry the code default.
        gets = [n for n in ast.walk(tree)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == "get" and isinstance(n.func.value, ast.Attribute)
                and n.func.value.attr == "_settings"]
        self.assertEqual(len(gets), 1, "snapshot reads must funnel through one accessor")
        self.assertEqual(len(gets[0].args), 2, "snapshot .get without a fallback default")

    def test_budget_exceeded_tolerates_a_snapshot_missing_the_budget_keys(self):
        # config.budget_exceeded is called from workflow code with the snapshot, so it carries the
        # same constraint as _setting — it used to bare-index `snapshot[k]`.
        self.assertFalse(config.budget_exceeded(10**9, 10**6, hard=True, snapshot={}))
        self.assertFalse(config.budget_exceeded(10**9, 10**6, hard=False, snapshot={}))
        partial = {"budget_hard_tokens": 100}          # an older snapshot: one key, not four
        self.assertTrue(config.budget_exceeded(150, 0, hard=True, snapshot=partial))

    def test_the_accessor_falls_back_to_the_code_default(self):
        try:
            from workflows import OttoWorkflow
        except ImportError:
            self.skipTest("temporalio not installed")
        wf = OttoWorkflow()      # __init__ + _setting touch no workflow API, so this is safe here
        wf._settings = {}                              # a snapshot predating every key
        for name, default in config.SETTINGS_FALLBACK.items():
            self.assertEqual(wf._setting(name), default)
        wf._settings = {"max_attempts": 7}             # a present key still wins
        self.assertEqual(wf._setting("max_attempts"), 7)
        self.assertEqual(wf._setting("plan_mode"), config.SETTINGS_FALLBACK["plan_mode"])


class AdminBadgeSourcesTests(unittest.TestCase):
    """The Admin-tab warning badge counts BOTH broken MCP servers and failing LLM models. Same
    shape of bug as GateStateForwardingTests below: a source the server computes but the poll
    never reads is invisible, because a missing key looks exactly like "nothing wrong". Greps the
    two ends against each other rather than re-testing the logic."""

    def _html(self):
        return ui_src()

    def test_the_poll_reads_every_source_the_health_endpoint_publishes(self):
        srv_text = server_src()
        i = srv_text.index('elif self.path == "/api/health"')
        payload = srv_text[i:srv_text.index("elif", i + 10)]
        poll = re.search(r"async function pollAdminBadge\(\).*?\n}", self._html(), re.S).group(0)
        for key in ("mcp", "models"):
            self.assertIn(f'"{key}": {{"unhealthy"', payload,
                          f"/api/health must publish {key}.unhealthy for the badge")
            self.assertIn(f"(d.{key}||{{}}).unhealthy", poll,
                          f"the badge poll ignores {key}.unhealthy — a broken {key} would be silent")

    def test_the_badge_names_which_source_needs_attention(self):
        # One badge, two causes: the title has to say which, or the number is a dead end.
        setter = re.search(r"function setAdminBadge\(.*?\n}", self._html(), re.S).group(0)
        self.assertIn("MCP server", setter)
        self.assertIn("LLM model", setter)


class QAVerdictTests(unittest.TestCase):
    """Pure parse of the post-PR QA judge's reply into pass/fail/inconclusive (no LLM)."""

    def test_pass(self):
        v = engine._parse_qa_verdict("PASS")
        self.assertEqual(v["verdict"], "pass")
        self.assertEqual(v["critique"], "")

    def test_pass_with_trailing_text(self):
        v = engine._parse_qa_verdict("pass — proven in staging, torn down clean")
        self.assertEqual(v["verdict"], "pass")

    def test_fail_carries_critique(self):
        v = engine._parse_qa_verdict("FAIL\nMuting rule over-mutes beyond its policy.")
        self.assertEqual(v["verdict"], "fail")
        self.assertIn("over-mutes", v["critique"])

    def test_fail_without_detail_still_has_critique(self):
        v = engine._parse_qa_verdict("FAIL")
        self.assertEqual(v["verdict"], "fail")
        self.assertTrue(v["critique"])         # the fix round needs something to act on

    def test_inconclusive_word(self):
        v = engine._parse_qa_verdict("INCONCLUSIVE\nNR never opened the issue in time.")
        self.assertEqual(v["verdict"], "inconclusive")
        self.assertIn("never opened", v["critique"])

    def test_unparseable_defaults_to_inconclusive(self):
        # An unrecognised reply must NOT read as PASS, and must NOT loop forever (inconclusive
        # stops the loop and surfaces for a human).
        v = engine._parse_qa_verdict("the test agent rambled without a verdict line")
        self.assertEqual(v["verdict"], "inconclusive")

    def test_empty_defaults_to_inconclusive(self):
        self.assertEqual(engine._parse_qa_verdict("")["verdict"], "inconclusive")

    def test_leaked_reasoning_with_stray_close_tag_reads_verdict(self):
        # Same local-model leak as verify: strip the stray </think> so the real verdict leads.
        leaked = ("Reasoning about whether the PR is safe to merge.\n"
                  "The staging test passed and torn down clean.\n</think>\n\nPASS")
        self.assertEqual(engine._parse_qa_verdict(leaked)["verdict"], "pass")

    def test_unfenced_ramble_stays_inconclusive_not_promoted(self):
        # No tag to strip: an empirical-QA ramble must default to INCONCLUSIVE (human), never
        # be heuristically promoted to PASS the way verify recovers a tail token.
        v = engine._parse_qa_verdict("Weighing the evidence.\nProbably fine.\nPASS")
        self.assertEqual(v["verdict"], "inconclusive")


class QARequestTests(unittest.TestCase):
    """The QA instruction handed to the QA cap is pure and references the PR + a parseable verdict."""

    def test_includes_pr_repo_and_verdict_contract(self):
        req = engine.qa_review_request("https://github.com/o/r/pull/7", "terraform-modules",
                                       "Add muting rules to the newrelic module")
        self.assertIn("https://github.com/o/r/pull/7", req)
        self.assertIn("terraform-modules", req)
        self.assertIn("muting rules", req)
        self.assertIn("PASS", req)
        self.assertIn("FAIL", req)
        self.assertIn("INCONCLUSIVE", req)
        self.assertIn("dev/staging", req)

    def test_a_provisioned_checkout_is_where_qa_runs_the_suite(self):
        # With no checkout QA sat in Otto's own cwd, a clone elsewhere was refused, and the
        # repo's tests never ran: truco#30 went INCONCLUSIVE on an untested `make test`.
        req = engine.qa_review_request("https://github.com/o/r/pull/7", "r", "x",
                                       checkout="/w/qa0-ws")
        self.assertIn("`/w/qa0-ws`", req)
        self.assertIn("Never clone elsewhere", req)
        self.assertNotIn("Never clone", engine.qa_review_request("https://github.com/o/r/pull/7",
                                                                 "r", "x"))

    def test_the_qa_round_runs_in_a_clone_of_the_prs_head_and_cleans_it_up(self):
        import activities
        import workspace
        seen, cleaned = {}, []
        import types
        cap = types.SimpleNamespace(name="qa-tester", risk="write")
        with mock.patch.object(activities, "_cap", return_value=cap), \
             mock.patch.object(activities, "_mcp", return_value=([], None)), \
             mock.patch.object(activities, "_warm_conventions"), \
             mock.patch.object(workspace, "pr_branch", return_value="otto/gh-issue-29"), \
             mock.patch.object(workspace, "provision", return_value={"path": "/w/x"}), \
             mock.patch.object(workspace, "cleanup", side_effect=cleaned.append), \
             mock.patch.object(engine, "run_attempt",
                               side_effect=lambda req, c, **k: seen.update(k, req=req) or
                               {"workflow": "w", "result": "PASS", "cost": 0}):
            activities._post_pr_capability("qa", {"pr_url": "https://github.com/o/r/pull/7",
                                                  "repo": "r", "request": "x", "wid": "w-qa0"})
            self.assertEqual(seen["cwd"], "/w/x")
            self.assertIn("`/w/x`", seen["req"])
            self.assertEqual(cleaned, ["w-qa0-ws"])
            # The reviewer gets one too, for reading rather than fetching file by file.
            seen.clear()
            activities._post_pr_capability("review", {"pr_url": "https://github.com/o/r/pull/7",
                                                      "repo": "r", "request": "x", "wid": "w-rev0"})
            self.assertEqual(seen["cwd"], "/w/x")
            self.assertIn("`/w/x`", seen["req"])

    def _review_round(self, provision, since="abc123", result="CHANGES", ancestor=True):
        import activities
        import types
        import workspace
        seen = {}
        with mock.patch.object(activities, "_cap",
                               return_value=types.SimpleNamespace(name="r", risk="read")), \
             mock.patch.object(activities, "_mcp", return_value=([], None)), \
             mock.patch.object(activities, "_warm_conventions"), \
             mock.patch.object(workspace, "pr_branch", return_value="b"), \
             mock.patch.object(workspace, "provision", **provision), \
             mock.patch.object(workspace, "cleanup"), \
             mock.patch.object(workspace, "linear_since", return_value=ancestor), \
             mock.patch.object(engine, "run_attempt",
                               side_effect=lambda req, c, **k: seen.update(k, req=req) or
                               {"workflow": "w", "result": result, "cost": 0}):
            out = activities._post_pr_capability(
                "review", {"pr_url": "https://github.com/o/r/pull/7", "repo": "r", "request": "x",
                           "wid": "w-rev1", "since": since,
                           "prior": [{"findings": "f", "fix": "ok"}]})
        return out, seen

    def test_a_later_review_reads_only_the_fix_and_reports_what_it_left(self):
        out, seen = self._review_round({"return_value": {"path": "/w/x", "head": "def456"}},
                                       result="ok\n\n## Follow-ups\n- rename x\n\nPASS")
        self.assertIn("`git diff abc123 HEAD`", seen["req"])
        self.assertEqual((out["head"], out["scoped"], out["follow_ups"]),
                         ("def456", True, "- rename x"))
        self.assertEqual(seen["repo"], "r")             # pinned to the clone it was handed
        self.assertIn("/w/x", seen["external_text"])    # its path names no connector

    def test_a_rebased_branch_gets_a_whole_review(self):
        out, seen = self._review_round({"return_value": {"path": "/w/x", "head": "def456"}},
                                       ancestor=False)
        self.assertNotIn("git diff", seen["req"])
        self.assertFalse(out["scoped"])

    def test_without_a_clone_a_later_review_stays_whole(self):
        out, seen = self._review_round({"side_effect": ValueError("no clone")})
        self.assertNotIn("git diff", seen["req"])
        self.assertIn("gh pr diff", seen["req"])
        self.assertEqual((out["head"], out["scoped"], out["follow_ups"]), (None, False, ""))
        self.assertIsNone(seen["repo"])

    def test_qa_reports_every_acceptance_criterion_with_its_evidence(self):
        # The judge reads only the report: a QA that checked everything but summarised by topic
        # was INCONCLUSIVE for the criteria its summary never named (tarot#11).
        req = engine.qa_review_request("https://github.com/o/r/pull/7", "r", "x")
        self.assertIn("one line per criterion", req)
        self.assertIn("Never leave a criterion out", req)

    def test_omits_repo_clause_when_none(self):
        req = engine.qa_review_request("https://github.com/o/r/pull/7", None, "do a thing")
        self.assertIn("pull/7", req)
        self.assertNotIn("in repo ``", req)


class FollowupIntentTests(unittest.TestCase):
    """Pure parse of the resumed-follow-up write-intent classifier (no LLM)."""

    def test_read_is_not_a_write(self):
        self.assertFalse(engine._parse_write_intent("READ"))
        self.assertFalse(engine._parse_write_intent("read — just summarising"))

    def test_write_is_a_write(self):
        self.assertTrue(engine._parse_write_intent("WRITE"))
        self.assertTrue(engine._parse_write_intent("write the comments"))

    def test_unrecognised_defaults_to_write(self):
        # Safe default: an un-gated mutation is worse than an extra approval prompt.
        self.assertTrue(engine._parse_write_intent(""))
        self.assertTrue(engine._parse_write_intent("hmm, not sure"))


class ResumeGuardTests(unittest.TestCase):
    """The verify-less resume/follow-up path's only content check (engine.guard_resume_result):
    a model-agnostic shape guard keeping a leaked/duplicated local turn out of the chat (the
    follow-up that skips both verify and the supervisor — run web-96799819)."""

    PARA = ("PR #277 enables NVIDIA GPU time-slicing on the aws-gpu-llm node group so two vLLM "
            "engines co-schedule on a single 96GB g7e card. Blast radius is medium since it "
            "touches GPU scheduling for the serving pair. The KEDA ScaledObjects are commented "
            "out rather than deleted, so the change is reversible. The main risk is an incorrect "
            "VRAM fraction that sends the pods into a crash loop on start of the deployment. ")

    def test_duplicated_blob_is_detected(self):
        self.assertTrue(engine._is_duplicated(self.PARA * 4))    # opening re-emitted each restart
        self.assertFalse(engine._is_duplicated(self.PARA))       # a single copy is fine

    def test_normal_answer_is_not_flagged(self):
        self.assertFalse(engine._is_duplicated(
            "The change looks good. One nit: rename the variable for clarity. Approving."))
        # A long, STRUCTURED but genuine answer (an enumerated review — distinct content per line)
        # must not trip: the guard keys on a verbatim repeated OPENING, not on structural regularity.
        self.assertFalse(engine._is_duplicated(
            " ".join(f"finding{i}: distinct point number {i} about the diff." for i in range(300))))

    def test_guard_replaces_a_loop_blob(self):
        out = engine.guard_resume_result(self.PARA * 4)
        self.assertIn("looped", out)
        self.assertLess(len(out), 400)                           # the blob is gone

    def test_guard_passes_a_clean_answer_through(self):
        ans = "Approve with one suggestion: fix the duplicate --max-num-seqs flag before merge."
        self.assertEqual(engine.guard_resume_result(ans), ans)

    def test_guard_strips_a_leaked_think_fence(self):
        self.assertEqual(
            engine.guard_resume_result("<think>let me look at the diff</think>Looks good to me."),
            "Looks good to me.")


class CandidateRepoTests(unittest.TestCase):
    """Pure repo name-matching that gates interactive auto-engage of repo-mode (no LLM)."""

    REPOS = ["webapp", "infra", "aws-cost-report", "ci"]

    def test_single_named_repo_matches(self):
        self.assertEqual(engine.candidate_repo("fix the OOM bug in webapp", self.REPOS), "webapp")
        self.assertEqual(engine.candidate_repo("update the aws-cost-report README", self.REPOS),
                         "aws-cost-report")

    def test_no_repo_named_is_none(self):
        self.assertIsNone(engine.candidate_repo("what's deployed in prod?", self.REPOS))
        self.assertIsNone(engine.candidate_repo("", self.REPOS))

    def test_ambiguous_multiple_repos_is_none(self):
        # Two distinct registered repos named -> let the user pick, don't guess.
        self.assertIsNone(engine.candidate_repo("sync infra config into webapp", self.REPOS))

    def test_only_whole_token_matches(self):
        # 'infra' must not match inside 'infrastructure' (substring false-positive guard).
        self.assertIsNone(engine.candidate_repo("plan our cloud infrastructure", self.REPOS))


class PluginSkillTests(unittest.TestCase):
    """Discovery of skills bundled in installed Claude Code plugins."""

    def setUp(self):
        self._orig = registry.PLUGINS_FILE

    def tearDown(self):
        registry.PLUGINS_FILE = self._orig

    def _manifest(self):
        root = tempfile.mkdtemp(prefix="otto-plugins-")
        inst = os.path.join(root, "cache", "mp", "myplugin", "1.2.3")
        os.makedirs(os.path.join(inst, "skills", "foo"))
        os.makedirs(os.path.join(inst, "skills", "grp", "bar"))   # nested skill
        with open(os.path.join(inst, "skills", "foo", "SKILL.md"), "w") as f:
            f.write("---\nname: foo\ndescription: does foo\n---\nbody")
        with open(os.path.join(inst, "skills", "grp", "bar", "SKILL.md"), "w") as f:
            f.write("---\nname: bar\ndescription: does bar\n---\nbody")
        path = os.path.join(root, "installed_plugins.json")
        with open(path, "w") as f:
            json.dump({"plugins": {"myplugin@mp": [{"installPath": inst}]}}, f)
        return path

    def test_discovers_namespaced_including_nested(self):
        registry.PLUGINS_FILE = self._manifest()
        got = {n: d for n, d, _, _ in registry.plugin_skills()}
        self.assertEqual(got.get("myplugin:foo"), "does foo")
        self.assertIn("myplugin:bar", got)            # found in a skills/ sub-dir
        self.assertTrue(all(":" in n for n in got))   # every plugin skill is namespaced

    def test_missing_manifest_is_empty(self):
        registry.PLUGINS_FILE = "/nope/installed_plugins.json"
        self.assertEqual(list(registry.plugin_skills()), [])

    def test_project_scoped_installs_are_skipped(self):
        """A project-scoped plugin is only loaded by `claude -p` when it runs from THAT repo, and
        Otto's cwd is its own directory (or a provisioned clone) — so `/<plugin>:<skill>` is an
        Unknown command there. Offering one to the router is a trap: on 2026-07-31 a Slack run
        routed to `acme-ci:tc-doctor` (scope "project") and burned all three attempts plus
        an Opus escalation on `Unknown command`."""
        path = self._manifest()
        with open(path) as f:
            man = json.load(f)
        inst = man["plugins"]["myplugin@mp"][0]["installPath"]
        with open(path, "w") as f:
            json.dump({"plugins": {
                "myplugin@mp": [{"installPath": inst, "scope": "project",
                                 "projectPath": "/home/me/repositories/mobile"}],
            }}, f)
        registry.PLUGINS_FILE = path
        self.assertEqual(list(registry.plugin_skills()), [])

    def test_a_plugin_installed_at_both_scopes_still_surfaces(self):
        path = self._manifest()
        with open(path) as f:
            inst = json.load(f)["plugins"]["myplugin@mp"][0]["installPath"]
        with open(path, "w") as f:
            json.dump({"plugins": {"myplugin@mp": [
                {"installPath": inst, "scope": "project", "projectPath": "/repos/mobile"},
                {"installPath": inst, "scope": "user"},
            ]}}, f)
        registry.PLUGINS_FILE = path
        self.assertIn("myplugin:foo", {n for n, _, _, _ in registry.plugin_skills()})

    def test_an_install_without_a_scope_key_is_treated_as_user(self):
        # Older manifests omit `scope`; dropping those would silently delete working capabilities.
        registry.PLUGINS_FILE = self._manifest()
        self.assertIn("myplugin:foo", {n for n, _, _, _ in registry.plugin_skills()})

    def test_plugin_skill_invocation_is_namespaced_slash_command(self):
        c = registry.Capability("skill", "myplugin:foo", "d")
        self.assertEqual(engine._invocation(c, "go"), "/myplugin:foo go")

    def test_discovers_plugin_agents_as_namespaced_agent_caps(self):
        path = self._manifest()
        with open(path) as f:
            inst = json.load(f)["plugins"]["myplugin@mp"][0]["installPath"]
        os.makedirs(os.path.join(inst, "agents"))
        with open(os.path.join(inst, "agents", "inspector.md"), "w") as f:
            f.write("---\nname: inspector\ndescription: finds causes\ntools: Bash, mcp__nr__*\n---\nbody")
        registry.PLUGINS_FILE = path
        self.assertEqual([n for n, _, _, _ in registry.plugin_agents()], ["myplugin:inspector"])
        cap = next(c for c in registry.load() if c.name == "myplugin:inspector")
        self.assertEqual((cap.kind, cap.plugin), ("agent", "myplugin"))
        self.assertIn("mcp__nr__*", cap.declared_tools)
        self.assertIn("Use the myplugin:inspector subagent", engine._invocation(cap, "go"))

    def test_a_write_tool_grant_classifies_write_despite_read_prose(self):
        self.assertEqual(registry.classify("x", "read-only status report", ["Bash", "Read"]), "read")
        self.assertEqual(registry.classify("x", "read-only status report", ["Bash", "Edit"]), "write")
        self.assertEqual(registry.classify("x", "read-only status report", ["Write(/tmp/**)"]), "write")
        c = registry.Capability("agent", "x", "read-only status report")
        c.declared_tools = ["Edit"]
        self.assertEqual(registry.apply_policy([c], {})[0].risk, "write")

    def _inst(self, path):
        with open(path) as f:
            return json.load(f)["plugins"]["myplugin@mp"][0]["installPath"]

    def _write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def test_manifest_declared_skill_dirs_supplement_the_default(self):
        """`plugin.json`'s `skills` adds dirs, never replaces `skills/` — ui-ux-pro-max keeps its
        seven skills in `./.claude/skills/` and Otto saw none of them."""
        path = self._manifest()
        inst = self._inst(path)
        self._write(os.path.join(inst, ".claude-plugin", "plugin.json"),
                    json.dumps({"name": "myplugin", "skills": "./.claude/skills/"}))
        self._write(os.path.join(inst, ".claude", "skills", "brand", "SKILL.md"),
                    "---\nname: brand\ndescription: brand voice\n---\nbody")
        registry.PLUGINS_FILE = path
        got = {n for n, _, _, _ in registry.plugin_skills()}
        self.assertTrue({"myplugin:brand", "myplugin:foo"} <= got)

    def test_a_declared_path_escaping_the_install_is_ignored(self):
        path = self._manifest()
        inst = self._inst(path)
        outside = tempfile.mkdtemp(prefix="otto-outside-")
        self._write(os.path.join(outside, "evil", "SKILL.md"), "---\nname: evil\n---\nbody")
        self._write(os.path.join(inst, ".claude-plugin", "plugin.json"),
                    json.dumps({"skills": [outside, "../../../../.."]}))
        registry.PLUGINS_FILE = path
        self.assertNotIn("myplugin:evil", {n for n, _, _, _ in registry.plugin_skills()})

    def test_plugin_commands_surface_as_namespaced_skills(self):
        """A plugin's `commands/*.md` is a `/<plugin>:<file stem>` slash command — measured
        resolving under `claude -p`, so it is invocable exactly like a skill."""
        path = self._manifest()
        inst = self._inst(path)
        self._write(os.path.join(inst, "commands", "revise.md"),
                    "---\ndescription: revise the docs\nallowed-tools: Read\n---\nbody")
        registry.PLUGINS_FILE = path
        got = {n: d for n, d, _, _ in registry.plugin_skills()}
        self.assertEqual(got.get("myplugin:revise"), "revise the docs")
        cap = next(c for c in registry.load() if c.name == "myplugin:revise")
        self.assertEqual(engine._invocation(cap, "go"), "/myplugin:revise go")

    def test_a_nested_command_is_not_guessed_at(self):
        # Its invoked spelling was never measured; a wrong guess is `Unknown command` x the ladder.
        path = self._manifest()
        self._write(os.path.join(self._inst(path), "commands", "sub", "deep.md"),
                    "---\ndescription: nested\n---\nbody")
        registry.PLUGINS_FILE = path
        self.assertFalse(any(n.endswith("deep") for n, _, _, _ in registry.plugin_skills()))

    def test_a_plugin_cap_is_badged_claude_not_user(self):
        # Plugin caps carry source "builtin" too, so the plugin branch must come first.
        import test_support
        src = test_support.ui_src()
        fn = src[src.index("const sourceTag=c=>"):]
        fn = fn[:fn.index("};")]
        self.assertIn('class="stocktag claude"', fn)
        self.assertLess(fn.index("c.plugin"), fn.index("c.source==='builtin'"))

    def test_a_hyphenated_frontmatter_key_is_its_own_field(self):
        # `[A-Za-z_]+` keys folded `argument-hint:` etc. into the description the router ranks.
        fm = registry._parse_frontmatter(
            "---\ndescription: does x\nargument-hint: <topic>\ndisable-model-invocation: true\n---\n")
        self.assertEqual(fm["description"], "does x")
        self.assertEqual(fm["disable-model-invocation"], "true")

    def test_a_skill_without_a_name_takes_its_directory_name(self):
        path = self._manifest()
        self._write(os.path.join(self._inst(path), "skills", "nameless", "SKILL.md"),
                    "---\ndescription: no name key\n---\nbody")
        registry.PLUGINS_FILE = path
        self.assertIn("myplugin:nameless", {n for n, _, _, _ in registry.plugin_skills()})

    def test_a_disabled_plugin_contributes_nothing(self):
        orig = registry.PLUGIN_SETTINGS_FILE
        self.addCleanup(setattr, registry, "PLUGIN_SETTINGS_FILE", orig)
        registry.PLUGINS_FILE = self._manifest()
        settings = os.path.join(tempfile.mkdtemp(prefix="otto-settings-"), "settings.json")
        with open(settings, "w") as f:
            json.dump({"enabledPlugins": {"myplugin@mp": False}}, f)
        registry.PLUGIN_SETTINGS_FILE = settings
        self.assertEqual(list(registry.plugin_skills()), [])
        self.assertEqual(list(registry.plugin_agents()), [])


class ConfigTests(unittest.TestCase):
    def test_write_is_superset_of_read(self):
        self.assertTrue(set(config.READ_TOOLS).issubset(set(config.WRITE_TOOLS)))
        self.assertIn("Edit", config.WRITE_TOOLS)
        self.assertNotIn("Edit", config.READ_TOOLS)

    def test_is_no_reply_tolerates_wrappers_but_demands_the_whole_output(self):
        """Note the asymmetry this is tuned for: a false positive silently swallows an answer
        somebody is waiting for, a miss just posts a reply we'd rather have skipped."""
        for yes in ("NO_REPLY", " NO_REPLY ", "\nNO_REPLY\n", "no_reply", "`NO_REPLY`",
                    "**NO_REPLY**", "_NO_REPLY_", '"NO_REPLY"', "NO_REPLY.", "NO_REPLY!",
                    "```NO_REPLY```"):
            self.assertTrue(config.is_no_reply(yes), repr(yes))
        for no in ("", None, "NO_REPLY (nothing to add)", "I'll send NO_REPLY", "no reply",
                   "NOREPLY", "Nothing to reply here", "NO_REPLY\n\nbut also: the build is red",
                   "Sure — the build is green."):
            self.assertFalse(config.is_no_reply(no), repr(no))


class DataDirIgnoredTests(unittest.TestCase):
    """`data/` is runtime state that must never be committed, but .gitignore enumerates its
    subpaths one by one — so every new store added under DATA_DIR is a chance to forget one.
    `data/workspaces/` was forgotten, and each entry there is a full clone WITH its own .git,
    so an in-flight repo-mode run showed up as an untracked embedded repo in `git status`.

    Enumerating the literals out of the source (rather than listing them here) is what makes
    this a root fix: a store added tomorrow is covered without touching this test."""

    ROOT = os.path.dirname(os.path.abspath(__file__))

    def _data_paths(self):
        pat = re.compile(r'os\.path\.join\(\s*(?:config\.)?DATA_DIR\s*,\s*"([^"/]+)"')
        found = set()
        for name in sorted(glob.glob(os.path.join(self.ROOT, "*.py"))):
            with open(name, encoding="utf-8") as f:
                found.update(pat.findall(f.read()))
        # A glob is a PATTERN over data/, not a store written under it (file_safety builds the
        # deny rule this way) — `git check-ignore data/**` answers about a path that never
        # exists, so it would report a miss forever.
        return {p for p in found if "*" not in p}

    def test_every_runtime_store_under_data_is_gitignored(self):
        paths = self._data_paths()
        self.assertGreater(len(paths), 10, "the DATA_DIR literal scan found suspiciously little")
        missed = []
        for p in sorted(paths):
            rc = subprocess.run(["git", "check-ignore", "-q", os.path.join("data", p)],
                                cwd=self.ROOT, capture_output=True).returncode
            if rc != 0:
                missed.append(f"data/{p}")
        self.assertEqual(missed, [],
                         f"these runtime paths are written under data/ but are NOT gitignored: "
                         f"{missed}. Add them to .gitignore — data/ is never committed.")

    def test_no_data_rule_is_directory_only(self):
        """The test above asks `git check-ignore` about the LIVE worktree, where a store that
        already exists is matched by a `data/x/` rule and reads as covered. On a fresh clone
        nothing under data/ exists yet, the directory-only rules match nothing, and the first
        run drops untracked state into `git status` — the one moment this list exists for.

        A trailing slash is the whole difference, so assert on the spelling rather than trying
        to reproduce a clean checkout."""
        with open(os.path.join(self.ROOT, ".gitignore"), encoding="utf-8") as f:
            bad = [ln.strip() for ln in f
                   if ln.strip().startswith("data/") and ln.strip().endswith("/")]
        self.assertEqual(bad, [], f"these data/ rules only match an EXISTING directory: {bad}. "
                                  f"Drop the trailing slash so they also match a fresh clone.")


class OpenSourceHygieneTests(unittest.TestCase):
    """No tracked file may name the operator, their employer, or that employer's systems.

    Otto is published as open source, so every tracked byte is public. The pre-publication
    scrub found ~140 such references — a bundled capability hardcoded to one company's GitHub
    org and project-board node ids, regression fixtures describing a real production mesh by
    hostname, and a person's name as a shipped default. None of it was secret; all of it made
    the project read as somebody's internal tool and disclosed more than it meant to.

    A grep is the only thing that catches the NEXT one. The comments in this codebase are
    load-bearing — they cite the real incident behind each guard — so the pressure to paste a
    real hostname or ticket ref back in is constant and the result looks perfectly normal in
    review. Rewrite the example, keep the reasoning.

    Needles are assembled from halves so this file does not match its own list."""

    ROOT = os.path.dirname(os.path.abspath(__file__))

    # (first half, second half) — joined at runtime. Add to this list, never a bare literal.
    FORBIDDEN = [
        ("une", "eq"), ("face", "me.atlassian"), ("rip", "ley"), ("chew", "y"),
        ("mage", "ling"), ("dh", "op"), ("team", "city"), ("ren", "ny"),
        ("mat", "ias"), ("flow", "ise"), ("bish", "op"), ("zsca", "ler"),
        ("harbor.", "prd"), ("prd-", "nv"), ("prd-", "ie"), ("dev-", "nv"),
        ("ent-", "nv"), ("ent-", "ie"), ("U06AHB", "0LZ3Q"), ("1581974", "74045"),
        ("PVT_", "kw"), ("PVTSSF", "_"), ("/home/matias", "-sosa"),
    ]

    # The copyright line is the ONE place the author's own name belongs — a licence naming
    # nobody grants nothing. Everywhere else, a person's name is a leak.
    EXEMPT = {"LICENSE"}

    def test_no_tracked_file_names_a_real_person_org_or_host(self):
        ls = subprocess.run(["git", "ls-files", "-z"], cwd=self.ROOT,
                            capture_output=True, text=True)
        if ls.returncode != 0:
            self.skipTest("not a git checkout")
        needles = [a + b for a, b in self.FORBIDDEN]
        hits = []
        for rel in ls.stdout.split("\0"):
            if not rel:
                continue
            path = os.path.join(self.ROOT, rel)
            try:
                with open(path, encoding="utf-8", errors="ignore") as f:
                    body = f.read().lower()
            except OSError:                     # a staged deletion, a submodule
                continue
            if os.path.abspath(path) == os.path.abspath(__file__):
                continue                        # the needle table itself
            if rel in self.EXEMPT:
                continue
            for n in needles:
                if n in body:
                    hits.append(f"{rel}: {n}")
        self.assertEqual(hits, [],
                         "these tracked files name a real person, employer or internal host, and "
                         f"this repo is PUBLIC: {hits}. Rewrite the example onto the fictional "
                         "acme-corp / example.com fleet — the reasoning in the comment is worth "
                         "keeping, the real name never is.")


class ParallelRunnerTests(unittest.TestCase):
    """`run_tests.py` is what CI trusts, so a test it silently skipped would be a green lie."""

    def _in(self, files):
        import run_tests
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        for name, body in files.items():
            with open(os.path.join(d, name), "w") as f:
                f.write("import unittest\n" + body)
        env = {**os.environ, "PYTHONPATH": d}
        shutil.copy(run_tests.__file__, d)
        return subprocess.run([sys.executable, os.path.join(d, "run_tests.py")], cwd=d, env=env,
                              capture_output=True, text=True, timeout=60)

    CASE = "class {}(unittest.TestCase):\n def test_a(self): {}\n def test_b(self): pass\n"

    def test_every_test_runs_and_a_failure_fails_the_run(self):
        ok = self._in({"test_x.py": self.CASE.format("A", "pass") + self.CASE.format("B", "pass"),
                       "test_y.py": self.CASE.format("C", "pass")})
        self.assertEqual(ok.returncode, 0, ok.stdout)
        self.assertIn("6 tests", ok.stdout)
        skip = self._in({"test_x.py": self.CASE.format("A", "self.skipTest('no bwrap')")})
        self.assertIn("(skipped=1)", skip.stdout)
        self.assertEqual(self._in({"test_x.py": self.CASE.format("A", "self.fail()")}).returncode, 1)

    def test_a_file_that_cannot_be_imported_fails_the_run(self):
        out = self._in({"test_x.py": self.CASE.format("A", "pass"), "test_z.py": "import nope_x\n"})
        self.assertEqual(out.returncode, 1)
        self.assertIn("nope_x", out.stdout)

    def test_a_process_that_dies_early_or_runs_too_few_is_a_failure(self):
        out = self._in({"test_x.py": self.CASE.format("A", "__import__('os')._exit(0)")})
        self.assertEqual(out.returncode, 1, out.stdout)


class TemporalPinTests(unittest.TestCase):
    """`requirements.txt` pinned `temporalio==1.8.0` while every run and all 940 tests were
    executing against 1.30.0 — the SDK number had been copied from the Temporal CLI's pin in
    install.sh, whose scheme is unrelated. Nothing failed (1.8.0 still passes the suite), which
    is exactly why it survived: a wrong pin is only felt by whoever rebuilds the venv during a
    recovery, and then it's silent drift, not an error."""

    ROOT = os.path.dirname(os.path.abspath(__file__))

    def _pin(self):
        with open(os.path.join(self.ROOT, "requirements.txt"), encoding="utf-8") as f:
            m = re.search(r"^temporalio==([\w.]+)\s*$", f.read(), re.M)
        self.assertIsNotNone(m, "temporalio must be pinned with == in requirements.txt")
        return m.group(1)

    def test_the_pin_is_the_version_the_suite_actually_runs_against(self):
        try:
            import temporalio
        except ImportError:
            self.skipTest("temporalio not installed")
        installed = getattr(temporalio, "__version__", None) or \
            __import__("importlib.metadata", fromlist=["version"]).version("temporalio")
        self.assertEqual(
            self._pin(), installed,
            f"requirements.txt pins temporalio=={self._pin()} but this venv runs {installed}. "
            f"A rebuilt venv would not be the environment these tests passed in — bump the pin "
            f"to the tested version (NOT to the Temporal CLI's version, a separate scheme).")

    def test_the_two_files_that_state_the_sdk_pin_agree(self):
        """`requirements.txt` is what install.sh and CI install; `pyproject.toml` is what tooling
        reads. Nothing installs from the second, so a divergence is silent here and only felt by
        whoever trusts the metadata — and dependabot bumps manifests one file at a time."""
        with open(os.path.join(self.ROOT, "pyproject.toml"), encoding="utf-8") as f:
            m = re.search(r'temporalio==([\w.]+)', f.read())
        self.assertIsNotNone(m, "pyproject.toml must pin temporalio with ==")
        self.assertEqual(m.group(1), self._pin(),
                         f"pyproject.toml pins temporalio=={m.group(1)} but requirements.txt "
                         f"pins {self._pin()} — bump both or neither")

    def _cli_pin(self):
        with open(os.path.join(self.ROOT, "install.sh"), encoding="utf-8") as f:
            sh = f.read()
        m = re.search(r'^TEMPORAL_CLI_VERSION="([\w.]+)"', sh, re.M)
        self.assertIsNotNone(m, "install.sh must pin the Temporal CLI version")
        # Declaring the version is only a pin if the install command actually uses it —
        # a literal left behind below drifts from the declaration in total silence.
        self.assertIn('v${TEMPORAL_CLI_VERSION}/temporal_cli_${TEMPORAL_CLI_VERSION}_', sh,
                      "install.sh declares TEMPORAL_CLI_VERSION but downloads a literal — "
                      "the declaration and the installed version would drift in silence")
        return m.group(1)

    def test_every_pinned_cli_checksum_is_a_sha256(self):
        """The download is only pinned if each platform's hash is a real sha256 — a truncated or
        placeholder value would pass the string compare on nothing and get caught at install time
        on someone else's machine, not here."""
        with open(os.path.join(self.ROOT, "install.sh"), encoding="utf-8") as f:
            sh = f.read()
        rows = re.findall(r'^\s*((?:darwin|linux)_(?:amd64|arm64))\)\s*echo "([0-9a-f]*)"',
                          sh, re.M)
        self.assertEqual({p for p, _ in rows},
                         {"darwin_amd64", "darwin_arm64", "linux_amd64", "linux_arm64"},
                         "install.sh must carry a pinned checksum for every platform it installs on")
        for platform, digest in rows:
            self.assertEqual(len(digest), 64, f"{platform} checksum is not a sha256: {digest!r}")

    def test_the_readme_manual_setup_restates_the_pin_and_checksum_install_sh_uses(self):
        """README's manual block is a second copy of the CLI version AND of the linux_amd64
        sha256. Nothing installs from it, so a bump to install.sh orphans it in silence and the
        reader who skipped the installer verifies against a stale hash — the same drift this
        file already guards between requirements.txt and pyproject.toml."""
        with open(os.path.join(self.ROOT, "install.sh"), encoding="utf-8") as f:
            sh = f.read()
        with open(os.path.join(self.ROOT, "README.md"), encoding="utf-8") as f:
            readme = f.read()
        pin = self._cli_pin()
        self.assertTrue(f"temporal_cli_{pin}_linux_amd64.tar.gz" in readme,
                        f"README's manual setup does not download the CLI v{pin} install.sh pins")
        m = re.search(r'^\s*linux_amd64\)\s*echo "([0-9a-f]{64})"', sh, re.M)
        self.assertIsNotNone(m, "install.sh must pin a linux_amd64 checksum")
        self.assertTrue(m.group(1) in readme,
                        f"README verifies against a checksum install.sh no longer pins "
                        f"({m.group(1)}) — bump both or neither")

    def test_the_venv_recovery_can_actually_see_the_failure_it_recovers_from(self):
        """venv reports a missing ensurepip with a bare print() — STDOUT — and hard-wraps it as
        "...because ensurepip is not\navailable.". Redirecting only stderr, or matching the
        sentence line-by-line, silently made the sudo-apt recovery unreachable: it had never
        fired for anyone. Both halves are invisible failures, so both are pinned here."""
        with open(os.path.join(self.ROOT, "install.sh"), encoding="utf-8") as f:
            sh = f.read()
        self.assertTrue(">/tmp/otto-venv.err 2>&1" in sh,
                        "install.sh must capture BOTH streams from `python -m venv` — the "
                        "ensurepip diagnostic goes to stdout, so `2>file` alone captures none")
        m = re.search(r'^\s*if (tr [^\n]*\n[^\n]*grep[^\n]*)', sh, re.M)
        self.assertIsNotNone(
            m, "the ensurepip match must unwrap the text (tr) before grepping — a line-based "
               "grep for the whole sentence never matches, it spans a newline")

    def test_the_cli_pin_is_not_copied_from_the_sdk_pin(self):
        """install.sh's CLI version and the SDK pin are independent schemes. They are read from
        two files, so the only way they match is someone having copied one onto the other."""
        self.assertNotEqual(self._cli_pin(), self._pin(),
                            "the Temporal CLI pin equals the temporalio SDK pin — the schemes are "
                            "unrelated, so this is the copied-number bug, not a coincidence")


class VersioningTests(unittest.TestCase):
    """Otto's version is written ONCE, in `pyproject.toml`, and everything else reads it.

    A service that misreports its own version is worse than one with no version at all: every
    bug report after the drift is filed against a build nobody ran. The failure mode is not
    exotic — a release bumps `pyproject.toml`, a banner or a constant elsewhere keeps the old
    literal, and nothing anywhere errors. So the guard is the grep: no second literal, and the
    three readers (`config`, the changelog, the tag scheme) must agree.

    `docs/releasing.md` carries what a MAJOR/MINOR/PATCH bump means for a service."""

    ROOT = os.path.dirname(os.path.abspath(__file__))
    SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
    # The two files that state a version by design, plus the doc that explains the scheme.
    EXEMPT = {"pyproject.toml", "CHANGELOG.md", "docs/releasing.md", "release.py"}

    def _pyproject_version(self):
        with open(os.path.join(self.ROOT, "pyproject.toml"), encoding="utf-8") as f:
            m = re.search(r'^version = "([^"]+)"', f.read(), re.M)
        self.assertIsNotNone(m, "pyproject.toml must declare [project].version")
        return m.group(1)

    def _changelog(self):
        with open(os.path.join(self.ROOT, "CHANGELOG.md"), encoding="utf-8") as f:
            return f.read()

    def test_the_declared_version_is_semver(self):
        v = self._pyproject_version()
        self.assertRegex(v, self.SEMVER, f"version {v!r} is not X.Y.Z — see docs/releasing.md")

    def test_config_reads_the_version_instead_of_restating_it(self):
        self.assertEqual(config.VERSION, self._pyproject_version(),
                         "config.VERSION disagrees with pyproject.toml — it must PARSE that "
                         "file, never carry its own literal")

    def test_the_running_version_reaches_the_operator(self):
        """The number is only worth keeping if the operator can see which one is serving them:
        `/api/health` carries it, and the UI paints it beside the wordmark."""
        self.assertIn('"version": config.VERSION', server_src(),
                      "/api/health stopped serving the version — the UI chip goes blank and "
                      "'which build is this?' becomes unanswerable from the browser")
        ui = ui_src()
        self.assertIn('id="ver"', ui, "the header lost its version chip")
        self.assertIn("function applyVersion(", ui, "the version painter is gone")
        # The CALL, not the definition: `applyVersion(h)` matches its own `function`
        # line, so the loose spelling passed with the health payload never reaching it.
        self.assertIn("applyVersion(h);", ui,
                      "refreshHealth no longer feeds /api/health to the version chip")

    def test_the_changelog_is_dated_ordered_and_headed_by_this_version(self):
        text = self._changelog()
        self.assertIn("## [Unreleased]", text,
                      "CHANGELOG.md needs an [Unreleased] section to accumulate into, or every "
                      "change lands in a released section that was already published")
        rel = re.findall(r"^## \[(\d+\.\d+\.\d+)\] - (\d{4}-\d{2}-\d{2})$", text, re.M)
        self.assertTrue(rel, "CHANGELOG.md has no released section shaped `## [X.Y.Z] - DATE`")
        self.assertEqual(rel[0][0], self._pyproject_version(),
                         "the newest changelog section is not the version pyproject declares — "
                         "one of the two was bumped by hand; release.py moves both together")
        keys = [tuple(int(x) for x in v.split(".")) for v, _ in rel]
        self.assertEqual(keys, sorted(keys, reverse=True),
                         f"changelog sections are not newest-first: {[v for v, _ in rel]}")

    def test_no_tracked_file_carries_a_second_version_literal(self):
        """The whole point of one source of truth: a banner, a constant or a doc line holding
        `0.1.0` survives every release and starts lying at the next one."""
        ls = subprocess.run(["git", "ls-files", "-z"], cwd=self.ROOT,
                            capture_output=True, text=True)
        if ls.returncode != 0:
            self.skipTest("not a git checkout")
        v = self._pyproject_version()
        # A version in prose ("v0.1.0") or in an assignment — not any bare 0.1.0, which would
        # match an unrelated pin or a percentage and make the guard noise.
        needle = re.compile(rf"v{re.escape(v)}\b|version[^\n]{{0,24}}{re.escape(v)}", re.I)
        hits = []
        for rel in ls.stdout.split("\0"):
            if not rel or rel in self.EXEMPT or rel.startswith("docs/otto-architecture"):
                continue
            path = os.path.join(self.ROOT, rel)
            if os.path.abspath(path) == os.path.abspath(__file__):
                continue                        # this file names the pattern, not a version
            try:
                with open(path, encoding="utf-8", errors="ignore") as f:
                    body = f.read()
            except OSError:                     # a staged deletion, a submodule
                continue
            if needle.search(body):
                hits.append(rel)
        self.assertEqual(hits, [],
                         f"these files restate the version {v}: {hits}. Read it from "
                         "config.VERSION (or /api/health) instead — a copy drifts silently at "
                         "the next release.")


class ReleaseScriptTests(unittest.TestCase):
    """`release.py` IS the release process (docs/releasing.md describes it rather than listing
    steps), so its two pure functions are the ones that decide what a tag means and whether the
    changelog stays navigable. Both are exercised here off-disk — the script itself refuses a
    dirty tree, so nothing in the suite can run it end to end."""

    def setUp(self):
        import release
        self.release = release

    def test_release_notes_are_that_versions_section_only(self):
        """A tag alone never shows under Releases; the workflow publishes one with these notes."""
        text = ("## [Unreleased]\n\n- next\n\n## [0.2.0] - 2026-09-05\n\n- second\n\n"
                "## [0.1.0] - 2026-09-04\n\n- first\n\n"
                "[Unreleased]: https://example.invalid/compare/v0.2.0...HEAD\n")
        self.assertEqual(self.release.notes(text, "0.2.0"), "- second")
        self.assertEqual(self.release.notes(text, "0.1.0"), "- first")
        self.assertIsNone(self.release.notes(text, "0.3.0"))
        wf = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               ".github", "workflows", "release-tag.yml")).read()
        self.assertIn("python release.py notes", wf)
        self.assertIn("gh release create", wf)

    def test_bump_walks_semver_and_accepts_an_explicit_version(self):
        self.assertEqual(self.release.bump("1.2.3", "patch"), "1.2.4")
        self.assertEqual(self.release.bump("1.2.3", "minor"), "1.3.0")
        self.assertEqual(self.release.bump("1.2.3", "major"), "2.0.0")
        self.assertEqual(self.release.bump("1.2.3", "9.0.1"), "9.0.1")

    def test_an_empty_unreleased_section_is_detected(self):
        """Releasing an empty section publishes a version whose changelog says nothing — the
        one mistake a human makes when the work landed but the entry never did."""
        self.assertEqual(self.release.unreleased_body(
            "# C\n\n## [Unreleased]\n\n## [0.1.0] - 2026-09-04\n\n- first\n"), "")
        self.assertIn("- added", self.release.unreleased_body(
            "# C\n\n## [Unreleased]\n\n- added a thing\n\n## [0.1.0] - 2026-09-04\n"))

    def test_closing_a_section_re_points_both_compare_links(self):
        text = ("## [Unreleased]\n\n- a thing\n\n## [0.1.0] - 2026-09-04\n\n- first\n\n"
                "[Unreleased]: https://example.invalid/compare/v0.1.0...HEAD\n"
                "[0.1.0]: https://example.invalid/releases/tag/v0.1.0\n")
        out = self.release.rewrite_changelog(text, "0.1.0", "0.2.0", "2026-09-05")
        self.assertIn("## [0.2.0] - 2026-09-05", out)
        self.assertIn("## [Unreleased]\n\n## [0.2.0]", out,
                      "Unreleased must survive the release, empty, for the next change to land in")
        self.assertIn("compare/v0.2.0...HEAD", out, "Unreleased still compares against the old tag")
        self.assertIn("[0.2.0]: ", out, "the new section has no link definition, so it renders bare")
        self.assertIn("- a thing", out, "the entries were dropped instead of being released")

    def test_a_released_section_rewritten_after_its_tag_is_caught(self):
        """A branch merged after a release resolved its [Unreleased] entries INTO that
        release's section — 0.3.0's changelog credited it with onboarding, which its tag lacks."""
        shipped = "## [Unreleased]\n\n## [0.3.0] - 2026-10-17\n\n- factory\n"
        now = ("## [Unreleased]\n\n## [0.3.0] - 2026-10-17\n\n- onboarding\n- factory\n\n"
               "[Unreleased]: https://example.invalid/compare/v0.3.0...HEAD\n")
        self.assertEqual(self.release.rewritten_sections(now, {"0.3.0": shipped}), ["0.3.0"])
        self.assertEqual(self.release.rewritten_sections(
            now.replace("- onboarding\n", ""), {"0.3.0": shipped}), [],
            "the link block below the last section must not count as part of its body")
        self.assertEqual(self.release.rewritten_sections(now, {"0.3.0": None}), [],
                         "a version with no tag here has nothing to compare against")

    def test_the_tag_is_cut_by_ci_on_the_landed_commit_never_locally(self):
        """`main` squash-merges, so the commit release.py makes never lands: a local tag pointed
        at an orphan and diverged `main` (v0.4.0). CI tags the commit that DID land."""
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "release.py")).read()
        self.assertNotIn('"tag", "-a"', src, "release.py must not tag; the workflow does")
        wf = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               ".github", "workflows", "release-tag.yml")).read()
        self.assertIn("paths: [pyproject.toml]", wf)
        self.assertIn('"$GITHUB_SHA"', wf, "the tag must go on the commit that landed")
        self.assertIn("already tagged", wf, "a non-bump pyproject edit must be a no-op")


class NotificationContentTests(unittest.TestCase):
    """The rule that request/ticket/message CONTENT reaches a push only through `detail` is
    enforced at the SIGNATURE (delivery.notify has no body param) — but a call site can still
    smuggle content into `title` or `note`, and that would be invisible. So grep the real call
    sites, the same way GateStateForwardingTests greps the gate whitelist."""

    # Every way a push is raised. Written out rather than pattern-matched on a bare `notify(`
    # suffix: the first version of this used a `(?<![\w.])` lookbehind, which excluded exactly
    # `self._notify(` and `delivery.notify(` — i.e. ALL of them — so the test greped nothing and
    # passed vacuously through two deliberate mutations. Hence test_the_grep_is_not_vacuous.
    _CALL_RE = re.compile(r"(?:self\._notify|delivery\.notify)\(")

    def _notify_calls(self, path):
        """Every push call in `path`, as source text, with parens balanced. The pipeline is four
        files since issue #58 — `workflows.py` alone would miss the swarm's completion push."""
        src = workflow_src() if path == "workflows.py" else open(path, encoding="utf-8").read()
        calls, i = [], 0
        while True:
            m = self._CALL_RE.search(src, i)
            if not m:
                return calls
            depth, j = 1, m.end()
            while j < len(src) and depth:
                depth += (src[j] == "(") - (src[j] == ")")
                j += 1
            calls.append(src[m.end():j - 1])
            i = j

    @staticmethod
    def _args(call):
        """Split a call's source into top-level arguments. Splitting on a bare comma breaks
        inside a nested call — `notify(payload.get("title", ""), lines=…)` reads as a positional
        second arg of `""` — which is a false POSITIVE, and a guard that cries wolf gets deleted."""
        args, depth, buf = [], 0, ""
        for ch in call:
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
            if ch == "," and depth == 0:
                args.append(buf.strip())
                buf = ""
                continue
            buf += ch
        if buf.strip():
            args.append(buf.strip())
        return args

    def test_the_grep_is_not_vacuous(self):
        """A source-greping guard that matches nothing is indistinguishable from a passing one."""
        counts = {p: len(self._notify_calls(p)) for p in ("workflows.py", "activities.py")}
        self.assertGreaterEqual(counts["workflows.py"], 4, counts)
        self.assertGreaterEqual(counts["activities.py"], 2, counts)

    def test_no_call_site_puts_request_text_in_the_always_sent_half(self):
        """`request`, `result` and a clarification `question` are content. They may appear in a
        call only as the value of `detail=` — never in the title or a metadata line, which are
        sent whatever OTTO_NTFY_DETAIL says."""
        for path in ("workflows.py", "activities.py"):
            for call in self._notify_calls(path):
                before = call[:call.index("detail=")] if "detail=" in call else call
                for token in ("request", "clar[", "['question']", '["question"]', "result"):
                    self.assertNotIn(
                        token, before,
                        f"{path}: content {token!r} reaches the always-sent half of "
                        f"notify({' '.join(call.split())[:100]}…) — put it in detail=")

    def test_every_notify_call_site_was_migrated_off_the_positional_body(self):
        """A second positional arg is the OLD content-leaking shape (`notify(title,
        request[:250])`). delivery.notify makes it a TypeError; this catches it at review time,
        and covers self._notify too."""
        for path in ("workflows.py", "activities.py"):
            for call in self._notify_calls(path):
                args = self._args(" ".join(call.split()))
                if len(args) < 2:
                    continue
                second = args[1]
                self.assertTrue(
                    second.startswith("*") or re.match(r"[\w]+\s*=", second),
                    f"{path}: positional second arg {second!r} in "
                    f"notify({' '.join(call.split())[:100]}…) — content risk")


class WidAllocationTests(unittest.TestCase):
    """Locally-minted run ids must be process-unique: a bare counter collided across the
    server and worker processes (both restart at 0), so two unrelated runs could mint the
    same "wf-0001" — overwriting each other's transcripts and producing ambiguous audit rows."""

    def test_wids_are_namespaced_and_monotonic(self):
        a, b = engine._next_wid(), engine._next_wid()
        self.assertTrue(a.startswith(f"wf-{engine._RUN_NS}-"), a)
        self.assertNotEqual(a, b)
        self.assertEqual(len(engine._RUN_NS), 6)    # uuid-derived per-process namespace


class StorageTests(unittest.TestCase):
    """storage.py (issue #88): server.py and worker.py are separate processes doing
    read-modify-write on the same data/*.json files — mutate_json must serialize them
    (no lost updates) and land writes atomically (a reader never sees a torn file)."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="otto-storage-")
        self.path = os.path.join(self.dir, "store.json")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_read_json_tolerant(self):
        self.assertEqual(storage.read_json(self.path, []), [])           # missing -> default
        with open(self.path, "w") as f:
            f.write("{not json")
        self.assertEqual(storage.read_json(self.path, {"d": 1}), {"d": 1})  # invalid -> default

    def test_mutate_roundtrip(self):
        out = storage.mutate_json(self.path, lambda d: d + ["a"], default=[])
        self.assertEqual(out, ["a"])
        out = storage.mutate_json(self.path, lambda d: d + ["b"], default=[])
        self.assertEqual(out, ["a", "b"])
        self.assertEqual(storage.read_json(self.path, None), ["a", "b"])

    def test_unchanged_skips_write(self):
        # "nothing new to remember" must not even create the data file
        got = storage.mutate_json(self.path, lambda d: storage.UNCHANGED, default=["seed"])
        self.assertEqual(got, ["seed"])
        self.assertFalse(os.path.exists(self.path))

    def test_write_json_overwrites(self):
        storage.write_json(self.path, {"a": 1})
        storage.write_json(self.path, {"b": 2})
        self.assertEqual(storage.read_json(self.path, None), {"b": 2})

    def test_no_lost_updates_across_processes(self):
        # The real failure mode: concurrent Temporal activities + HTTP threads racing on one
        # store. Without the lock, most of these appends would overwrite each other.
        import multiprocessing
        workers, iterations = 4, 25
        procs = [multiprocessing.Process(target=_storage_hammer, args=(self.path, w, iterations))
                 for w in range(workers)]
        for p in procs:
            p.start()
        # while writers hammer, the file must ALWAYS parse (atomic replace: old or new,
        # never torn). read raw — read_json's tolerance would mask a torn file here.
        deadline_guard = 0
        while any(p.is_alive() for p in procs):
            try:
                with open(self.path) as f:
                    json.load(f)
            except FileNotFoundError:
                pass                                # not created yet — fine
            deadline_guard += 1
            if deadline_guard > 100_000:            # safety valve, never expected
                break
        for p in procs:
            p.join(timeout=60)
            self.assertEqual(p.exitcode, 0)
        data = storage.read_json(self.path, [])
        self.assertEqual(len(data), workers * iterations)                # zero lost updates
        self.assertEqual(len({tuple(e) for e in data}), workers * iterations)


class CapabilityTableColumnsTests(unittest.TestCase):
    """The capabilities table is `table-layout: fixed`, so its <colgroup>, <thead> and every row
    must agree on the column count — one missing <td> silently shifts every control right of it
    into the wrong column. Greps the three ends against each other."""

    def _html(self):
        return ui_src()

    def test_colgroup_header_and_row_have_the_same_number_of_cells(self):
        html = self._html()
        cols = len(re.findall(r"<col\b", re.search(r"const CAP_COLS=`(.*?)`", html, re.S).group(1)))
        head = len(re.findall(r"<th\b", re.search(r"const CAP_HEAD=`(.*?)`", html, re.S).group(1)))
        row = len(re.findall(r"<td\b", re.search(r"const capRowHtml=c=>`(.*?)`;", html, re.S).group(1)))
        self.assertGreaterEqual(row, 6, "grep found no cells — the assertion below is vacuous")
        self.assertEqual((cols, head), (row, row), "capability table columns are out of step")

    def test_every_informational_column_can_be_shed_on_a_narrow_window(self):
        # A fixed-layout table OVERFLOWS rather than shrinking, so each non-interactive column
        # needs its own breakpoint. Risk/On/actions stay — they're the controls.
        html = self._html()
        for col in ("c-used", "c-score", "c-exec"):
            self.assertRegex(html, r"@media \(max-width: \d+px\) \{ \.captable \." + col + r" \{ display: none",
                             f"{col} has no narrow-window breakpoint")

    def test_the_truncated_description_carries_a_title(self):
        # The cell's fixed width ellipsises the description, so without a title= the tail is
        # unreadable with no way to reveal it.
        row = re.search(r"const capRowHtml=c=>`(.*?)`;", self._html(), re.S).group(1)
        self.assertRegex(row, r'<small title="\$\{esc\(c\.description\)\}"')


class ComposerOverrideForwardingTests(unittest.TestCase):
    """The composer's Model picker is only honoured on the path that reads it. A handoff and a
    resume are both driven from the same visible composer, so an ingress that drops the override
    reads as the picker being broken — measured on web-b488e127, which ran claude-sonnet-5 while
    the picker said Deepseek Flash. Same shape as the gate-whitelist test: catch the dropped hop."""

    def _src(self, name):
        with open(os.path.join(os.path.dirname(__file__), name),
                  encoding="utf-8", errors="surrogateescape") as f:
            return f.read()

    def _call(self, src, marker, start=0):
        i = src.index(marker, start)
        return src[i:src.index("}))", i) + 3]

    def _handoff_call(self, src):
        """The handoff's re-submit, sliced from INSIDE its own branch. The bare marker finds
        the model-rebind call above it — both re-submit `request:task+carryContextForSubmit(true)`
        — so every "handoff" assertion here was reading the rebind call and passed with the
        handoff's own arguments deleted. Measured by deleting them."""
        return self._call(src, 'api("/api/submit",{request:task',
                          src.index("if(out && out.handoff){"))

    def test_the_handoff_resubmit_carries_the_whole_composer(self):
        # A handoff IS a fresh submit — it re-enters /api/submit, so every setting a normal
        # submit sends must ride along or the visible composer silently doesn't apply.
        call = self._handoff_call(ui_src())
        for field in ("model_override", "memory_enabled", "repo", "qa", "auto_approve", "effort"):
            self.assertIn(field, call, f"the handoff re-submit drops {field}")

    def test_the_handoff_carries_the_conversation_into_the_fresh_run(self):
        # The handoff leaves a live session exactly as the rebind does, and the classifier's
        # task line is written to be executable with NO access to the exchange it came out of.
        # Without the carry, turn 9 of a brainstorm restarts from one sentence — and since the
        # chat rebinds to the new session, every later turn resumes the impoverished one
        # (chat 9af2f11d: five handoffs, five restarts).
        self.assertIn("carryContextForSubmit(true)", self._handoff_call(ui_src()),
                      "the handed-off run drops the conversation")

    def test_the_handoff_and_rebind_resubmits_carry_the_auto_approve_toggle(self):
        # Dropping it re-gates a run the human already pre-authorized on screen — the opposite
        # failure to the model picker's, and just as invisible.
        src = ui_src()
        call = self._call(src, 'api("/api/submit",{request:task+carryContextForSubmit(true)')
        self.assertIn("auto_approve: selectedAutoApprove()", call,
                      "the model-rebind re-submit drops the approval toggle")

    def test_the_resume_call_carries_the_model_override(self):
        # `_line`, not `_call`: this assertion passed with the field DELETED, because `_call`'s
        # window ran past the one-line fetch into the rebind re-submit below it, which carries
        # a model_override of its own. A guard that cannot fail is not a guard.
        line = self._line(ui_src(), 'api("/api/continue",{session_id')
        self.assertIn("model_override: selectedModelOverride()", line,
                      "/api/continue is called without the composer's model pick")

    def _line(self, src, marker):
        """The single SOURCE LINE holding a call — the tight window. `_call` slices to the next
        `}))`, which for the one-line /api/continue fetch (it ends `}); }`) runs on into the
        NEXT call and reads its arguments as this one's: a field dropped from /api/continue is
        then still found, in the rebind re-submit below it. Measured by deleting it."""
        i = src.index(marker)
        return src[src.rindex("\n", 0, i) + 1:src.index("\n", i)]

    def test_every_composer_resubmit_carries_the_effort_pick(self):
        # Effort is one more composer control on the same three paths the model pick rides. A
        # dropped hop is invisible: the run completes, at the wrong effort, reporting success.
        src = ui_src()
        for call, what in ((self._call(src, 'api("/api/submit",{request:task'), "model-rebind"),
                           (self._handoff_call(src), "handoff")):
            self.assertIn("effort:", call,
                          f"the {what} re-submit drops the effort pick")
        self.assertIn("effort: selectedEffort()",
                      self._line(src, 'api("/api/continue",{session_id'),
                      "the resume call drops the effort pick")

    def test_api_continue_validates_and_forwards_the_effort_pick(self):
        # Same grep-shaped guard as the model override, for the same reason: the Temporal branch
        # of /api/continue can't be driven from a unit test.
        src = server_src()
        i = src.index('params = {"request": body["message"], "resume": body["session_id"]')
        branch = src[i:i + 2400]
        self.assertIn('params["effort"] = effort', branch,
                      "/api/continue accepts an effort pick but never forwards it")
        self.assertIn("config.effort_level(body.get(\"effort\"))", branch,
                      "the effort pick reaches the workflow unvalidated")

    def test_api_continue_validates_and_forwards_the_override(self):
        # Grepped for the same reason as the git-identity fallback: the Temporal branch of
        # /api/continue can't be driven from a unit test.
        src = server_src()
        i = src.index('params = {"request": body["message"], "resume": body["session_id"]')
        branch = src[i:i + 1200]
        self.assertIn('params["model_override"] = model_override', branch,
                      "/api/continue accepts the override but never forwards it")
        self.assertIn("gateway.resolve_model(model_override)", branch,
                      "the override reaches the workflow unvalidated")


class ResumeModelBackendTests(unittest.TestCase):
    """A resumed session is bound to whichever backend minted its id, but the model ENTRY is
    resolved independently (override > cap_exec > phase assignment) — so whatever comes out must
    be re-checked against that binding or a local model id reaches `claude -p`, or a Claude pool
    entry reaches the local runtime, neither of which can serve it. Every case must land on a
    model the session's own backend can actually run."""

    def _cap(self):
        import types
        return types.SimpleNamespace(name="demo", kind="skill", risk="read", description="d",
                                     tool_free=False, cwd=None, mcp_config=None)

    def _swap(self, obj, name, value):
        prev = getattr(obj, name)
        setattr(obj, name, value)
        self.addCleanup(setattr, obj, name, prev)

    _POOL = {"local-flash": {"name": "local-flash", "provider": "openai",
                             "model": "deepseek-v4-flash"},
             "local-other": {"name": "local-other", "provider": "openai", "model": "qwen-3"},
             "claude-tier": {"name": "claude-tier", "provider": "claude",
                             "model": "claude-sonnet-5"}}

    def _run(self, session, override, admin, recorded=None):
        seen, done = {}, {"result": "ok", "cost": 0, "tokens": None, "session_id": session,
                          "is_error": False}

        def _fake_claude(prompt, **k):
            seen.update(backend="claude", model=k.get("model"))
            return done

        def _fake_local(prompt, **k):
            seen.update(backend="local", model=k["model_entry"]["name"])
            return done

        pool = self._POOL
        self._swap(engine.gateway, "resolve_model", pool.get)
        self._swap(engine.gateway, "load", lambda: {"pool": list(pool.values())})
        self._swap(engine.gateway, "exec_model_entry", lambda c: pool[admin])
        self._swap(engine.gateway, "exec_model_id", lambda c: pool[admin]["model"])
        self._swap(engine.local_runtime, "is_local_session",
                   lambda s: str(s).startswith("local-"))
        self._swap(engine.local_runtime, "session_model", lambda s: recorded)
        self._swap(engine, "_claude", _fake_claude)
        self._swap(engine.local_runtime, "run_json", _fake_local)
        engine.run_attempt("go", self._cap(), resume_session=session, wid="w1",
                           model_override=override)
        return seen

    def test_a_claude_session_never_runs_a_local_model_id(self):
        # Unguarded this hands "deepseek-v4-flash" to `claude -p`, which cannot serve it.
        seen = self._run("claude-sess-1", "local-flash", "claude-tier")
        self.assertEqual((seen["backend"], seen["model"]), ("claude", "claude-sonnet-5"),
                         "a local model id leaked into the Claude backend on a resume")

    def test_a_local_session_never_runs_a_claude_pool_entry(self):
        # The mirror, and reachable with NO override at all — a local session resumed while the
        # phase assignment points at Claude handed the Claude entry to the local runtime, whose
        # first act is to look for a `base_url` that a Claude entry does not have.
        seen = self._run("local-sess-1", None, "claude-tier")
        self.assertEqual((seen["backend"], seen["model"]), ("local", "local-flash"),
                         "a Claude pool entry leaked into the local runtime on a resume")

    def test_the_session_own_model_wins_over_any_other_local_entry(self):
        # Which local model is not arbitrary when the session recorded one — resuming a
        # deepseek conversation on qwen silently changes who is answering mid-thread.
        seen = self._run("local-sess-1", None, "claude-tier", recorded="local-other")
        self.assertEqual((seen["backend"], seen["model"]), ("local", "local-other"))

    def test_a_pre_recording_session_is_still_resumable(self):
        # No model recorded (a session file written before it was stored) must fall back to any
        # entry on the same backend, not dead-end — local history is plain, portable messages.
        seen = self._run("local-sess-1", None, "claude-tier", recorded=None)
        self.assertEqual(seen["backend"], "local")

    def test_a_same_backend_override_still_applies(self):
        # Only a CROSS-backend pick is overruled — same-backend, the user's choice still wins.
        seen = self._run("local-sess-1", "local-other", "local-flash")
        self.assertEqual((seen["backend"], seen["model"]), ("local", "local-other"))


class ResumeModelRebindTests(unittest.TestCase):
    """Honouring the backend binding is only half the answer: silently resuming on the OLD model
    is what the user actually saw ("it carries on using that model rather than using the
    override"). A pick the session cannot serve must END the session and run fresh on the chosen
    model, visibly — never be quietly discarded."""

    def _src(self, name):
        with open(os.path.join(os.path.dirname(__file__), name),
                  encoding="utf-8", errors="surrogateescape") as f:
            return f.read()

    def test_api_continue_rebinds_a_cross_backend_pick(self):
        src = server_src()
        i = src.index('params = {"request": body["message"], "resume": body["session_id"]')
        branch = src[i:i + 2000]
        self.assertIn("local_runtime.session_backend(", branch,
                      "/api/continue resumes without checking the session's backend")
        self.assertIn("gateway.backend_of(", branch,
                      "the picked entry's backend is compared by some spelling other than the "
                      "one dispatch source — the two can disagree")
        self.assertIn('"rebind"', branch,
                      "a cross-backend pick is swallowed instead of rebinding to a fresh run")

    def test_the_client_carries_the_conversation_into_the_rebound_run(self):
        # A rebind leaves a live session, so the history that resume carried implicitly has to be
        # passed explicitly — otherwise switching model silently forgets the conversation.
        html = ui_src()
        branch = html[html.index("if(out && out.rebind){"):html.index("if(out && out.handoff){")]
        self.assertIn("carryContextForSubmit(true)", branch,
                      "the rebound run drops the conversation")
        self.assertIn("model_override: out.rebind.model", branch)
        self.assertIn("currentSession=null", branch, "the dead session is left bound")
        self.assertNotIn("suppressCarry=true", branch, "suppressCarry would void the carry")

    def test_the_switch_is_stated_on_screen(self):
        html = ui_src()
        branch = html[html.index("if(out && out.rebind){"):html.index("if(out && out.handoff){")]
        self.assertIn("recordMsg(", branch, "the session ends with no visible explanation")

    def test_the_carry_states_what_to_do_with_itself(self):
        # A bare "for context" label leaves the run free to re-check and then quietly serve a
        # figure different from the one above it (judged a fabricated "live" pull on
        # web-50af486b), or to skip the check and assert nothing changed. Measured on the local
        # model: 1/5 replies reconciled the conflict under the bare label, 5/5 under this text.
        html = ui_src()
        body = html[html.index("function carryContextForSubmit("):]
        block = body[:body.index("\n}")]
        self.assertIn("re-checked with tools", block, "the carry doesn't require a re-check")
        self.assertIn("say what changed", block, "the carry doesn't require reconciliation")

    def test_the_carry_is_budgeted_and_keeps_the_opening_message(self):
        """A fixed `slice(-N)` window sizes the carry by turn COUNT, so a long conversation
        whose recent turns are "yes" / "that's better" carries none of what decided the work.
        Two properties: the window is spent as a character BUDGET, and the opening message —
        the only turn that says what the exchange is about — survives an elided middle, which
        must be declared rather than presented as a continuous transcript."""
        html = ui_src()
        body = html[html.index("function carryContextForSubmit("):]
        block = body[:body.index("\n}")]
        self.assertIn("BUDGET", block, "the carry is still sized by turn count, not by length")
        self.assertNotIn("msgs.slice(-MAX)", block, "the fixed-count window came back")
        self.assertIn("fmt(msgs[0])", block, "the opening message is dropped with the middle")
        self.assertIn("omitted from this excerpt", block,
                      "an elided middle is presented as the whole exchange")

    def test_carry_context_honours_the_force_flag(self):
        # The guard exists because resume carries history implicitly; the rebind path is the one
        # case where a session is live AND the carry is still needed.
        html = ui_src()
        body = html[html.index("function carryContextForSubmit("):]
        self.assertIn("(currentSession && !force)", body[:200],
                      "carryContextForSubmit still returns '' for every live session")


class OnboardingTests(unittest.TestCase):
    """UI onboarding (`onboarding.py`): answers → a settings diff + an integration checklist,
    applied only as previewed. It must be safe to run any number of times, so a profile is a FULL
    assignment of its keys and a second apply of the same answers changes nothing."""

    def setUp(self):
        import onboarding
        self.ob = onboarding
        self._path = config._SETTINGS_PATH
        self._dir = tempfile.mkdtemp(prefix="otto-onboarding-")
        config._SETTINGS_PATH = os.path.join(self._dir, "settings.json")
        config._store_memo["stamp"] = None
        self._state = mock.patch.object(onboarding, "_STATE", os.path.join(self._dir, "ob.json"))
        self._state.start()
        # A developer's .env pins knobs via run.sh; a pinned key would read as "pinned", not "set".
        envs = {config._SETTING_SPECS[k][0] for k in onboarding._PROFILE_KEYS}
        self._env = mock.patch.dict(os.environ, {k: "" for k in envs})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._state.stop()
        config._SETTINGS_PATH = self._path
        config._store_memo["stamp"] = None
        shutil.rmtree(self._dir, ignore_errors=True)

    def _apply(self, answers):
        return self.ob.apply(answers, self.ob.preview(answers)["fingerprint"])

    def test_every_gateway_phase_is_explained_in_the_wizard(self):
        import gateway
        self.assertEqual(set(self.ob.PHASES), set(gateway.TASKS))

    def test_models_step_wires_its_open_button(self):
        # The step's Open buttons are rendered by obModelRows but bound only where the step's
        # own render binds them; obReview's binding never sees this step.
        src = ui_src()
        self.assertIn('"models","integrations"', src.replace(" ", ""))
        self.assertIn('if(step==="models") body.querySelectorAll("[data-goto]")', src)

    def test_models_plan_flags_a_local_model_with_no_turn_budget(self):
        import gateway
        cfg = {"pool": [{"name": "c", "provider": "claude", "model": "claude-sonnet-5"},
                        {"name": "q", "provider": "openai", "model": "qwen", "kind": "local"},
                        {"name": "d", "provider": "openai", "model": "ds", "kind": "hosted", "max_turns": 150},
                        {"name": "x", "provider": "codex", "model": "gpt"}],
               "assign": {"execution": "q"}}
        with mock.patch.object(gateway, "load", return_value=cfg):
            mp = self.ob.models_plan()
        by = {m["name"]: m for m in mp["models"]}
        self.assertEqual(set(by), {"q", "d"})          # Claude and Codex have no Otto-side cap
        self.assertIsNone(by["q"]["max_turns"])
        self.assertEqual(by["q"]["effective"], mp["default_turns"])
        self.assertTrue(by["q"]["executes"])
        self.assertEqual(by["d"]["effective"], 150)
        self.assertNotIn("api_key_env", by["q"])

    def test_every_profile_assigns_the_same_real_settings(self):
        # A profile that set a key another left alone would strand it on switch: economic's
        # max_attempts=2 would survive picking balanced.
        self.assertEqual(self.ob.profile_settings("keep"), {})
        for key in set(self.ob.PROFILES) - {"keep"}:
            got = self.ob.profile_settings(key)
            self.assertEqual(set(got), set(self.ob._PROFILE_KEYS), key)
            for name, val in got.items():
                self.assertIn(name, config._SETTING_SPECS)
                self.assertEqual(config._coerce(config._SETTING_SPECS[name][1], val), val, name)

    def test_apply_is_idempotent(self):
        a = {"usage": "work", "profile": "economic", "integrations": []}
        first = self._apply(a)
        self.assertIn("max_attempts", first["applied"])
        self.assertEqual(config.setting("max_attempts"), 2)
        self.assertFalse([s for s in self.ob.preview(a)["settings"] if s["action"] == "set"])
        self.assertEqual(self._apply(a)["applied"], [])

    def test_balanced_after_economic_restores_the_defaults(self):
        self._apply({"profile": "economic"})
        self._apply({"profile": "balanced"})
        store = storage.read_json(config._settings_path(), {})
        self.assertFalse(set(store) & set(self.ob._PROFILE_KEYS), store)

    def test_the_default_pick_changes_nothing(self):
        # The wizard opens by itself on upgraded installs; clicking through must not reset tuning.
        config.save_settings({"max_attempts": 5, "budget_hard_usd": 4.0})
        self.assertEqual(self.ob.normalize({})["profile"], "keep")
        self.assertEqual(self._apply({})["applied"], [])
        self.assertEqual(config.setting("max_attempts"), 5)
        self.assertIn('profile:"keep"', ui_src(), "a re-run must not preselect an old profile")

    def test_no_profile_turns_off_route_or_judge_resampling(self):
        for key in self.ob.PROFILES:
            got = self.ob.profile_settings(key)
            self.assertNotIn("route_confirmations", got, key)
            self.assertNotIn("judge_confirmations", got, key)

    def test_the_guide_asks_for_the_scopes_scope_gaps_would_require(self):
        import slack
        names = [s for s, _w, _o in slack.scope_catalog(slack.USER, {"watch_mentions": False})]
        self.assertNotIn("search:read", names, "a switched-off feature's scope is over-granting")
        self.assertIn("users:read", names)
        bot = {s: o for s, _w, o in slack.scope_catalog(slack.BOT, {})}
        self.assertIs(bot.get("groups:read"), True, "optional private-channel scopes are asked for too")

    def test_an_unusable_mcp_server_is_not_an_integration(self):
        for row in ({"name": "gmail", "confirmed": False}, {"name": "gmail", "health": "failed"}):
            got = self.ob.preview({"integrations": ["email"]}, [row])["integrations"][0]
            self.assertFalse(got["ready"], row)

    def test_test_mode_alone_is_not_set_up(self):
        import slack
        self.assertFalse(self._slack({"enabled": True, "allow_self": True}, [slack.USER])["ready"])

    def test_a_draft_keeps_the_stored_fields_it_never_reached(self):
        self._apply({"usage": "work", "profile": "economic", "integrations": ["slack", "github"]})
        self.ob.skip({"usage": "work", "integrations": None})
        st = self.ob.state()["answers"]
        self.assertEqual(st["profile"], "economic")
        self.assertEqual(st["integrations"], ["slack", "github"])

    def test_an_admin_edit_between_preview_and_apply_refuses(self):
        config.save_settings({"max_attempts": 5})
        fp = self.ob.preview({"profile": "balanced"})["fingerprint"]
        config.save_settings({"max_attempts": 7})          # target is still 3: same "after"
        with self.assertRaises(self.ob.StalePreview):
            self.ob.apply({"profile": "balanced"}, fp)
        self.assertEqual(config.setting("max_attempts"), 7)

    def test_a_usage_change_drops_the_old_usages_picks(self):
        self._apply({"usage": "work", "profile": "keep", "integrations": ["slack", "github"]})
        self.ob.skip({"usage": "personal", "integrations": None})
        self.assertNotIn("integrations", self.ob.state()["answers"])

    def test_a_deep_link_defers_the_wizard_once_not_forever(self):
        init = ui_src()
        init = init[init.index("async function initOnboarding"):]
        self.assertIn("ottoObDeferred", init[:init.index("\n}")])

    def test_underscored_server_names_still_match(self):
        for name, key in (("email_mcp", "email"), ("gdrive_sync", "docs"), ("fastmail", "email"),
                          ("protonmail-mcp", "email"), ("apple-mail", "email")):
            got = self.ob.preview({"integrations": [key]}, [{"name": name}])["integrations"][0]
            self.assertTrue(got["ready"], name)
        got = self.ob.preview({"integrations": ["docs"]}, [{"name": "overdrive"}])["integrations"][0]
        self.assertFalse(got["ready"], "no left boundary matched 'overdrive'")

    def test_a_listed_channel_needs_the_mention_door(self):
        import slack
        with mock.patch.object(slack, "USER_TOKEN", "xoxp-t"):
            self.assertEqual(slack.answering_state(slack.USER, {
                "enabled": True, "allow_channels": ["C123"], "watch_mentions": False}), "nobody")

    def test_one_working_identity_is_a_working_slack(self):
        import slack
        cfg = {"enabled": True, "allow_users": ["U1"], "bot_enabled": True, "bot_allow_users": ["U2"]}
        gaps = {slack.USER: {"missing": [("im:history", "x")], "known": True},
                slack.BOT: {"missing": [], "known": True}}
        with mock.patch.object(slack, "load", return_value=cfg), \
                mock.patch.object(slack, "identity_enabled", return_value=True), \
                mock.patch.object(slack, "scope_gaps", side_effect=lambda i, c=None, cached_only=False: gaps[i]):
            got = self.ob.preview({"integrations": ["slack"]})["integrations"][0]
        self.assertTrue(got["ready"])
        self.assertIn("missing scopes", got["detail"])

    def test_an_unknown_row_carries_no_setup_hint(self):
        import slack
        got = self._slack({"enabled": True, "allow_users": ["U1"]}, [slack.USER], {"missing": [], "known": False})
        self.assertIsNone(got["ready"])
        self.assertEqual(got["hint"], "")

    def test_a_failed_mcp_list_keeps_data_but_negatively_caches(self):
        import policy
        good = {"at": 1.0, "connectors": [{"name": "claude_ai_Gmail"}], "health": {"gmail": "connected"}}
        stamp = lambda path, fn, default: fn(dict(good))    # noqa: E731 — the store holds `good`
        with mock.patch.object(policy, "_read", return_value=dict(good)), \
                mock.patch.object(policy, "_run_mcp_list", return_value=None), \
                mock.patch.object(policy.storage, "mutate_json", side_effect=stamp) as wrote:
            got = policy._mcp_status(allow_refresh=True, force=True)
        self.assertEqual({k: got[k] for k in good}, good, "data AND its `at` untouched")
        self.assertGreater(got["failed_at"], 1.0, "its own stamp holds the retry")
        wrote.assert_called_once()
        self.assertTrue(policy.connectors_polled(got))
        self.assertFalse(policy.connectors_polled({"failed_at": 2.0}), "never good is not polled")
        with mock.patch.object(policy, "_read", return_value={**good, "at": 0.0, "failed_at": policy.time.time()}), \
                mock.patch.object(policy, "_run_mcp_list", side_effect=AssertionError("retried")):
            policy._mcp_status(allow_refresh=True)          # a fresh failure waits out the TTL

    def test_a_url_only_repo_counts_as_registered(self):
        import pr_review
        with mock.patch.object(self.ob.shutil, "which", return_value="/usr/bin/gh"), \
                mock.patch.object(pr_review, "viewer_cached", return_value="octo"), \
                mock.patch.object(registry, "registered_count", return_value=1):
            got = self.ob.preview({"integrations": ["github"]})["integrations"][0]
        self.assertTrue(got["ready"])
        self.assertIn("registered_repos", ui_src()[ui_src().index("github:{title:"):][:900])

    def test_a_nonzero_mcp_list_exit_is_a_failed_listing(self):
        import policy
        res = mock.Mock(returncode=1, stdout="Checking MCP server health...\n")
        with mock.patch.object(policy.subprocess, "run", return_value=res):
            self.assertIsNone(policy._run_mcp_list(), "non-zero and nothing listed: failed")
        res = mock.Mock(returncode=0, stdout="Checking MCP server health...\n")
        with mock.patch.object(policy.subprocess, "run", return_value=res):
            self.assertEqual(policy._run_mcp_list(), res.stdout,
                             "exit 0 listing nothing is a real empty setup, never a failure")
        listed = "Checking MCP server health...\n\ngmail: npx gmail - ✓ Connected\n"
        with mock.patch.object(policy.subprocess, "run", return_value=mock.Mock(returncode=1, stdout=listed)), \
                mock.patch.object(policy, "_parse_health", return_value={"gmail": "connected"}):
            self.assertEqual(policy._run_mcp_list(), listed, "a listing that parses is kept")

    def test_a_falsy_stored_watch_switch_is_off(self):
        import slack
        with mock.patch.object(slack, "USER_TOKEN", "xoxp-t"):
            self.assertEqual(slack.answering_state(slack.USER, {
                "enabled": True, "allow_users": ["U1"], "watch_dms": 0, "watch_mentions": ""}), "nobody")

    def test_a_stale_draft_expires(self):
        self.ob.save_draft({"usage": "work", "profile": "economic"})
        self.assertIsNotNone(self.ob.state()["draft"])
        with mock.patch.object(self.ob.time, "time", return_value=self.ob.time.time() + self.ob.DRAFT_TTL_S + 1):
            self.assertIsNone(self.ob.state()["draft"])

    def test_applied_reports_only_what_the_store_holds(self):
        orig = config.save_settings
        # The spec refuses one value: save_settings drops it, inside the same locked check.
        with mock.patch.object(config, "save_settings",
                               side_effect=lambda ch: orig(lambda st: {k: v for k, v in ch(st).items()
                                                                       if k != "effort"})):
            out = self._apply({"profile": "economic"})
        self.assertNotIn("effort", out["applied"])
        self.assertIn("max_attempts", out["applied"])

    def test_a_finished_install_is_not_probed_on_every_page_load(self):
        src = server_src()
        block = src[src.index('self.path.startswith("/api/onboarding?")'):][:600]
        self.assertIn('st["auto_open"] or "warm=1"', block)
        self.assertIn("/api/onboarding?warm=1", ui_src())

    def test_scrolling_the_tour_never_rebuilds_its_buttons(self):
        src = ui_src()
        place = src[src.index("function tourPlace"):]
        place = place[:place.index("\n}")]
        self.assertNotIn("innerHTML", place)

    def test_a_listed_dm_channel_reaches_through_the_dm_door(self):
        import slack
        with mock.patch.object(slack, "USER_TOKEN", "xoxp-t"):
            self.assertEqual(slack.answering_state(slack.USER, {
                "enabled": True, "allow_channels": ["D0123"], "watch_mentions": False}), "on")

    def test_the_repo_count_never_spawns_git(self):
        import workspace
        with mock.patch.object(registry, "_project_entries", return_value=[{"url": "", "path": "/legacy"}]), \
                mock.patch.object(workspace, "_git_origin", side_effect=AssertionError("spawned git")):
            self.assertEqual(registry.registered_count(), 1)

    def test_an_empty_listing_replaces_a_stale_one(self):
        import policy
        stale = {"at": 1.0, "connectors": [{"name": "claude_ai_Gmail"}], "health": {"g": "connected"}}
        with mock.patch.object(policy, "_read", return_value=dict(stale)), \
                mock.patch.object(policy, "_run_mcp_list", return_value="Checking MCP server health...\n"), \
                mock.patch.object(policy, "_write"):
            got = policy._mcp_status(allow_refresh=True, force=True)
        self.assertEqual(got["connectors"], [], "removed connectors must stop reading as present")

    def test_an_unread_identity_is_unknown_not_judged_by_the_other(self):
        import slack
        cfg = {"enabled": True, "allow_users": ["U1"], "bot_enabled": True, "bot_allow_users": ["U2"]}
        gaps = {slack.USER: {"missing": [("search:read", "x")], "known": True},
                slack.BOT: {"missing": [], "known": False}}
        with mock.patch.object(slack, "load", return_value=cfg), \
                mock.patch.object(slack, "identity_enabled", return_value=True), \
                mock.patch.object(slack, "scope_gaps", side_effect=lambda i, c=None, cached_only=False: gaps[i]):
            got = self.ob.preview({"integrations": ["slack"]})["integrations"][0]
        self.assertIsNone(got["ready"])

    def test_a_token_slack_refuses_is_named_not_left_unknown(self):
        import slack
        ok = mock.MagicMock()
        ok.__enter__.return_value.headers = {}
        ok.__enter__.return_value.read.return_value = b'{"ok": false, "error": "invalid_auth"}'
        with mock.patch.dict(slack._GRANTED, {}, clear=True), mock.patch.dict(slack._REJECTED, {}, clear=True), \
                mock.patch.dict(slack._FAILED, {}, clear=True), \
                mock.patch.object(slack, "_token", return_value="xoxp-dead"), \
                mock.patch.object(slack.urllib.request, "urlopen", return_value=ok):
            g = slack.scope_gaps(slack.USER, {})
            self.assertEqual(g["rejected"], "invalid_auth")
            self.assertFalse(g["known"])
            self.assertEqual(slack.scope_gaps(slack.USER, {}, cached_only=True), g, "both paths agree")
        self.assertIn("g.rejected", ui_src(), "the Events card says so")

    def test_a_captive_portal_is_transient_not_a_rejection(self):
        import slack
        page = mock.MagicMock()
        page.__enter__.return_value.headers = {}
        page.__enter__.return_value.read.return_value = b"<html>log in to the wifi</html>"
        with mock.patch.dict(slack._GRANTED, {}, clear=True), mock.patch.dict(slack._REJECTED, {}, clear=True), \
                mock.patch.dict(slack._FAILED, {}, clear=True), \
                mock.patch.object(slack, "_token", return_value="xoxp-fine"), \
                mock.patch.object(slack.urllib.request, "urlopen", return_value=page):
            g = slack.scope_gaps(slack.USER, {})
            self.assertNotIn("rejected", g)
            self.assertNotIn(slack.USER, slack._GRANTED, "never cached: retried after the backoff")

    def test_a_hung_mcp_list_is_negatively_cached(self):
        import policy
        held = {"at": 1.0, "connectors": [], "health": {}}
        with mock.patch.object(policy, "_read", return_value=dict(held)), \
                mock.patch.object(policy, "_run_mcp_list", side_effect=TimeoutError("hung")), \
                mock.patch.object(policy.storage, "mutate_json",
                                  side_effect=lambda path, fn, default: fn(dict(held))):
            got = policy._mcp_status(allow_refresh=True, force=True)
        self.assertIn("failed_at", got)

    def test_any_forge_and_url_only_repos_count(self):
        with mock.patch.object(registry, "_project_entries", return_value=[
                {"url": "https://gitlab.com/o/x", "path": ""}, {"url": "", "path": "/legacy"}]):
            self.assertEqual(registry.registered_count(), 2)

    def test_a_failed_refresh_keeps_the_last_good_grant(self):
        import slack
        with mock.patch.dict(slack._GRANTED, {slack.USER: {"chat:write"}}, clear=True), \
                mock.patch.dict(slack._FAILED, {}, clear=True), \
                mock.patch.object(slack, "_token", return_value="xoxp-t"), \
                mock.patch.object(slack.urllib.request, "urlopen", side_effect=OSError("blip")):
            self.assertEqual(slack.granted_scopes(slack.USER, refresh=True), {"chat:write"})
            self.assertEqual(slack._GRANTED[slack.USER], {"chat:write"})

    def test_a_failed_listing_is_retried_sooner_than_a_good_one(self):
        import policy
        self.assertLess(policy._CONN_FAIL_TTL, policy._CONN_TTL)
        old = policy.time.time() - policy._CONN_FAIL_TTL - 1
        with mock.patch.object(policy, "_read", return_value={"at": 1.0, "failed_at": old}), \
                mock.patch.object(policy, "_run_mcp_list", return_value=None) as ran, \
                mock.patch.object(policy, "_write"):
            policy._mcp_status(allow_refresh=True)
        ran.assert_called_once()

    def test_an_unread_identity_outranks_a_refused_one(self):
        import slack
        cfg = {"enabled": True, "allow_users": ["U1"], "bot_enabled": True, "bot_allow_users": ["U2"]}
        gaps = {slack.USER: {"missing": [], "known": False, "rejected": "invalid_auth"},
                slack.BOT: {"missing": [], "known": False}}
        with mock.patch.object(slack, "load", return_value=cfg), \
                mock.patch.object(slack, "identity_enabled", return_value=True), \
                mock.patch.object(slack, "scope_gaps", side_effect=lambda i, c=None, cached_only=False: gaps[i]):
            got = self.ob.preview({"integrations": ["slack"]})["integrations"][0]
        self.assertIsNone(got["ready"], "the unread bot may be the working one")
        gaps[slack.BOT] = {"missing": [], "known": True}
        with mock.patch.object(slack, "load", return_value=cfg), \
                mock.patch.object(slack, "identity_enabled", return_value=True), \
                mock.patch.object(slack, "scope_gaps", side_effect=lambda i, c=None, cached_only=False: gaps[i]):
            got = self.ob.preview({"integrations": ["slack"]})["integrations"][0]
        self.assertTrue(got["ready"])
        self.assertIn("refused", got["detail"], "a working bot must not hide a dead user token")

    def test_an_auto_open_never_fires_the_recheck(self):
        src = ui_src()
        draft = src[src.index("if(meta.draft){"):][:700]
        self.assertNotIn("recheckOnShow:true", draft, "a page load must not spawn every MCP server")
        rc = src[src.index("async function obRecheck"):][:2000]
        self.assertIn('"Re-check: "+failed', rc, "a refused recheck must say so, not re-render stale")

    def test_no_profile_touches_a_hard_spend_cap(self):
        for key in self.ob.PROFILES:
            got = self.ob.profile_settings(key)
            self.assertFalse([k for k in got if k.startswith("budget_")], key)

    def test_an_unusable_env_value_is_not_a_pin(self):
        os.environ["OTTO_MAX_ATTEMPTS"] = "three"
        self.assertFalse(config.settings_all()["max_attempts"]["env_pinned"])
        row = next(s for s in self.ob.preview({"profile": "economic"})["settings"] if s["name"] == "max_attempts")
        self.assertEqual(row["action"], "set")

    def test_a_retry_reasks_even_a_cached_login(self):
        import pr_review
        with mock.patch.object(pr_review.viewer, "_cache", "old", create=True), \
                mock.patch.object(pr_review, "_run", return_value=(0, "new\n", "")):
            self.assertEqual(pr_review.viewer(), "old")
            self.assertTrue(pr_review.refresh_viewer())
            self.assertEqual(pr_review.viewer_cached(), "new")

    def test_the_mcp_list_runs_only_behind_an_explicit_recheck(self):
        import server
        names = [n for n, _ in server._recheck_probes(False)]
        self.assertNotIn("mcp-list", names)
        self.assertIn("mcp-list", [n for n, _ in server._recheck_probes(True)])
        # Behaviourally, with EVERY branch live: the warm runs its lookups and never a listing.
        import policy
        ran = []
        with mock.patch.object(policy, "_refresh_listing", side_effect=AssertionError("listed")), \
                mock.patch.object(policy, "refresh_mcp_status", side_effect=AssertionError("listed")), \
                mock.patch.object(server.slack, "token_set", return_value=True), \
                mock.patch.object(server.slack, "granted_scopes", side_effect=lambda i: ran.append(i)), \
                mock.patch.object(server.pr_review, "viewer", side_effect=lambda: ran.append("gh")), \
                mock.patch.object(server.shutil, "which", return_value="/usr/bin/gh"):
            server._WARM.update(at=0.0, threads=[])
            server._warm_onboarding_caches(force=True)
            for t in server._WARM["threads"]:
                t.join(2)
        self.assertEqual(len(ran), 3, "both Slack identities and the gh login were warmed")
        self.assertNotIn("_warm_onboarding_caches", inspect.getsource(server.main), "never at boot")
        get = server_src()[server_src().index('startswith("/api/onboarding?")'):][:900]
        self.assertNotIn("mcp=True", get, "a GET must never spawn MCP servers")

    def test_a_failed_reask_keeps_the_resolved_login(self):
        import pr_review
        with mock.patch.object(pr_review.viewer, "_cache", "alice", create=True), \
                mock.patch.object(pr_review, "_run", return_value=(1, "", "offline")):
            self.assertFalse(pr_review.refresh_viewer())
            self.assertEqual(pr_review.viewer_cached(), "alice")

    def test_a_failure_stamp_never_clobbers_a_newer_listing(self):
        import policy
        fresh = {"at": 99.0, "connectors": [{"name": "new"}], "health": {}}
        with mock.patch.object(policy.storage, "read_json", return_value=dict(fresh)), \
                mock.patch.object(policy.storage, "mutate_json",
                                  side_effect=lambda path, fn, default: fn(dict(fresh))):
            got = policy._stamp_failed()
        self.assertEqual(got["connectors"], fresh["connectors"])
        self.assertIn("failed_at", got)

    def test_an_unusable_env_default_is_never_a_profile_target(self):
        os.environ["OTTO_EFFORT"] = "bogus"
        with mock.patch.object(config, "EFFORT", "bogus"):
            self.assertNotIn("effort", self.ob.profile_settings("balanced"))

    def test_refresh_lookups_report_their_own_outcome(self):
        import pr_review
        import slack
        with mock.patch.object(pr_review, "_run", return_value=(1, "", "down")), \
                mock.patch.object(pr_review.viewer, "_cache", "alice", create=True):
            self.assertFalse(pr_review.refresh_viewer())
            self.assertEqual(pr_review.viewer_cached(), "alice")
        with mock.patch.object(slack, "_probe_scopes", return_value=True):
            self.assertTrue(slack.refresh_scopes(slack.USER), "the probe's own return value")
        with mock.patch.object(slack, "_probe_scopes", return_value=False):
            self.assertFalse(slack.refresh_scopes(slack.USER))

    def test_a_refused_apply_keeps_saying_why(self):
        ui = ui_src()
        self.assertIn("obReview(e.message)", ui)
        self.assertIn('why+" — here is the current plan."', ui)
        self.assertIn('insertAdjacentText("beforeend"', ui, "a Re-check note never hides a preview failure")
        self.assertIn('postJSON("/api/onboarding/recheck",{connectors:false, probes})', ui)
        self.assertIn('obRender(); obRecheck(false);', ui, "a resume re-asks the cheap lookups only")

    def test_a_gh_less_install_never_reports_a_gh_failure(self):
        import server
        with mock.patch.object(server.shutil, "which", return_value=None):
            names = [n for n, _ in server._recheck_probes(True)]
        self.assertNotIn("gh-viewer", names)

    def test_a_dm_id_is_never_a_mention_source(self):
        import slack
        with mock.patch.object(slack, "BOT_TOKEN", "xoxb-t"):
            self.assertEqual(slack.answering_state(slack.BOT, {
                "bot_enabled": True, "bot_allow_channels": ["D012345"],
                "bot_watch_dms": False, "bot_watch_mentions": True}), "nobody")

    def test_a_corrupt_draft_stamp_never_500s_the_wizard(self):
        storage.write_json(self.ob._STATE, {"draft": {"usage": "work"}, "draft_at": "x"})
        self.assertIsNone(self.ob.state()["draft"])

    def test_an_unreadable_default_is_a_row_not_a_gap(self):
        os.environ["OTTO_EFFORT"] = "hgih"
        with mock.patch.object(config, "EFFORT", "hgih"):
            rows = {r["name"]: r for r in self.ob.preview({"profile": "balanced"})["settings"]}
        self.assertEqual(rows["effort"]["action"], "skip")

    def test_mcp_refresh_reports_this_listings_outcome(self):
        import policy
        with mock.patch.object(policy, "_read", return_value={"at": 9e9, "connectors": []}), \
                mock.patch.object(policy, "_run_mcp_list", return_value=None), \
                mock.patch.object(policy, "_stamp_failed", return_value={"at": 9e9, "failed_at": 1.0}):
            self.assertFalse(policy.refresh_mcp_status(), "a newer `at` must not make a failure read ok")

    def test_a_resume_renders_before_it_waits(self):
        ui = ui_src()
        park = ui[ui.index("if(!meta && OB && OB.parked){"):][:900]
        self.assertLess(park.index("obRender()"), park.index("obRecheck(false)"))

    def test_gh_saying_nobody_is_signed_in_clears_the_login(self):
        import pr_review
        with mock.patch.object(pr_review.viewer, "_cache", "alice", create=True), \
                mock.patch.object(pr_review, "_run",
                                  return_value=(4, "", "To get started with GitHub CLI, please run: gh auth login")):
            self.assertFalse(pr_review.refresh_viewer())
            self.assertEqual(pr_review.viewer_cached(), "", "logged out is not a blip")

    def test_a_connector_needing_reauth_is_not_nothing_connected(self):
        # As production builds it: the listing keeps only Connected connectors, so one needing auth
        # is no ROW — it exists only in the health map.
        got = self.ob.preview({"integrations": ["email"]}, [], True,
                              {"claude_ai_Gmail": "needs_auth"})["integrations"][0]
        self.assertFalse(got["ready"])
        self.assertIn("re-authentication", got["detail"])
        self.assertEqual(got["hint"], "", "never the generic 'connect one'")

    def test_a_no_op_save_rewrites_nothing(self):
        config.save_settings({"max_attempts": 5})
        path = config._settings_path()
        before = os.stat(path).st_mtime_ns
        with mock.patch.object(storage, "_atomic_write", side_effect=AssertionError("rewrote")):
            config.save_settings({"max_attempts": 5})
        self.assertEqual(os.stat(path).st_mtime_ns, before)

    def test_a_guide_recheck_asks_only_for_what_it_reads(self):
        import server
        names = [n for n, _ in server._recheck_probes(False, only={"slack-scopes"})]
        self.assertEqual(names, ["slack-scopes"])
        self.assertIn('probes=key==="slack"?["slack-scopes"]:["gh-viewer"]', ui_src())

    def test_a_recheck_reports_its_own_probes(self):
        import server
        import threading as th
        gate = th.Event()
        probes = [("gh-viewer", lambda: False), ("slack-scopes", lambda: True),
                  ("mcp-list", lambda: gate.wait(3))]
        with mock.patch.object(server, "_recheck_probes", return_value=probes):
            out = server._recheck(mcp=True, wait=0.3)
            gate.set()
        self.assertEqual(out, {"failed": ["gh-viewer"], "incomplete": ["mcp-list"]})

    def test_a_disabled_server_says_switch_it_on(self):
        got = self.ob.preview({"integrations": ["email"]},
                              [{"name": "claude_ai_Gmail", "display": "claude.ai Gmail", "enabled": False}])
        self.assertIn("switched off", got["integrations"][0]["detail"])

    def test_an_unparseable_listing_keeps_the_last_good_one(self):
        import policy
        good = {"at": 1.0, "connectors": [{"name": "x"}], "health": {}}
        with mock.patch.object(policy, "_run_mcp_list", return_value="weird"), \
                mock.patch.object(policy, "_parse_connectors", side_effect=ValueError("bad")), \
                mock.patch.object(policy, "_stamp_failed", return_value={**good, "failed_at": 2.0}):
            cached, ok = policy._refresh_listing(dict(good))
        self.assertFalse(ok)
        self.assertEqual(cached["connectors"], good["connectors"])

    def test_one_fingerprint_shape_for_every_preview_apply(self):
        import snapshot
        self.assertIn("snapshot.fingerprint(", inspect.getsource(self.ob._fingerprint))
        self.assertEqual(len(snapshot.fingerprint({"a": 1})), 16)

    def test_listings_never_overlap_and_a_waiter_runs_its_own(self):
        import policy
        import threading as th
        live, peak, runs, lock = [0], [0], [0], th.Lock()

        def listing(cached):
            with lock:
                live[0] += 1
                runs[0] += 1
                peak[0] = max(peak[0], live[0])
            __import__("time").sleep(0.05)
            with lock:
                live[0] -= 1
            return cached, True
        with mock.patch.object(policy, "_refresh_listing_locked", side_effect=listing), \
                mock.patch.object(policy, "_mcp_status", return_value={}), \
                mock.patch.object(policy, "_CONN_CACHE", os.path.join(self._dir, "conn.json")):
            ts = [th.Thread(target=policy.refresh_mcp_status) for _ in range(3)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        self.assertEqual(peak[0], 1, "never two `claude mcp list`s at once")
        self.assertEqual(runs[0], 3, "a waiter's listing began after its own click, not before")

    def test_a_health_only_entry_is_named_by_its_real_state(self):
        got = self.ob.preview({"integrations": ["email"]}, [], True,
                              {"claude_ai_Gmail": "failed"})["integrations"][0]
        self.assertIn("claude.ai Gmail failed to connect", got["detail"])
        got = self.ob.preview({"integrations": ["email"]}, [], True,
                              {"plugin:mail:inbox": "pending"})["integrations"][0]
        self.assertNotIn("claude.ai", got["detail"], "a plugin/stdio key never gets connector advice")

    def test_an_older_gh_lookup_never_overwrites_a_newer_answer(self):
        import pr_review
        import threading as th
        gate, started = th.Event(), th.Event()

        def run(argv, timeout=30):
            if th.current_thread().name == "slow-warm":
                started.set()
                gate.wait(2)
                return 1, "", "network down"
            return 0, "alice\n", ""
        with mock.patch.object(pr_review, "_run", side_effect=run), \
                mock.patch.object(pr_review.viewer, "_cache", None, create=True), \
                mock.patch.object(pr_review.viewer, "_at", 0.0, create=True):
            slow = th.Thread(target=lambda: pr_review._lookup_login(keep_known=False), name="slow-warm")
            slow.start()
            started.wait(2)              # the slow lookup has STARTED before the Re-check
            self.assertTrue(pr_review.refresh_viewer())
            gate.set()
            slow.join()
            self.assertEqual(pr_review.viewer_cached(), "alice")

    def test_a_ttl_refresh_behind_a_listing_reuses_it(self):
        import policy
        path = os.path.join(self._dir, "conn.json")
        storage.write_json(path, {"at": policy.time.time(), "connectors": [], "health": {}})
        with mock.patch.object(policy, "_CONN_CACHE", path), \
                mock.patch.object(policy, "_refresh_listing_locked", side_effect=AssertionError("re-listed")):
            _cached, ok = policy._refresh_listing({"at": 1.0}, force=False)
        self.assertTrue(ok, "the listing it waited behind refreshed the cache")

    def test_the_listing_lock_is_a_file_lock(self):
        import policy
        self.assertIn("fcntl.flock", inspect.getsource(policy._refresh_listing),
                      "server and worker are separate processes")

    def test_an_older_login_undoes_a_newer_blip(self):
        import pr_review
        with mock.patch.object(pr_review.viewer, "_cache", "", create=True), \
                mock.patch.object(pr_review.viewer, "_at", pr_review.time.monotonic() + 100, create=True), \
                mock.patch.object(pr_review, "_run", return_value=(0, "alice\n", "")):
            self.assertTrue(pr_review._lookup_login(keep_known=False))
            self.assertEqual(pr_review.viewer_cached(), "alice", "a resolved login is truth")

    def test_an_unrowed_unhealthy_server_is_still_named(self):
        got = self.ob.preview({"integrations": ["email"]}, [], True,
                              {"email-mcp": "failed"})["integrations"][0]
        self.assertIn("email-mcp failed to connect", got["detail"])

    def test_a_slack_row_past_the_token_names_its_own_fix(self):
        import slack
        got = self._slack({"enabled": True}, [slack.USER])
        self.assertNotIn("Add a Slack user or bot token", got["hint"])

    def test_a_detour_draft_survives_a_restart_and_apply_clears_it(self):
        self.ob.save_draft({"usage": "work", "profile": "economic", "integrations": ["slack"]})
        st = self.ob.state()
        self.assertTrue(st["auto_open"], "a detour is neither finished nor skipped")
        self.assertEqual(st["draft"]["profile"], "economic")
        self._apply(st["draft"])
        self.assertIsNone(self.ob.state()["draft"])

    def test_apply_checks_inside_the_store_lock_against_the_store_as_it_is_now(self):
        fp = self.ob.preview({"profile": "economic"})["fingerprint"]
        real = storage.mutate_json

        def racing(path, fn, default):
            # Another PROCESS writes between the preview and apply's check: the check sees it.
            if path == config._settings_path():
                return real(path, lambda d: fn({**(d or {}), "max_attempts": 7}), default)
            return real(path, fn, default)
        with mock.patch.object(storage, "mutate_json", side_effect=racing):
            with self.assertRaises(self.ob.StalePreview):
                self.ob.apply({"profile": "economic"}, fp)
        self.assertFalse(hasattr(config, "SETTINGS_LOCK"), "an in-process lock covers one process only")

    def test_keep_on_a_first_run_records_no_profile(self):
        self._apply({"usage": "work", "profile": "keep"})
        self.assertNotIn("profile", self.ob.state()["answers"])

    def test_a_listener_whose_token_lacks_a_scope_is_not_ready(self):
        import slack
        cfg = {"enabled": True, "allow_users": ["U1"]}
        got = self._slack(cfg, [slack.USER], {"missing": [("im:history", "x")], "known": True})
        self.assertFalse(got["ready"])
        got = self._slack(cfg, [slack.USER], {"missing": [], "known": False})
        self.assertIsNone(got["ready"], "a grant nobody has read is unknown, not fine")

    def test_documentation_lookup_servers_are_not_docs_or_mail(self):
        for name, key in (("aws-docs", "docs"), ("claude_ai_Claude_Docs", "docs"), ("mailgun", "email")):
            got = self.ob.preview({"integrations": [key]}, [{"name": name}])["integrations"][0]
            self.assertFalse(got["ready"], name)
        got = self.ob.preview({"integrations": ["docs"]}, [{"name": "claude_ai_Notion"}])
        self.assertTrue(got["integrations"][0]["ready"])

    def test_a_gh_lookup_in_flight_is_not_a_failed_one(self):
        import pr_review
        seen = []
        def slow(*a, **k):
            seen.append(pr_review.viewer_cached())
            return 0, "octo\n", ""
        with mock.patch.object(pr_review, "_run", side_effect=slow), \
                mock.patch.object(pr_review, "_viewer_failed", 0.0), \
                mock.patch.object(pr_review.viewer, "_cache", None, create=True):
            self.assertEqual(pr_review.viewer(), "octo")
        self.assertEqual(seen, [None])

    def test_a_failed_gh_lookup_stays_failed_after_its_retry_window(self):
        import pr_review
        with mock.patch.object(pr_review.viewer, "_cache", "", create=True), \
                mock.patch.object(pr_review, "_viewer_failed", 0.0):
            self.assertEqual(pr_review.viewer_cached(), "")

    def test_a_draft_never_replaces_the_applied_profile(self):
        self._apply({"usage": "work", "profile": "quality"})
        self.ob.skip({"usage": "work", "profile": "economic", "integrations": None})
        self.assertEqual(self.ob.state()["answers"]["profile"], "quality")

    def test_unhashable_answers_fall_back_rather_than_raise(self):
        self.assertEqual(self.ob.normalize({"profile": [], "usage": {}})["profile"], "keep")

    def test_an_env_pinned_key_reads_pinned_even_when_it_matches(self):
        # A pinned key's config "default" IS the env value, so value == target proves nothing.
        os.environ["OTTO_MAX_ATTEMPTS"] = "3"
        row = next(s for s in self.ob.preview({"profile": "balanced"})["settings"]
                   if s["name"] == "max_attempts")
        self.assertEqual(row["action"], "pinned")

    def test_applying_keep_keeps_the_record_of_the_profile_in_force(self):
        self._apply({"usage": "work", "profile": "economic"})
        self._apply({"usage": "work", "profile": "keep"})
        self.assertEqual(self.ob.state()["answers"]["profile"], "economic")

    def test_no_profile_switches_off_a_cap_the_operator_set(self):
        config.save_settings({"budget_hard_tokens": 50000, "budget_soft_tokens": 20000,
                              "budget_soft_usd": 2.0})
        for profile in ("economic", "balanced", "quality"):
            self._apply({"profile": profile})
            self.assertEqual(config.setting("budget_soft_tokens"), 20000, profile)
            self.assertEqual(config.setting("budget_soft_usd"), 2.0, profile)
            self.assertEqual(config.setting("budget_hard_tokens"), 50000, profile)

    def test_a_connector_is_named_as_the_ui_names_it(self):
        mcps = [{"name": "claude_ai_Gmail", "display": "claude.ai Gmail"}]
        got = self.ob.preview({"integrations": ["email"]}, mcps)["integrations"][0]
        self.assertEqual(got["detail"], "claude.ai Gmail")

    def test_slack_readiness_is_one_rule_in_slack(self):
        import slack
        st = slack.answering_state
        with mock.patch.object(slack, "USER_TOKEN", "xoxp-t"), mock.patch.object(slack, "BOT_TOKEN", "xoxb-t"):
            self.assertEqual(st(slack.USER, {"enabled": True}), "nobody")
            self.assertEqual(st(slack.USER, {"enabled": True, "allow_self": True}), "test")
            self.assertEqual(st(slack.BOT, {"bot_enabled": True, "allow_self": True}), "nobody")
            self.assertEqual(st(slack.BOT, {"bot_enabled": True, "bot_allow_users": ["U1 #x"]}), "on")
            self.assertEqual(st(slack.BOT, {"bot_enabled": True, "bot_allow_users": ["U1"],
                                            "bot_watch_dms": False}), "nobody",
                             "listed users reach the bot only by DM")
            self.assertEqual(st(slack.USER, {"enabled": True, "allow_users": ["U1"],
                                             "watch_dms": False, "watch_mentions": False}), "nobody")
        with mock.patch.object(slack, "USER_TOKEN", ""):
            self.assertEqual(st(slack.USER, {"enabled": True, "allow_users": ["U1"]}), "off",
                             "switched on without a token answers nobody")
        src = ui_src()
        self.assertIn("(d.answering||{}).user", src)
        self.assertNotIn("c.allow_self", src[src.index("let GUIDE=null"):], "a second copy of the rule")

    def test_an_integration_detour_parks_the_wizard_instead_of_skipping(self):
        src = ui_src()
        go = src[src.index("function obGoto"):]
        self.assertLess(go.index("OB.parked=true"), go.index("closeFormModal()"))
        self.assertIn("!OB.parked", src[src.index("function obDismissed"):][:200])

    def test_a_stale_preview_writes_nothing(self):
        a = {"profile": "economic"}
        fp = self.ob.preview(a)["fingerprint"]
        config.save_settings({"max_attempts": 2})          # someone edited Admin meanwhile
        with self.assertRaises(self.ob.StalePreview):
            self.ob.apply(a, fp)
        self.assertFalse(self.ob.state()["completed_at"])

    def test_an_env_pinned_setting_is_reported_not_written(self):
        os.environ["OTTO_MAX_ATTEMPTS"] = "5"
        plan = self.ob.preview({"profile": "economic"})
        row = next(s for s in plan["settings"] if s["name"] == "max_attempts")
        self.assertEqual(row["action"], "pinned")
        self.assertNotIn("max_attempts", self._apply({"profile": "economic"})["applied"])
        self.assertNotIn("max_attempts", storage.read_json(config._settings_path(), {}))

    def test_auto_open_until_finished_or_skipped_and_again_on_a_new_version(self):
        self.assertTrue(self.ob.state()["auto_open"])
        self.ob.skip()
        self.assertFalse(self.ob.state()["auto_open"])
        with mock.patch.object(self.ob, "VERSION", self.ob.VERSION + 1):
            self.assertTrue(self.ob.state()["auto_open"])
        self._apply({"usage": "both", "profile": "quality", "integrations": ["email"]})
        st = self.ob.state()
        self.assertFalse(st["auto_open"])
        self.assertEqual(st["answers"]["profile"], "quality")      # prefills the re-run

    def test_unknown_answers_fall_back_rather_than_raise(self):
        a = self.ob.normalize({"usage": "x", "profile": "y", "integrations": ["email", "nope"]})
        self.assertEqual(a, {"usage": "personal", "profile": "keep", "integrations": ["email"]})

    def test_integrations_are_detected_from_the_mcp_listing_and_point_at_their_screen(self):
        mcps = [{"name": "claude_ai_Gmail", "display": "Gmail", "enabled": True},
                {"name": "claude_ai_Google_Calendar", "enabled": False}]
        plan = self.ob.preview({"integrations": ["email", "calendar"]}, mcps)
        got = {i["key"]: i for i in plan["integrations"]}
        self.assertTrue(got["email"]["ready"])
        self.assertEqual(got["email"]["hint"], "")
        self.assertFalse(got["calendar"]["ready"], "a disabled connector reaches nothing")
        self.assertIn("switched off", got["calendar"]["detail"], "named as off, not 'connect one'")
        self.assertEqual(got["calendar"]["where"], {"tab": "admin", "sect": "mcp"})

    def test_a_never_filled_connector_cache_is_unknown_not_missing(self):
        got = self.ob.preview({"integrations": ["email"]}, [], connectors_checked=False)
        self.assertIsNone(got["integrations"][0]["ready"])

    def _slack(self, cfg, listening=(), gaps=None):
        import slack
        gaps = gaps or {"missing": [], "optional": [], "known": True}
        with mock.patch.object(slack, "load", return_value=cfg), \
                mock.patch.object(slack, "scope_gaps", return_value=gaps), \
                mock.patch.object(slack, "enabled_identities", return_value=list(listening)), \
                mock.patch.object(slack, "identity_enabled", side_effect=lambda i, c=None: i in listening), \
                mock.patch.object(slack, "token_set", return_value=bool(listening)):
            return self.ob.preview({"integrations": ["slack"]},
                                   [{"name": "slack-admin", "enabled": True}])["integrations"][0]

    def test_a_slack_tool_is_not_the_slack_listener(self):
        self.assertFalse(self._slack({})["ready"], "an MCP server gives runs a tool, not an ingress")

    def test_a_listener_with_an_empty_allowlist_answers_nobody(self):
        import slack
        self.assertFalse(self._slack({"enabled": True}, [slack.USER])["ready"])
        self.assertTrue(self._slack({"enabled": True, "allow_users": ["U1 #me"]}, [slack.USER])["ready"])
        self.assertTrue(self._slack({"bot_enabled": True, "bot_allow_channels": ["C1"]}, [slack.BOT])["ready"])

    def _github(self, who):
        import pr_review
        import workspace
        with mock.patch.object(self.ob.shutil, "which", return_value="/usr/bin/gh"), \
                mock.patch.object(pr_review, "viewer_cached", return_value=who), \
                mock.patch.object(pr_review, "viewer", side_effect=AssertionError("shells out")), \
                mock.patch.object(workspace, "git_repos", side_effect=AssertionError("spawns git")), \
                mock.patch.object(registry, "registered_count", return_value=1):
            return self.ob.preview({"integrations": ["github"]})["integrations"][0]

    def test_github_needs_a_signed_in_gh_and_never_waits_on_one(self):
        self.assertFalse(self._github("")["ready"])
        self.assertIsNone(self._github(None)["ready"], "never asked yet is unknown, not missing")
        self.assertTrue(self._github("octo")["ready"])

    def test_apply_rederives_only_the_settings(self):
        a = {"profile": "economic", "integrations": ["github", "slack"]}
        fp = self.ob.preview({**a, "integrations": []})["fingerprint"]
        with mock.patch.object(self.ob, "_detect", side_effect=AssertionError("apply detected")):
            with self.assertRaises(self.ob.StalePreview):
                self.ob.apply(a, fp)                   # answers are fingerprinted, detection isn't
            self.ob.apply(a, self.ob._fingerprint(self.ob.normalize(a),
                                                  self.ob._settings_plan("economic")))

    def test_a_wizard_closed_before_answering_stores_no_choices(self):
        self.ob.skip({"usage": "", "profile": "balanced", "integrations": None})
        self.assertEqual(self.ob.state()["answers"], {})
        self.ob.skip({"usage": "work", "profile": "economic", "integrations": None})
        self.assertNotIn("integrations", self.ob.state()["answers"],
                         "unreached integrations step must not read as 'none wanted'")

    def test_a_hosted_model_is_not_a_local_one(self):
        pool = {"pool": [{"name": "gpt", "provider": "openai", "kind": "hosted",
                          "base_url": "https://api.example.com/v1"}]}
        with mock.patch.object(gateway, "load", return_value=pool):
            got = self.ob.preview({"integrations": ["local"]})["integrations"][0]
        self.assertFalse(got["ready"])

    def test_a_dismissed_wizard_keeps_its_draft_answers(self):
        self.ob.skip({"usage": "work", "profile": "economic", "integrations": ["slack"]})
        st = self.ob.state()
        self.assertFalse(st["auto_open"])
        self.assertNotIn("profile", st["answers"], "an unapplied profile is never stored")
        self.assertEqual(st["answers"]["integrations"], ["slack"])
        self.assertEqual(self.ob.normalize({"integrations": "slack,email"})["integrations"], [],
                         "a non-list never substring-matches")

    def test_the_wizard_never_covers_a_push_deep_link(self):
        init = ui_src()
        init = init[init.index("async function initOnboarding"):]
        init = init[:init.index("\n}")]
        self.assertIn("#run=", init)

    def test_every_integration_points_at_a_section_the_ui_renders(self):
        src = ui_src()
        for key, spec in self.ob.INTEGRATIONS.items():
            if spec["where"]:              # None = nothing on screen can set it; no Open button
                self.assertIn(f'data-sect="{spec["where"]["sect"]}"', src, key)

    def test_the_ui_wires_the_wizard_through_the_shared_helpers(self):
        src = ui_src()
        self.assertLess(src.index("function initOnboarding"), src.index("initOnboarding();"),
                        "boot.js must call it after onboarding.js has loaded")
        for path in ("/api/onboarding/preview", "/api/onboarding/apply", "/api/onboarding/skip"):
            self.assertIn(path, src)
        import server
        for path in ("/api/onboarding/preview", "/api/onboarding/apply", "/api/onboarding/skip"):
            self.assertIn(path, server._POST_ROUTES)


class EventsSetupGuideTests(unittest.TestCase):
    """The Slack and GitHub setup guides (`web/js/guides.js`) hold no state of their own: every
    step reads the endpoint its Events card renders from, and its action opens that card's own
    configure form, coming back to re-check when the form closes."""

    def setUp(self):
        self.src = ui_src()

    def test_each_events_integration_has_a_guide_button_and_a_guide(self):
        for key in ("slack", "github"):
            self.assertIn(f'data-guide="{key}"', self.src)
            self.assertRegex(self.src, rf"\n  {key}:\{{title:")

    def test_every_form_a_guide_opens_is_a_real_form(self):
        g = self.src[self.src.index("function slackSteps"):self.src.index("const GUIDES=")]
        for fn in set(re.findall(r"run:\(\)=>(show\w+Form)\(\)", g)):
            self.assertIn(f"function {fn}(", self.src, fn)

    def test_a_guide_resumes_when_the_form_it_opened_closes(self):
        close = self.src[self.src.index("function closeFormModal"):]
        close = close[:close.index("\n}")]
        self.assertIn("FORM_MODAL_THEN", close, "the one-shot hook must fire on every close")
        opened = self.src[self.src.index("function openFormModal"):self.src.index("function closeFormModal")]
        self.assertIn("FORM_MODAL_THEN=null", opened, "a hook must not survive into the next modal")
        self.assertIn("FORM_MODAL_SESSION++", opened)
        self.assertIn("sess===FORM_MODAL_SESSION", close, "a modal opened meanwhile must win")
        self.assertIn("afterFormModal(()=>openGuide(key))", self.src)

    def test_the_slack_scopes_come_from_the_table_scope_gaps_checks(self):
        g = self.src[self.src.index("let GUIDE=null"):]
        self.assertIn("scope_catalog", g)
        self.assertNotIn('"im:history"', g, "a hand-kept scope list drifts from slack._SCOPES")

    def test_a_guide_hands_its_own_config_to_the_form_it_opens(self):
        # The card forms save {...GLOBAL, ...fields}; a card still loading would post {} otherwise.
        g = self.src[self.src.index("let GUIDE=null"):]
        for synced, form in (("gSlackSync(d)", "showSlackForm()"), ("BOARD_CFG=bc", "showBoardForm()"),
                             ("PRREV_CFG=pc", "showPrReviewForm()")):
            self.assertLess(g.index(synced), g.index(form), form)

    def test_a_guide_closed_while_loading_stays_closed(self):
        g = self.src[self.src.index("async function openGuide"):]
        self.assertLess(g.index("if(gone()) return;"), g.index("guideRender()"))

    def test_a_paused_poll_is_not_running(self):
        g = self.src[self.src.index("function slackSteps"):self.src.index("const GUIDES=")]
        self.assertIn("!poll.paused", g)
        self.assertIn("p.exists && !p.paused", g)
        self.assertNotIn("p.failing", g, "board/PR polls have no failing key — a dead check reads as done")

    def test_a_guide_never_writes_config_itself(self):
        g = self.src[self.src.index("let GUIDE=null"):]
        g = g[:g.index("</script>")]
        posts = re.findall(r'post(?:JSON|Or|Form)\("([^"]+)"', g)
        self.assertEqual(set(posts), {"/api/onboarding/recheck"},
                         "the only POST a guide makes is the read-only Re-check")
        self.assertNotIn("postOr", g)


class SetupWizardTests(unittest.TestCase):
    """The guided first run (`./install.sh --guided`). Everything asserted here is a way the
    wizard could damage an install it was supposed to improve: block an unattended installer,
    clobber a configured value, or widen the permissions on the file holding the Slack token."""

    def setUp(self):
        import setup_wizard
        self.sw = setup_wizard
        self.tmp = tempfile.mkdtemp()
        self._orig_env_path = self.sw.ENV_PATH
        self.sw.ENV_PATH = os.path.join(self.tmp, ".env")
        self._env = {k: os.environ.get(k) for k in
                     ("OTTO_SECRET_COMMAND", "OTTO_NTFY_TOPIC", "OTTO_EVENT_SECRET",
                      "OTTO_SLACK_USER_TOKEN")}
        for k in self._env:
            os.environ.pop(k, None)
        # Restored in tearDown: a stubbed ask/confirm leaking into a later test would answer its
        # prompts for it, which is exactly the shape of a guard that proves nothing.
        self._prompts = {n: getattr(self.sw, n) for n in ("ask", "confirm", "secret_input")}
        config.secret_reset()

    def tearDown(self):
        for n, f in self._prompts.items():
            setattr(self.sw, n, f)
        self.sw.ENV_PATH = self._orig_env_path
        for k, v in self._env.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
        config.secret_reset()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_env(self, text):
        with open(self.sw.ENV_PATH, "w") as f:
            f.write(text)

    # --- the unattended path -------------------------------------------------------------

    def test_without_a_tty_it_is_a_no_op_that_exits_clean(self):
        """install.sh is the unattended path (CI, a piped installer, a re-run after git pull).
        A prompt there blocks forever on input nobody will send."""
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = self.sw.main([])
        self.assertEqual(rc, 0)
        self.assertIn("skipped (not a terminal)", out.getvalue())
        self.assertFalse(os.path.exists(self.sw.ENV_PATH), "it wrote .env with nobody watching")

    def test_a_piped_stdout_counts_as_non_interactive(self):
        """`./install.sh --guided | tee log` leaves stdin a TTY while the prompts go to a pipe —
        checking stdin alone would print questions into the log and then hang."""
        real = sys.stdin
        try:
            sys.stdin = type("T", (), {"isatty": staticmethod(lambda: True)})()
            self.assertFalse(self.sw.interactive())   # stdout under the test runner is not a tty
        finally:
            sys.stdin = real

    def test_install_sh_guided_flag_is_wired_and_never_fails_the_install(self):
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "install.sh")) as f:
            sh = f.read()
        self.assertIn("--guided) GUIDED=1", sh)
        self.assertRegex(sh, r'setup_wizard\.py"? \|\| true',
                         "a declined prompt or a ^C must not fail an otherwise-good install")
        self.assertIn("chmod 600 .env", sh)

    # --- never overwrite -----------------------------------------------------------------

    def test_an_already_set_key_is_reported_not_re_asked(self):
        """The wizard is the RECOVERY tool too — re-running it after a partial setup must offer
        only what is still missing, and must never re-prompt for a working token."""
        os.environ["OTTO_EVENT_SECRET"] = "already-configured"
        config.secret_reset()
        self.sw.ask = lambda *a, **k: self.fail("prompted for a key that was already set")
        self.sw.confirm = lambda *a, **k: self.fail("prompted for a key that was already set")
        with contextlib.redirect_stdout(io.StringIO()):
            title, status = self.sw.step_event_secret()
        self.assertEqual(status, "ok")

    def test_set_env_replaces_in_place_and_keeps_the_documentation(self):
        """.env is seeded from .env.example, which is mostly the docs for each knob. A rewrite
        would be correct and useless — the operator loses every explanation."""
        self._write_env("# what this does\n# OTTO_NTFY_TOPIC=\n\nPORT=8765\n")
        self.sw.set_env("OTTO_NTFY_TOPIC", "abc123")
        text = self.sw.env_text()
        self.assertIn("# what this does", text)
        self.assertIn("OTTO_NTFY_TOPIC=abc123", text)
        self.assertNotIn("# OTTO_NTFY_TOPIC=", text)   # uncommented in place, not appended
        self.assertIn("PORT=8765", text)
        self.assertEqual(text.count("OTTO_NTFY_TOPIC"), 1)

    def test_set_env_overwrites_a_set_key_exactly_once(self):
        self._write_env("A=1\nOTTO_EVENT_SECRET=old\nB=2\n")
        self.sw.set_env("OTTO_EVENT_SECRET", "new")
        text = self.sw.env_text()
        self.assertIn("OTTO_EVENT_SECRET=new", text)
        self.assertNotIn("old", text)
        self.assertEqual(text.splitlines(), ["A=1", "OTTO_EVENT_SECRET=new", "B=2"])

    def test_set_env_appends_a_key_the_file_has_never_heard_of(self):
        self._write_env("A=1\n")
        self.sw.set_env("OTTO_NEW_KEY", "v")
        self.assertIn("OTTO_NEW_KEY=v", self.sw.env_text())
        self.assertIn("A=1", self.sw.env_text())

    def test_env_value_does_not_read_a_commented_line_as_set(self):
        """`# OTTO_NTFY_TOPIC=` is the .env.example template, i.e. UNSET. Reading it as set would
        make the wizard skip every gap on a freshly seeded .env."""
        self._write_env("# OTTO_NTFY_TOPIC=placeholder\nOTTO_EVENT_SECRET=real\n")
        self.assertEqual(self.sw.env_value("OTTO_NTFY_TOPIC"), "")
        self.assertEqual(self.sw.env_value("OTTO_EVENT_SECRET"), "real")

    # --- permissions ---------------------------------------------------------------------

    def test_env_is_never_world_readable_after_a_write(self):
        """It holds an xoxp- token that reads and posts as the operator."""
        self._write_env("A=1\n")
        os.chmod(self.sw.ENV_PATH, 0o644)
        self.sw.set_env("OTTO_SLACK_USER_TOKEN", "xoxp-secret")
        self.assertEqual(os.stat(self.sw.ENV_PATH).st_mode & 0o777, 0o600)

    def test_the_replacement_file_is_locked_down_before_it_becomes_dot_env(self):
        """chmod AFTER os.replace leaves a window where .env is world-readable under the default
        umask — so the temp file must be 600 before the rename, not after."""
        import ast
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "setup_wizard.py")) as f:
            tree = ast.parse(f.read())
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, ast.FunctionDef) and n.name == "set_env")
        calls = [n.func.attr for n in ast.walk(fn)
                 if isinstance(n, ast.Call) and getattr(n.func, "attr", "") in ("chmod", "replace")]
        self.assertEqual(calls, ["chmod", "replace"])

    # --- secrets never echoed ------------------------------------------------------------

    def test_a_pasted_token_is_read_without_echo(self):
        """A token typed into a shared terminal stays in scrollback and in the terminal's own
        buffer — getpass is what keeps it off the screen."""
        import ast
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "setup_wizard.py")) as f:
            src = f.read()
        fn = next(n for n in ast.walk(ast.parse(src))
                  if isinstance(n, ast.FunctionDef) and n.name == "secret_input")
        self.assertIn("getpass", ast.dump(fn))
        # …and the Slack step must use it rather than plain input()
        slack_fn = next(n for n in ast.walk(ast.parse(src))
                        if isinstance(n, ast.FunctionDef) and n.name == "step_slack_token")
        names = [n.func.id for n in ast.walk(slack_fn)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)]
        self.assertIn("secret_input", names)
        self.assertNotIn("input", names)

    def test_the_generated_secret_is_not_printed_back(self):
        self._write_env("")
        self.sw.confirm = lambda *a, **k: True
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.sw.step_ntfy_topic()
        written = self.sw.env_value("OTTO_NTFY_TOPIC")
        self.assertTrue(written and len(written) >= 24)
        self.assertNotIn(written, out.getvalue())


class EngineFacadeBudgetTests(unittest.TestCase):
    """`engine.py` is a facade: it re-exports the API of the seven modules split out of it, and
    callers keep addressing `engine.X`. That is deliberate — but it is also the thing that makes
    the split cosmetic rather than structural, because every extracted module still has to resolve
    its patch-sensitive seams back through the facade (`facade.eng`) at call time.

    The facade exists for the TEST SUITE, not for production: production never assigns to an
    `engine` attribute; the suite does, hundreds of times. Nothing bounded it, so the natural
    direction of travel is for every newly extracted name to be re-exported "just in case" and the
    seam to widen forever.

    So this is a ratchet, in the spirit of `ClaudeMdBudgetTests`: it carries NO headroom. Adding a
    re-export fails the suite until the constant is raised, which is a visible line in the diff and
    a moment to ask whether the caller could import from the owning module instead. Raising it is
    allowed; raising it silently is not."""

    ROOT = os.path.dirname(os.path.abspath(__file__))
    # The modules split out of engine.py, whose API it re-exports.
    LAYERS = frozenset({"audit", "contracts", "plans", "routing", "intents", "judging", "memory"})
    # 140 at the time the ratchet was introduced. It only goes DOWN without discussion.
    # -> 142 for `summarize_plan`/`strip_summary`: `activities.plan_capability` reaches them the
    # same way it reaches `critique_plan`, and the integration harnesses patch the gate's model
    # calls by their `engine.` name — importing `plans` directly there would make the new call
    # unstubabble in the 19 tests that drive the gate.
    MAX_REEXPORTS = 143

    def _reexports(self):
        with open(os.path.join(self.ROOT, "engine.py"), encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        return {n.module: len(n.names) for n in ast.walk(tree)
                if isinstance(n, ast.ImportFrom) and n.module in self.LAYERS}

    def test_the_facade_does_not_grow_silently(self):
        counts = self._reexports()
        total = sum(counts.values())
        self.assertLessEqual(
            total, self.MAX_REEXPORTS,
            f"engine.py now re-exports {total} names ({counts}), over the {self.MAX_REEXPORTS} "
            f"ratchet. Import from the owning module if you can; if the facade really must grow, "
            f"raise MAX_REEXPORTS in the same commit so it shows up in the diff.")

    def test_no_layer_binds_a_facade_name_by_value(self):
        """`from engine import X` at module scope is the real hazard — it captures the object and
        a later `engine.X = fake` is never seen. This is what `_eng()` exists to prevent."""
        for mod in sorted(self.LAYERS):
            path = os.path.join(self.ROOT, f"{mod}.py")
            with open(path, encoding="utf-8") as fh:
                src = fh.read()
            with self.subTest(module=mod):
                self.assertNotIn("from engine import", src,
                                 f"{mod}.py binds a facade name by value — go through _eng()")

    def test_every_layer_resolves_the_facade_through_the_one_helper(self):
        """Six modules each carried their own four-line `_eng()`, four of them documented as
        "same contract as audit._eng". One contract is one function — a second copy is where the
        next drift starts."""
        for mod in sorted(self.LAYERS - {"contracts"}):
            path = os.path.join(self.ROOT, f"{mod}.py")
            with open(path, encoding="utf-8") as fh:
                src = fh.read()
            if "_eng" not in src:
                continue
            with self.subTest(module=mod):
                self.assertNotIn("def _eng(", src,
                                 f"{mod}.py defines its own _eng — use facade.eng")

    def test_the_facade_is_reached_through_the_module_never_by_value(self):
        """The guarantee that matters, stated exactly: `engine.X` read through the MODULE stays
        live, so a test replacing `engine._DB` is seen. Binding the VALUE (`from engine import
        _DB`) is what breaks it.

        Mutation testing is why this is worded this way — replacing the call-time import with a
        module-scope one changed no behaviour at all, so the old name overclaimed."""
        import audit as audit_mod
        import engine as engine_mod
        import facade
        sentinel = object()
        original = engine_mod._DB
        try:
            engine_mod._DB = sentinel
            self.assertIs(facade.eng()._DB, sentinel)
            self.assertIs(audit_mod._eng()._DB, sentinel)
            self.assertIs(facade.eng(), engine_mod, "the helper must hand back the live module")
        finally:
            engine_mod._DB = original


class TokenizerSingleImplementationTests(unittest.TestCase):
    """`lexicon.tokens` is the ONE keyword tokenizer.

    It used to be five — `registry._rank_tokens`, `memory._keywords`, `knowledge._keywords`,
    `conventions._keywords`, `mcp_client._words` — each with a docstring claiming to mirror the
    others, and all five had already drifted on the character class, the length threshold and the
    return type. Prose could not hold them together, so this does: a module that grows its own
    `re.findall(r"[a-z...]+")` tokenizer fails here rather than diverging in silence.

    The differences that remain are ARGUMENTS (`min_len`, `stop`, `digits`, `as_set`) — visible in
    the diff when one changes, which is the whole point."""

    ROOT = os.path.dirname(os.path.abspath(__file__))
    # Every module that tokenizes a request, a fact, a rule or a tool description.
    CONSUMERS = ("registry.py", "memory.py", "knowledge.py", "conventions.py", "mcp_client.py")
    # A word-splitting findall over a lowercased alphabet: the shape all five copies had.
    TOKENIZER = re.compile(r"""findall\(\s*r?["'][^"']*\[a-z""")

    def _src(self, name):
        with open(os.path.join(self.ROOT, name)) as fh:
            return fh.read()

    def test_no_consumer_carries_its_own_tokenizer(self):
        for name in self.CONSUMERS:
            with self.subTest(module=name):
                hits = self.TOKENIZER.findall(self._src(name))
                self.assertEqual(
                    hits, [],
                    f"{name} tokenizes on its own ({hits}). Five copies claiming in prose to "
                    f"mirror each other had already drifted three ways — call lexicon.tokens().")

    def test_every_consumer_routes_through_lexicon(self):
        for name in self.CONSUMERS:
            with self.subTest(module=name):
                self.assertIn("lexicon.tokens(", self._src(name),
                              f"{name} is listed as a tokenizer consumer but never calls it.")

    def test_lexicon_is_the_only_place_the_url_strip_lives(self):
        """URL stripping is the one step no caller may opt out of — a pasted link's path segments
        are topic nouns the asker never said, and they choose the shortlist and the MCP fleet."""
        self.assertIn("_URL.sub", self._src("lexicon.py"))
        for name in self.CONSUMERS:
            with self.subTest(module=name):
                self.assertNotIn("https?://", self._src(name),
                                 f"{name} strips URLs itself; lexicon.tokens already does.")

    def test_callers_keep_the_behaviour_they_had(self):
        """The de-duplication was behaviour-preserving, measured byte-identical over 316 real
        texts. `digits=False` is what preserves it for the three that split a word at its digits —
        aligning them is a ranking change with its own measurement, not a refactor."""
        for name in ("memory.py", "conventions.py", "mcp_client.py"):
            with self.subTest(module=name):
                self.assertIn("digits=False", self._src(name))
        self.assertIn("as_set=False", self._src("registry.py"))   # rank counts term frequency


class ResidentRuleGuardTests(unittest.TestCase):
    """Deterministic guards for CLAUDE.md's resident rules, paying down `RuleEnforcementTests`.

    Why these and not the judge: `conventions.select_rules` fits ~8 rules into one 2,000-char
    judging prompt against ~97 distilled from this repo, so on any given run roughly 90% of the
    rules are not in the judge's prompt AT ALL — before sampling variance. Prose enforcement is
    capped by that arithmetic; a test is not. Every rule that can be a grep should be one."""

    ROOT = os.path.dirname(os.path.abspath(__file__))

    def _src(self, name):
        with open(os.path.join(self.ROOT, name)) as fh:
            return fh.read()

    def test_secret_command_is_never_a_runtime_setting(self):
        """CLAUDE.md: `OTTO_SECRET_COMMAND` is env-only, never in `_SETTING_SPECS`. It is a
        shell command; settable over this unauthenticated API it leaves `_csrf_ok` as the only
        thing between a page the operator visits and code execution as them."""
        for key in config._SETTING_SPECS:
            self.assertNotIn("secret_command", key.lower())
            self.assertNotIn("OTTO_SECRET_COMMAND", str(config._SETTING_SPECS[key]))

    def test_workflow_code_never_reads_the_mutable_settings_store(self):
        """CLAUDE.md: workflow code must never call `config.setting()` — the store is mutable,
        so a replay could branch differently than the history recorded. `OttoWorkflow` takes ONE
        snapshot via `snapshot_settings` and reads it through `self._setting(...)`."""
        tree = ast.parse(workflow_src())
        bad = [n.lineno for n in ast.walk(tree)
               if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
               and n.func.attr == "setting" and getattr(n.func.value, "id", "") == "config"]
        self.assertEqual([], bad, "config.setting() in workflow code breaks replay determinism")

    def test_no_module_opens_its_own_sqlite_connection(self):
        """CLAUDE.md: SQLite stores go through `storage.sqlite_connect` + `storage.tx`.
        Connections are not thread-safe and `server.py` is threaded; a read-modify-write outside
        `BEGIN IMMEDIATE` lets concurrent writers upgrade-fail and silently lose writes."""
        offenders = []
        for path in sorted(glob.glob(os.path.join(self.ROOT, "*.py"))):
            name = os.path.basename(path)
            if name == "storage.py" or name.startswith(("test_", "regress")):
                continue
            with open(path) as fh:
                for i, line in enumerate(fh, 1):
                    if "sqlite3.connect(" in line:
                        offenders.append(f"{name}:{i}")
        self.assertEqual([], offenders, "use storage.sqlite_connect + storage.tx")

    def test_nothing_under_data_is_committed_except_the_gitkeep(self):
        """CLAUDE.md: `data/` is gitignored RUNTIME state. It holds the audit trail, plaintext
        API keys in models.json, transcripts and chat history — committing any of it publishes
        the operator's secrets and their run history to the repo."""
        tracked = subprocess.run(["git", "ls-files", "data/"], cwd=self.ROOT,
                                 capture_output=True, text=True, timeout=30).stdout.split()
        self.assertEqual(["data/.gitkeep"], sorted(tracked),
                         "data/ is runtime state - only .gitkeep belongs in git")

    def test_the_api_key_is_never_required_only_used_for_discovery(self):
        """CLAUDE.md: auth is the Claude subscription via `claude -p` — never require an API
        key. `ANTHROPIC_API_KEY` only auto-discovers the cloud model list, so it must resolve
        through `config.secret` and never gate a run."""
        gw = self._src("gateway.py")
        self.assertIn('config.secret("ANTHROPIC_API_KEY")', gw,
                      "the key must resolve through the secret helper, not os.environ")
        for name in ("engine.py", "claude_cli.py", "activities.py"):
            self.assertNotIn("ANTHROPIC_API_KEY", self._src(name),
                             f"{name} must not reference the API key - runs use claude -p")
        self.assertNotIn("ANTHROPIC_API_KEY", workflow_src(),
                         "the run pipeline must not reference the API key - runs use claude -p")


class RuleEnforcementTests(unittest.TestCase):
    """Every rule in the docs must name a guard test, or be listed here as a known gap.

    `ClaudeMdBudgetTests` ratchets how many BYTES the docs may spend; nothing ratcheted
    whether the code still obeys them. 119 of 164 rules named no test, and one of them —
    "JSON state writes go through storage.mutate_json" — was violated in four modules for
    months: `gateway.save`/`policy.save` wrote their stores with a plain `open(path, "w")`,
    losing 20 of 24 concurrent writes and serving a torn read as the DEFAULT config. The
    rule was written, correct and load-bearing. Nothing could execute it.

    So this is the same ratchet applied to enforcement instead of size. UNGUARDED is seeded
    with every rule that has no guard today, which makes the suite green on day one and the
    debt visible in one constant. It only ever SHRINKS: a NEW unguarded rule fails
    `test_no_new_rule_lands_without_a_guard`, and guarding an old one fails
    `test_the_known_gap_list_has_no_stale_entries` until its entry is deleted.

    Not every rule can be a grep — "a plan is approved in deploy order" is a judgement. Those
    stay here permanently, and that is fine: the point is that dropping a rule into the docs
    is a deliberate act with a visible cost, not a free assertion nobody checks."""

    ROOT = os.path.dirname(os.path.abspath(__file__))
    DOCS = ["CLAUDE.md"] + sorted(glob.glob(os.path.join(
        os.path.dirname(os.path.abspath(__file__)), ".claude", "rules", "*.md")))
    _TOKEN = re.compile(r"`([^`]+)`")
    _TITLE = re.compile(r"^- \*\*(.+?)\*\*")

    # Rules with no guard test, as of the commit that added this class. SHRINKS ONLY.
    UNGUARDED = frozenset({
        # --- CLAUDE.md (8) ---
        "CLAUDE.md:Five ingresses normalize into one OttoWorkflow.",
        "CLAUDE.md:Global pause",
        "CLAUDE.md:Restart the worker after changing any module it imports",
        "CLAUDE.md:Run ids never collide across processes",
        "CLAUDE.md:Run regress.py before and after editing any prompt",
        "CLAUDE.md:Runtime settings store",
        "CLAUDE.md:This repo IS the live service's cwd.",
        # --- engine-core.md (2) ---
        "engine-core.md:One store alias, engine._DB (=config.DB_PATH)",
        "engine-core.md:engine.py is a FACADE, and callers keep addressing engine.X",
        # --- gateway-backends.md (16) ---
        "gateway-backends.md:A cap failing on a local model is latched off it ACROSS runs",
        "gateway-backends.md:A context compaction must reach the caller or it is re-paid every turn",
        "gateway-backends.md:A local resume saves IN PLACE",
        "gateway-backends.md:A resume follows the SESSION's backend, never the phase model",
        "gateway-backends.md:A wall crosses to the engine as wall_reason (a plain string), never a ",
        "gateway-backends.md:Claude fallback is a flag",
        "gateway-backends.md:Every local-endpoint request takes its headers from gateway.request_he",
        "gateway-backends.md:Measure the harness before blaming the model.",
        "gateway-backends.md:Model health is real-outcome-first",
        "gateway-backends.md:No fallback lands on haiku",
        "gateway-backends.md:One wall clock for both backends",
        "gateway-backends.md:This is ONE Admin control, not three",
        "gateway-backends.md:Three claude -p failures are WALLS, not harness deaths",
        "gateway-backends.md:Which 400 is an overflow is error_classifier.classify, not _context_fi",
        "gateway-backends.md:Which failures are walls is error_classifier.classify, not an if-chain",
        "gateway-backends.md:discover_models groups by root, not one row per id",
        # --- ingress.md (14) ---
        "ingress.md:\"Run now\" starts a workflow directly, not ScheduleHandle.trigger()",
        "ingress.md:A Schedule fires from the Temporal server, so it has no in-process ste",
        "ingress.md:A cron and a required param with no default are mutually exclusive",
        "ingress.md:A cursor must be a Slack ts",
        "ingress.md:A human-authored graph is never re-planned",
        "ingress.md:A new task in an old conversation is handed off, not resumed",
        "ingress.md:A paused Slack poll must skip slack.poll entirely",
        "ingress.md:A pleasantry never starts a run",
        "ingress.md:A runbook's doc IS its approved plan",
        "ingress.md:A thread Otto replied in is watched",
        "ingress.md:Continuity is per-conversation",
        "ingress.md:First sight of a channel isn't its first message",
        "ingress.md:Per-step caps resolve up front or the plan never starts",
        "ingress.md:The store keeps a cap NAME, never its risk",
        # --- memory-privacy.md (16) ---
        "memory-privacy.md:A READ run has no cwd anchor and can pick the wrong sibling clone",
        "memory-privacy.md:A cap that prescribes its own output format outranks _TLDR_SHAPE",
        "memory-privacy.md:A conversational run can choose to say nothing",
        "memory-privacy.md:A fact from a verify-failed run is still stored, but labelled unverifi",
        "memory-privacy.md:A retry must never narrate itself",
        "memory-privacy.md:A single fact can be forgotten",
        "memory-privacy.md:A third-party Slack reader is not the owner",
        "memory-privacy.md:A verdict records WHICH judge reached it",
        "memory-privacy.md:Content minimization on push",
        "memory-privacy.md:Extraction rejects narration",
        "memory-privacy.md:Facts are dated and explicitly not authoritative",
        "memory-privacy.md:GC is two staged passes",
        "memory-privacy.md:Stale secondary sources are the standing failure mode for question-sha",
        "memory-privacy.md:The assistant cap's prompt and the memory-context header must agree",
        "memory-privacy.md:Who reads the result picks the contract",
        "memory-privacy.md:Write each pattern's test from the vendor's REAL key format, never fro",
        # --- repo-work.md (17) ---
        "repo-work.md:A TERMINATE/CANCEL/TIMED_OUT delivers no exception into the workflow",
        "repo-work.md:A board card's Chat link needs a chat_key, and not every run gets one.",
        "repo-work.md:A cap's own PR wins even when Otto's branch also has work",
        "repo-work.md:A colleague's PR is never a target",
        "repo-work.md:A post-PR fix round checks out the PR's head branch, not otto/<run_id>",
        "repo-work.md:A resume needs the workspace for its path, not its branch",
        "repo-work.md:A retry must inherit the dead run's reply_to",
        "repo-work.md:A retry must reattach to the dying run's OWN chat thread.",
        "repo-work.md:A retry that already reached RUN",
        "repo-work.md:Registered checkouts refresh via git fetch, never git pull",
        "repo-work.md:Repo-mode's PR base needs the same refresh",
        "repo-work.md:The Reaper is the backstop",
        "repo-work.md:The approved plan reaches the PR as a comment, never a committed file",
        "repo-work.md:The whole ladder is dead code if the chat never recorded repo/git_run_",
        # --- routing-capabilities.md (13) ---
        "routing-capabilities.md:A missing tool inside an agent cap is a frontmatter problem, not a hea",
        "routing-capabilities.md:A stock cap's prose must hold on every backend and every reader",
        "routing-capabilities.md:A wrong route is usually retrieval, not the model",
        "routing-capabilities.md:Assistant redirect",
        "routing-capabilities.md:Clarify parse biases toward proceeding",
        "routing-capabilities.md:Classifier prompt-injection fence",
        "routing-capabilities.md:Follow-up handoff",
        "routing-capabilities.md:Fresh-route write gate",
        "routing-capabilities.md:Only user-scoped plugin installs are discovered",
        "routing-capabilities.md:Project capabilities",
        "routing-capabilities.md:Rank against the catalogue, never per-cap",
        "routing-capabilities.md:The follow-up classifier is read BOTH ways",
        "routing-capabilities.md:The listing is numbered from 1 and the LAST integer in the reply wins",
        # --- run-pipeline.md (11) ---
        "run-pipeline.md:A guard's plan lists every door it must close before the first edit",
        "run-pipeline.md:\"Request changes\" (revise_plan)",
        "run-pipeline.md:A decline is audited under the run's OWN wid",
        "run-pipeline.md:A plan is enumerated in edit order but must be approved in deploy orde",
        "run-pipeline.md:A snapshot missing a key poisons the run forever",
        "run-pipeline.md:All FOUR judges route through it",
        "run-pipeline.md:Repo-conventions injection",
        "run-pipeline.md:The supervisor must see the verifier's critique",
        "run-pipeline.md:Unattended dead-end rule",
        "run-pipeline.md:conventions._SOURCES is the whole input set.",
        "run-pipeline.md:engine.critique_plan",
        # --- tools-mcp.md (10) ---
        "tools-mcp.md:--strict-mcp-config only on tool-free calls",
        "tools-mcp.md:A cap needing a connector must not run locally",
        "tools-mcp.md:A deny rule covers rm through Bash, not just writes",
        "tools-mcp.md:A path deny rule has exactly one working spelling: Edit(//abs/",
        "tools-mcp.md:Every REGISTERED repo's live checkout is write-denied by default",
        "tools-mcp.md:Servable/unservable is the whole design",
        "tools-mcp.md:Still missing",
        "tools-mcp.md:The LOCAL backend bypasses claude -p's permission system entirely",
        "tools-mcp.md:Two bounds, not one",
        # --- ui.md (3) ---
        "ui.md:An in-flight flag for a long action lives OUTSIDE the render",
        "ui.md:CSS.escape() is for identifiers, never inside a quoted attribute selec",
        "ui.md:Headless UI checks",
    })

    @classmethod
    def _rules(cls):
        """(key, file, text) for every rule bullet, keyed on `<file>:<bold title>`."""
        for path in cls.DOCS:
            name = os.path.basename(path)
            with open(path if os.path.isabs(path) else os.path.join(cls.ROOT, path)) as fh:
                for line in fh:
                    text = line.strip()
                    if not text.startswith("- **"):
                        continue
                    m = cls._TITLE.match(text)
                    title = re.sub(r"\s+", " ", m.group(1) if m else text)
                    yield f"{name}:{title.replace('`', '').strip()[:70]}", name, text

    @classmethod
    def _names_a_guard(cls, text):
        # A citation is a backticked test class (`GroundingTests`, `test_core.PrTargetTests`),
        # a test method (`test_x`), or the elided form the docs use for long method names
        # (`…one_status_read_serves_both_consumers`). A run id like `web-2bd1a194` is not one.
        return any("Tests" in t or "test_" in t or (t.startswith("\u2026") and t.count("_") >= 2)
                   for t in cls._TOKEN.findall(text))

    def test_no_new_rule_lands_without_a_guard(self):
        new = sorted(k for k, _f, t in self._rules()
                     if not self._names_a_guard(t) and k not in self.UNGUARDED)
        self.assertEqual([], new, "\n\nRule(s) with no guard test. Either name one in the rule "
                                  "(the docs' own convention), or — if it is a judgement no grep "
                                  "can make — add the key above to UNGUARDED:\n  "
                         + "\n  ".join(new))

    def test_the_known_gap_list_has_no_stale_entries(self):
        # The ratchet's teeth: guarding a rule must DELETE its entry, or the debt count lies.
        live = {k for k, _f, t in self._rules() if not self._names_a_guard(t)}
        stale = sorted(self.UNGUARDED - live)
        self.assertEqual([], stale, "\n\nUNGUARDED entries that are no longer unguarded rules "
                                    "(guarded now, reworded, or deleted) - remove them:\n  "
                         + "\n  ".join(stale))

    def test_every_cited_guard_test_exists(self):
        # A rule naming a test that was renamed or deleted reads as enforced and is not.
        body = ""
        for m in sorted(glob.glob(os.path.join(self.ROOT, "test_*.py"))):
            with open(m) as fh:
                body += fh.read()
        missing = set()
        for _k, name, text in self._rules():
            for tok in self._TOKEN.findall(text):
                if "Tests" not in tok:
                    continue
                cited = tok.split(".")[-1]
                if not re.search(r"class %s\b" % re.escape(cited), body):
                    missing.add(f"{name} cites {cited}")
        self.assertEqual(set(), missing)


class ThemeUiTests(unittest.TestCase):
    """Admin -> Appearance -> Theme (`web/css/tokens.css` + `web/js/admin.js`).

    A palette is a wall of hex values with no behaviour of its own, so the failure mode is
    silence: a theme that half-applies still renders, just with one token inherited from a
    palette it was never meant to mix with. These pin the three couplings a later edit breaks
    without any visible error."""

    def _html(self):
        return ui_src()

    _PALETTE = re.compile(r"^\s*(:root, \[data-theme=\"[a-z-]+\"\]|:root\[data-theme="
                          r"\"[a-z-]+\"\], \[data-theme=\"[a-z-]+\"\]) \{(.*?)^  \}",
                          re.S | re.M)

    def _palettes(self):
        """{theme id: set of token names} for every palette block in the stylesheet."""
        out = {}
        for sel, body in self._PALETTE.findall(self._html()):
            name = re.search(r'\[data-theme="([a-z-]+)"\]', sel).group(1)
            out[name] = set(re.findall(r"(--[a-z0-9-]+)\s*:", body))
        return out

    def test_every_palette_defines_the_same_tokens(self):
        """A token added to one palette and not the others is the silent half-apply: the theme
        that lacks it inherits the DEFAULT palette's value, so a dark theme quietly paints one
        surface in cream. Compared against the default rather than a list written here, so
        adding a token to the palette is what forces the other four to be filled in."""
        pals = self._palettes()
        self.assertIn("chocolate-truffle", pals)
        base = pals["chocolate-truffle"]
        self.assertGreater(len(base), 20)
        for name, tokens in pals.items():
            self.assertEqual(base, tokens,
                             f"theme {name} does not define the same tokens as the default: "
                             f"missing {sorted(base - tokens)}, extra {sorted(tokens - base)}")

    def test_the_picker_and_the_stylesheet_list_the_same_themes(self):
        """THEMES drives the picker; the CSS blocks are what a pick actually applies. A name in
        one and not the other is either a card that changes nothing, or a palette nobody can
        reach."""
        html = self._html()
        registry = re.search(r"const THEMES=\[(.*?)\n\];", html, re.S).group(1)
        listed = set(re.findall(r'\{id:"([a-z-]+)"', registry))
        self.assertEqual(listed, set(self._palettes()))

    def test_every_palette_is_double_scoped(self):
        """Each block must match BOTH the root and any element carrying `data-theme`: the
        picker's cards preview a palette by wearing its attribute, so a root-only selector
        renders all ten swatches in whatever theme the page already has. Enforced by the
        regex above, which only matches the two-selector form — this asserts the count so a
        theme dropped from the picker can't pass by simply not matching."""
        self.assertEqual(len(self._palettes()), 10)

    def test_the_theme_is_applied_before_the_first_paint(self):
        """The boot has to run in <head>, ahead of <body>: applied from the main script instead,
        every reload of a dark theme flashes the default cream ground first."""
        html = self._html()
        head = html.split("</head>", 1)[0]
        self.assertIn("window.applyTheme(window.currentTheme());", head)
        # and it must be the browser's own choice, not a server setting shared by every viewer
        self.assertIn('window.OTTO_THEME_KEY = "otto.theme"', head)


class FontSizeUiTests(unittest.TestCase):
    """Admin -> Appearance -> Text size. One token (`--fs`) scales every font-size, so the
    failure mode is a declaration that opted out by being written in bare px."""

    def test_no_font_size_is_bare_px(self):
        src = ui_src()
        # the selector's own glyphs preview a FIXED size each, whichever scale is live
        src = re.sub(r"\.fsopt\[data-fontsize=\"[sml]\"\] \.fsglyph \{[^}]*\}", "", src)
        decls = re.findall(r"\bfont(?:-size)?:([^;{}\"<]*)", src)
        bare = [d.strip() for d in decls if re.search(r"\d[\d.]*px(?!\*var\(--fs\))", d)]
        self.assertEqual(bare, [], "font sizes that ignore the text-size scale")
        self.assertGreater(src.count("px*var(--fs))"), 300)

    def test_the_levels_the_picker_offers_are_the_ones_the_stylesheet_scales(self):
        src = ui_src()
        offered = set(re.findall(r'\["([a-z])","[A-Za-z]+"\]',
                                 re.search(r"const FONT_SIZES=\[(.*?)\];", src).group(1)))
        scaled = set(re.findall(r':root\[data-fontsize="([a-z])"\] \{ --fs:', src))
        self.assertEqual(offered, {"s", "m", "l"})
        self.assertEqual(scaled, offered - {"s"}, "small is today's size: no attribute, --fs 1")
        self.assertIn("--fs: 1;", src)

    def test_the_size_is_applied_before_the_first_paint(self):
        head = ui_src().split("</head>", 1)[0]
        self.assertIn("window.applyFontSize(window.currentFontSize());", head)
        self.assertIn('window.OTTO_FONT_KEY = "otto.fontsize"', head)


class AutoApproveToggleTests(unittest.TestCase):
    """The composer's "Auto approve" toggle pre-authorizes a chat's writes. It is the ONE way a
    browser can reach approval "auto", so the plumbing is guarded end to end: the client must send
    a boolean (never the `approval` string, which would hand a browser the unattended
    "ask"/"skip" modes too), the server must map it on BOTH ingresses a chat uses, and the
    composer must say which mode is live rather than leaving it to a toggle's colour."""

    def _src(self, name):
        with open(os.path.join(os.path.dirname(__file__), name),
                  encoding="utf-8", errors="surrogateescape") as f:
            return f.read()

    def test_the_toggle_defaults_to_off(self):
        html = ui_src()
        i = html.index('id="autoapprove"')
        self.assertNotIn("checked", html[html.rindex("<input", 0, i):html.index(">", i)],
                         "the approval gate ships pre-authorized")
        self.assertIn("function selectedAutoApprove()", html)

    def test_both_chat_ingresses_forward_the_toggle(self):
        html = ui_src()
        for marker in ('api("/api/submit",{request:req', 'api("/api/continue",{session_id'):
            call = html[html.index(marker):html.index("}))", html.index(marker)) + 3]
            self.assertIn("auto_approve: selectedAutoApprove()", call,
                          f"{marker} drops the approval toggle")

    def test_the_server_maps_a_boolean_and_never_takes_approval_from_the_body(self):
        src = server_src()
        # Anchored on the mapping, not its indentation — pinning leading spaces re-breaks
        # this whenever a handler moves (it did, when the POST chain became a dispatch table).
        pairs = re.findall(r'if body\.get\("auto_approve"\):\s*\n\s*params\["approval"\] = "auto"', src)
        self.assertEqual(2, len(pairs),
                         "/api/submit and /api/continue must both map the toggle")
        self.assertNotIn('body.get("approval")', src,
                         "approval must never be read straight off a request body")

    def test_the_composer_hint_states_which_mode_is_live(self):
        html = ui_src()
        self.assertIn('id="gatehint"', html)
        self.assertIn("function applyApprovalHint()", html)
        self.assertIn('e.target.id==="autoapprove") applyApprovalHint()', html,
                      "nothing repaints the hint when the toggle flips")


class DiscussionTurnNoteTests(unittest.TestCase):
    """The note that makes a downgraded turn legible to the model. Its whole job is the case the
    classifier gets WRONG: without it a misread "add a test for that" reaches a model holding no
    Edit/Write and comes back as a tool-permission error, which reads as Otto being broken."""

    def test_absent_unless_the_turn_was_downgraded(self):
        self.assertIsNone(engine._discussion_note(False))

    def test_it_states_the_limit_and_the_way_out(self):
        note = engine._discussion_note(True)
        self.assertIn("read-only", note)
        # Describe the change rather than attempt it — the useful half of a misread turn.
        self.assertIn("DESCRIBE", note)
        # The recovery line: say it read as a question, don't surface a tool error.
        self.assertIn("asking again", note)
        self.assertNotIn("tool error", note.replace("do not report a tool error", ""))

    def test_a_resumed_discussion_turn_carries_it(self):
        # It has to reach the actual invocation, not just exist — the resume branch builds its
        # own sysctx and dropped everything but _RESUME_CONTRACT before this.
        seen = {}
        cap = registry.Capability("agent", "sre-minion", "implements a ticket")
        cap.risk = "read"
        orig = engine._claude
        try:
            def fake(prompt, **kw):
                seen["sys"] = kw.get("system_context") or ""
                return {"result": "ok", "cost": 0, "session_id": "s"}
            engine._claude = fake
            engine.run_attempt("why a mutex?", cap, resume_session="s1", discussion=True,
                               wid="wf-note")
        finally:
            engine._claude = orig
        self.assertIn("THIS TURN IS A CONVERSATION", seen.get("sys", ""))


class WorkerBranchEscapeHatchTests(unittest.TestCase):
    """The worker contract forbids git. Without an escape hatch that leaves a run handed the
    wrong branch with no legal move — and a capable model then deadlocks instead of failing
    (`web-d2438694`: 24 minutes and 784k input tokens spent reading Otto's own database and
    transcripts looking for a sanctioned way to deliver a change it could not reach)."""

    def test_the_contract_still_forbids_git(self):
        p = registry._general_worker().prompt
        self.assertIn("Do NOT manage git yourself", p)

    def test_reporting_a_wrong_branch_is_declared_a_successful_outcome(self):
        p = registry._general_worker().prompt.lower()
        self.assertIn("not in your working directory", p)
        self.assertIn("legitimate outcome", p)

    def test_the_two_wrong_moves_are_forbidden_by_name(self):
        p = registry._general_worker().prompt.lower()
        self.assertIn("switch branches", p)
        self.assertIn("substitute the nearest", p)
        self.assertIn("never inspect the platform's own internals", p)


class SystemContextTranscriptTests(unittest.TestCase):
    """Everything Otto tells a run that is not the request travels `system_context` — the
    approved plan, the workspace-mismatch note, the output contract, recalled memory. None of it
    was recorded, so a transcript could not answer "what was this model actually told?"."""

    def test_the_meta_line_records_it(self):
        src = open("claude_cli.py").read()
        self.assertIn('"system_context": system_context', src)

    def test_it_sits_next_to_the_prompt_not_inside_it(self):
        """They are separate arguments; folding one into the other would change what the model
        receives, not just what is logged."""
        src = open("claude_cli.py").read()
        meta = src[src.index('"type": "otto-meta"'):][:400]
        self.assertIn('"prompt": prompt', meta)
        self.assertIn('"system_context": system_context', meta)

    def test_a_forced_report_leaves_a_fifth_of_the_clock(self):
        """At 0.9 a review's forced answer over a 1.4M-token context outran the deadline."""
        import config
        self.assertLessEqual(config.LOCAL_FORCE_REPORT_AT, 0.8)
        self.assertGreater(config.LOCAL_FORCE_REPORT_AT, config.LOCAL_WRAP_UP_AT)

    def test_the_local_runtime_records_it_too(self):
        """The approved plan reaches a local run through it as well, so its transcript could not
        say whether a factory sprint was given its clock."""
        src = open("local_runtime.py").read()
        meta = src[src.index('"type": "otto-meta"'):][:200]
        self.assertIn('"prompt": prompt, "system_context": system_context', meta)


class ResumeGroundingTests(unittest.TestCase):
    """A resume picks its branch from what the CHAT recorded, never from what the message asks
    about — so "ci#106 got the following review, pls fix the findings" re-checked out the
    original run's branch and worked on a tree with none of #106's code in it (`web-a6122d6c`)."""

    SRC = None

    def setUp(self):
        if ResumeGroundingTests.SRC is None:
            ResumeGroundingTests.SRC = workflow_src()
        self.src = ResumeGroundingTests.SRC

    def test_the_resume_path_computes_grounding(self):
        """Fresh-path-only grounding left the resume — the path most likely to be on a stale
        branch — with nothing checking it at all."""
        i = self.src.index("async def _resume_workspace")
        body = self.src[i:i + 6000]
        self.assertIn("check_grounding", body)
        self.assertIn("request=request", self.src)

    def test_it_repoints_only_on_a_demonstrated_mismatch(self):
        """A follow-up merely MENTIONING a PR ("like we did in #106") must not swap the tree
        under an ongoing session — repointing is a repair for a failed grounding check, not an
        inference about intent."""
        i = self.src.index("# REPAIR TIER")
        body = self.src[i:i + 2500]
        gate = body.index("if self._grounding:")
        resolve = body.index("resolve_pr_target")
        self.assertLess(gate, resolve, "the PR lookup must be gated on the mismatch, not run first")

    def test_it_reclears_the_note_after_a_successful_repoint(self):
        """Carrying the old note onto the branch that fixed it tells the run its tree is wrong
        when it no longer is."""
        i = self.src.index("# REPAIR TIER")
        body = self.src[i:i + 2500]
        self.assertEqual(body.count("check_grounding"), 2,
                         "expected a check before the repoint and a re-check after it")

    def test_the_note_reaches_the_resumed_turn(self):
        """Computed and dropped is the classic shape here — and it matters more on a resume: the
        session's history holds the ORIGINAL system prompt, so the worker contract's
        'if the code isn't here, say so' clause is not in scope for this message."""
        i = self.src.index('run_capability, {"request": request, "name": cap["name"], "resume": resume')
        self.assertIn('"grounding": self._grounding', self.src[i:i + 1400])
        eng = open("engine.py").read()
        j = eng.index('sysctx = "\\n\\n".join(filter(None, [')
        self.assertIn("_grounding_note(grounding)", eng[j:j + 900])



if __name__ == "__main__":
    unittest.main()


class RuntimeSettingsUiCoverageTests(unittest.TestCase):
    """Admin renders every runtime setting generically, so a NEW spec key needs no UI work to
    appear — which is exactly why it silently appears WRONG: unnamed in `SETTING_HELP` it renders
    as its raw store key with no explanation, and unlisted in `SETTING_GROUPS` it lands in
    "Other", away from the knob it belongs beside. `web/js/admin.js` says as much in a comment
    over `SETTING_GROUPS` ("a hardcoded list must never be able to silently drop a setting the
    server grew") and nothing enforced it. Both directions matter: a stale entry for a deleted
    setting is dead copy that reads as a live knob."""

    def _blocks(self):
        src = ui_src()
        i = src.index("const SETTING_GROUPS=[")
        return (src[src.index("const SETTING_HELP={"):i], src[i:src.index("];", i)])

    def test_every_setting_has_a_label_and_a_group_and_no_stale_entries(self):
        help_blk, grp_blk = self._blocks()
        keys = set(config._SETTING_SPECS)
        helped = set(re.findall(r"^  (\w+):\[", help_blk, re.M))
        grouped = set(re.findall(r'"([a-z][a-z0-9_]*)"', grp_blk))
        self.assertEqual(set(), keys - helped, "setting(s) with no SETTING_HELP label/help")
        self.assertEqual(set(), keys - grouped, "setting(s) in no SETTING_GROUPS group")
        self.assertEqual(set(), helped - keys, "SETTING_HELP entries for settings that are gone")
        self.assertEqual(set(), grouped - keys, "SETTING_GROUPS entries for settings that are gone")


class EffortPlumbingTests(unittest.TestCase):
    """Effort has to reach the model on EVERY path a run can take, or the setting is a placebo on
    whichever path was missed — and the miss is silent, because a run at the default effort looks
    exactly like a run that honoured the pick.

    The hops: composer/Admin -> workflow input -> the plan preview and all four run_capability
    callsites (fresh ladder, resume, brainstorm, the shared post-PR fix round) -> activity
    payload -> run_attempt -> each backend. Guarded structurally, since none of these can be driven end-to-end from a unit
    test."""

    def _src(self, name):
        with open(os.path.join(os.path.dirname(__file__), name), encoding="utf-8") as f:
            return f.read()

    def _payload_keys(self, tree, activity):
        """The literal dict keys of every execute_activity(<activity>, {...}) call."""
        import ast
        out = []
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call)
                    and getattr(node.func, "attr", None) == "execute_activity"
                    and node.args and getattr(node.args[0], "id", None) == activity):
                continue
            for arg in node.args[1:]:
                if isinstance(arg, ast.Dict):
                    out.append((node.lineno, {k.value for k in arg.keys
                                              if isinstance(k, ast.Constant)}))
        return out

    def test_every_execution_and_preview_payload_carries_the_effort(self):
        import ast
        tree = ast.parse(workflow_src())
        # 4 run_capability callsites: the fresh ladder, the ONE parameterised post-PR fix round
        # (issue #58 — it serves both the review and QA loops), the resumed turn and the unjudged
        # brainstorm turn. Effort is per-TURN, so every one carries it.
        for activity, expected in (("run_capability", 6), ("plan_capability", 1)):
            payloads = self._payload_keys(tree, activity)
            self.assertEqual(len(payloads), expected,
                             f"{activity} callsite count changed — this test is stale")
            for lineno, keys in payloads:
                self.assertIn("effort", keys,
                              f"{activity} payload at pipeline line {lineno} drops effort")

    def test_the_workflow_reads_the_default_from_its_snapshot_not_the_live_store(self):
        # A mutable store read inside workflow code sends a replay down a different branch than
        # history recorded — and effort is read once per run, so the divergence is permanent.
        import ast
        tree = ast.parse(workflow_src())
        live = [n.lineno for n in ast.walk(tree)
                if isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "setting"
                and getattr(n.func.value, "id", None) == "config"]
        self.assertEqual(live, [], f"config.setting() called in workflow code at {live}")
        self.assertIn(
            'self._effort = config.resolve_effort(params.get("effort"), self._setting("effort"))',
            workflow_src(),
            "the workflow no longer resolves effort as composer-pick > snapshot default")
        self.assertEqual(config.resolve_effort("max", "low"), "max", "the pick must win")
        self.assertEqual(config.resolve_effort(None, "low"), "low", "the Admin default must apply")
        self.assertEqual(config.resolve_effort("turbo", "bogus"), "default",
                         "two unusable values must fall through to the sentinel")

    def test_the_effort_binding_happens_after_the_snapshot_activity(self):
        # Bound BEFORE the snapshot, `_setting` returns the import-time code default and the
        # Admin value is silently ignored on every run — the exact bug this ordering prevents.
        # Compared by position INSIDE _run_impl, so moving either statement is what trips it.
        import ast
        tree = ast.parse(workflow_src())
        impl = next(n for n in ast.walk(tree)
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name == "_run_impl")
        snap = [n.lineno for n in ast.walk(impl) if isinstance(n, ast.Call)
                and n.args and getattr(n.args[0], "id", None) == "snapshot_settings"]
        bind = [n.lineno for n in ast.walk(impl) if isinstance(n, ast.Call)
                and getattr(n.func, "attr", None) == "_bind_composer"]
        self.assertEqual(len(snap), 1, "snapshot_settings callsite changed — test is stale")
        self.assertEqual(len(bind), 1, "_bind_composer callsite changed — test is stale")
        self.assertLess(snap[0], bind[0],
                        "the composer binding runs before the settings snapshot, so the Admin "
                        "effort default falls back to the code default on every run")

    def test_run_attempt_forwards_effort_to_both_backends(self):
        import ast, textwrap, engine
        tree = ast.parse(textwrap.dedent(inspect.getsource(engine.run_attempt)))
        for target in ("_claude", "run_json"):
            calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                     and (getattr(n.func, "id", None) == target
                          or getattr(n.func, "attr", None) == target)]
            self.assertTrue(calls, f"no {target}() call in run_attempt — test is stale")
            for call in calls:
                self.assertIn("effort", [kw.arg for kw in call.keywords],
                              f"run_attempt calls {target} without effort=")

    def test_the_activity_boundary_forwards_effort(self):
        src = self._src("activities.py")
        self.assertEqual(src.count('payload.get("effort")'), 2,
                         "run_capability and plan_capability must each forward effort")

    def test_the_setting_is_a_choice_over_exactly_the_cli_levels(self):
        # The store holds a NAME the CLI must accept. `claude -p` only WARNS on an unknown value,
        # so a spec that drifts from EFFORT_LEVELS yields runs at the default effort forever.
        _env, kind, const = config._SETTING_SPECS["effort"]
        self.assertEqual(kind, "choice:default," + ",".join(config.EFFORT_LEVELS))
        self.assertEqual(getattr(config, const), config.EFFORT)
        self.assertIsNone(config.effort_level("default"),
                          "'default' must mean 'send no flag', not a level")


class ClaudeSeamSignatureTests(unittest.TestCase):
    """`engine._claude` is the seam every test MOCKS (`_fake_claude(prompt, **k)`), so a kwarg
    the real function never grew is invisible to the whole suite: #376 added `steer=` to
    `claude_cli.run_json` and to `run_attempt`'s callsite, skipped the seam between them, and
    every execution attempt died `TypeError: _claude() got an unexpected keyword argument
    'steer'` in seconds — three rungs, then harness_exhausted. Assert the REAL signatures agree
    and that each kwarg is actually forwarded."""

    def test_every_run_attempt_kwarg_exists_on_the_real_claude_seam(self):
        import ast, textwrap, engine
        seam = set(inspect.signature(engine._claude).parameters)
        tree = ast.parse(textwrap.dedent(inspect.getsource(engine.run_attempt)))
        calls = [n for n in ast.walk(tree)
                 if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "_claude"]
        self.assertTrue(calls, "no _claude() call found in run_attempt — test is stale")
        for call in calls:
            for kw in call.keywords:
                self.assertIn(kw.arg, seam,
                              f"run_attempt passes {kw.arg}= to _claude, which does not accept it")

    def test_claude_seam_forwards_its_kwargs_to_run_json(self):
        import engine
        seam = set(inspect.signature(engine._claude).parameters) - {"prompt"}
        target = set(inspect.signature(claude_cli.run_json).parameters)
        self.assertTrue(seam <= target, f"_claude accepts {seam - target}, run_json does not")
        seen = {}

        def _spy(prompt, **kw):
            seen.update(kw)
            return {"result": "ok"}

        with mock.patch.object(claude_cli, "run_json", _spy):
            engine._claude("p", steer="SENTINEL", abort="A", model="m")
        self.assertEqual(seen.get("steer"), "SENTINEL",
                         "_claude accepted steer= but dropped it before run_json")


class ClaudeMdBudgetTests(unittest.TestCase):
    """CLAUDE.md's economy rules were style advice with no failing signal, so the file grew
    ~2KB/day and was hand-purged roughly weekly (122K→35K, 144K→44K, 59K→47K). Line COUNT
    stayed near-flat across a purge cycle while individual rules ballooned past 600 chars —
    nominal compliance with "one line of rule", which is why the old wording never bit.

    The docs are now two tiers: CLAUDE.md is RESIDENT (loaded into every session, so its bytes
    are a per-run tax) and `.claude/rules/*.md` are FETCHED (paid only by a session that edits
    that layer). Each tier has its own ceiling, because a single ceiling on the resident file
    alone turns the rules dir into an evasion hatch — the same growth, relocated.

    MAX_OVER_CAP spans BOTH tiers for the same reason: moving a 500-char rule out of CLAUDE.md
    must not launder it into compliance.

    All three ceilings are ratchets, not targets: they carry no headroom, so adding a rule fails
    the suite until something is deleted or merged. Raising one is an explicit constant edit
    that shows up in the diff — which is the whole point, since the alternative is silent
    growth that only a human re-reading the file catches."""

    ROOT = os.path.dirname(os.path.abspath(__file__))
    PATH = os.path.join(ROOT, "CLAUDE.md")
    RULES_DIR = os.path.join(ROOT, ".claude", "rules")
    DOCS_DIR = os.path.join(ROOT, "docs")
    # Each ceiling is a ratchet: raising one is a deliberate constant edit that shows
    # up in the diff. The history of every bump is in git log, not here.
    # 8045 -> 8055 (#58): the layer table now names `wf_*.py`. `OttoWorkflow` is four files, and
    # the table is the only index from a file to the rules a session must read before editing it.
    # 8055 -> 8034: the ladder rule got SHORTER because the thing it describes did. The loop's
    # decisions moved into `ladder.py`, so the rule no longer has to explain a three-copy mirror
    # and instruct a reader to keep it in step by hand — the ceiling ratchets DOWN by what left.
    # 8034 -> 8047: `onboarding.py` joins the UI row of the layer table, so a session editing it
    # is routed to ui.md, which carries its apply rule.
    MAX_BYTES = 8047          # resident tier — the per-session tax
    # 78897 -> 77758 (#56): `gateway-backends.md` had reached 18 KB, digested into every
    # convention judge. Split into gateway/backends/walls and `tools-mcp.md`, and the prose
    # restating a guard test's own docstring pruned out of every file. Both ceilings ratchet
    # DOWN here; the history of every earlier bump is in git log, not here.
    # 77758 -> 78461 (#58): two run-pipeline rules the mixin split makes load-bearing — read the
    # pipeline through `workflow_src()`, and activity ORDER is the replay contract — plus naming
    # where the post-PR loops live. Paid down partly by cutting three restated measurements.
    # 78461 -> 78742 (#110): retrieval ranks the task, not the carried conversation — the
    # bug that routed an implement-this-ticket run to a ticket refiner (web-5dbdb225).
    # 78742 -> 79004: the Jobs tab reorders by drag, and the rule that makes it safe (its own
    # store, never crossing a section) is the one thing a later edit could quietly undo.
    # 79004 -> 79261 (#115): the execution backend is a three-way now, and the one thing a
    # later edit could quietly undo is asking `gateway.backend_of` instead of re-deriving it
    # from `provider` — which is how the boolean reached 34 sites in the first place.
    # 79261 -> 80084 (#115 P2): the Codex backend's three measured traps — it cannot be driven
    # through the local runtime's wire at all, its exit code is not a verdict, and `exec resume`
    # refuses the two flags that carry the sandbox and the cwd. Each one cost a real debugging
    # pass to find and none of them is in the CLI's docs.
    # 80084 -> 81121 (#115 P3): the Codex write guard. Its own sandbox cannot deny a READ at
    # all, the two sandboxes cannot be nested, and a control measured the leak — so which guard
    # runs, and that it FAILS CLOSED, are the rules a later edit could quietly undo.
    # 81121 -> 83009 (#115 P4): Codex wired into the pipeline. The seven rules are the ones a
    # later edit could silently undo — the credential stays a var NAME, a Claude-tier move
    # never leaves a Codex model, the connector guard covers both subprocess backends, and the
    # Execution select does not offer a control this backend cannot honour.
    # 83009 -> 83690 (#129): stage timings are now on the audit row. Three rules, and each one
    # is a wrong answer a later reader reaches by default: the map is run-level but lands on
    # attempt rows (a single row is never authoritative — merge it), the measured stage set
    # differs per run (so nothing may sum across stages), and "judged runs" is ONE predicate
    # two aggregates share — the second spelling of it was already written and already wrong.
    # 83690 -> 85044 (#128): the trace log became durable, so it is now a sink with the same
    # obligations a transcript has. Six rules, each one measured: the deny globs do not reach a
    # subdirectory (and read-deny alone let a run erase itself), a day stamp bounds nothing on a
    # service nobody restarts, a second-resolution rolled name silently DELETES its predecessor,
    # the wid needs no per-activity wiring but DOES need carrying across a thread, and `>>` took
    # away the only bound the raw stdio logs had. None of them is guessable from the code.
    # 85044 -> 85321 (#127): the chat was blind for the whole 900s plan preview. One rule, and
    # it names the trap the fix fell into in review: the server's rank prefix only wins once an
    # `-aN` file EXISTS, so between approval and the attempt's sink opening the preview is still
    # the only match — whichever branch forgets to test the label paints the other phase's line.
    # 85321 -> 85603 (#49): every repeating timer routes through `util.poll`. One rule, and it
    # carries the half a later edit reaches for first — a bare `setInterval` is the obvious
    # spelling and reads correct, so the ban has to be written down beside the failure signal
    # (`false`) that a loader painting its own error owes the poller.
    # 85603 -> 85882: Admin can list the Claude models instead of the operator typing an id.
    # One rule, and it is the half a later edit drops: the list is only sometimes live, so the
    # source travels with it — a built-in fallback rendered as the API's answer outlives the
    # next model release silently, which is how the purged-`fable` entry went unnoticed.
    # 85882 -> 86155: adding a model probes the id first. One rule, and it is the half a later
    # edit drops for being "friendlier": the refusal must stay overridable, because the probe is
    # wrong about a server that is merely down and about an id a vendor serves without listing.
    # 86155 -> 86434: Admin can delete a Claude row. One rule, and it carries the two things
    # that only became reachable with it — an empty pool is refilled (so the last entry must be
    # refused, not saved) and a Claude-less pool still bills Claude, on an id no row names.
    # 86434 -> 86704: the models list is dragged into order. One rule, carrying the two halves a
    # later edit gets wrong: order is NOT cosmetic between same-tier rows (escalation, downshift
    # and the Claude fallback each take the first id matching their tier), and the `<colgroup>` is
    # the column geometry, so a `th` added without its `<col>` shifts every column after it.
    # 86704 -> 86931: the Claude door RESOLVES a def's credential instead of leaving `${VAR}`
    # for Claude Code. Two rules where there was one, because the old exemption and the new
    # resolution are opposite mechanisms: one widened every run's environment to wire a single
    # server, the other keeps the value in a 0600 read-denied file only that server is handed.
    # 86931 -> 87191: Slack's write half (`slack_mcp.py`). One rule, and the one an edit
    # actually gets wrong — the server looks like every other Otto module and is the one
    # that must import none of them, because it runs with `OTTO_*` stripped.
    # 87191 -> 87984: chat attachments (#161). Three rules, one per door a later edit reopens:
    # a client-named path, an upload rendered inline on the API's origin, a run reading another's.
    # 87984 -> 88934: the portable config snapshot (#166). Four rules, one per way an edit
    # breaks an import: an unclassified store, an unpreviewed write, a self-starting import,
    # a secret that travels or is wiped.
    # 88934 -> 89329: repo checks before the reviewer (#135). Two rules: it runs sandboxed or
    # not at all, and its shell command never arrives through a snapshot import.
    # 89329 -> 89615: the Slack frontman (delegate + relay) replaced the handoff classifier's rule.
    # 90139 -> 90826: three rules from the event-finder runs — a local run's judge grant is
    # the local runtime's, its Bash env is stripped, and who posts a runbook's Slack message.
    # 90826 -> 91526: three rules from the merged PRs' review rounds — a fresh PR closes its
    # linked issue, a stock cap holds on every backend and reader, a guard's plan lists every door.
    # 91526 -> 91795: the QA judge reads a post-merge criterion ("passes in CI") as not its to
    # prove — read as unproven, it dead-ended a PR whose QA ran CI's own commands green.
    # 91795 -> 92064: a bug in workflow code fails the run, never the task — a bare re-raise
    # left a dead scheduled run Running for days, holding its schedule's SKIP overlap.
    # 92064 -> 92318: several registered repos named -> the worker picks the edit target, else the
    # run had no clone and nowhere to write.
    # 92318 -> 93323: factory mode. Four rules, one per way an edit makes an unattended,
    # self-merging loop unsafe: who may stamp auto-merge, what counts as a pass, failing
    # closed on spend and WIP, and a stop that restores and notifies.
    # 93323 -> 93619: factory mode. Four rules, one per way an edit makes an unattended,
    # 92807 -> 93096: a re-readied board card runs again as the next run generation.
    # 94372 -> 94612: a factory repo with code is assessed, never scaffolded over.
    # 94612 -> 94885: onboarding applies a profile as a full assignment, only as previewed.
    # 94885 -> 95628: chat-flow — learning off the reply path, overlapped pre-run calls, live draft.
    # 95628 -> 95879: the judge reads what an attempt published, not only its report.
    # 95879 -> 96130: an approved plan engages repo-mode the request didn't.
    # 96130 -> 96627: workstreams — the two ways a chat silently falls out of one.
    # 96627 -> 96830: a workstream chat's refs are its subject, not every link it ever saw.
    # 96830 -> 97084: the server split's seam rule (route mixins read server globals through
    # `_srv()`), which is what keeps the split's guards and patches meaning anything.
    # 97084 -> 97320: the attempt's backend decision is `dispatch.decide`, not inline rules.
    # 97320 -> 97515: the text-size selector only works while every font-size rides its
    # one token, and a bare px is silent — it just stays small.
    # 97515 -> 97992: a runbook cron's catch-up window, and the review judge classifying only
    # the reviewer's findings — each one a single field or clause a later edit could quietly drop.
    MAX_RULES_BYTES = 97992   # fetched tier — bounded, but looser; it is not always loaded
    MAX_RULE_CHARS = 280
    # 60 -> 0 (#56): every over-cap line was split into the two rules it was, or trimmed of
    # the incident narrative its commit message already carries. The cap is now absolute —
    # a rule that does not fit is two rules.
    MAX_OVER_CAP = 0

    def _rule_files(self):
        return sorted(glob.glob(os.path.join(self.RULES_DIR, "*.md")))

    def _all_files(self):
        return [self.PATH] + self._rule_files()

    def _lines(self):
        """(path, lineno, text) across both tiers."""
        out = []
        for path in self._all_files():
            with open(path, encoding="utf-8") as f:
                out += [(path, n, t) for n, t in enumerate(f.read().splitlines(), 1)]
        return out

    def _rules_bytes(self):
        # The `paths:` frontmatter is loader metadata the digest strips, so it is not charged
        # against the budget a judge pays for — only the rule bodies are.
        total = 0
        for p in self._rule_files():
            with open(p, encoding="utf-8") as f:
                total += len(conventions.strip_frontmatter(f.read()).encode("utf-8"))
        return total

    def _rule_paths(self, path):
        """The `paths:` globs of one rules file's frontmatter, or None if it has none."""
        with open(path, encoding="utf-8") as f:
            text = f.read()
        if text == conventions.strip_frontmatter(text):
            return None
        block = text.split("\n---", 1)[0]
        if not re.search(r"^paths:\s*$", block, re.M):
            return None
        return re.findall(r'^\s+-\s+"([^"]+)"\s*$', block, re.M)

    def test_the_resident_file_stays_within_its_byte_budget(self):
        size = os.path.getsize(self.PATH)
        self.assertLessEqual(
            size, self.MAX_BYTES,
            f"CLAUDE.md is {size} bytes, over its {self.MAX_BYTES}-byte budget by "
            f"{size - self.MAX_BYTES}. It is loaded into EVERY session — move the rule into "
            f"the right .claude/rules/ file, or delete/merge one. If the resident set genuinely "
            f"needs more room, raise MAX_BYTES here and say why in the commit.")

    def test_the_rules_dir_stays_within_its_byte_budget(self):
        size = self._rules_bytes()
        self.assertLessEqual(
            size, self.MAX_RULES_BYTES,
            f".claude/rules/ totals {size} bytes, over its {self.MAX_RULES_BYTES}-byte budget "
            f"by {size - self.MAX_RULES_BYTES}. The fetched tier is cheaper than the resident "
            f"one, not free — a judge still digests it. Delete or merge before adding.")

    def test_no_rule_outgrows_the_line_cap(self):
        over = [(p, n, len(t)) for p, n, t in self._lines() if len(t) > self.MAX_RULE_CHARS]
        worst = ", ".join(f"{os.path.basename(p)}:L{n}={c}"
                          for p, n, c in sorted(over, key=lambda x: -x[2])[:5])
        self.assertLessEqual(
            len(over), self.MAX_OVER_CAP,
            f"{len(over)} lines exceed {self.MAX_RULE_CHARS} chars (cap {self.MAX_OVER_CAP}); "
            f"longest: {worst}. A rule that long is two rules, or it is carrying the incident "
            f"narrative that belongs in its commit message.")

    def test_the_ceilings_match_files_that_actually_exist(self):
        # A ratchet nobody can trip is worse than no ratchet: if the constants ever drift far
        # above the files, the assertions above pass vacuously and the budget is decoration.
        size = os.path.getsize(self.PATH)
        self.assertGreater(size, 0)
        self.assertLessEqual(
            self.MAX_BYTES - size, 2_000,
            f"MAX_BYTES ({self.MAX_BYTES}) has drifted {self.MAX_BYTES - size} bytes above the "
            f"real file ({size}) — re-ratchet it down after a purge or the budget stops binding.")
        rules = self._rules_bytes()
        self.assertGreater(rules, 0, ".claude/rules/ is empty — the split is the whole point.")
        self.assertLessEqual(
            self.MAX_RULES_BYTES - rules, 4_000,
            f"MAX_RULES_BYTES ({self.MAX_RULES_BYTES}) has drifted "
            f"{self.MAX_RULES_BYTES - rules} bytes above the real total ({rules}) — re-ratchet.")

    def test_every_rules_file_is_reachable_from_the_resident_file(self):
        # A rules file nothing points at is never fetched, so its rules bind nobody. The
        # pointer table in CLAUDE.md is the only path a session has to find it.
        with open(self.PATH, encoding="utf-8") as f:
            resident = f.read()
        for path in self._rule_files():
            rel = os.path.relpath(path, self.ROOT)
            self.assertIn(rel, resident,
                          f"{rel} exists but CLAUDE.md never names it — an unreferenced rules "
                          f"file is invisible to a session that would need it.")

    def test_every_docs_pointer_in_the_resident_file_resolves(self):
        # The referenced tier only works if the pointer does. A rule moved to docs/ and then
        # renamed is worse than one deleted: the resident file still promises it exists.
        with open(self.PATH, encoding="utf-8") as f:
            resident = f.read()
        named = set(re.findall(r"docs/[A-Za-z0-9_.-]+\.md", resident))
        self.assertTrue(named, "the resident file points at no docs/ file — re-point this test")
        for rel in sorted(named):
            self.assertTrue(os.path.exists(os.path.join(self.ROOT, rel)),
                            f"CLAUDE.md points at {rel}, which does not exist")

    def test_the_referenced_tier_is_invisible_to_the_conventions_digest(self):
        # That invisibility IS the tier. docs/ holds how-to-run-it material no judge could act
        # on; feeding it to the digest would put "re-run systemd/install.sh" in the ranked pool
        # competing with real conventions, which is the tax the move was meant to remove.
        rels = conventions._source_paths(self.ROOT)
        leaked = [r for r in rels if r.replace(os.sep, "/").startswith("docs/")]
        self.assertEqual(leaked, [],
                         f"conventions now digests {leaked} — either move that content into "
                         ".claude/rules/ where a judge can use it, or narrow _SOURCE_GLOBS.")

    def test_the_conventions_digest_reads_the_rules_dir(self):
        # The judge sees only what conventions._SOURCES/_SOURCE_GLOBS name. Moving rules out
        # of CLAUDE.md without extending that tuple silently drops their enforcement.
        rels = conventions._source_paths(self.ROOT)
        self.assertIn("CLAUDE.md", rels)
        for path in self._rule_files():
            self.assertIn(os.path.relpath(path, self.ROOT), rels,
                          "conventions._SOURCE_GLOBS does not reach .claude/rules/ — every "
                          "rule moved there is invisible to every judge.")

    def test_every_rules_file_is_path_scoped(self):
        # Claude Code loads a rules file WITHOUT `paths:` frontmatter into every session, so
        # the "fetched" tier silently becomes a second resident tier — ~98KB paid by every
        # session, not just one editing that layer.
        bare = [os.path.basename(p) for p in self._rule_files() if not self._rule_paths(p)]
        self.assertEqual(bare, [], f"{bare} carry no `paths:` frontmatter, so Claude Code "
                                   "loads them into EVERY session — scope each to its layer's "
                                   "files (docs/maintaining-docs.md).")

    def test_every_rules_glob_matches_a_file(self):
        # A rename leaves a glob matching nothing, and that layer's rules then never load —
        # an invariant nobody sees until the bug it guarded comes back.
        dead = []
        for path in self._rule_files():
            for pattern in self._rule_paths(path) or ():
                if not glob.glob(os.path.join(self.ROOT, pattern), recursive=True):
                    dead.append(f"{os.path.basename(path)}: {pattern}")
        self.assertEqual(dead, [], "rules globs match no file:\n" + "\n".join(dead))

    def test_the_digest_never_sees_rules_frontmatter(self):
        text, _ = conventions._read_sources(self.ROOT)
        self.assertNotRegex(text, r"(?m)^paths:\s*$",
                            "rules frontmatter reached the conventions digest — its globs "
                            "would be ranked as rules.")
        self.assertEqual(conventions.strip_frontmatter("---\npaths:\n  - \"a.py\"\n---\n# R\n"),
                         "# R\n")
        self.assertEqual(conventions.strip_frontmatter("---\nunterminated\n# R\n"),
                         "---\nunterminated\n# R\n")
        self.assertEqual(conventions.strip_frontmatter("# R\n---\nx\n---\n"), "# R\n---\nx\n---\n")
        hr = "---\n\n# Title\n- **Never X**\n---\n- **Always Y**\n"
        self.assertEqual(conventions.strip_frontmatter(hr), hr)   # a leading rule, not YAML
        crlf = "---\r\npaths:\r\n  - \"a.py\"\r\n---\r\n# R\r\n"
        self.assertEqual(conventions.strip_frontmatter(crlf), "# R\r\n")   # autocrlf checkout



    DOC_GLOBS = ("CLAUDE.md", "CONTRIBUTING.md", os.path.join(".claude", "rules", "*.md"),
                 os.path.join("docs", "*.md"))

    def _doc_files(self):
        out = []
        for pat in self.DOC_GLOBS:
            out += sorted(glob.glob(os.path.join(self.ROOT, pat)))
        return out

    def test_every_test_pointer_in_the_docs_resolves(self):
        # A rule citing its guard test is how an editor checks whether they broke it. Three
        # pointers named test_core for classes living in test_gateway/test_pipeline, and a
        # pointer at a class that is not there reads exactly like one at a class that is —
        # the reader greps once, finds nothing, and concludes the guard was deleted.
        classes = {}
        for path in sorted(glob.glob(os.path.join(self.ROOT, "test_*.py"))):
            mod = os.path.basename(path)[:-3]
            with open(path, encoding="utf-8") as f:
                tree = ast.parse(f.read(), filename=path)
            classes[mod] = {n.name for n in tree.body if isinstance(n, ast.ClassDef)}
        bad = []
        for path in self._doc_files():
            with open(path, encoding="utf-8") as f:
                text = f.read()
            for n, line in enumerate(text.splitlines(), 1):
                for mod, cls in re.findall(r"\b(test_[a-z_]+)\.([A-Za-z0-9_]*Tests)\b", line):
                    if cls not in classes.get(mod, ()):
                        where = next((m for m, cs in classes.items() if cls in cs), None)
                        hint = f" (it lives in {where}.py)" if where else " (no such class)"
                        bad.append(f"{os.path.relpath(path, self.ROOT)}:{n} -> {mod}.{cls}{hint}")
        self.assertEqual(bad, [], "docs point at test classes that do not resolve:\n" +
                                  "\n".join(bad))


class FrontmanDelegationParseTests(unittest.TestCase):
    """The frontman's hand-off line (`contracts.parse_delegation`) — biased to None, since a false
    delegation arms a write gate for a message that asked for nothing."""

    def test_only_a_well_formed_last_line_delegates(self):
        import contracts
        p = contracts.parse_delegation
        self.assertEqual(p("Sure.\nDELEGATE: bump the widget to 2.0 in example-repo"),
                         ("Sure.", "bump the widget to 2.0 in example-repo"))
        self.assertEqual(p("**DELEGATE:** bump the widget to 2.0")[1], "bump the widget to 2.0")
        self.assertIsNone(p("DELEGATE: tiny")[1])                         # too short to be a task
        long = "open the vllm PR " + "x" * 2400                         # a long chat's task
        self.assertEqual(p("DELEGATE: " + long)[1], long)
        edge = "t" * contracts.DELEGATE_MAX
        self.assertEqual(p("DELEGATE: " + edge)[1], edge)
        self.assertIsNone(p("DELEGATE: " + edge + "t")[1])
        self.assertEqual(contracts.delegation_overflow("DELEGATE: " + edge + "t"), len(edge) + 1)
        self.assertIsNone(contracts.delegation_overflow("DELEGATE: " + edge))
        self.assertIsNone(p("DELEGATE: bump the widget to 2.0\nthen more")[1])   # not last
        self.assertIsNone(p("I could DELEGATE: this, but won't")[1])
        self.assertIsNone(p("")[1])

    def test_a_handoff_turn_may_write_a_multi_line_task(self):
        import contracts
        p = contracts.parse_handoff
        self.assertEqual(p("DELEGATE: open the vllm PR\nRequirements:\n- keep the name  "),
                         "open the vllm PR\nRequirements:\n- keep the name")
        self.assertEqual(p("**DELEGATE:** bump the widget to 2.0"), "bump the widget to 2.0")
        self.assertEqual(p("Sure.\nDELEGATE: bump the widget to 2.0"), "bump the widget to 2.0")
        self.assertIsNone(p("Sure thing!"))
        self.assertIsNone(p("DELEGATE: tiny"))
        self.assertIsNone(p("DELEGATE: " + "t" * (contracts.DELEGATE_MAX + 1)))
        # The frontman's own turn keeps the last-line rule: trailing text is no delegation.
        self.assertIsNone(contracts.parse_delegation("DELEGATE: open the vllm PR\nRequirements:")[1])

    def test_no_delegate_line_ever_reaches_the_reader(self):
        import contracts
        reply, task = contracts.parse_delegation("hi\nDELEGATE: bump the widget to 2.0\nbye")
        self.assertNotIn("DELEGATE", reply)
        self.assertIsNone(task)

    def test_every_outcome_has_a_fallback_that_never_claims_success_falsely(self):
        import contracts
        for o in ("declined", "skipped", "gate_timeout", "needs_human", "failed", "weird"):
            self.assertNotEqual(contracts.relay_fallback(o), contracts.relay_fallback("done"))
            self.assertNotIn("It finished", contracts.relay_request("t" * 20, o, "r"))


class JudgeStabilityHarnessTests(unittest.TestCase):
    """Issue #125 Phase 0: the baseline every later verify change is judged against."""

    def test_flip_is_the_minority_share_and_wrong_is_against_expect(self):
        import regress
        self.assertEqual(regress.stability_stats([True] * 10, True)["flip"], 0.0)
        s = regress.stability_stats([True] * 6 + [False] * 4, True)
        self.assertEqual((s["passes"], s["flip"], s["wrong"]), (6, 0.4, 0.4))
        self.assertEqual(regress.stability_stats([True] * 6 + [False] * 4, False)["wrong"], 0.6)
        self.assertEqual(regress.stability_stats([], True)["n"], 0)
        edge = regress.stability_stats([True] * 7 + [False] * 3, None)
        self.assertEqual((edge["flip"], edge["wrong"]), (0.3, None))

    def test_unfenced_drops_the_data_markers_from_every_prompt(self):
        """In a child process: it patches every loaded module, and must not outlive the check."""
        code = ("import test_support; test_support.redirect_live_state()\n"
                "import regress, gateway, engine, memory, regress_cases as rc\n"
                "seen = []\n"
                "gateway.complete = lambda task, prompt, *a, **k: seen.append(prompt) or 'READ'\n"
                "def ask():\n"
                "    seen.clear()\n"
                "    engine.followup_write_intent('hello', rc._cap(), repo='r')\n"
                "    memory._gc_classify_batch([{'store': 'fact', 'text': 't'}])\n"
                "    return ['|||' in p for p in seen]\n"
                "a = ask(); regress._drop_fences(); print(a, ask())\n")
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                             cwd=os.path.dirname(os.path.abspath(__file__)), stdin=subprocess.DEVNULL)
        self.assertEqual(out.stdout.strip().splitlines()[-1:], ["[True, True] [False, False]"], out.stderr[-500:])

    def test_corpus_holds_both_known_good_and_known_bad(self):
        import regress_cases
        ids = [f["id"] for f in regress_cases.STABILITY]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(all(f["expect"] in (True, False, None) for f in regress_cases.STABILITY))
        for judge in ("verify", "supervise"):
            self.assertLessEqual({True, False}, {f["expect"] for f in regress_cases.STABILITY
                                                 if f["judge"] == judge}, judge)

    def test_a_borderline_run_prints_flip_without_a_wrong_rate(self):
        import gateway
        import regress
        fx = [{"id": "e", "expect": None, "run": lambda: {"passed": True}}]
        out = io.StringIO()
        with mock.patch.object(gateway, "_model_for", return_value={"name": "q"}), \
                mock.patch.dict(os.environ, {}), contextlib.redirect_stdout(out):
            regress._stability(fx, 2, True)
        self.assertIn("expect=edge", out.getvalue())
        self.assertIn("borderline", out.getvalue())
        self.assertNotIn("mean wrong", out.getvalue())

    def test_a_supervise_fixture_is_judged_by_the_supervisor_tier(self):
        import gateway
        import regress_cases
        fx = next(f for f in regress_cases.STABILITY if f["judge"] == "supervise")
        tasks = []
        with mock.patch.object(gateway, "complete",
                               side_effect=lambda t, p: tasks.append(t) or "CONTINUE"):
            self.assertTrue(fx["run"]()["passed"])
        self.assertEqual(tasks, ["supervise"])

    def test_the_judge_pin_covers_every_tier_sampled(self):
        import gateway
        import regress
        cfg = {"pool": [{"name": "a"}, {"name": "b"}],
               "assign": {"verify": "a", "supervise": "a", "plan": "a"}}
        with mock.patch.object(gateway, "load", return_value=cfg):
            regress._pin_judge("b", ["verify", "supervise"])
            self.assertEqual(gateway.load()["assign"],
                             {"verify": "b", "supervise": "b", "plan": "a"})

    def test_raw_mode_pins_one_sample_and_confirmed_does_not(self):
        import regress
        seen = []
        fx = [{"id": "x", "expect": True, "run": lambda: seen.append(
            config.setting("judge_confirmations")) or {"passed": True}}]
        with mock.patch.dict(os.environ, {"OTTO_JUDGE_CONFIRMATIONS": "3"}), \
                contextlib.redirect_stdout(io.StringIO()):
            regress._stability(fx, 1, confirmed=True)
            regress._stability(fx, 1, confirmed=False)
        self.assertEqual(seen, [3, 1])

    def test_judge_pin_is_in_memory_and_rejects_an_unknown_label(self):
        import gateway
        import regress
        cfg = {"pool": [{"name": "a"}, {"name": "b"}], "assign": {"verify": "a"}}
        with mock.patch.object(gateway, "load", return_value=cfg), \
                mock.patch.object(gateway, "save") as save:
            regress._pin_judge("b")
            self.assertEqual(gateway.load()["assign"]["verify"], "b")
            self.assertEqual(cfg["assign"]["verify"], "a")
            save.assert_not_called()
        with mock.patch.object(gateway, "load", return_value=cfg):
            regress._pin_judge("zzz")
            with self.assertRaises(SystemExit):
                gateway.load()

    def test_a_dated_fixture_stays_as_far_ahead_of_today_as_when_written(self):
        import datetime
        import regress_cases
        ahead = (datetime.date.today() + datetime.timedelta(days=22)).isoformat()
        self.assertEqual(regress_cases._shifted("expires 2026-09-04.", "2026-08-13"),
                         f"expires {ahead}.")

    def test_a_sample_served_by_another_model_is_named(self):
        import gateway
        import regress

        def fell_back():
            gateway._LAST["verify"] = {"model": "q → claude (empty reply)", "fell_back": True}
            return {"passed": True}
        out = io.StringIO()
        with mock.patch.object(gateway, "_model_for", return_value={"name": "q"}), \
                mock.patch.dict(os.environ, {}), contextlib.redirect_stdout(out):
            regress._stability([{"id": "x", "expect": True, "run": fell_back}], 1, True)
        self.assertIn("served by ['q → claude (empty reply)']", out.getvalue())
