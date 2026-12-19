# TeslaUSB development workflow

Keep `main` deployable. Before editing, check the current branch, worktrees,
and working tree status. Preserve unrelated work and other sessions' branches.

## Use pstack

Open every new GitHub issue body with `Use $pstack:poteto-mode.` Start work on
every issue or task with `pstack:poteto-mode`, including existing issues that
omit that line. Read the installed skill instructions and use the other pstack
skills that fit the work. For example, use
`pstack:blast-radius` to assess affected paths, `pstack:architect` for design,
`pstack:tdd` for behavior changes, `pstack:deslop` before committing, and
`pstack:technical-writing` for docs and PR descriptions.

Before merging any code PR, have an authorized reviewer apply
`pstack:thermo-nuclear-code-quality-review` to the full diff against the
target branch. Ask the reviewer to suggest simpler designs and flag tangled
control flow or duplicated logic. Check correctness and data safety separately.
Re-run affected tests after fixes. If a skill is unavailable, report the
gap and have the same reviewer perform the equivalent checks.

## Code reviews

Use only the official Claude Code CLI and Grok Build CLI for all code
reviews, including full-diff reviews, independent reviews, and second
opinions. The local CLIProxyAPI endpoint is disabled. Never start or use
it or another proxy. Use each CLI's own sign-in.

Codex may prepare the diff, coordinate reviews, run tests, and fix findings.
Never use Codex, its subagents, Antigravity, Gemini, or any other reviewer
for code reviews. Follow the current review rules on `origin/main` if a skill,
older worktree, or helper message names a different reviewer.

Request a second opinion when reviewers disagree or a high-risk change
warrants one, especially if it could lose footage or prevent boot.
Skip extra reviews for routine changes.

### Run a review on the project Mac mini

Prepare one sanitized UTF-8 request (up to 128 KiB) in `sanitized-review.txt`.
Include the review question, relevant context, diff, and test results.
For a pre-merge review, include the full diff and the review criteria above.
If the full request exceeds the limit, report the gap and hold the merge.

Run exactly one command for each authorized request.

| Purpose | Command |
| --- | --- |
| Routine code review | `~/.local/bin/teslausb-review routine < sanitized-review.txt` |
| High-risk change, including a disputed one | `~/.local/bin/teslausb-review high-risk < sanitized-review.txt` |
| Disagreement alone | `~/.local/bin/teslausb-review disagreement < sanitized-review.txt` |

For a sign-in and quota check without a review, run
`~/.local/bin/teslausb-review status`. A status check supplies no verdict.

The helper reads standard input. Do not pass `-p` or a prompt argument to
the helper. It invokes Claude Code with `--print` (short form `-p`),
`--model claude-opus-5-5 --effort medium`, and Grok Build on fallback with
`--model grok-4.7 --verbatim -p` (`-p` means `--single`). The helper supplies
the safety flags and passes the request on standard input to each CLI.
Never run the provider commands directly for TeslaUSB reviews.

The helper runs one review at a time and checks Claude quota before and
after a Claude request. Above 40% remaining in every applicable window,
Claude may handle all three review categories.
At 25% through 40%, report the warning and reserve Claude for high-risk work.
Below 25%, or if quota is stale or unknown, skip Claude. Never bypass the
helper, retry a failed call, or split a request to evade its limits.

The helper uses Claude Opus 5.5 Medium first. It falls back to Grok Build
4.7 only if Claude is unavailable at preflight or reports a quota limit.
Read the verdict on stdout and the reviewer and warnings on stderr.
Report the actual reviewer, warnings, and gaps. If the helper is missing,
busy, or fails to return a complete verdict, stop the review. Keep all
required checks and hold the merge if a required review is unavailable.
Never repeat a review because a post-check failed.

These review paths send prompts to hosted models. Share only the relevant,
authorized diff and context. Exclude credentials, personal configuration,
vehicle data, and footage.

Ask for specific failure cases and tests. Resolve disagreements against the
code and test results. Record any remaining risks in the PR.

## Choose the workflow

- Documentation, roadmap updates, and minor cosmetic changes may go directly
  to `main` if they leave behavior unchanged and branch rules allow it.
