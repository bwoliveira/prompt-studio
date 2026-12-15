// Tests of bin/pr, the real script, against a temporary git repository, a bare origin and a fake `gh` on PATH, with no
// network. bin/pr pushes, opens the pull request ready for review and waits for CI; it never runs a local review and
// never merges (AGENTS.md, "Review").
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, writeFileSync, readFileSync, existsSync, chmodSync, rmSync, mkdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const PR_SCRIPT = new URL('../pr', import.meta.url);
const BASE_SCRIPT = new URL('./base-branch.mjs', import.meta.url);

function git(cwd, ...args) {
  const r = spawnSync('git', args, { cwd, encoding: 'utf8' });
  if (r.status !== 0) throw new Error(`git ${args.join(' ')}: ${r.stderr}`);
  return r.stdout.trim();
}

// A clone whose remote.origin.fetch maps only one branch (`git clone --single-branch`): origin/<other> does not exist.
function singleBranch(dir, only) {
  git(dir, 'config', 'remote.origin.fetch', `+refs/heads/${only}:refs/remotes/origin/${only}`);
  for (const ref of git(dir, 'for-each-ref', '--format=%(refname)', 'refs/remotes/origin/').split('\n').filter(Boolean)) {
    // origin/HEAD stays, as in a real single-branch clone; --no-deref: never delete what a symbolic ref points at.
    if (ref !== `refs/remotes/origin/${only}` && ref !== 'refs/remotes/origin/HEAD') git(dir, 'update-ref', '--no-deref', '-d', ref);
  }
}

// A repository with bin/pr, a bare origin and a branch fix/x one commit ahead. It also carries a bin/review that only
// logs, standing for the old local Codex review: bin/pr must never call it.
function prRepo(baseBranch = 'main', extraBranch = null) {
  const origin = mkdtempSync(join(tmpdir(), 'ps-origin-'));
  git(origin, 'init', '-q', '--bare', '-b', baseBranch);
  const dir = mkdtempSync(join(tmpdir(), 'ps-pr-'));
  git(dir, 'init', '-q', '-b', baseBranch);
  git(dir, 'config', 'user.email', 't@t');
  git(dir, 'config', 'user.name', 't');
  mkdirSync(join(dir, 'bin', 'lib'), { recursive: true });
  writeFileSync(join(dir, 'bin', 'pr'), readFileSync(PR_SCRIPT));
  writeFileSync(join(dir, 'bin', 'lib', 'base-branch.mjs'), readFileSync(BASE_SCRIPT));
  writeFileSync(join(dir, 'bin', 'review'), '#!/bin/sh\necho "$*" >> "$FAKE_REVIEW_LOG"\nexit 0\n');
  chmodSync(join(dir, 'bin', 'pr'), 0o755);
  chmodSync(join(dir, 'bin', 'review'), 0o755);
  writeFileSync(join(dir, 'a.txt'), 'one\n');
  git(dir, 'add', '.');
  git(dir, 'commit', '-qm', 'base');
  git(dir, 'remote', 'add', 'origin', origin);
  git(dir, 'push', '-q', 'origin', baseBranch);
  if (extraBranch) git(dir, 'push', '-q', 'origin', `${baseBranch}:refs/heads/${extraBranch}`);
  git(dir, 'fetch', '-q', 'origin');
  git(dir, 'switch', '-qc', 'fix/x');
  writeFileSync(join(dir, 'a.txt'), 'one\ntwo\n');
  git(dir, 'commit', '-qam', 'change');
  return { dir, origin };
}

