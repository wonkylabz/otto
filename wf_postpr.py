"""The post-PR loops — code review and QA — as ONE parameterised fix loop.

`_run_review_loop` and `_run_qa_loop` were ~110 lines each and identical modulo the activity
names, the audit labels, the wid suffix and four sentences of English (issue #58). Every
invariant in `repo-work.md` that binds a post-PR round — the verdict's `source`, an errored
round ending the loop, no LOCAL backend under a one-shot round, checking out the PR's OWN head
branch — therefore had to be fixed twice, and a fix applied to one copy read as applied to both.

`_LOOPS` holds everything the two rounds do NOT share; `_run_fix_loop` holds everything they do.
The activity SEQUENCE is unchanged in both directions, which is what keeps an in-flight history
replaying identically across this refactor.

Mixed into `workflows.OttoWorkflow`, which is where `self._setting`, `self._account`, `self._plan`
and the composer bindings live. Imported under `workflow.unsafe.imports_passed_through()`: this is
deterministic workflow code that must not be re-imported into the sandbox behind the class that
inherits it.
"""
from datetime import timedelta

from temporalio import exceptions, workflow

from wf_runtime import (_EXEC_CEILING, _FIX_NO_LADDER, _HEARTBEAT, _JUDGE_CEILING, _RETRY,
                        _RETRY_EXEC, _failure_detail)

with workflow.unsafe.imports_passed_through():
    import config
    import ladder
    import repo_checks
    from activities import (cleanup_workspace, finalize_workspace, judge_qa, judge_review,
                            file_follow_ups, merge_pr, pr_head_branch, provision_workspace,
                            qa_capability,
                            record_attempt, review_capability, run_capability, run_repo_checks)


# What the fix round is TOLD, minus the sentence naming which judge raised the findings. Shared
# on purpose: it is the operative instruction, and the half that has to be right. The critique it
# is concatenated with is model-written and has been observed asking for exactly what the last two
# sentences forbid — "update the PR description (append a section, don't wipe it)" — so the
# immediate instruction has to contradict that, in both loops, in one place
# (`test_repo.PrBodyContractTests`).
_FIX_ORDER = ("committing the fix to the current branch (do NOT open a new PR). "
              "The findings are about the CODE: fix those. Do not append "
              "a section to the PR description recording this round — edit "
              "the description in place only if what the PR does has "
              "actually changed.\n")

# Told to a fix round re-run on Claude after the first attempt died: the clone is NOT clean.
_ROUND_NO_LADDER = ("the post-PR round died off Claude, and a round is one-shot, with no ladder "
                    "rung above it — so Claude covers it")
_BACKSTOP_NOTE = ("\nAn earlier attempt at this round died before it finished and may have left "
                  "uncommitted or partial edits, or commits, in this tree. Check `git status`, `git diff` "
                  "and `git log` first: keep what is right, fix or revert what is not. It ended "
                  "with: ")

