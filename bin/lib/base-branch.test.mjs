// Tests of bin/lib/base-branch.mjs, the base branch of bin/pr, against temporary git repositories with no network.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, writeFileSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

const SCRIPT = fileURLToPath(new URL('./base-branch.mjs', import.meta.url));

function git(cwd, ...args) {
  const r = spawnSync('git', args, { cwd, encoding: 'utf8' });
  if (r.status !== 0) throw new Error(`git ${args.join(' ')}: ${r.stderr}`);
  return r.stdout.trim();
}

// A repository on <baseBranch> with one commit and, with withOrigin, a bare origin it was pushed to.
function makeRepo(baseBranch = 'main', withOrigin = false) {
  const dir = mkdtempSync(join(tmpdir(), 'ps-base-'));
  git(dir, 'init', '-q', '-b', baseBranch);
  git(dir, 'config', 'user.email', 't@t');
  git(dir, 'config', 'user.name', 't');
  writeFileSync(join(dir, 'a.txt'), 'one\n');
  git(dir, 'add', '.');
  git(dir, 'commit', '-qm', 'base');
  if (withOrigin) {
    const origin = mkdtempSync(join(tmpdir(), 'ps-base-origin-'));
    git(origin, 'init', '-q', '--bare', '-b', baseBranch);
    git(dir, 'remote', 'add', 'origin', origin);
    git(dir, 'push', '-q', 'origin', baseBranch);
  }
  return dir;
}

const printBase = (repo, env = {}, args = ['--print-base']) =>
  spawnSync(process.execPath, [SCRIPT, ...args], { cwd: repo, encoding: 'utf8', env: { ...process.env, BASE_BRANCH: '', ...env } });

test('--print-base: BASE_BRANCH wins, then the default branch of origin, then main', () => {
  const trunk = makeRepo('trunk', true);
  assert.equal(printBase(trunk).stdout.trim(), 'trunk', 'read from origin, not assumed');
  assert.equal(printBase(trunk, { BASE_BRANCH: 'develop' }).stdout.trim(), 'develop');
  assert.equal(printBase(makeRepo()).stdout.trim(), 'main', 'no origin: fallback');
});

test('--print-base: a default branch changed on origin wins over the stale cached origin/HEAD; offline, the cache serves', () => {
  const repo = makeRepo('main', true);
  const origin = git(repo, 'remote', 'get-url', 'origin');
  git(repo, 'fetch', '-q', 'origin');
  git(repo, 'remote', 'set-head', 'origin', 'main');
  git(repo, 'push', '-q', 'origin', 'main:refs/heads/trunk');
  git(origin, 'symbolic-ref', 'HEAD', 'refs/heads/trunk');
  assert.equal(git(repo, 'symbolic-ref', '--short', 'refs/remotes/origin/HEAD'), 'origin/main', 'precondition: stale cache');
  assert.equal(printBase(repo).stdout.trim(), 'trunk', 'the current default of origin, not the cached one');
  git(repo, 'remote', 'set-url', 'origin', join(origin, 'gone'));
  assert.equal(printBase(repo).stdout.trim(), 'main', 'origin unreachable: the cached origin/HEAD');
});

test('resolveBaseBranch: a query to origin that times out still falls back to the cached origin/HEAD', () => {
  const repo = makeRepo('main', true);
  git(repo, 'push', '-q', 'origin', 'main:refs/heads/trunk');
  git(repo, 'fetch', '-q', 'origin');
  git(repo, 'remote', 'set-head', 'origin', 'trunk');
  // An origin that never answers: the ext transport runs a command that only sleeps.
  git(repo, 'config', 'protocol.ext.allow', 'always');
  git(repo, 'remote', 'set-url', 'origin', 'ext::sh -c sleep% 40');
  const module = new URL('./base-branch.mjs', import.meta.url).href;
  const started = Date.now();
  const r = spawnSync(process.execPath, ['--input-type=module', '-e',
    `import { resolveBaseBranch } from ${JSON.stringify(module)}; console.log(resolveBaseBranch({}, { remoteTimeoutMs: 300 }))`],
  { cwd: repo, encoding: 'utf8' });
  assert.equal(r.status, 0, r.stderr);
  assert.equal(r.stdout.trim(), 'trunk', 'the cached origin/HEAD, not the main fallback');
  assert.ok(Date.now() - started < 4000, 'the query to origin was cut at its timeout');
});

test('base-branch.mjs refuses any other use, so a typo never prints a wrong base', () => {
  const repo = makeRepo();
  for (const args of [[], ['--base'], ['--print-base', 'x']]) {
    const r = printBase(repo, {}, args);
    assert.equal(r.status, 2, JSON.stringify(args));
    assert.equal(r.stdout, '', JSON.stringify(args));
  }
  rmSync(repo, { recursive: true, force: true });
});

test('base-branch.mjs names no person and calls no review tool', () => {
  const text = readFileSync(SCRIPT, 'utf8');
  assert.doesNotMatch(text, /Bruno|codex/i);
});