- For bug fixes and features, use one GitHub issue per meaningful change.
  Reuse an existing issue when possible. Start one `codex/<issue>-<slug>`
  branch from current `origin/main` and open one PR targeting `main` per issue.
  Use a separate worktree when sessions overlap.
- For filesystem, storage, recovery, or boot changes, always use an isolated
  worktree. Test failure and recovery paths and obtain an independent review
  before merging. Follow the code review rules above.

## Continue work across context windows

Keep one active owner per issue. On the project Mac mini, new session
starts are frozen until the user reopens them. The exceptions are the
**TeslaUSB Context Manager**, verified continuations of sessions running
at the freeze, and the single **TeslaUSB Post-merge Hardware QA** chat.
A handoff continues the same task, permissions, branch,
worktree and PR. Never start another issue or agent to fill a free slot.
Keep all required reviews. If a reviewer is unavailable, hold the merge.

Use `~/.local/share/teslausb-context/registry.json` to check the current
owner and generation before resuming work or making changes. The manager
follows `RUNBOOK.md` in that directory. Never publish local thread IDs,
checkpoints or credentials.

1. At about 70% context use, the manager requests a dated, redacted
   checkpoint. Save the scope, user limits, exact checkout and changes,
   tests, evidence links, risks, suggested skills and next step. Keep working.
2. At about 80%, wait for a safe boundary and an explicit pause request.
   Finish or release live operations first. Never interrupt Pi work, merges,
   reviews, writes, background jobs or scheduled reports. Refresh the
   checkpoint, confirm the pause and end the turn. Stay paused until the
   manager explicitly resumes you.
3. The successor verifies live state and checkout access read-only.
   The manager checks both acknowledgments, transfers ownership and routing,
   then archives the predecessor only after confirming the worktree will
   survive. The new owner starts work only after an explicit resume.
4. If anything is uncertain, keep the existing chat and checkout intact.
   Never infer permission from a percentage, timeout or missing lock.
   Allow normal compaction when a safe transfer is unavailable.

## Hand off completed code directly to QA

When coding is done, send the test plan directly to the existing
**TeslaUSB Post-merge Hardware QA** chat, including for draft PRs.
Read its current ID from
`~/.local/share/teslausb-test-pi/hardware-qa.thread` on the Mac mini.
Include the PR link, exact head, expected behavior, tests to run, existing
results and remaining gaps. Send changed revisions back to QA. Reuse
results for the same tree and environment. Keep software verification
moving while hardware checks remain open.

QA sends failures directly to the issue owner for correction and retest.
After the relevant checks pass, QA rechecks the PR head and posts one
**Verified** comment for that revision. Include the tested SHA, checks,
results and limits. Use **Verified — software only** when physical
validation remains open. Record outstanding tests in `deferred-qa.md`.
Update the same comment when further checks pass. Never certify a failed
or untested scope. Verification does not authorize merging.

Hardware QA may run isolated synthetic Pi tests only after a Management
grant and matching reservation. Respect any narrower limits on a test.
Get separate user approval before deployment, reboot, service or USB
changes, destructive tests or vehicle use. Never transfer credentials or
use real footage. Leave unavailable checks pending.

## Reserve the shared test Pi

**TeslaUSB Roadmap Management** is the project's **TeslaUSB Management**
chat. On the project Mac mini, read its thread ID from
`~/.local/share/teslausb-test-pi/management.thread` for Pi requests,
releases and other authorized project updates.

TeslaUSB Roadmap Management assigns one session at a time to the shared
Raspberry Pi Zero 2 W and its USB volumes. This includes read-only probes,
SSH, background jobs and access from other hosts. A turn covers only work
the user has authorized. Device restrictions still apply.

1. Message **TeslaUSB Roadmap Management** in this project before connecting.
   Give your issue, chat, intended actions, authorization, readiness and
   estimated duration. Report cancellations or delays. Continue offline
   work while waiting. Never claim a free lock or take over an overdue turn.
2. Management queues ready, authorized requests in arrival order unless
   the user sets a priority. It records each turn on the project Mac mini,
   claims `~/.local/share/teslausb-test-pi.lock` with an atomic `mkdir` and
   writes the chat, scope and unique grant ID to `owner` inside it.
   Only Management may create, change or release this lock.