# Everything the two loops do NOT share. `cap_field` is BOTH the key the capability activity
# returns its resolved cap name under and the key this loop returns it under, so the two summary
# renderers keep reading exactly what they read before.
#
# `source` is load-bearing, not a label: this verdict is judge_review/judge_qa's opinion of THE
# PR, and a review that correctly finds must-fix findings is a SUCCESSFUL review. Recorded
# sourceless it read as a verify verdict about the reviewer, so 16 of github-pr-review's 33
# recorded failures were really "Otto's own PR wasn't clean" — and since a post-PR round raises no
# needs-you card, no human could ever accept one, so false_fails stayed 0 and the scorecard
# pointed at the capability instead. `scorecard` counts source=="judge" only.
_LOOPS = {
    "review": {
        "attr": "_review",
        "rounds_setting": "max_review_rounds",
        "capability": review_capability,
        "judge": judge_review,
        "cap_field": "review_cap",
        "source": "review",
        "wid": "rev",
        "fix_wid": "revfix",
        "label": "review",
        "fix_label": "review-fix",
        "fix_lead": "A code review of this PR raised findings. Address them, ",
        "blocked_lead": "Review raised findings but",
        "unfinished_lead": "Review raised findings but",
        # The human-facing appendix, one line per verdict. Declarative because the WORDING is the
        # only thing that ever differed between the two loops' summaries — the assembly around it
        # (the rounds suffix, the critique clip, the fall-through to failure) was copied verbatim.
        "summary": {
            "cap_default": "review",
            "pass": "✅ **Code review ({cap}): clean**{fixes} — no blocking findings.{crit}",
            "inconclusive": "⚠️ **Code review ({cap}): INCONCLUSIVE**{fixes} — couldn't assess "
                            "it; PR left draft for a human.{crit}",
            "unavailable": "_Code review was requested but the review capability (`{cap}`) isn't "
                           "registered/enabled._",
            "failed": "❌ **Code review ({cap}): unaddressed findings**{fixes} — PR left draft "
                      "for human review.{crit}",
        },
    },
    "qa": {
        "attr": "_qa",
        "rounds_setting": "max_qa_rounds",
        "capability": qa_capability,
        "judge": judge_qa,
        "cap_field": "qa_cap",
        "source": "qa",
        "wid": "qa",
        "fix_wid": "fix",
        "label": "QA",
        "fix_label": "QA-fix",
        "fix_lead": "The QA validation of this PR did not pass. Address these findings, ",
        "blocked_lead": "QA failed but",
        "unfinished_lead": "QA failed and",
        "summary": {
            "cap_default": "QA",
            "pass": "✅ **{cap}: PASS**{fixes} — the PR is empirically validated and safe to merge.",
            "inconclusive": "⚠️ **{cap}: INCONCLUSIVE**{fixes} — couldn't be proven either way; "
                            "PR left draft for a human.{crit}",
            "unavailable": "_QA was requested but the QA capability (`{cap}`) isn't "
                           "registered/enabled._",
            "failed": "❌ **{cap}: still FAILING**{fixes} — PR left draft for human review.{crit}",
        },
    },
}


