# Review rules

OpenCodeReview reviews every pull request of Prompt Studio, and every review reads this file from the pull request's base commit. [AGENTS.md](AGENTS.md) holds the project rules; this file says which breaks of those rules to report and which findings to leave out. CI already runs `node scripts/build.mjs --check` (the generated `desktop/plugin.js` and `desktop/studio-core.mjs` match `desktop/src/`), the Node tests, the Python tests and gitleaks over the pull request's commits, so do not report what those checks catch.

## Privacy and the user's text

Report, as the highest severity, a change that:

- lets an API key, token or provider credential reach a log, an HTTP response, the browser or the repository, or lets provider error text or the session transcript reach an HTTP response or the browser (`docs/CONTRACT.md` allows only server-side exception logs);
- reads more of the session than `docs/CONTRACT.md` (`POST /context`) allows (the last eight active user and assistant turns plus the compaction summary, with tool output and reasoning left out and secrets masked), reads it in a new session, with the AI off or with that Settings option off, or puts the session summary into the final prompt;
- serves one session's or profile's data to another;
- sends a message on the user's behalf, other than through **Send now**;
- loses or overwrites the user's draft: the Studio must return it untouched when it closes without generating;
- lets pasted text close its tags or be read as instructions instead of data;
- stores secrets, declares environment variables, edits `config.yaml` directly, or makes `install.sh` change configuration other than through `hermes plugins enable` and `hermes config set`.

## Plugin contract

- The plugin sends no sampling parameters (`temperature`, `top_p`) to the model (`docs/adr/0001-no-sampling-parameters.md`). Report any.
- The Desktop half imports only `@hermes/plugin-sdk`, `react` and `react/jsx-runtime`, reads and writes the message field only through `host.composer` (`docs/adr/0003-host-composer-only.md`), and reads no internal stores and changes nothing in the app's DOM. Report a break of that.
- Report a change to `dashboard/` that breaks a route, field or error code `desktop/` relies on, or that contradicts `docs/CONTRACT.md`.
- Report an edit to the installed Hermes code, an official Hermes skill or plugin, or code that updates the plugin by itself.
- Report a model call that no longer goes through Hermes' auxiliary client and the `prompt_studio` task.

## Prompts

- The baseline prompt must come out with the AI off, slow or unavailable: the Desktop waits for the AI only up to the deadlines in `docs/CONTRACT.md`, then uses the baseline. Report a change that removes that fallback or waits longer.
- Each rule line of an engine comes from the vendor's documentation, with its quote in `docs/PROMPT-DOCS-REVIEW.md`. Report a new or changed rule line without one.
- Report a changed prompt snapshot (`tests/desktop/fixtures/prompt-snapshots/`) that the pull request does not explain.

## Tests

Report a finding when the diff:

- adds a test whose assertions all still hold if the feature under test is deleted;
- compares jsdom nodes with `assert.equal` or `deepEqual` (a failing diff of DOM nodes once used over 8 GB of RAM); `assert.ok(a === b)` is the safe form;
- asserts only that a mock was called, when the observable result could be asserted instead;
- makes a real model or network call.

Do not report a missing test unless you can name the regression it would catch.

## Leave out

- Style and formatting, import order and naming preferences that match the surrounding code.
- Findings about the generated bundles' contents, `package-lock.json`, the doc snapshots or the images.
- Guards for states that types, schemas or callers already rule out.
- A defect with no concrete trigger. When the trigger comes from outside this repository (Hermes, a provider, the installed Desktop), name it; when you cannot show one, ask a question instead.
- A problem already raised on this pull request, again on lines it did not change.

## Severity

These meanings narrow the ones in your review instructions. Report every defect you can prove, at any severity, and keep `high` for real harm.

- **high**: an ordinary path leads to real harm. Name the trigger in the detail: who does what, with which input or state, and what then goes wrong.
  - Ordinary means a supported flow with a realistic trigger, even if it is not daily: a user opens the Studio over a draft, answers or skips steps, switches target or language, runs with the AI on, off or failing, sends or places the prompt; Hermes updates under an installed plugin; `install.sh` runs on a home or a profile.
  - Real harm here is everything under "Privacy and the user's text" above, plus:
    - the plugin no longer loads, or the Studio cannot open, produce a prompt or place it in the composer, for every user of a supported Hermes;
    - a prompt sent or placed with content the user did not choose;
    - sampling parameters sent to the model;
    - a broken contract between `dashboard/` and `desktop/`.
- **medium**: a real defect that is not `high`: its path is uncommon but plausible, or its harm is small, visible and recoverable.
- **low**: a defect that needs something unusual to happen:
  - two keys, requests or timers in one exact order, when no ordinary path above produces that order;
  - an input, a Hermes answer or a stored state the repository shows no sign of producing;
  - an error or timeout in a dependency, when the code fails closed or the next open repairs it;
  - harm that is cosmetic, heals itself, or stays in logs and diagnostics.

Privacy, credentials and the user's draft are never `low`: rate them by their path to harm.

Between `high` and `medium`, pick `medium` and say in the detail what would make it `high`. Do not pick `low` while a plausible path to the harm listed above remains.

## Each finding

- Say who hits the trigger, the observable harm and how often the trigger happens in supported use; write "unknown" when you cannot tell. A reproduction proves the path, not the frequency.
- Say whether the finding is new in this pull request, repeated from an earlier review of it, or already present on the base, and name the mechanism it belongs to, not just the file.
- Propose the smallest fix inside the pull request's scope; name a sibling file only when it breaks the same contract.
- List changed files you could not review apart from the findings.
- Your severity is advisory: the maintainer triages the findings published inline and all questions, and decides when to stop.
