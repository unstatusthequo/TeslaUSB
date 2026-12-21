# TeslaUSB development workflow

Keep `main` deployable. At the start of work and before merging, fetch
`origin/main` and read `git show origin/main:AGENTS.md`. Use that policy
across worktrees and continuations. Respect the user's scope, explicit
holds, and narrower issue instructions. Preserve existing assignments,
open operations and reservations. Old session freezes and generic
approval prompts in earlier briefs do not apply.

## Own the assignment through completion

Management assigns one owner per issue. A direct user assignment also
counts. Check the branch, worktrees and working tree before editing.
On the project Mac mini, check the owner and generation in
`~/.local/share/teslausb-context/registry.json` before resuming registered
work. Resolve competing ownership with Management. Leave other work intact.

- For each meaningful feature or fix, reuse or open one GitHub issue.
  Begin new issue bodies with `Use $pstack:poteto-mode.` Use pstack skills
  that fit the task. Work on `codex/<issue>-<slug>` from current
  `origin/main`. Use an isolated worktree for overlapping or high-risk work.
- The assignment authorizes investigation, edits, local and synthetic
  tests, commits, publishing the issue branch to this repository, and
  opening and updating its PR, including a draft. Every change to
  `main` goes through a PR, including documentation.
- For documentation, behavior-neutral cosmetics and routine code, the
  owner may mark the PR ready and squash-merge once the checks below pass.
  Proceed without another approval. For high-risk work, Management records
  the user's issue-specific merge authority and conditions once. Proceed
  when those conditions and the required checks pass.
- Carry the same authority through fixes and compaction. A narrower grant,
  a spent attempt or an explicit hold still controls the affected action.
  Continue independent work while a dependency is pending. Ask only for a
  missing decision that falls outside the assignment.

## Choose checks by risk

Classify by possible effects, including indirect effects. Use high risk
when uncertain. Respect branch rules, required CI and named issue gates
in every category. Run `git diff --check` against the target branch.

- **Documentation or behavior-neutral cosmetics.** Check the affected
  content or appearance.
- **Routine code with bounded effects.** Run relevant syntax, regression
  and behavior tests. Exercise the affected user flow where applicable.
  Leave the full suite to the nightly run. Hosted review and dedicated
  QA are optional for this and the preceding category unless an explicit
  issue requirement applies. A busy reviewer or optional check can be
  skipped. Resolve any known failures or actionable findings.
- **High risk.** Filesystem, storage, recovery, boot, footage, USB recording
  and backup integrity changes also require targeted failure and recovery
  tests, the full Linux suite on the final candidate, a full-diff helper
  verdict and independent review of the same revision. Use disposable
  fixtures for interruption, low space, repeated starts and other relevant
  failures. Hardware QA verifies hardware-sensitive behavior on the
  matching revision. Keep issue-specific hardware gates, including the
  combined #60 and #61 pilot before merging #61.

Add regression coverage for fixes and behavior tests for features. Run
tests and reviews in parallel when possible. Reuse results for an identical
tree and environment. Repeat affected checks after fixes and refresh the
full suite for high-risk changes. If the base changes, check the combined
diff and retest affected behavior. Keep required verdicts current.

## Code reviews

Use `~/.local/bin/teslausb-review` on the project Mac mini for every
required helper verdict. The assignment covers the required, sanitized
helper request within the approved scope. Follow the Mac's reviewer,
quota, size and sign-in controls. Only the helper may invoke Claude Code
or Grok Build for this project. Keep CLIProxyAPI disabled. Never proxy a
review. Additional independent opinions require separate authorization
for that reviewer and material. They cannot replace the helper or retry
a failed review.

For required reviews, include the full diff against the target, relevant
requirements, test evidence and the review question. Ask the reviewer to
apply `pstack:thermo-nuclear-code-quality-review`, suggest simpler designs,
flag duplication and tangled control flow, and check correctness, data
safety, failure cases and tests. If the skill is unavailable, report the
gap and have the same reviewer perform the equivalent checks.

Prepare one sanitized UTF-8 `sanitized-review.txt` of at most 128 KiB
including all context. Follow the Mac's exact target and size rules for
the authorized high-risk PR #90 exception only. Exclude credentials,
personal configuration, vehicle data and footage. Never split a request
to evade limits. Select one command for each authorized request.

| Purpose | Command |
| --- | --- |
| Routine review | `~/.local/bin/teslausb-review routine < sanitized-review.txt` |
| High risk, including disputes | `~/.local/bin/teslausb-review high-risk < sanitized-review.txt` |
| Disagreement alone | `~/.local/bin/teslausb-review disagreement < sanitized-review.txt` |

Use `~/.local/bin/teslausb-review status` for readiness only. If busy,
leave the required review pending and continue other work. Never bypass
the helper, retry a failed submission or repeat a review after a failed
post-check. Report the actual reviewer, warnings and gaps. Resolve
disagreements against code and test evidence. Hold the affected merge
if any required verdict is missing or incomplete.

