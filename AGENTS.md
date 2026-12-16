# Agent rules for Prompt Studio

Guidance for any coding agent working in this repository (Hermes, Claude Code, Codex). Human docs: `README.md`,
`docs/DESKTOP-DEV.md`, `docs/CONTRACT.md`.

## Changes

- Change only what the task needs; no extra features, refactors or new abstractions.
- Never edit the installed Hermes code, official Hermes skills or official plugins. A Hermes problem the plugin
  cannot fix goes into README.md as guidance for the user (what to do to avoid it); no upstream issue unless Bruno
  asks.
- The plugin sends no sampling parameters (temperature, top_p) to the model: Hermes decides them for each model.
- Edit `desktop/src/*`, then `node scripts/build.mjs`; never edit `desktop/plugin.js` or `desktop/studio-core.mjs`.
- New behavior comes with tests. UI tests never compare jsdom nodes with `assert.equal`/`deepEqual` (a failing diff
  of DOM nodes once used over 8 GB of RAM); use `assert.ok(a === b)`. Run the Node tests under a memory cap, for
  example `systemd-run --scope -p MemoryMax=1500M -p MemorySwapMax=0 timeout 280 node --test tests/desktop/*.test.mjs`.
- Every user-visible change goes into `CHANGELOG.md` under `## Unreleased`. Releases are cut only when Bruno decides; do not bump
  versions in feature branches.

## Pull requests

Work on a branch (`<type>/<subject>`), one subject per PR. Push through `bin/pr`, never a plain `git push`: it pushes
the branch, opens its PR ready for review (or reuses the open one), waits for CI and stops. It never merges.

CI (`.github/workflows/ci.yml`: build check, `npm test`, Python tests, gitleaks) must be green before a merge: `bin/pr` waits for the checks of the pushed commit and fails on pending or failing ones.

## Review

[REVIEW.md](REVIEW.md) tells OpenCodeReview what to report and how to rate it; this section tells the agent what to
fix. Use the Hermes `ai-pr-review-flow` skill for operational details; this section takes precedence here. The agent
runs the review cycle itself; Bruno does not need to start it.

### Who reviews

- Before the first `bin/pr` of a branch, run the tests, commit the whole change and run the `mattpocock:code-review`
  skill (its two axes, Standards and Spec, in fresh subagents) on the committed diff. Fix confirmed P0/P1 and gaps
  against the task first, with tests.
- Those two axes and OpenCodeReview are the only reviews, whatever the risk. Do not add Hermes `/review`, a local Codex
  run, security reviews or reviews of fix commits; OpenCodeReview reviews every pushed head. Tests are not reviews
  and still run.
- Open PRs ready for review, not as drafts: OpenCodeReview skips drafts. Do not request Codex or another bot, and
  treat stray automated feedback as below the bar.

### Wait for the result

Use `opencodereview-watch` in the coordinating Hermes session. If the PR was not registered there, call
`ocr_watch(action="watch", pr="bwoliveira/prompt-studio#<n>")`. End the turn without polling. On resume without a
wake-up, check `ocr_watch(action="status", pr="bwoliveira/prompt-studio#<n>")` and match `reviewed_commit` to the
current PR head.

If the plugin is unavailable or reports a persistent `last_error`, use the fallback from `ai-pr-review-flow` as a
background terminal job with completion notification, then end the turn. Never run both waiters:

```bash
~/.hermes/skills/software-development/ai-pr-review-flow/scripts/ocr-wait.py --repo bwoliveira/prompt-studio --pr <n>
```

A skipped, failed, timed-out or `Not published` result never authorizes the merge. Follow the skill's retry,
republication and escalation rules; never substitute a result for an older head. A result with an evidence warning
("Review completed with limited evidence") is limited, not clean: list the warnings in the triage comment, and when
changed files were left unreviewed, merge only after a full rerun or a split PR reviews them.

### Triage

Applies to every review: `mattpocock:code-review` and OpenCodeReview. Triage and the stop decision follow the Hermes
skill `review-policy`: findings are claims; the reviewer's label is part of the claim and the agent decides.
- **Harm sentence before any fix:** "When [real person or workflow] hits [supported trigger], which happens [observed
  rate / evidence-based estimate / unknown], [observable harm] follows", citing the proof (`file:line`, test, log) and
  the reviewed commit. A reproduction proves possibility, not frequency.