class PostPrMixin:
    """The review and QA loops that run AFTER a repo-mode draft PR is opened."""

    async def _fix_workspace(self, repo, run_id, pr_url):
        """Provision the clone a post-PR fix round commits into. Returns the workspace, or None
        when the branch carrying the work can't be checked out.

        Two things `from_branch=True` alone gets wrong here. It defaults to `otto/<run_id>`,
        but a run asked to amend an EXISTING pull request pushes to that PR's branch and never
        pushes its own — so the fetch asks for a ref that was never created. And it raises,
        which for a post-PR loop is fatal in the wrong direction: the work is already committed,
        pushed and reviewed by the time either loop runs, so an unprovisionable fix round must
        degrade to inconclusive rather than fail the workflow and report a finished run as
        Failed (`web-346d40a5`)."""
        branch = None
        if pr_url:
            got = await workflow.execute_activity(
                pr_head_branch, {"repo": repo, "pr_url": pr_url},
                start_to_close_timeout=timedelta(seconds=90), retry_policy=_RETRY)
            branch = got.get("branch")
        try:
            return await workflow.execute_activity(
                provision_workspace,
                {"repo": repo, "run_id": run_id, "from_branch": True, "branch": branch},
                start_to_close_timeout=timedelta(minutes=15), heartbeat_timeout=_HEARTBEAT,
                retry_policy=_RETRY)
        except exceptions.ActivityError:
            return None

    @staticmethod
    def _loop_blocked(kind, out):
        """The needs-human record for a loop that didn't come back clean, carrying its critique
        as the CAUSE — a terminal row with the reason alone can never say why it stopped."""
        return {"reason": f"{kind}_{out['state']}", "detail": (out.get("critique") or "")[:500]}

    @staticmethod
    def _fix_error(fix):
        """One-line reason a post-PR fix round produced nothing, for the human-facing critique.
        Clipped WITH a marker — an unmarked cut manufactures a defect the reader then blames."""
        res = str(fix.get("result") or "").strip() or "(no output)"
        return res[:300] + " […clipped]" if len(res) > 300 else res

    async def _fix_attempt(self, payload):
        """Run one fix round. A dead ACTIVITY (a worker restart mid-round) comes back as an
        errored round rather than raising: the PR is open and the clone may hold commits, so it
        must still be finalized and end the loop inconclusive, never fail the workflow. It
        carries no `backend`, so it never earns the Claude re-run: nothing says what it already
        published, and a ceiling timeout or a repeatable crash would only die again."""
        try:
            return await workflow.execute_activity(
                run_capability, {**payload, "effort": self._effort},
                start_to_close_timeout=_EXEC_CEILING, heartbeat_timeout=_HEARTBEAT,
                retry_policy=_RETRY_EXEC)
        except exceptions.ActivityError as e:
            if isinstance(e.cause, exceptions.CancelledError):
                raise                   # the RUN is being cancelled: stop, never finalize a push
            return {"workflow": payload["wid"], "is_error": True, "cost": 0,
                    "result": f"(the fix round died before it finished: {_failure_detail(e)})"}

    async def _round_capability(self, spec, payload):
        """One review or QA pass against the PR."""
        return await workflow.execute_activity(
            spec["capability"], payload,
            start_to_close_timeout=_EXEC_CEILING, heartbeat_timeout=_HEARTBEAT,
            retry_policy=_RETRY_EXEC)

    async def _run_fix_loop(self, kind, request, cap, repo, pr_url, rounds=None, tag="",
                            since=None, prior=()):
        """Judge the opened PR with `kind`'s capability; on an adverse verdict, fold its findings
        into a fix on the SAME branch and re-judge. Returns {state, rounds, <cap_field>,
        critique?} where state is pass | fail | inconclusive | unavailable.

        Bounded by the loop's own rounds setting (the judging capability runs at most rounds + 1
        times). PASS ends clean; INCONCLUSIVE or a still-adverse verdict after the budget stops
        for a human (PR stays draft). Both loops are pre-authorized — enabling them IS the grant,
        the reviewer is read-only, and each fix run reuses the already-approved write capability.
        """
        spec = _LOOPS[kind]
        # `rounds`/`tag`: a judge-only pass (0 fix rounds) under ids of its own (`-rev` + tag),
        # so its transcript and audit row never overwrite the first pass's.
        rounds = max(0, self._setting(spec["rounds_setting"]) if rounds is None else rounds)
        run_id = workflow.info().workflow_id
        cap_field, cap_name = spec["cap_field"], None
        # Each judging pass sees what earlier rounds raised and what the fixes did, or a cold
        # reviewer moves the goalposts and can demand the reverse of a fix it asked for.
        prior = list(prior)
        # What follow-up passes left for later, on the run so every way out of the loop keeps it.
        # `since` is the commit the last judging pass read.
        later = self.__dict__.setdefault("_later", [])
        for rnd in range(rounds + 1):    # round 0 = the initial pass; then up to `rounds` fix+redo
            setattr(self, spec["attr"], {"state": spec["source"], "round": rnd})
            # Patched: a history recorded before this command must still replay (`regress/fixtures/`).
            checks = {}
            if workflow.patched("repo-checks"):
                checks = await workflow.execute_activity(
                    run_repo_checks,
                    {"repo": repo, "pr_url": pr_url, "run_id": f"{run_id}-chk{spec['wid']}{tag}{rnd}"},
                    start_to_close_timeout=_EXEC_CEILING, heartbeat_timeout=_HEARTBEAT,
                    retry_policy=_RETRY)
            if checks.get("state") == "fail":
                # The finding is already known and specific: no reviewer round to rediscover it.
                verdict = {"verdict": "fail", "critique": repo_checks.critique(checks)}
            else:
                try:
                    payload = {"pr_url": pr_url, "repo": repo, "request": request,
                               "wid": f"{run_id}-{spec['wid']}{tag}{rnd}", "prior": list(prior),
                               "since": since}
                    out = await self._round_capability(spec, payload)
                    self._account(out)
                    # The same one re-run a dead fix round gets (`ladder.fix_backstop`): judging
                    # a dead run's error text can only say inconclusive, which parks a PR for a
                    # human over an endpoint hiccup. Patched: a history recorded before it
                    # replays without these commands.
                    if (ladder.fix_backstop(out, self._setting("local_fallback"))
                            and not config.budget_exceeded(
                                self._spent["output"], self._spent["cost"],
                                hard=True, snapshot=self._settings)
                            and workflow.patched("post-pr-round-backstop")):
                        await workflow.execute_activity(
                            record_attempt,
                            {"wid": out["workflow"],
                             "request": f"[{spec['label']}, {out.get('backend')}] {request}",
                             "name": out.get(cap_field), "result": out["result"],
                             "cost": out.get("cost", 0), "attempt": rnd + 1,
                             "tokens": out.get("tokens"), "model": out.get("model"),
                             "duration_s": out.get("duration_s"), "backend": out.get("backend"),
                             "verdict": None, "remember": False, "repo": repo},
                            start_to_close_timeout=timedelta(seconds=120), retry_policy=_RETRY)
                        out = await self._round_capability(spec, dict(
                            payload, attempt=2, local_disabled=True, supervise_enforce=False,
                            local_disabled_reason=_ROUND_NO_LADDER))
                        self._account(out)
                except exceptions.ActivityError as e:
                    if isinstance(e.cause, exceptions.CancelledError):
                        raise
                    # A worker restart mid-round (heartbeat timeout) is a harness death, not a
                    # verdict — and the PR is already open, so failing the WORKFLOW reported a
                    # finished run as `workflow_error` (gh-issue-47). Stop for a human instead.
                    setattr(self, spec["attr"], {"state": "inconclusive", "round": rnd})
                    return {"state": "inconclusive", "rounds": rnd, cap_field: cap_name,
                            "critique": f"The {spec['label']} run died before it finished "
                                        f"({_failure_detail(e)}) — nothing was judged."}
                if out.get("missing"):
                    setattr(self, spec["attr"], {"state": "unavailable", "round": rnd})
                    return {"state": "unavailable", "rounds": rnd, cap_field: out.get(cap_field)}
                cap_name = out.get(cap_field)
                # A pass that died partway read part of the PR, so it moves no baseline.
                if not out.get("is_error"):
                    since = out.get("head") or since
                if out.get("follow_ups"):
                    later.append(out["follow_ups"])
                judged = {"request": request, "result": out["result"], "repo": repo,
                          "scoped": bool(out.get("scoped"))}
                note = repo_checks.judge_note(checks)
                if note:
                    judged["checks"] = note
                verdict = await workflow.execute_activity(
                    spec["judge"], judged,
                    start_to_close_timeout=_JUDGE_CEILING, retry_policy=_RETRY)
                # Audit the round as its own attempt (passed only on an outright PASS), stamped
                # with the verdict's own `source` — see `_LOOPS` for why it is load-bearing.
                await workflow.execute_activity(
                    record_attempt,
                    {"wid": out["workflow"], "request": f"[{spec['label']}] {request}",
                     "name": cap_name, "result": out["result"], "cost": out.get("cost", 0),
                     "attempt": rnd + 1, "tokens": out.get("tokens"), "model": out.get("model"),
                     "duration_s": out.get("duration_s"), "backend": out.get("backend"),
                     "fallback_from": out.get("fallback_from"),
                     "fallback_reason": out.get("fallback_reason"),
                     "fallback_detail": out.get("fallback_detail"),
                     "verdict": {"passed": verdict["verdict"] == "pass",
                                 "critique": verdict.get("critique", ""), "source": spec["source"]},
                     "remember": False, "repo": repo},
                    start_to_close_timeout=timedelta(seconds=120), retry_policy=_RETRY)
            setattr(self, spec["attr"], {"state": verdict["verdict"], "round": rnd})
            if verdict["verdict"] == "pass":
                return {"state": "pass", "rounds": rnd, cap_field: cap_name, "checks": checks,
                        "head": since}
            critique = verdict.get("critique", "")
            if verdict["verdict"] == "inconclusive":
                return {"state": "inconclusive", "rounds": rnd, cap_field: cap_name,
                        "critique": critique, "checks": checks}
            # FAIL (must/should-fix findings) — fix on the same branch unless the budget is spent.
            if rnd == rounds:
                return {"state": "fail", "rounds": rnd, cap_field: cap_name,
                        "critique": critique, "checks": checks}
            setattr(self, spec["attr"], {"state": "fixing", "round": rnd})
            ws = await self._fix_workspace(repo, run_id, pr_url)
            if ws is None:
                return {"state": "inconclusive", "rounds": rnd, cap_field: cap_name,
                        "critique": f"{spec['blocked_lead']} the fix round could not run — the "
                                    "branch carrying this PR's work could not be checked out.\n"
                                    + critique}
            fix_payload = {"request": request, "name": cap["name"], "attempt": 1,
                           "critique": spec["fix_lead"] + _FIX_ORDER + critique,
                           "cwd": ws["path"], "wid": f"{run_id}-{spec['fix_wid']}{rnd}",
                           "repo": repo, "approved_plan": self._plan,
                           "model_override": self._model_override}
            fix_started = workflow.now().isoformat()
            fix = await self._fix_attempt(fix_payload)
            self._account(fix)
            # The round runs on the operator's backend, local included. One-shot, so a local
            # death has no ladder rung above it: `ladder.fix_backstop` decides whether it gets
            # one — the same round on Claude, in the same clone, told what the dead run left.
            # The dead attempt keeps its own audit row. Patched: a history recorded before it
            # replays without these commands.
            # Never past the hard budget: the main ladder stops before launching another attempt.
            if (ladder.fix_backstop(fix, self._setting("local_fallback"))
                    and not config.budget_exceeded(self._spent["output"], self._spent["cost"],
                                                   hard=True, snapshot=self._settings)
                    and workflow.patched("local-fix-backstop")):
                await workflow.execute_activity(
                    record_attempt,
                    {"wid": fix["workflow"], "request": f"[{spec['fix_label']} r{rnd + 1}, "
                                                        f"{fix.get('backend')}] {request}",
                     "name": cap["name"], "result": fix["result"], "cost": fix.get("cost", 0),
                     "attempt": rnd + 1, "tokens": fix.get("tokens"), "model": fix.get("model"),
                     "duration_s": fix.get("duration_s"), "backend": fix.get("backend"),
                     "verdict": None, "remember": False, "repo": repo},
                    start_to_close_timeout=timedelta(seconds=120), retry_policy=_RETRY)
                # The last rung: a supervisor kill here discards the only try left.
                fix = await self._fix_attempt(dict(
                    fix_payload, attempt=2, local_disabled=True, supervise_enforce=False,
                    local_disabled_reason=_FIX_NO_LADDER,
                    critique=fix_payload["critique"] + _BACKSTOP_NOTE + self._fix_error(fix)))
                self._account(fix)
            landed = await workflow.execute_activity(
                finalize_workspace,
                {"run_id": run_id, "title": request[:120], "head": ws["head"],
                 "existing_pr": True, "branch": ws["branch"],
                 # The fix's own result drafts its commit message — the request alone would
                 # title every round after the original task.
                 "summary": (fix.get("result") or "")[:8000],
                 "summary_is_error": bool(fix.get("is_error")),
                 "body_edited_since": fix_started},
                start_to_close_timeout=timedelta(minutes=15), heartbeat_timeout=_HEARTBEAT,
                retry_policy=_RETRY)
            await workflow.execute_activity(
                cleanup_workspace, {"run_id": run_id},
                start_to_close_timeout=timedelta(seconds=60), retry_policy=_RETRY)
            await workflow.execute_activity(
                record_attempt,
                {"wid": fix["workflow"], "request": f"[{spec['fix_label']} r{rnd + 1}] {request}",
                 "name": cap["name"], "result": fix["result"], "cost": fix.get("cost", 0),
                 "attempt": rnd + 1, "tokens": fix.get("tokens"), "model": fix.get("model"),
                 "duration_s": fix.get("duration_s"), "backend": fix.get("backend"),
                 "fallback_from": fix.get("fallback_from"),
                 "fallback_reason": fix.get("fallback_reason"),
                 "verdict": None, "remember": False, "repo": repo},
                start_to_close_timeout=timedelta(seconds=120), retry_policy=_RETRY)
            if fix.get("is_error"):
                # The fix round errored or timed out, so it did not finish addressing the
                # findings. Re-judging runs the same judge over a diff it already failed and
                # spends the rest of the budget reaching the same verdict (run web-2bd1a194: a
                # 944s fix round died at the local model's output wall having committed nothing,
                # and the loop re-reviewed anyway). Stop for a human, mirroring the `ws is None`
                # path. Checked AFTER finalize on purpose: a round that committed and THEN died
                # keeps its commits (`_resume_workspace`'s rule — dead-end, never discard), and
                # finalize is a no-op when it committed nothing. Not counted as a round, so the
                # summary cannot advertise a fix that did not land.
                return {"state": "inconclusive", "rounds": rnd, cap_field: cap_name,
                        "critique": f"{spec['unfinished_lead']} the fix round did not finish — "
                                    f"{self._fix_error(fix)}\n" + critique}
            if ((landed or {}).get("pushed") is False and not (landed or {}).get("body_edited")
                    and workflow.patched("fix-round-no-push")):
                # Nothing reached the PR, so the next round re-reviews the diff it just failed
                # (`web-bce4211b`: four identical review_fail rounds). Stop for a human. A round
                # that only edited the PR description changed what the judge reads: re-judge.
                return {"state": "inconclusive", "rounds": rnd, cap_field: cap_name,
                        "critique": f"{spec['unfinished_lead']} the fix round pushed nothing to "
                                    f"the PR ({(landed or {}).get('detail') or 'no changes'}).\n"
                                    + critique}
            prior.append({"findings": critique, "fix": fix.get("result") or ""})
        return {"state": "fail", "rounds": rounds, cap_field: cap_name}

    async def _auto_merge(self, params, pr, review, qa, notes, request=None, cap=None, repo=None):
        """Factory mode (`factory.apply` sets `auto_merge`, only from the board poll activity):
        merge the PR once BOTH loops PASSED — never on a skipped or inconclusive one. A refused
        merge (conflict, branch protection) is a human's, routed to Blocked like a failed QA.
        Returns whether it merged. Absent from every history recorded before it, so those replay
        untouched."""
        # A factory ticket's deliverable IS a merged PR. One that opened none (it reported a
        # missing prerequisite, or found nothing to change) is Blocked for the PM, never Done.
        # Patched: a run in flight across this change replays without the extra terminal row.
        if (params.get("auto_merge") and not (pr and pr.get("pr_url")) and not self._needs_human
                and workflow.patched("factory-no-pr")):
            self._needs_human = {"reason": "factory_no_pr"}
            return False
        if not (params.get("auto_merge") and pr and pr.get("pr_url") and not self._needs_human
                and (review or {}).get("state") == "pass" and (qa or {}).get("state") == "pass"):
            return False
        # Review ran BEFORE QA, so a QA fix round pushed commits no reviewer has read. Review the
        # final tree once more; anything short of a clean pass with no fix of its own (which QA
        # would then not have seen) is a human's. Patched: in-flight runs replay without it.
        if ((qa or {}).get("rounds") and request is not None
                and workflow.patched("factory-rereview")):
            # Judge-only: a fix here would push commits QA never saw, so any finding is a human's.
            # Only QA's commits: the whole PR already passed, so a cold read moves the goalposts.
            head = (review or {}).get("head")
            again = await self._run_fix_loop(
                "review", request, cap, repo, pr["pr_url"], rounds=0, tag="re", since=head,
                prior=[{"findings": "The review passed.",
                        "fix": "QA fix rounds pushed more commits."}] if head else ())
            if again.get("state") != "pass":
                self._needs_human = {"reason": "merge_unreviewed",
                                     "detail": (again.get("critique") or "")[:500]}
                return False
        self._enter("MERGE")
        out = await workflow.execute_activity(
            merge_pr, {"pr_url": pr["pr_url"], "factory": params.get("factory")},
            start_to_close_timeout=timedelta(minutes=10), heartbeat_timeout=_HEARTBEAT,
            retry_policy=_RETRY)
        self._leave("MERGE")
        if not out.get("merged"):
            self._needs_human = {"reason": "merge_failed", "detail": out.get("error", "")}
            return False
        notes.append("\n\n_✅ Merged automatically (factory mode): review and QA both passed._")
        # Patched: a history recorded before this command must still replay. The PR has merged,
        # so nothing here may fail the run.
        later = "\n\n".join(getattr(self, "_later", None) or [])
        if later and workflow.patched("review-follow-ups"):
            try:
                await workflow.execute_activity(
                    file_follow_ups, {"pr_url": pr["pr_url"], "text": later},
                    start_to_close_timeout=timedelta(seconds=120), retry_policy=_RETRY)
            except exceptions.ActivityError as e:
                if isinstance(e.cause, exceptions.CancelledError):
                    raise
        return True

    async def _run_review_loop(self, request, cap, repo, pr_url):
        """Code-review the opened PR, fixing must/should-fix findings on the same branch.
        Runs BEFORE QA so review findings are fixed before empirical validation."""
        return await self._run_fix_loop("review", request, cap, repo, pr_url)

    async def _run_qa_loop(self, request, cap, repo, pr_url):
        """Empirically validate the opened PR, fixing QA failures on the same branch."""
        return await self._run_fix_loop("qa", request, cap, repo, pr_url)

    def _loop_summary(self, kind, outcome):
        """Human-facing appendix describing one post-PR loop's outcome, appended to the result.

        This was `_review_summary` and `_qa_summary` — 19 and 16 lines, structurally identical down
        to a byte-identical pluralisation expression and critique clip, differing only in wording.
        `_LOOPS` was built to hold exactly that kind of difference, and the summaries were the one
        thing left outside it. An unknown state falls through to the failure line: a verdict nobody
        anticipated must read as "a human should look", never as silence."""
        if not outcome:
            return ""
        spec = _LOOPS[kind]["summary"]
        cap = outcome.get(_LOOPS[kind]["cap_field"]) or spec["cap_default"]
        rounds = outcome.get("rounds", 0)
        fixes = f" after {rounds} fix round{'s' if rounds != 1 else ''}" if rounds else ""
        crit = (outcome.get("critique") or "").strip()
        crit = f"\n\n{crit[:800]}" if crit else ""
        later = "\n\n".join(getattr(self, "_later", None) or []) if kind == "review" else ""
        clip = " […clipped]" if len(later) > 800 else ""
        crit = crit + (f"\n\n**Left for later:**\n{later[:800]}{clip}" if later else "")
        line = spec.get(outcome.get("state")) or spec["failed"]
        if outcome.get("state") == "fail" and (outcome.get("checks") or {}).get("state") == "fail":
            line = "❌ **Repo checks still failing**{fixes} — PR left draft for human review.{crit}"
        return "\n\n" + line.format(cap=cap, fixes=fixes, crit=crit) + _checks_line(outcome)


def _checks_line(outcome):
    """The repo's own suite, as the PR reader sees it. Silent when nothing was declared: a
    skipped check is never presented, so it can never read as a pass."""
    c = (outcome or {}).get("checks") or {}
    cmd = f"`{c.get('command')}`"
    if c.get("state") == "pass":
        return f"\n🧪 Repo checks ({cmd}): passed."
    if c.get("state") == "fail":
        return f"\n🧪 Repo checks ({cmd}): FAILED (exit {c.get('exit')})."
    if c.get("state") == "error":
        return f"\n🧪 Repo checks ({cmd}): could not run — {c.get('reason')}."
    return ""