// Fake gh and fake codex on PATH: both log every call. `gh pr list` answers FAKE_OPEN_PR (empty = no open PR),
// `gh pr create` answers PR #8, `gh pr view` succeeds.
function fakeGh() {
  const bin = mkdtempSync(join(tmpdir(), 'ps-gh-'));
  writeFileSync(join(bin, 'codex'), `#!/bin/sh\necho "$*" >> "${bin}/codex.log"\nexit 0\n`);
  chmodSync(join(bin, 'codex'), 0o755);
  writeFileSync(join(bin, 'gh'), `#!/bin/sh
echo "$*" >> "${bin}/log"
case "$1 $2" in
  "pr list") printf '%s\\n' "$FAKE_OPEN_PR" ;;
  "pr create")
    while [ $# -gt 0 ]; do [ "$1" = "--body-file" ] && cp "$2" "${bin}/body"; shift; done
    echo "https://github.com/o/r/pull/8" ;;
  "pr view") case "$*" in *body*) printf '%s\\n' "$FAKE_PR_BODY" ;; *state*) echo "OPEN" ;; *) echo "https://github.com/o/r/pull/1" ;; esac ;;
  "api repos/"*check-runs*)
    # The check runs of one commit, as gh prints them with --jq '.check_runs[] | [.name,.status,.conclusion] | @tsv'.
    # FAKE_CHECKS: one answer per call, the last one repeats. Presets: p = all three jobs succeeded, w = all three
    # running, f = Python tests failed, n = nothing registered yet. Otherwise an answer lists the jobs as
    # node=<state>,python=<state>,gitleaks=<state> (an absent job is not registered); state is a conclusion
    # (success, failure, cancelled, skipped, neutral, timed_out) or running.
    n=$(cat "${bin}/checks.n" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "${bin}/checks.n"
    answer=$(echo "\${FAKE_CHECKS:-p}" | awk -v n="$n" '{print $(n > NF ? NF : n)}')
    case "$answer" in
      p) answer="node=success,python=success,gitleaks=success" ;;
      w) answer="node=running,python=running,gitleaks=running" ;;
      f) answer="node=success,python=failure,gitleaks=success" ;;
      n) answer="" ;;
    esac
    for pair in $(echo "$answer" | tr ',' ' '); do
      case "\${pair%%=*}" in node) name="Build check and Node tests" ;; python) name="Python tests" ;; *) name="gitleaks" ;; esac
      state="\${pair#*=}"
      if [ "$state" = running ]; then printf '%s\\tin_progress\\t\\n' "$name"; else printf '%s\\tcompleted\\t%s\\n' "$name" "$state"; fi
    done ;;
esac
exit 0
`);
  chmodSync(join(bin, 'gh'), 0o755);
  return bin;
}

function prEnv(gh, extra = {}) {
  return { ...process.env, PATH: `${gh}:${process.env.PATH}`, BASE_BRANCH: '', FAKE_REVIEW_LOG: join(gh, 'review.log'), ...extra };
}

// Runs bin/pr in the repository, then removes the repository, its origin and the fake gh. `inspect(dir)` reads the
// repository before it goes.
function runPr(repo, env = {}, args = [], inspect = () => ({})) {
  const { dir, origin } = repo;
  const gh = fakeGh();
  const r = spawnSync('bash', ['bin/pr', ...args], { cwd: dir, encoding: 'utf8', env: prEnv(gh, env) });
  const read = (f) => (existsSync(join(gh, f)) ? readFileSync(join(gh, f), 'utf8') : '');
  const out = { ...r, log: read('log'), body: read('body'), review: read('review.log'), codex: read('codex.log'), ...inspect(dir, origin) };
  for (const d of [dir, origin, gh]) rmSync(d, { recursive: true, force: true });
  return out;
}