3. Wait for a direct grant from Management. Check that the owner and grant
   ID match before connecting or reconnecting. From another host, have
   Management verify the match. If anything differs, stop and report it.
4. When finished, stop your jobs, clean up temporary resources and close
   connections. Send Management the grant ID, cleanup result, device state
   and any remaining changes. Report trouble immediately. Never pass a turn
   directly to another chat.
5. Management verifies the matching release and safe state, clears only
   that reservation, then reserves the Pi for the next ready chat and
   tells it to proceed. If a session disappears, cleanup is uncertain or
   the lock disagrees with the queue, pause handoffs until reconciled.
   Elapsed time alone never releases the Pi.

## Choose checks by risk

Use one dedicated chat per issue. At the start of work and again before
merging, read the current `AGENTS.md` on `origin/main`. Apply these rules
even when the issue worktree predates them. Classify the change by what
could go wrong, including indirect effects.

- For documentation and behavior-neutral cosmetics, check the affected
  content and run `git diff --check`.
- For routine code changes, run relevant regression and behavior tests,
  syntax checks for changed code, and `git diff --check`. Exercise the
  affected user flow where applicable. Leave the full suite to the nightly
  run unless the change has broad or uncertain effects.
- For filesystem, storage, recovery, boot, USB recording, or backup integrity
  changes, also run the full Linux suite on the final candidate before
  merging. Require independent review and targeted failure and recovery
  tests. Use disposable fixtures for interrupted writes, low space, repeated
  starts, and any other relevant failures. Protect real footage and devices.
  Use this level if the risk is unclear.

Run tests and reviews in parallel when possible. Reuse results for the
same tested tree and environment. After a fix, repeat affected checks and
refresh the full suite for high-risk changes. If the base changes, check the
combined diff and retest affected behavior. Never skip a required check.

## Nightly regression tests

At 3 AM Eastern the project Mac mini checks the latest remote `main` in an
isolated Linux ARM64 container. It skips an unchanged passing commit. It
runs the full suite, extra interruption and recovery tests, and large
synthetic archive copies. Keep successful runs quiet. Report failures with
the tested commit, changes since the last pass, and the log location.

Before merging on the Mac mini, check `~/.local/share/teslausb-nightly/HOLD`.
If present, pause unrelated merges and investigate the failure. Allow a
verified fix for the regression. Run `~/.local/share/teslausb-nightly/run`
again after the fix. Only a successful run clears the hold. Report runner
outages separately. A missing runner or a skipped run supplies no test
evidence. Other hosts must check with the roadmap session for active holds.

## Verify and merge

1. Add regression coverage for fixes and behavior tests for features.
   Complete the checks above and the full-diff pstack review for code PRs.
2. Update the README and changelog when behavior or operator steps change.
   Link the issue in the PR, explain the change and risks, and record tests
   run, results, and any gaps in hardware or vehicle validation.
3. Respect branch rules and required CI. Resolve real failures and actionable
   review findings before merging. Skip waiting for optional automatic
   reviews or empty integration suites with no check runs. If no CI runs,
   report local results and gaps. Human approval is optional unless branch
   rules require it.
4. Squash merge by default. Verify the change landed on `main`, then delete
   the merged remote branch automatically when authorized and safe. Preserve
   branches needed by other PRs or active worktrees.

Handle routine Git and GitHub steps within the user's authorized scope.
These conventions do not grant permission to publish, merge, or delete.

## Close out each issue

Send **TeslaUSB Management** a concise completion notice using the live
`management.thread` route. Skip progress reports and intermediate sign-offs.
Keep required resource reservations, releases and safety stops separate.

- Link the issue and PR. State what changed and whether the issue is closed.
- Link the merge commit and confirm it landed on `main`, or state what
  still blocks the merge.
- Report test counts, review findings and CI results. Flag any checks
  that failed, were skipped or were unavailable.
- Say whether the remote branch, local branch and worktree were removed
  or kept. Explain any pending cleanup.
- List remaining validation gaps, including Raspberry Pi or in-vehicle
  testing, and any follow-up work.
