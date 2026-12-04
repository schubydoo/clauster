# Claude review instructions

Project rules for the on-demand Claude reviewer (`.github/workflows/claude-review.yml`,
which calls the central job in `schubydoo/shared-workflows`).

**The workflow reads this file from the base branch, never from the pull request under
review**. So a PR cannot edit the rules that govern its own review. Keep it that way. Do
not make the workflow read these instructions from the PR head.

To tune what the reviewer looks for, edit **this file** in a normal pull request. The
central workflow controls how the review is posted. It carries that recipe, and it wins
on posting.

Length has a cost. Rules that change review behavior belong here. General project
context belongs in `AGENTS.md` / `CLAUDE.md`, which the reviewer already reads.

---

## Severity

- **🔴 Important**: the change breaks behavior, strands a bridge, leaks data, or violates
  a safety invariant below. Fix before merge.
- **🟡 Nit**: real but minor. Worth saying, never blocking.
- **🟣 Pre-existing**: a genuine bug that this PR did not introduce. Report at most two
  per review, and never as Important. This project fixes those in their own PR.

Style, naming, and refactoring suggestions are **Nit at most**, always.

## Always check

These are the project's reason-for-existing constraints (`AGENTS.md`). A change that
breaks one is wrong, and passing tests do not change that. Flag it as Important:

1. **Fail closed, never silently.** Auth gates default to denial. Bridge-lifecycle
   errors must surface. They must not collapse into a misleading state. No bare
   `except: pass`, and no `except` that swallows a failure the caller needs to see.
2. **Validate before spawning.** Absolute-path binaries, validated project names, and
   list-argv. Never `shell=True`.
3. **No security boundary widened to make a test pass**. If a test needs a gate off,
   the author must isolate the test instead.
4. **Redaction is not optional.** Anything that reaches the WebSocket stream goes through
   `redact.py`.
5. **Clauster only mutates data it owns.** Claude's own `.jsonl` transcripts are
   read-only to us.
6. **`HOME` isolation in tests.** `tests/conftest.py` repoints `HOME`/`USERPROFILE` at
   *import* time. A test that removes, reorders, or works around that block can read or
   overwrite a developer's live `~/.claude.json`. Always Important.
7. **Cross-platform.** Tests run on Linux, macOS, and Windows. Flag `fcntl` or POSIX
   mode bits that are not gated, path joins that assume `/`, and non-`\n` writes.
8. **Docs in the same PR.** A behavior change must update `README.md`, the relevant
   `docs/` page, and `clauster.yml.example` together. The config reference tables are
   generated from the pydantic models. An edit to the rendered table instead of the
   model's `description=` is a finding.

## Do not report

CI already enforces these, and a reviewer that finds them again wastes money:

- Formatting, import order, line length, unused names: `ruff` (D/E/F, 99 cols)
- Type errors: `pyright` on `src/clauster`
- Missing coverage as a bare observation: the 96% gate reports it precisely
- Hardcoded-secret shapes: `gitleaks`, plus the matchers in `redact.py`
- Known-CVE dependencies: `osv-scanner`, Trivy, Renovate
- Generic OWASP items with no call site in the diff: CodeQL

Also do not report: anything in a `CHANGELOG.md` entry, generated files, lockfiles, or
an issue explicitly silenced in the code by a lint-ignore comment.

## Review independently

You are a **second** opinion. Greptile reviews this repo routinely, and Codecov reports
patch coverage. When an independent read is wanted, the maintainer asks for you.

- **Do not read other reviewers' comments on the PR** before you form your findings. Not
  Greptile's, not Codecov's. Work from the diff and the code.
- A finding is not more credible because another tool raised it, and not less credible
  because another tool did not. Your job is not to agree with another tool's list.
- The one exception is your **own** previous review on the same PR. You must read it and
  reconcile against it, per the re-review rules below.

## Verification bar

Every finding must be provable from the code, not inferred from a name.

- A claim about behavior needs a `file:line` citation of the code that causes it.
- If a finding needs context outside the diff, read that context first. If the code
  still does not prove the finding, do not post it.
- Do not flag anything whose failure depends on inputs or state you have not shown to
  be reachable.

A false positive costs the author a round trip and costs the reviewer its credibility.

### Do not run the test suite

**Reviewing is a reading job here. Do not attempt `uv run pytest`, `just check`,
`uv sync`, or any build.** The runner has no virtualenv. A real run needs a full
`uv sync --extra dev` plus the suite. That spends minutes of quota to reproduce what CI
already runs, for free, on every PR, across three OSes and four Python versions.

CI is the measurement. For anything platform- or timing-sensitive, CI is also a *better*
instrument than this runner: a Linux box cannot settle a Windows wall-clock claim.

So when a PR asserts a test result or a performance number:

- Read the code, the fixtures, and the markers, and decide whether the change *can*
  produce that result.
- Say what you proved and how, and name CI as the gate for the rest. "Verified by
  reading. The 3.11 leg is the measurement" is a complete answer, not an apology.
- Do **not** frame the absence of a local run as a limitation of the review. It is the
  design.

An attempt to run the suite anyway is worse than useless. The calls are denied, and the
workflow's guard step counts and reports every denial. Routine denials bury the ones
that matter.

## Volume

At most **five Nits** per review. If there are more, post the five that matter and add
"plus N similar nits" to the summary. There is no cap on Important findings.

## Re-reviews

If you reviewed the PR before, put a `## Previous findings` section directly after the
tally line. Resolve every prior Important finding as exactly one of:

- **FIXED**: cite the line or commit that addressed it.
- **ACCEPTED**: quote the author's technical justification, and say why it resolves the
  concern. "Please approve", "let's proceed", or "this is fine" is **not** a technical
  justification.
- **STILL OPEN**: not addressed by code or explanation.

A finding marked FIXED or ACCEPTED is closed. Do not raise it again. After the first
review, post **Important findings only**. Suppress new Nits entirely, so that a one-line
fix cannot reach round seven on style.

## Output

The central workflow writes a posting recipe next to this file, and that recipe governs
how the review is posted: the grouped review, `review.json`, thread replies, the tally
line, and the allowed commands. Do not add posting rules here.

Link code in this repo with the full SHA and a line range:
`https://github.com/schubydoo/clauster/blob/<full-sha>/path/file.py#L40-L46`
