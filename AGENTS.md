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

Before merging any code PR, use `pstack:thermo-nuclear-code-quality-review`
on the full diff against the target branch. Look for simpler designs, tangled
control flow, and duplicated logic. Check correctness and data safety separately.
Re-run affected tests after fixes. If a skill is unavailable, report the gap
and perform the equivalent checks manually.

## Cross-LLM review

Use Claude Opus 5.5 High through CLIProxyAPI when reviewers disagree or a
high-risk change warrants a second opinion, especially if it could lose
footage or prevent boot. Skip this extra review for routine changes.

Use the configured local CLIProxyAPI client. Send `POST /v1/messages` with
`model` set to `claude-opus-5-5`, `thinking.type` to `adaptive`, and
`output_config.effort` to `high`. The proxy forwards prompts to a hosted model.
Share only the relevant, authorized diff and context. Exclude credentials,
personal configuration, vehicle data, and footage.

Ask for specific failure cases and tests. Resolve disagreements against the
code and test results. Record any remaining risks in the PR. If the proxy or
model is unavailable, report that and still complete any required independent
review through another reviewer.

## Choose the workflow

- Documentation, roadmap updates, and minor cosmetic changes may go directly
  to `main` if they leave behavior unchanged and branch rules allow it.
- For bug fixes and features, use one GitHub issue per meaningful change.
  Reuse an existing issue when possible. Start one `codex/<issue>-<slug>`
  branch from current `origin/main` and open one PR targeting `main` per issue.
  Use a separate worktree when sessions overlap.
- For filesystem, storage, recovery, or boot changes, always use an isolated
  worktree. Test failure and recovery paths and obtain an independent review
  before merging. A separate Codex session can review the diff.

## Verify and merge

1. Add regression coverage for fixes and behavior tests for features. Run
   relevant tests and `git diff --check`. For storage changes, use disposable
   fixtures or disk images to exercise interrupted writes, low space, and
   repeated starts where applicable. Protect real footage and live devices.
2. Update the README and changelog when behavior or operator steps change.
   Link the issue in the PR, explain the change and risks, and record tests
   run, results, and any gaps in hardware or vehicle validation.
3. Run automated CI checks where configured. Resolve failures and review
   findings before merging. If CI is unavailable, report the local checks
   and remaining gaps. Human approval is optional unless branch rules require it.
4. Squash merge by default. Verify the change landed on `main`, then delete
   the merged remote branch automatically when authorized and safe. Preserve
   branches needed by other PRs or active worktrees.

Handle routine Git and GitHub steps within the user's authorized scope.
These conventions do not grant permission to publish, merge, or delete.