// bin/pr counts its deadlines with Bash SECONDS, whole seconds, so a deadline of N s really expires after N-1 to N s.
// Tests where the wait must succeed use CHECKS_PATIENT: a deadline far beyond the longest simulated sequence (a few
// polls, 1 s apart), so a slow or loaded machine cannot expire it. Tests where the wait must give up use
// CHECKS_EXPIRE: they only assert that it gives up (a slower machine gives up no later), except for the check that it
// read more than once, which 3 s leaves room for even if the first read stalls for a second.
const CHECKS_PATIENT = { CHECKS_POLL_SECONDS: '1', CHECKS_TIMEOUT_SECONDS: '120', CHECKS_REGISTER_SECONDS: '120' };
const CHECKS_EXPIRE = { CHECKS_POLL_SECONDS: '1', CHECKS_TIMEOUT_SECONDS: '3', CHECKS_REGISTER_SECONDS: '3' };

// ---- No local review, no merge ----

test('bin/pr pushes HEAD, opens the pull request ready for review, waits for CI and stops without merging', () => {
  const repo = prRepo();
  const head = git(repo.dir, 'rev-parse', 'HEAD');
  const r = runPr(repo, { FAKE_OPEN_PR: '', ...CHECKS_PATIENT }, [], (dir, origin) => ({ pushed: git(origin, 'rev-parse', 'refs/heads/fix/x') }));
  assert.doesNotMatch(r.log, /^pr merge/m, 'bin/pr never merges');
  assert.equal(r.status, 0, r.stderr + r.stdout);
  assert.equal(r.pushed, head, 'the branch on origin is the local HEAD');
  assert.match(r.log, /^pr create --base main --head fix\/x --title change --body-file /m, r.log);
  assert.doesNotMatch(r.log, /--draft/, 'opened ready for review: OpenCodeReview skips drafts');
  assert.match(r.log, new RegExp(`^api repos/\\{owner\\}/\\{repo\\}/commits/${head}/check-runs`, 'm'), 'the check runs of the pushed commit are read:\n' + r.log);
  assert.doesNotMatch(r.log, /^pr merge/m, 'bin/pr never merges');
  assert.doesNotMatch(r.log, /-X DELETE|git\/refs\/heads/, 'the remote branch stays for the review');
  assert.match(r.stderr, /Not merged/, r.stderr);
  assert.match(r.stdout, /https:\/\/github\.com\/o\/r\/pull\/\d+/, 'prints the pull request URL');
});

test('bin/pr runs no local review: neither bin/review nor the Codex CLI is called', () => {
  for (const open of ['', '7']) {
    const r = runPr(prRepo(), { FAKE_OPEN_PR: open, FAKE_PR_BODY: 'x', ...CHECKS_PATIENT });
    assert.equal(r.review, '', `open=${open}: bin/review was not called`);
    assert.equal(r.codex, '', `open=${open}: codex was not called`);
    assert.equal(r.status, 0, r.stderr + r.stdout);
  }
});

test('bin/pr names no review step and no merge command', () => {
  const pr = readFileSync(PR_SCRIPT, 'utf8');
  assert.doesNotMatch(pr, /gh pr merge/);
  assert.doesNotMatch(pr, /bin\/review|codex|--skip-review|local-review --summary|splice-summary/i);
});

test('bin/pr refuses an option instead of taking it as the title (the old --skip-review included)', () => {
  const r = runPr(prRepo(), { FAKE_OPEN_PR: '' }, ['--skip-review'], (dir, origin) => ({
    remote: spawnSync('git', ['rev-parse', '--verify', '-q', 'refs/heads/fix/x'], { cwd: origin, encoding: 'utf8' }).stdout.trim(),
  }));
  assert.notEqual(r.status, 0, r.stdout);
  assert.match(r.stderr, /--skip-review/);
  assert.equal(r.remote, '', 'nothing was pushed');
  assert.doesNotMatch(r.log, /^pr create/m);
});

