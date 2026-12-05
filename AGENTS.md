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

Work on a branch (`<type>/<subject>`), one subject per PR. There is no CI review on GitHub: both reviews run locally.

CI (`.github/workflows/ci.yml`: build check, `npm test`, Python tests, gitleaks) must be green before a merge: `bin/pr` waits for the checks and blocks on pending or failing ones.

The agent runs the whole review cycle itself; Bruno is not asked to type `/review` or `/loop` nor to follow the Codex
review. Hermes agents follow the skill `pr-review-autopilot`.

**Before the first `bin/pr` of a branch, two reviews, in this order:**
1. **Hermes `/review`, fired by the agent.** When the implementation is done, tests pass and everything is committed,
   the agent writes a short brief in the session (goal, branch, commits, risk areas) and fires `/review` itself with
   the `hermes-review` helper: `"${HERMES_SLASH_DIR:-$HOME/.hermes/scripts/hermes-slash}/hermes-review" --focus
   "<brief>"`, then ends its turn so the review can start. The helper is local to the maintainer's Hermes install and
   is not shipped with this repository. The agent runs the same review as a subagent instead, with the brief, this file
   and the diff, and says so in the PR description, when the helper is not installed or not executable there, when it
   reports the session "not live in the dashboard backend", or when the agent does not run in a Hermes session. Any
   other error of the helper means a wrong call: fix it and fire again. It triages the findings (below) and
   records in the PR description what `/review` found and what was done.
2. **Local Codex review (`bin/review`).** It runs by itself inside `bin/pr` with the Codex CLI; P0 or P1 block the
   push. P2 and P3 are printed in the log and in the PR body and go through the same triage. `bin/pr` pushes and
   merges right after an approval, so run `bin/review` before `bin/pr` and triage the P2 and P3 it lists; `bin/pr`
   then reuses the approval of the same commit. A push blocked only by below-the-bar findings: list them with their
   harm sentences and ask Bruno.

**The agent keeps the Codex review going until the stop rule below.** Once the `/review` fixes are committed, it starts
`bin/pr` in the background with its output in a log file and a loop every five minutes
(`hermes-loop start --every 5m --prompt "<what to check>"`, tick prompt in the skill; a background watcher when the
session is not reachable). Each round it reads the log, triages every finding, fixes each confirmed P0/P1 with a test,
commits and runs `bin/pr` again, until nothing NEW is a confirmed P0/P1 and the PR is merged. It stops and asks Bruno
only to dismiss a P0 or P1, for a fix outside the PR's scope, for `bin/pr --skip-review`, or when the same area draws
a confirmed P0/P1 in two consecutive rounds and the one simplification is not obvious.

### Review triage

Applies to `/review` and to the local Codex review. Findings are claims; the reviewer's label is part of the claim and
the agent decides.
- **Harm sentence before any fix:** who is affected, the trigger, how often it happens (observed, estimated from
  evidence, or unknown) and the observable harm, citing the proof (`file:line`, test, log) and the commit.
- **Bar: only a confirmed P0/P1** in the PR's scope gets a commit, with a test that fails first. A trigger that needs
  a rare precondition (two actions at the same instant, a failure at the exact moment of another, state only an
  unreleased build writes) is below the bar: list it, no commit, no issue. Data loss, unauthorized access, private
  data exposure or an irreversible external effect is not downgraded for rarity; if its fix is outside the scope,
  stop and ask Bruno.
- **Stop on novelty:** stop the fix loop when nothing NEW is a confirmed P0/P1 (a repeated, re-anchored or
  pre-existing finding is not new; harm the diff makes newly reachable is new, even on unchanged lines). Checking a fix
  is not a new round, and a review with no findings is not the goal.
- **Same area twice:** when the same area or mechanism draws a confirmed P0/P1 in two consecutive rounds, do not write
  a third patch: cut the part, simplify it once, or ask Bruno with a recommendation.
- **Record:** one table per round in the PR description (finding, area, harm sentence, new/repeated/pre-existing,
  verdict, proof).

When the Codex review approves, `bin/pr` pushes, opens the PR and merges it (squash, only the reviewed commit) without
waiting for Bruno. Fixes after `/review` do not repeat it unless Bruno asks; they always go up through `bin/pr`, never
a plain `git push`. `bin/pr --skip-review` only with Bruno's authorization.