## Keep the same chat

On the Mac mini, follow `~/.local/share/teslausb-context/RUNBOOK.md`.
At the first context warning, save one dated, private checkpoint at a
safe boundary. Include the issue, worktree, branch, head, changes, tests,
permissions, holds, live operations and next step. Continue in the same
chat through automatic compaction. Verify ownership, checkout, head,
active work and holds before resuming. Never interrupt a live operation
or start a transfer because of a percentage or forecast.

Only use a verified transfer if the owner cannot continue. The Context
Manager verifies a safe pause, checkout retention, successor readiness,
routing and read-only startup before archival and explicit resume.
Retain the existing chat and checkout on uncertainty. Keep thread IDs,
private checkpoints and credentials local.

## Work with Hardware QA

For hardware-sensitive work, named QA requirements or requested optional
checks, send the test plan directly to the existing Hardware QA chat when
coding is done, including for drafts. Use the live `hardware-qa.thread`
in `~/.local/share/teslausb-test-pi/`. Include the PR link, exact head,
expected behavior, tests, results and gaps. Send changed revisions back
to QA. Keep software checks moving while physical work is pending.

QA sends failures to the owner. QA alone rechecks the head and posts one
**Verified** comment per passing revision with the SHA, checks, results
and limits. Use **Verified — software only** when physical checks remain.
Update the same comment for later evidence and track gaps in
`deferred-qa.md`. Verification covers only tested behavior.

## Reserve the disposable Pi and card

Hardware QA is the sole operator. TeslaUSB Roadmap Management is the sole
arbiter. Follow the live `hardware-qa.md` and `queue.md` in the Pi directory.
Offline preparation needs no reservation.

1. QA sends one readiness message via `management.thread` with the issue,
   kit, allowed operations, duration, retry bounds and cleanup. Management
   grants one exclusive reservation for the full bounded session. Include
   identity and reachability checks, unprivileged diagnostics, synthetic
   fixtures, bounded read-only retries and cleanup as applicable. Include a
   controlled reboot only where existing issue authority covers it.
2. Management queues ready requests in order unless the user sets priority.
   Only Management claims `~/.local/share/teslausb-test-pi.lock` by atomic
   `mkdir` and writes the owner, scope and unique grant ID to `owner`.
   QA waits for a direct grant and verifies the live owner, ID, device,
   scope, limits and expiry before access and reconnection. This covers
   probes, SSH, USB volumes and jobs from any host.
3. Complete covered steps under that grant. Stop the affected operation on
   identity mismatch, unknown write state, credential requirement, failed
   cleanup or an out-of-scope failure. Report safety stops immediately.
   Management records one explicit user decision for privilege changes,
   active deployment, service or USB changes, destructive tests, non-test
   media or vehicle use. Preserve narrower restrictions and one-shot limits.
   Never transfer credentials or use real footage.
4. QA stops jobs, removes temporary resources, closes connections and
   reports the grant ID, cleanup, device state and remaining changes once.
   Management verifies the release and clears only the matching reservation
   before granting the next session. Hold on uncertainty. Time alone never
   releases a reservation.

## Nightly regression tests

At 3 AM Eastern the Mac mini checks remote `main` in an isolated Linux
ARM64 container. It skips an unchanged passing commit. Keep passes quiet.
Report failures with the SHA, changes since the last pass and log location.
Report runner outages separately. A skipped run supplies no test evidence.

Before merging, check `~/.local/share/teslausb-nightly/HOLD` on the Mac
mini or ask Management from another host. Investigate a failure before
declaring a change unaffected. Hold affected or uncertain merges. Allow
a verified fix and rerun `~/.local/share/teslausb-nightly/run` after it
lands. Only a passing run clears the hold.

## Merge and close out

Link the issue and record risks, tests, verdicts, CI results and hardware
gaps in the PR. Update the README and changelog for behavior or operator
changes. Check the current head before merging. Skip empty check suites
and optional automated reviews. Report local evidence when no CI runs.

Verify the squash commit on `main`, close the resolved issue and remove
the merged branch when safe. Preserve branches needed by active worktrees
or dependent PRs. Send Management one completion notice by its live route.
Include issue and PR links, merge commit or blocker, results, remaining
gaps, and branch and worktree cleanup. Skip intermediate sign-offs.

For the first two routine issues and the first eligible disposable-kit
session after PR #122 merged, use the existing PR or QA record. Record
human interruptions, forced transfers, reservation count and time spent
waiting on gates. Use zero for observed zeroes and mark unknowns explicitly.

For each of those two issues, note whether the chat compacted. Report
any work repeated because the owner lost context and any approvals or
holds the owner overlooked. Exclude required retests from repeated work.