- **Bar: only a confirmed P0/P1** in the PR's scope gets a commit, with a test that fails first. P0 is critical harm,
  such as a leaked key or session data served to the wrong session; P1 is serious harm on a realistic supported path,
  such as the Studio losing the user's draft, sending a prompt on its own, sending sampling parameters, or no longer
  opening or producing a prompt on a supported Hermes. A trigger that needs a rare precondition (two actions at the
  same instant, a failure at the exact moment of another, state only an unreleased build writes) is below the bar:
  list it, no commit, no issue. Data loss, unauthorized access, private data exposure, an irreversible external effect,
  or a harm on the short "never `low`" list in [REVIEW.md](REVIEW.md) (privacy, credentials, the user's draft) is not
  downgraded for rarity; if its fix is outside the scope, stop and ask Bruno. Cheapness never promotes a finding.
- **Read OpenCodeReview's result:** check every `high` against the reviewed commit with `file:line` evidence or a
  test. Skim the title and trigger or impact of `medium` and unlabeled items in the full result, not just the wake-up,
  and verify any P0/P1 candidate as you would a `high`. Read questions in full; a product decision goes to Bruno with
  a recommendation and blocks the merge until decided. Findings that stay out of inline publication (below **Post
  findings from**, pruned by the edge-case triage, or suggestions) are not triaged; the triage comment gives only their
  count. A finding a maintainer restores to the selection is published inline and triaged like any other.
- **Fix the smallest boundary** that restores the broken contract; touch a sibling file only with evidence that it
  breaks the same contract.
- **Record:** one PR triage comment per reviewed head: the commit; the table (finding | area/mechanism | harm sentence
  | new / repeated / pre-existing | verdict | proof) with one row per P0/P1 candidate and per rare-setup case; whether
  any P0/P1 was confirmed; pending product decisions; and counts of the rest below the bar by level. Below the bar means
  no fix, issue, inline reply or extra round. Reply inline only to P0/P1 candidates: the pushed fix commit and its
  failing-first test, or the evidence of a false positive.

### Rounds and merge

- A round is a reviewed head with at least one confirmed P0/P1. Clean, false-positive-only and below-bar-only heads do
  not count. Push only confirmed fixes, through `bin/pr`, and wait for OpenCodeReview's automatic review of each fix
  push; do not request a manual confirmation review.
- **Stop on novelty:** stop fixing when nothing NEW is a confirmed P0/P1. A repeated, re-anchored or pre-existing
  finding is not new (harm the diff makes newly reachable is new, even on unchanged lines). A confirmed P0/P1 that is
  still open is never "not new": it keeps blocking the merge. A review with no findings is not the goal; never re-run a
  review to make it clean. Stopping is not merging.
- **Same area twice:** when the same area or mechanism draws a confirmed P0/P1 in two consecutive rounds, do not write
  a third patch: cut the part (never by restoring the round-one defect), simplify it once, or ask Bruno with a
  recommendation.
- **Cap: two rounds.** If round two still has a confirmed blocker, push the tested fix, wait for its review, record the
  triage and hand the merge decision to Bruno, even if that review is clean.
- **Merge** only with Bruno's OK, the three CI jobs green on the current head, a published OpenCodeReview result of
  that head covering every changed file, the triage recorded, and no open P0/P1 or product decision. Squash-merge
  pinned to the reviewed head: `gh pr merge <n> --squash --match-head-commit <reviewed-sha>`. If the head moves, wait
  for its review and checks. Do not use `--delete-branch`.

## PR evidence
Every PR carries GitHub PR artifacts for its current head, as `.github/evidence.yml` and the Hermes skill `gh-pr-artifact-local` define: always an `evidence-summary`, plus the before/after proof each changed effect requires. Publish them pinned to the tested head (`--commit <sha>`) as soon as the PR exists and again after every push. The `pr-evidence` check fails when a required artifact for the head is missing; do not merge while it fails.