test('bin/pr reuses the OPEN pull request of the branch, never an old merged one with the same name, and leaves its body alone', () => {
  const r = runPr(prRepo(), { FAKE_OPEN_PR: '7', FAKE_PR_BODY: 'Closes #35', ...CHECKS_PATIENT });
  assert.equal(r.status, 0, r.stderr + r.stdout);
  assert.match(r.log, /pr list --head fix\/x --base main --state open/, r.log);
  assert.doesNotMatch(r.log, /^pr create/m);
  assert.doesNotMatch(r.log, /^pr edit/m, 'the description written by hand stays');
  assert.match(r.stderr, /PR #7/);
});

test('bin/pr lists the commits in the body of a new pull request', () => {
  const r = runPr(prRepo(), { FAKE_OPEN_PR: '', ...CHECKS_PATIENT });
  assert.equal(r.status, 0, r.stderr + r.stdout);
  assert.doesNotMatch(r.log, /--fill/);
  assert.match(r.body, /^- change$/m, 'the commit subjects are listed');
  assert.doesNotMatch(r.body, /local-review|Local Codex review/);
});

// ---- Base branch ----

test('bin/pr reads the base branch from origin', () => {
  const r = runPr(prRepo('trunk'), { FAKE_OPEN_PR: '', ...CHECKS_PATIENT });
  assert.equal(r.status, 0, r.stderr + r.stdout);
  assert.match(r.log, /pr list --head fix\/x --base trunk --state open/, r.log);
  assert.match(r.log, /pr create --base trunk /, r.log);
});

test('bin/pr: BASE_BRANCH overrides the base branch', () => {
  const r = runPr(prRepo('main', 'develop'), { FAKE_OPEN_PR: '', BASE_BRANCH: 'develop', ...CHECKS_PATIENT });
  assert.equal(r.status, 0, r.stderr + r.stdout);
  assert.match(r.log, /pr list --head fix\/x --base develop --state open/, r.log);
});

test('bin/pr: BASE_BRANCH is fetched into origin/<base> in a single-branch clone, so the body lists the right commits', () => {
  const repo = prRepo('main', 'release');
  singleBranch(repo.dir, 'main');
  const r = runPr(repo, { FAKE_OPEN_PR: '', BASE_BRANCH: 'release', ...CHECKS_PATIENT }, [], (dir) => ({
    release: git(dir, 'rev-parse', 'origin/release'), main: git(dir, 'rev-parse', 'origin/main'),
  }));
  assert.equal(r.status, 0, r.stderr + r.stdout);
  assert.equal(r.release, r.main);
  assert.match(r.body, /^- change$/m, 'the commit list against origin/release');
});

// Since git 2.48 a plain `git fetch` also creates refs/remotes/origin/HEAD (a symbolic ref to origin/<default>), as a clone
// does. `git update-ref -d` follows a symbolic ref and deletes its target, so the helper must not do that.
test('singleBranch keeps origin/<only> when origin/HEAD exists, whatever the git version, and drops the other branches', () => {
  const { dir, origin } = prRepo('main', 'release');
  git(dir, 'symbolic-ref', 'refs/remotes/origin/HEAD', 'refs/remotes/origin/main');
  singleBranch(dir, 'main');
  const refs = git(dir, 'for-each-ref', '--format=%(refname)', 'refs/remotes/origin/').split('\n');
  assert.ok(refs.includes('refs/remotes/origin/main'), refs.join(','));
  assert.ok(!refs.includes('refs/remotes/origin/release'), refs.join(','));
  assert.equal(git(dir, 'rev-parse', 'origin/main'), git(dir, 'rev-parse', 'main'));
  for (const d of [dir, origin]) rmSync(d, { recursive: true, force: true });
});

test('bin/pr refuses to run on the base branch itself', () => {
  const repo = prRepo('trunk');
  git(repo.dir, 'switch', '-q', 'trunk');
  const r = runPr(repo);
  assert.notEqual(r.status, 0);
  assert.match(r.stderr, /Create a branch/);
});

test('bin/pr names no person and hard-codes no base branch', () => {
  const text = readFileSync(PR_SCRIPT, 'utf8');
  assert.doesNotMatch(text, /Bruno/);
  assert.doesNotMatch(text, /origin\/main|--base main|"main"|'main'.*git fetch/);
});

// ---- bin/pr waits for the CI jobs of the pushed commit ----

test('bin/pr does not report success while a check fails, and says so', () => {
  const r = runPr(prRepo(), { FAKE_OPEN_PR: '7', FAKE_CHECKS: 'f', ...CHECKS_PATIENT });
  assert.notEqual(r.status, 0, r.stdout);
  assert.match(r.stderr, /checks failed/i, r.stderr);
  assert.doesNotMatch(r.log, /^pr merge/m);
});

test('bin/pr waits while checks are pending and reports success once they pass', () => {
  const r = runPr(prRepo(), { FAKE_OPEN_PR: '7', FAKE_CHECKS: 'w w p', ...CHECKS_PATIENT });
  assert.equal(r.status, 0, r.stderr + r.stdout);
  assert.equal(r.log.match(/check-runs/g).length, 3, r.log);
  assert.match(r.stderr, /Checks of PR #7 passed/);
  assert.doesNotMatch(r.log, /^pr merge/m);
});

test('bin/pr gives up while checks are still pending when the timeout runs out', () => {
  const r = runPr(prRepo(), { FAKE_OPEN_PR: '7', FAKE_CHECKS: 'w', ...CHECKS_EXPIRE });
  assert.notEqual(r.status, 0, r.stdout);
  assert.match(r.stderr, /still pending/i, r.stderr);
});

test('bin/pr waits for the checks to be registered right after the push, and fails when none ever appear', () => {
  const late = runPr(prRepo(), { FAKE_OPEN_PR: '7', FAKE_CHECKS: 'n n p', ...CHECKS_PATIENT });
  assert.equal(late.status, 0, late.stderr + late.stdout);
  const never = runPr(prRepo(), { FAKE_OPEN_PR: '7', FAKE_CHECKS: 'n', ...CHECKS_EXPIRE });
  assert.notEqual(never.status, 0, never.stdout);
  assert.match(never.stderr, /no checks/i, never.stderr);
});

test('bin/pr: a check that fails after being pending fails the run too', () => {
  const r = runPr(prRepo(), { FAKE_OPEN_PR: '7', FAKE_CHECKS: 'w f', ...CHECKS_PATIENT });
  assert.notEqual(r.status, 0, r.stdout);
});

// gh 2.101 `pr checks` exits 0 for cancelled, skipped and neutral checks and when only some jobs registered, so the
// wait reads the check runs of the pushed commit and wants each job of ci.yml to be a success.
for (const state of ['cancelled', 'skipped', 'neutral', 'timed_out', 'failure']) {
  test(`bin/pr fails when a CI job is ${state}, and names it`, () => {
    for (const checks of [`node=${state},python=success,gitleaks=success`, `node=success,python=success,gitleaks=${state}`, `node=${state}`]) {
      const r = runPr(prRepo(), { FAKE_OPEN_PR: '7', FAKE_CHECKS: checks, ...CHECKS_PATIENT });
      assert.notEqual(r.status, 0, `${checks}: ${r.stdout}`);
      assert.match(r.stderr, /checks failed/i, r.stderr);
      assert.match(r.stderr, new RegExp(state), r.stderr);
    }
  });
}

test('bin/pr does not report success when only some of the CI jobs registered: it waits, then times out naming the missing ones', () => {
  const r = runPr(prRepo(), { FAKE_OPEN_PR: '7', FAKE_CHECKS: 'node=success', ...CHECKS_EXPIRE });
  assert.notEqual(r.status, 0, r.stdout);
  assert.ok(r.log.match(/check-runs/g).length > 1, 'it kept waiting for the other jobs:\n' + r.log);
  assert.match(r.stderr, /Python tests/, r.stderr);
  assert.match(r.stderr, /gitleaks/, r.stderr);
  assert.doesNotMatch(r.stderr, /Build check and Node tests/, 'the job that succeeded is not reported missing');
});

test('bin/pr reports success once the jobs that were missing register and succeed', () => {
  const r = runPr(prRepo(), { FAKE_OPEN_PR: '7', FAKE_CHECKS: 'node=success node=success,python=running node=success,python=success,gitleaks=success', ...CHECKS_PATIENT });
  assert.equal(r.status, 0, r.stderr + r.stdout);
  assert.match(r.stderr, /Checks of PR #7 passed/);
});

test('bin/pr fails while a job is still running past the deadline, even when the others succeeded', () => {
  const r = runPr(prRepo(), { FAKE_OPEN_PR: '7', FAKE_CHECKS: 'node=success,python=running,gitleaks=success', ...CHECKS_EXPIRE });
  assert.notEqual(r.status, 0, r.stdout);
  assert.match(r.stderr, /still pending/i, r.stderr);
  assert.match(r.stderr, /Python tests/, r.stderr);
});

// ---- Review rules in the docs ----

test('docs: only a confirmed P0/P1 blocks, and the loop stops on novelty and on a repeated area', () => {
  const read = (p) => readFileSync(new URL(`../../${p}`, import.meta.url), 'utf8');
  for (const p of ['AGENTS.md', 'CONTRIBUTING.md', 'docs/DESKTOP-DEV.md', 'bin/pr']) {
    assert.doesNotMatch(read(p), /P0, P1 or P2|P0, P1 and P2/, p);
  }
  const agents = read('AGENTS.md');
  assert.match(agents, /harm sentence/);
  assert.match(agents, /nothing NEW/);
  assert.match(agents, /two consecutive rounds/);
  assert.doesNotMatch(agents, /third time|until the review reports none/);
  assert.match(agents, /newly reachable/);
});

const REVIEW_DOCS = ['AGENTS.md', 'README.md', 'CONTRIBUTING.md', 'CONTEXT.md', 'docs/DESKTOP-DEV.md', 'docs/REGRESSION-TESTS.md', 'REVIEW.md',
  'package.json', '.github/workflows/ci.yml', 'bin/pr'];

test('docs: no contributor doc points at the removed local Codex review or at bin/pr merging', () => {
  const read = (p) => readFileSync(new URL(`../../${p}`, import.meta.url), 'utf8');
  for (const p of REVIEW_DOCS) {
    const text = read(p).replace(/\s+/g, ' ');
    assert.doesNotMatch(text, /bin\/review|local-review|review-prompt\.md|review-schema\.json|--skip-review|CODEX_TIMEOUT_SECONDS|Codex review/, p);
    assert.doesNotMatch(text, /bin\/pr (pushes, opens the pull request and merges|merges)/, p);
  }
});

test('docs: REVIEW.md tells OpenCodeReview the severities and the harms of this repository', () => {
  const review = readFileSync(new URL('../../REVIEW.md', import.meta.url), 'utf8');
  for (const level of ['**high**', '**medium**', '**low**']) assert.ok(review.includes(level), level);
  for (const harm of ['desktop/plugin.js', 'temperature', 'host.composer', 'never `low`']) assert.ok(review.includes(harm), harm);
});

test('docs: AGENTS.md sends the review to the two code-review axes and OpenCodeReview, and the merge to the maintainer', () => {
  const agents = readFileSync(new URL('../../AGENTS.md', import.meta.url), 'utf8').replace(/\s+/g, ' ');
  assert.match(agents, /\[REVIEW\.md\]\(REVIEW\.md\)/);
  assert.match(agents, /`mattpocock:code-review`/);
  assert.match(agents, /Open PRs ready for review, not as drafts/);
  assert.match(agents, /It never merges/);
  assert.match(agents, /gh pr merge <n> --squash --match-head-commit <reviewed-sha>/);
  assert.doesNotMatch(agents, /pr-review-autopilot|hermes-loop|hermes-review/);
});
