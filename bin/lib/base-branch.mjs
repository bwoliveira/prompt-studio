#!/usr/bin/env node
// The base branch of bin/pr: `node bin/lib/base-branch.mjs --print-base` prints it.
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

function sh(cmd, args, opts = {}) {
  const r = spawnSync(cmd, args, { encoding: 'utf8', ...opts });
  if (r.error) throw r.error;
  return r;
}

// The branch pull requests go into: BASE_BRANCH, else the current default branch of origin, else main. origin is
// asked first: the cached origin/HEAD is not refreshed by a fetch and stays on the old branch after the repository
// changes its default (main -> trunk), so it only serves when origin cannot be reached.
export function resolveBaseBranch(env = process.env, { remoteTimeoutMs = 20000 } = {}) {
  if (env.BASE_BRANCH && env.BASE_BRANCH.trim()) return env.BASE_BRANCH.trim();
  // Each lookup fails on its own: a query to origin that errors or times out still leaves the cached origin/HEAD.
  const attempt = (lookup) => { try { return lookup(); } catch { return null; } };
  const current = attempt(() => {
    const ls = sh('git', ['ls-remote', '--symref', 'origin', 'HEAD'], { timeout: remoteTimeoutMs });
    const m = ls.status === 0 && /^ref: refs\/heads\/(\S+)\s+HEAD$/m.exec(ls.stdout);
    return m ? m[1] : null;
  });
  if (current) return current;
  const cached = attempt(() => {
    const sym = sh('git', ['symbolic-ref', '--quiet', '--short', 'refs/remotes/origin/HEAD']);
    const ref = sym.stdout.trim();
    return sym.status === 0 && ref.startsWith('origin/') ? ref.slice('origin/'.length) : null;
  });
  return cached || 'main';
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  const args = process.argv.slice(2);
  if (args.length !== 1 || args[0] !== '--print-base') {
    console.error('Usage: node bin/lib/base-branch.mjs --print-base');
    process.exitCode = 2;
  } else {
    console.log(resolveBaseBranch());
  }
}
