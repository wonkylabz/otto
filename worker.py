"""The Temporal WORKER - hosts the workflow + activities and polls the task queue.

Run this in its own terminal (after `temporal server start-dev`). It connects to the
local Temporal server and waits for work. The Eno client (eno.py) starts workflows.
"""
import asyncio
import concurrent.futures

from temporalio.client import Client
from temporalio.worker import Worker
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions

import os

import activities
from workflows import (BoardPollWorkflow, FactorySprintWorkflow, OttoWorkflow,
                       PrReviewPollWorkflow, ReaperWorkflow, SlackPollWorkflow, LearnWorkflow,
                       DigestWorkflow, SweepWorkflow, MemoryGcWorkflow)

TASK_QUEUE = os.environ.get("OTTO_TASK_QUEUE", "otto")


def workflow_runner(modules=("workflows",)):
    """The sandbox, with workflow code FROZEN at worker startup like every other module.

    Sandboxed, `workflows.py` was re-read from disk per workflow instance while its passed-through
    mixins stayed at startup, so a `git pull` before a restart ran new code against old: run
    `web-fd301c60-d1` died on `'OttoWorkflow' object has no attribute '_resolve_pr_target'`."""
    return SandboxedWorkflowRunner(
        restrictions=SandboxRestrictions.default.with_passthrough_modules(*modules))

# Every @activity.defn in activities.py MUST be listed here, or the workflow will
# call an unregistered activity and Temporal retries it forever (silent hang).
# test_core.test_worker_registers_every_activity guards against drift.
ACTIVITIES = [
    activities.route_request, activities.clarify_request,
    activities.resolve_pinned_cap,
    activities.classify_request, activities.classify_followup, activities.classify_fast_lane,
    activities.plan_capability, activities.suggest_repo,
    activities.plan_swarm, activities.merge_results,
    activities.plan_task_steps, activities.execute_plan,
    activities.provision_workspace, activities.finalize_workspace,
    activities.cleanup_workspace, activities.recover_pr_branch,
    activities.pr_head_branch, activities.resolve_pr_target, activities.check_grounding,
    activities.snapshot_repos, activities.detect_repo_changes,
    activities.run_capability, activities.verify_capability,
    activities.qa_capability, activities.judge_qa,
    activities.review_capability, activities.judge_review, activities.run_repo_checks,
    activities.record_attempt, activities.record_skip, activities.distil_memory,
    activities.deliver_result, activities.interim_notice, activities.open_chat,
    activities.record_chat,
    activities.poll_board, activities.poll_pr_reviews, activities.poll_slack,
    activities.finalize_terminal,
    activities.reap_stuck, activities.notify_human, activities.flush_digest, activities.run_sweep,
    activities.run_memory_gc,
    activities.snapshot_settings, activities.estop_check,
    activities.factory_gate, activities.factory_after_sprint, activities.merge_pr,
    activities.factory_playtest, activities.file_follow_ups,
]


async def main():
    client = await Client.connect("localhost:7233")
    # Sync activities (subprocess + file IO) run in a thread pool.
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        worker = Worker(
            client,
            task_queue=TASK_QUEUE,
            workflows=[OttoWorkflow, LearnWorkflow, BoardPollWorkflow, PrReviewPollWorkflow, ReaperWorkflow,
                   DigestWorkflow, SweepWorkflow, MemoryGcWorkflow,
                       SlackPollWorkflow, FactorySprintWorkflow],
            activities=ACTIVITIES,
            activity_executor=executor,
            workflow_runner=workflow_runner(),
        )
        print(f"[worker] running on task queue '{TASK_QUEUE}'  (Ctrl-C to stop)")
        await worker.run()


if __name__ == "__main__":
    asyncio.run(main())
