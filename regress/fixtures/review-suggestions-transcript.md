> **PR #1152**: feat(alerts): alert when active monitor is queued 5 runs in a row
> **Author**: a-dev | **Base**: main
> **Scope**: New enterprise-only NRQL incident condition for sustained SESSION_QUEUE runs, gated behind a new `active_monitor_queue_failures_to_alert` var (default 0).
> **Blast radius**: Low — enterprise only (ent-us/ent-eu set 5, all other envs default 0), rides the existing `acme-incidents-*` workflow, no notification-channel or PagerDuty changes.

**[suggestion] The new NRQL has never been executed against the enterprise account, and `terraform plan` was not run**
`observability/alerts/alert-conditions.tf:291`
`sum(active_monitor.result.all) - sum(active_monitor.result.non_queue_failure)` is untested arithmetic in the subaccount where it matters. If either gauge is absent or the subtraction yields no data, the condition silently never fires — the exact silent-signal failure this PR exists to fix. Run the query against the enterprise account and `terraform plan` for ent-us/ent-eu before merge.

**[suggestion] `issue_title` overstates what the query measures**
`observability/alerts/alert-conditions.tf:288`
"5 runs in a row" implies consecutiveness the NRQL cannot express; it counts queued runs inside a 900s window. At a 180s cadence those coincide, but a missed run plus 5 queued runs across the window still breaches. Reword to match the sibling condition's phrasing ("has failed N times within X minutes").

**[nitpick] No floor below 5 on the new var**
`observability/alerts/parameters.tf:46-55`
Validation permits any whole number ≥ 0. A value of 1 would open an incident on a single SESSION_QUEUE run, which `report-results.js:46` explicitly calls expected under load. Consider a `>= 3` minimum or documenting the intended floor.

**[praise]** PagerDuty correctly left unset for enterprise, so the condition rides the existing Slack + EventBridge workflow with no routing changes.

**[praise]** The `> 0` gate plus `concat` makes this a genuine no-op for stg/prd/dev — no risk of perturbing existing conditions.

Approve with suggestions

CHANGES — two should-fix items: (1) the new NRQL subtraction at `alert-conditions.tf:291` has never been run against the enterprise account and `terraform plan` was not executed, so a no-data result would leave the outage signal silent again; (2) the `issue_title` at `alert-conditions.tf:288` claims "5 runs in a row" but the query counts queued runs within a 900s window, not consecutive ones — reword to match the sibling condition's phrasing.
