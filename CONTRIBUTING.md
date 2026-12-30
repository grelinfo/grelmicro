# Contributing to grelmicro

Thank you for your interest in contributing. This document captures
the conventions the project follows so your pull request lands
quickly and cleanly.

grelmicro aims for the same level of polish and documentation
ergonomics as [FastAPI](https://fastapi.tiangolo.com/) and
[Pydantic](https://docs.pydantic.dev/). When in doubt, imitate those
two projects.

## Reporting a bug

Open a bug report at
<https://github.com/grelinfo/grelmicro/issues/new/choose>. Anyone with
a GitHub account can file one. There is no mailing list and no other
channel to learn.

Search the
[existing issues](https://github.com/grelinfo/grelmicro/issues?q=is%3Aissue)
first, so a known problem keeps one thread instead of three.

The bug report form asks for what a fix needs:

- The grelmicro version. Print it with
  `python -c "from importlib.metadata import version; print(version('grelmicro'))"`.
- The Python version and the operating system.
- The backend in use (Memory, Redis, Valkey, Postgres, or SQLite).
- A minimal snippet that reproduces the problem, plus the full
  traceback.
- What you expected to happen instead.

What happens after you file:

- You get a reply within a few days.
- A confirmed bug is labelled `bug` and given a `priority:high`,
  `priority:medium`, or `priority:low` label.
- A report that turns out to be a usage question or a documentation
  gap is relabelled and answered in the same thread.
- Fixes ship in the next patch release, and the issue closes when that
  release publishes.

Every report stays public and searchable in the
[issue archive](https://github.com/grelinfo/grelmicro/issues?q=is%3Aissue),
open and closed alike.

Security issues are the one exception. Report a vulnerability
privately through the
[security policy](https://github.com/grelinfo/grelmicro/security/policy),
never in a public issue.

## Requesting a feature

Open a feature request at the same address,
<https://github.com/grelinfo/grelmicro/issues/new/choose>. Describe the
problem you hit first and the API you would like second. Feature
requests get the same reply window as bug reports. Accepted ones are
labelled `enhancement` and prioritised alongside everything else. See
[Issues and releases](#issues-and-releases) for how those labels drive
a release.

## Quick start

```bash
# Install with all extras for development
uv sync --all-extras

# Install the pre-commit hooks (runs all CI gates on every commit)
uv run pre-commit install

# Run the full gate set on demand
uv run pre-commit run --all-files
```

The pre-commit configuration (`.pre-commit-config.yaml`) is the
single source of truth for what "passes CI": ruff, ty, pytest
(unit and integration), coverage, and file-hygiene hooks.

## Your first contribution

Browse [issues labelled `good first issue`](https://github.com/grelinfo/grelmicro/issues?q=is%3Aopen+is%3Aissue+label%3A%22good+first+issue%22).
They are scoped so a contributor unfamiliar with the codebase can
finish them in one sitting.

A typical first contribution touches three places:

- **Code** in `grelmicro/<module>/...`. Public functions and
  parameters use `Annotated[..., Doc("one-line behavior")]`.
- **Test** in `tests/<module>/test_<thing>.py`. One docstring per
  test, Arrange / Act / Assert comments, name describes the
  scenario and expected outcome.
- **Docs** in `docs/<module>.md` and a runnable example under
  `docs/snippets/<module>/`. The snippet must run on its own.

Example shapes (copy and adapt):

```python
# grelmicro/<module>/<thing>.py
from typing import Annotated
from typing_extensions import Doc


class Counter:
    """Monotonic event counter."""

    def __init__(
        self,
        *,
        initial: Annotated[
            int,
            Doc("Starting value. Must be `>= 0`."),
        ] = 0,
    ) -> None:
        self._value = initial

    @property
    def value(self) -> int:
        """Current counter value."""
        return self._value

    def increment(
        self,
        amount: Annotated[
            int,
            Doc("Increment step. Must be `> 0`."),
        ] = 1,
    ) -> None:
        """Increase the counter by `amount`."""
        self._value += amount
```

```python
# tests/<module>/test_<thing>.py
from grelmicro.<module>.<thing> import Counter


def test_counter_increment_advances_value() -> None:
    """`increment` advances the value by the given amount."""
    # Arrange
    counter = Counter(initial=10)
    # Act
    counter.increment(amount=5)
    # Assert
    assert counter.value == 15
```

A `docs/changelog.md` entry under `## Unreleased` is required.
One short bullet, the PR link at the end. Match the surrounding
entries.

A change that makes a new version stop reading what an old one stored
also adds a row to a "State and rolling deploys" section in that minor's
`docs/migration.md` notes, creating the section if needed: the old and
new keys, what a mix of old and new workers does, and what to do about
it.

If anything is unclear, open the PR as a draft and ask. Reviewing
a partially-correct PR is faster than guessing.

## Branch and commit conventions

- Work on a branch named for the change, e.g. `feat/<name>` or
  `fix/<name>`.
- Every commit and PR title **must** follow the
  [gitmoji](https://gitmoji.dev/) convention. The format is a single
  emoji followed by a short imperative sentence:

  ```
  <emoji> <message>
  ```

  - `emoji`: one emoji from the [gitmoji list](https://gitmoji.dev/)
    that describes what the change does. The emoji replaces the type
    keyword, so there is no `feat:`, `fix:`, or `docs:` and no scope
    in parentheses. Pick the emoji whose meaning fits best.
  - `message`: an imperative sentence in lowercase, kept to one line
    of about 72 characters, with no trailing period. Say what the
    change does for a reader of the log, such as
    `🐛 open tasks after their backends so the first run succeeds`,
    not `🐛 fix bug` or `🐛 update app.py`.

  The [full gitmoji list](https://gitmoji.dev/) is the source of
  truth. The ones that cover most grelmicro commits, with the
  exact code and description from gitmoji.dev:

  | Emoji | `:code:` | Description (from gitmoji.dev) |
  |---|---|---|
  | ✨ | `:sparkles:` | Introduce new features. |
  | 🐛 | `:bug:` | Fix a bug. |
  | 📝 | `:memo:` | Add or update documentation. |
  | ♻️ | `:recycle:` | Refactor code. |
  | ✅ | `:white_check_mark:` | Add, update, or pass tests. |
  | ⚡️ | `:zap:` | Improve performance. |
  | 🔒️ | `:lock:` | Fix security or privacy issues. |
  | 👷 | `:construction_worker:` | Add or update CI build system. |
  | ⬆️ | `:arrow_up:` | Upgrade dependencies. |
  | 🚨 | `:rotating_light:` | Fix compiler / linter warnings. |
  | 🔥 | `:fire:` | Remove code or files. |
  | 🎨 | `:art:` | Improve structure / format of the code. |

  Sample titles in the current style (emoji, then an imperative
  sentence, no type keyword or scope):

  - `✨ add DuplicateFilter for noisy repeated log records`
  - `🔒 grant security-events write to the workflow lint job`
  - `👷 add attestations and wheel verification to the release`
  - `📝 update the changelog for the next release`
  - `♻️ bind the algorithm to the strategy once at construction`
  - `⬆️ bump pydantic-settings from 2.14.1 to 2.14.2`

- The PR number is appended automatically on squash merge
  (`... (#123)`), so you do not write it in the title yourself.
- Keep each commit atomic: one logical change that builds and passes
  the tests on its own.
  - A fix and the test that proves it go in the same commit.
  - A refactor, a formatting pass and a behavior change go in separate
    commits, so a reviewer can read each one alone.
  - A commit that only makes sense with the next one is two halves of
    one change: make them one commit.
- A PR lands on `main` as one squash commit with the PR title as its
  line, so one PR carries one change. Split unrelated work into
  separate PRs.

### Branches and releases

- `main` is the next release. Every commit on `main` can be released that
  day.
- Work happens on a short branch and merges by one squash PR. Aim for days,
  not weeks. A branch that cannot merge yet stays a draft PR.
- A PR merges only when it is complete: code, tests, docs and its
  `docs/changelog.md` entry. Unfinished work stays off `main`. A large
  feature may land in steps if each step can be released and exports
  nothing unfinished.
- A PR with a `### Breaking` or `### Deprecated` entry merges only while
  the breaking window is open. The maintainer opens the window, at most
  about once a month, and keeps it to a few days before the `0.x.0`
  release.
- Opening the window cuts `release/0.N` from the newest `0.N.y` tag. From
  then on `main` is `0.N+1`, and patches for `0.N` are tagged on
  `release/0.N`.
- While no window is open there is no release branch, and patches are
  tagged on `main`.
- A fix lands on `main` first. Then a PR to `release/0.N` brings it over
  with `git cherry-pick -x`. A fix that applies only to the old line says
  so in its PR.
- Exception: an embargoed security fix is prepared privately. On release
  day it lands on `main` and on `release/0.N`, and is tagged the same day.
- Before the `0.N+1.0` tag, every commit on `release/0.N` is covered on
  `main`: the same code, or a test that proves the same behaviour.
- `release/0.N` is deleted when `0.N` stops getting patches. Only the
  newest release gets fixes, as the [security policy](.github/SECURITY.md)
  says, so that is when `0.N+1.0` is tagged. The tags keep the history.
- The maintainer, or someone he names, merges, one PR at a time.

## Code style

### Type annotations

Mechanical style rules (modern unions, built-in generics,
keyword-only arguments, import layout) are enforced by ruff and
ty: let the tooling fail the hook and fix what it points at.
The rules below are the ones the tooling can't check:

- Annotate **every public parameter** with
  [`typing.Annotated`](https://docs.python.org/3/library/typing.html#typing.Annotated)
  and
  [`typing_extensions.Doc`](https://peps.python.org/pep-0727/).
  Each `Annotated` block reads as a self-contained paragraph of
  documentation.
- Mark deprecated parameters with
  [`typing_extensions.deprecated`](https://peps.python.org/pep-0702/)
  as a second `Annotated` entry so type-checkers and IDEs surface
  the deprecation inline. Keep the runtime warning from
  [Deprecations](#deprecations) alongside it.
- Keep `__init__` bodies thin. Attribute assignment only. Delegate
  validation to a frozen Pydantic config model.

### Comments

Document what a symbol is and why it exists **on the symbol**, the way
FastAPI does, not in a block of `#` comments above it. A reader hovering
the symbol in an IDE, and mkdocstrings, should see the explanation.

- For parameters and fields, use `Annotated[type, Doc("...")]`.
- For a class or function, use its docstring.
- For a module constant or class attribute, use a `Doc(...)` annotation
  on the annotated assignment, or an attribute docstring (a string
  literal directly under the assignment).
- Reserve `#` comments for short notes about non-obvious local logic
  inside a function body. Do not use them to describe a public or
  module-level symbol.

Avoid (an explanatory `#` block describing a constant):

```python
# Advisory-lock namespace for the rate limiter. hashtextextended is
# PG's 64-bit text hash with a configurable seed. A distinct seed
# isolates rate-limiter keys from any other advisory lock.
_RATE_LIMITER_ADVISORY_NAMESPACE = 0x67726C72_72746C6D
```

Prefer (an attribute docstring the symbol carries):

```python
_RATE_LIMITER_ADVISORY_NAMESPACE = 0x67726C72_72746C6D
"""Advisory-lock namespace for the rate limiter.

`hashtextextended` is Postgres's 64-bit text hash with a configurable
seed. A distinct seed isolates rate-limiter keys from any other
advisory lock in the same database.
"""
```

### Pydantic models

- Every configuration class is
  `BaseModel, frozen=True, extra="forbid"`.
- Every field is annotated with `Annotated[type, Doc("...")]`.
- For discriminated unions, include a `kind: Literal["..."]`
  discriminator field and wrap the union with
  `Annotated[A | B, Discriminator("kind")]`. `kind` avoids
  shadowing the Python `type` builtin on every config object.
- Expose the config through a `@property def config(self) -> XConfig`
  on the front-door class.

### Naming

- Full English words. No `algo`, `ctx`, `cfg`. The one exception
  is the underscore-prefixed private module names
  (`_protocol.py`, `_component.py`).
- Public primitives get short, descriptive class names
  (`RateLimiter`, `Lock`, `CircuitBreaker`).
- Vendor- or product-specific names do **not** appear in public
  docstrings or user-facing docs. Industry conventions are OK
  ("token bucket", "sliding window"). Brand names are not.
  Attribution of adapted code belongs in `THIRD_PARTY_NOTICES.md`.

### Error messages

- Always actionable. Include the offending value where relevant
  (`f"cost must be between 1 and {limit}, got {cost}"`).
- Domain errors inherit from a package-specific base
  (`ResilienceError`, `LoggingError`, `SyncError`) which itself
  inherits from `GrelmicroError`.
- Use
  [`typing.assert_never`](https://docs.python.org/3/library/typing.html#typing.assert_never)
  in `match` statements over discriminated unions so new variants
  fail type-check immediately.

### Catching broad exceptions

Ruff enforces this, through `BLE001` and `RUF100`.

- An `except Exception:` or `except BaseException:` that re-raises the
  caught exception (a bare `raise`, `raise error`, or
  `raise Other(...) from error`), or logs it with the traceback
  (`logger.exception(...)` or `exc_info=True`), needs nothing more.
  Raising a new exception `from None` counts as swallowing it.
- One that swallows the exception on purpose carries
  `# noqa: BLE001`, so the choice reads as deliberate.
- A `# noqa: BLE001` on a handler that re-raises it or logs it is
  refused as unused. Do not add one to make a handler look intentional.
- Name the exception with a word, `error` or `exc` as the code does,
  never a single letter. A test checks the package for that.

### Runtime-cost discipline

- A primitive with a pluggable strategy or algorithm should
  resolve the choice **once at construction** (bind it to a
  concrete object) and forward directly on every call. No
  `isinstance` / `match` dispatch on the hot path.
- Sync code paths that will be called from loops or
  `logging.Filter.filter()` must avoid allocation and I/O where
  possible. Prefer `time.monotonic` to `time.time`.

## Docstring style

We use [MkDocs Material](https://squidfunk.github.io/mkdocs-material/)
with [mkdocstrings](https://mkdocstrings.github.io/) and the Google
docstring style.

### Conventions

- **Markdown only.** No reStructuredText directives
  (`:class:`, `:meth:`, `:func:`, `:mod:`).
- **Single backticks** (`` `Name` ``) for inline code and type
  references. Double backticks are not required.
- **Cross-references** use mkdocstrings syntax:
  `` [`Name`][grelmicro.full.path.Name] ``. The label may be
  shortened to the local name. The target path must be fully
  qualified.
- **External links** use plain markdown: `[Label](url)`.
- **RFC and PEP references** link to the official page in
  Markdown files under `docs/`: `[RFC 9211](https://www.rfc-editor.org/rfc/rfc9211.html)`
  and `[PEP 702](https://peps.python.org/pep-0702/)`. Inside
  Python docstrings, keep them as plain text (`RFC 9211`,
  `PEP 702`) so they read naturally in IDEs and tracebacks.
- **Runnable example** in every public class docstring. Include
  all necessary `import` statements and show the primitive in use.
- **"Read more" link** at the end of class docstrings, pointing
  to the section of the user guide that covers the feature:
  `` Read more in the [Topic](../topic.md#section) docs. ``
- **Google-style `Args:` / `Returns:` / `Raises:` sections** on
  method docstrings. `__init__` docstrings stay as a one-line
  summary because the parameter docs live in the `Annotated`
  `Doc(...)` blocks.
- **Triple-quoted multi-paragraph `Doc(...)`** blocks with blank
  leading and trailing lines. Single-paragraph `Doc(...)` may use
  one line of prose.
- **No em dashes.** Use `: `, ` - ` (spaced), or `(…)` to separate
  clauses. Rewrite the sentence if none of those fit.
- **No semicolons in prose.** Split into two sentences or use a
  comma. Semicolons remain fine inside code blocks, SQL snippets,
  and parametrize IDs.

### Plain English for non-native readers

A large share of grelmicro's readers are professional developers
whose first language is not English. Write accordingly. This
applies to every user-facing surface: Markdown pages under `docs/`,
docstrings that mkdocstrings renders, the README, and release
notes.

- **Plain, industry-standard vocabulary.** Use the words readers
  already know from FastAPI, Pydantic, AWS, Kubernetes, and the
  Python standard library. Prefer "backend", "primitive", "request
  path", "timeout", "retry", "deadline" over invented or clever
  alternatives.
- **Short active sentences.** Aim for 15-20 words. Split rather
  than stack clauses with "and", "which", or a comma.
- **No idioms or metaphors.** Examples to avoid: "plumbing",
  "eating threads", "hitting a key", "touching a lock", "gate the
  task behind", "boring in the best possible way", "à la carte",
  "surface the health", "in the spirit of". Literal verbs win.
- **No anthropomorphic phrasing.** "The primitive asks for...",
  "the backend speaks a protocol..." - rewrite with a literal
  subject ("The primitive needs...", "the backend implements a
  protocol...").
- **No marketing adjectives without support.** Drop "effortlessly",
  "aggressively", "ergonomic", "blazing", "best possible way". If
  you claim something is fast or production-ready, either point to
  a benchmark or test suite, or rewrite with the concrete feature
  that delivers it.
- **Name technologies we integrate with** (FastAPI, Redis,
  PostgreSQL, Kubernetes, OpenTelemetry). Do not drop vendor
  names for flavour or comparison ("like <other library>",
  "in the <vendor> style"). Industry concept names (JSON, sliding window,
  token bucket) are fine.
- **Compact shorthand is fine inside code blocks** (`~3x`, `1:1`,
  `1/sec`), but expand it in prose ("about 3 times faster",
  "maps directly", "1 per second").

### Example (a public class)

```python
class RateLimiter:
    """Rate limiter with a pluggable algorithm.

    Summary paragraph.

    Second paragraph explaining a subtle constraint.

    Example:
    ```python
    from grelmicro.resilience import RateLimiter

    rl = RateLimiter.token_bucket("api", capacity=10, refill_rate=1)
    ```

    Read more in the [Rate Limiter](../resilience/rate-limiter.md) docs.
    """
```

## Testing

- Name tests with the shape
  `test_<component>_<scenario>_<expected_outcome>`. For example:
  `test_ratelimiter_acquire_rejected_when_limit_exceeded`,
  `test_cache_get_returns_none_when_expired`,
  `test_lock_release_raises_when_not_owned`.
  Existing tests that follow an older shape are migrated opportunistically.
- Every test function has a one-line docstring.
- Use **Arrange / Act / Assert** comments to separate phases.
- Parametrize related cases with `pytest.mark.parametrize`.
- Mark integration tests (those that require Docker / a live
  service) with `pytest.mark.integration`. Unit tests run by
  default.
- Prefer fixtures with a `_` prefix for side-effect-only setups
  (consumed via `@pytest.mark.usefixtures`). Fixtures returning a
  value the test uses drop the prefix.
- **100 % line + branch coverage** across unit + slow + integration is
  enforced twice: locally by the pre-commit `coverage-report` hook, and
  in CI by the `Enforce Combined Coverage` step, both running
  `coverage report --fail-under=100`. A pull request or push that touches
  code runs all three tiers and enforces the total, so a regression fails
  there rather than in the next nightly. The nightly schedule, a manual
  dispatch, and a release add the Python matrix and the demo tier. The CI
  step is pinned to the primary Python, because a version-split module
  such as
  `outbox/_uuid.py` leaves dead code on the other interpreters and the
  total is below 100 % there by design.
- Codecov's project status is **advisory**. A pull request measures the
  unit tier alone and a full run measures all three, so comparing a head
  against a base built from a different tier flip-flops. Trust the
  `Enforce Combined Coverage` step, not the Codecov percentage.

### Running tests

```bash
# Unit tests only (no Docker required)
uv run pytest -m "not integration"

# Integration tests (requires Docker for Redis and Postgres containers)
uv run pytest -m integration

# Full suite with combined coverage (matches the local pre-commit gate)
uv run pytest -m "not integration" --cov
uv run pytest -m integration --cov --cov-append
uv run coverage report --fail-under=100

# The tier the Release workflow runs, which adds the slow marker
just test-full
```

### Before cutting a release

A release tag is immutable, so a failure found after tagging burns the
version and forces a patch bump. Run the preflight first, which runs what
the Release workflow will run:

```bash
just release-check 0.33.1
```

It refuses unless the working tree is clean and `HEAD` is the tip of the
branch the version is cut from on `origin`, because anything else is not
what would be tagged. That branch is `release/0.N` for a `0.N.y` while it
exists, and `main` otherwise. It then checks that
`docs/changelog.md` has a section for the version, dated today or, while
the version is untagged, any day since the last release. It runs the
full test tier, builds the docs with `--strict`, runs the tests on every
other Python in the release matrix, and smoke-tests the demo stack. Use
`just release-check-fast` to skip the matrix and the demo tier while
iterating.

The matrix step matters more than it looks. 0.34.0 passed every other check
and still failed its release on Python 3.14, which burns the version,
because the preflight tested only the primary interpreter. `just
test-matrix` reads its version list out of `reusable-tests.yml`, so it
cannot drift away from what CI runs.

`just release-notes 0.33.1` prints that version's changelog section, which
is what the GitHub Release body should hold.

Before every release, run `just release-audit 0.33.1` and paste the report
into the release discussion. It checks the changelog against the patch
policy: a patch has no Breaking or Deprecated entries. It lists the
public API changes since the last tag and fails a patch that removes or
changes a name. It fails a minor that removes a name no release warned
about. It fails on a deprecation due at this version, on a patch that adds
a warning, and on a changed default that switches less than 4 weeks after
the release that first warned about it. It fails a Python floor raised in
a patch or above the newest supported Python minus two. It also needs a
green CI run and a green dry run of `release.yml` for this version at
`HEAD`. On `main` the CI run is the latest nightly. A release branch has
no nightly, so there it is the push run of `HEAD`, and the full tier (the
Python matrix, the slow, integration and demo tiers) comes from the
required dry run of `release.yml`. It fails
a tree with uncommitted changes, a `HEAD` that is not the tip of the branch
the version is cut from on GitHub, and a version already tagged or not above
the newest release. It asks the public [OSV](https://osv.dev) database about
every declared minimum version and every locked Python and Rust package, and
fails on any known advisory. Raise the minimum or update the lock to clear
one. Missing evidence fails too, such as no earlier release tag, or an answer
from GitHub or OSV it cannot read. It ends with READY or NOT READY.

The public API part of the audit also runs on every branch, as the
`public-api-warned` pre-commit hook or `just api-check`. A public name
removed or changed with no warning at the last release tag then fails
before the pull request, not on release day. It reads only local tags, so
a clone without them fails it: run `git fetch --tags origin`.

### Cutting a release

Pick the version first. Pre-1.0, `0.x.0` is the breaking position, so a
release with any `### Breaking` entry takes the next minor and everything
else takes the next patch. The queued entries are under `## Unreleased` in
`docs/changelog.md`.

Then one command does everything ahead of the tag:

```bash
just release 0.40.0
```

It renames `## Unreleased` to `## 0.40.0 - <today>`, then runs the full
preflight, then prints the tag command for you to run.

The first run stops after the rename, because the changelog change has to
be on its branch before it can be released: `release-check` refuses unless
`HEAD` is the tip of that branch on `origin`, and `main` is protected. So the
rename goes in its own pull request:

```bash
git checkout -b chore/release-0.40.0
git commit -m "🔖 Prepare the 0.40.0 release" -- docs/changelog.md
gh pr create --fill && gh pr merge --squash --admin
git checkout main && git pull
```

Run `just release 0.40.0` again from `main`. This time it reaches the
preflight, and on success prints the tag command. It targets the full hash
of the commit the preflight checked, never a branch that can move:

```bash
just release-notes 0.40.0 > /tmp/notes-0.40.0.md
gh release create 0.40.0 --target <full commit hash> \
    --title 0.40.0 --notes-file /tmp/notes-0.40.0.md --latest=false
```

Creating the tag is deliberately left to you. It is immutable, and a
version that fails after tagging is burned. Everything that can be checked
has been checked by this point.

Pushing the tag starts `release.yml`, which runs the full matrix again,
builds, attests provenance, verifies that provenance, and only then
publishes to PyPI over OIDC. The release stays off Latest until PyPI
serves the version, even without `--latest=false`, so the release page
never announces a version `pip` cannot resolve. A patch to an older line
never becomes Latest, and neither does a manual run of the workflow.
When the workflow finishes, confirm the published artifacts with
`just verify-release 0.40.0`.

### Cutting a patch from a release branch

While the breaking window is open, `main` already holds the next minor, so
a patch for the current one is cut from its release branch. The commands
are those of [Cutting a release](#cutting-a-release): for `0.40.1`,
`just release`, `release-check` and `release-audit` find `release/0.40` on
`origin` and work on it in place of `main`. CI runs on the branch and on
pull requests to it as it does for `main`. When `origin` has no
`release/0.40`, all three say the patch is cut from `main`.

Before it cuts anything, `just release` refuses a patch whose
`## Unreleased` holds a Breaking or Deprecated entry or a `💥` entry, since
only a minor ships those. It also refuses a heading no release reads, such as
`###Deprecated` or `### Upgrading`, and names it to rename. The audit applies
the same rule. Older spellings count as today's sections: Features as Added,
Fixes as Fixed, Performance as Changed, Deprecations as Deprecated and
Removals as Breaking.

1. The fix merges to `main` first. A branch from `origin/release/0.40`
   cherry-picks its squash commit with `git cherry-pick -x <commit>`, and a
   PR with the base `release/0.40` brings it in, with its changelog entry
   under `## Unreleased`.
2. `just release 0.40.1` on a branch from `release/0.40` cuts the changelog
   and prints the PR to open against `release/0.40`. Run it again from
   `release/0.40` once that PR merged. It runs the preflight and prints the
   dry run and the tag command for the branch. The audit then reads the CI
   run of `HEAD` on the branch in place of the nightly on `main`.
3. Bring the release's changelog section to `main` by a PR, so the
   changelog on `main` lists every release.

`release.yml` publishes the patch like any release. It also deploys the docs
of that tag to the site, which is right while `0.40` is the newest release.

### Verifying a published release

The README advertises SLSA Build Level 2. That claim holds only while
provenance keeps being produced and keeps verifying, so it is checkable
in one command:

```bash
just verify-release 0.33.0
```

It downloads the wheel and the sdist from PyPI, verifies build provenance
for each with `gh attestation verify`, then resolves and imports the
published version and checks its `Documentation` URL. Verification is
bound to the file digest, so a tampered artifact finds no attestation.

## Documentation

- Every public module, class, method, and dataclass field has a
  docstring.
- Every user-facing feature has a section in the relevant
  `docs/*.md` page and a runnable snippet under
  `docs/snippets/<topic>/`.
- Snippets must be **self-contained and runnable**: include
  every `import` and define every variable they reference.
- Cross-reference classes with mkdocstrings syntax so the docs
  site auto-links to the API reference.
- When adding a decision point (e.g. multiple algorithms), write
  an explicit **"Choosing a ..." guide**: a numbered decision
  list plus a side-by-side comparison table.
- When a page moves or goes away, add its old path to `redirect_maps` in
  `mkdocs.yml`, so links and search results keep working.
- [`docs/roadmap.md`](docs/roadmap.md) holds direction, the issue
  tracker holds the queue. It carries no issue numbers and needs no
  edit when one closes. Touch it when a direction changes, which is
  rare.

Every release publishes the site to GitHub Pages. To republish
without cutting a release, run the `Docs` workflow:

```bash
gh workflow run docs.yml --ref main
```

## Third-party material

If you adapt code from another project, even a snippet:

1. Credit the source in `THIRD_PARTY_NOTICES.md` with a link to
   the original repo and its copyright line.
2. Verify the licence is compatible with MIT. Both the source
   repo and our root `LICENSE` must remain consistent.
3. Add a comment near the adapted code pointing to the
   `THIRD_PARTY_NOTICES.md` section.
4. Never use vendor-specific names in API documentation. Keep
   attribution in `THIRD_PARTY_NOTICES.md` only.

## Architectural conventions

### Providers, adapters, and components

- Every storage-agnostic primitive (`Lock`, `RateLimiter`, cache,
  ...) has a matching `XBackend` Protocol under the package's
  `_protocol.py`, with at least a Memory and a Redis adapter.
- A concrete backend is an **adapter** named `<Vendor><Kind>Adapter`
  (`RedisLockAdapter`, `MemoryCacheAdapter`). A **provider**
  (`RedisProvider`, `PostgresProvider`, `MemoryProvider`) owns a
  vendor connection and builds the matching adapters through factory
  methods (`redis.lock()`, `redis.cache()`).
- A **component** (`Coordination`, `Cache`, `RateLimiterComponent`,
  ...) wraps one kind of backend. The user wires everything through
  the app: `Grelmicro(uses=[provider, Component(...)])`. Construction
  is pure: `__init__` performs no I/O and no global writes. The app
  opens every registered item as one async context manager.
- Inside `async with micro:` (or under the FastAPI and FastStream
  integrations in `grelmicro.integrations`), a primitive that omits an
  explicit backend resolves the active app through
  `Grelmicro.current()`, so handlers and tasks find their backend
  without extra wiring.

### About grelmicro versions

grelmicro follows [Semantic Versioning](https://semver.org) and is in
its `0.x` phase.

In `0.x`, the minor is the breaking position: a `0.x.0` release may
change the public API, and a `0.x.y` release is a safe patch.

| Release | What it may ship |
|---|---|
| Patch (`0.x.y`) | Bug fixes, new features and new public API, docs, performance work, and support for a new Python version. Never a removal, a changed default or behavior, or a new warning. |
| Minor (`0.x.0`) | Breaking changes, the `GrelmicroFutureWarning` for an upcoming change, the switches it warned about, and dropping a Python version. |

A patch upgrade never changes what an app relied on or what its test suite
sees. [Versions and upgrades](docs/versioning.md) is the promise to users,
and `just release-audit` enforces it.

A release is cut from `main`, or from its release branch while the breaking
window is open, as [Branches and releases](#branches-and-releases) says. A
breaking change waits on `main` behind its warning until the release that
switches it. The
public API is guarded by a snapshot test
(`tests/test_public_api.py`), so an accidental change to the public
surface fails CI. Every intentional break appears under **Breaking** in
[`docs/changelog.md`](docs/changelog.md) with a migration note.

`1.0` is reserved for the point where the public API is promised
stable. It is a maturity milestone, not a calendar or launch event. We
cross it when the API has held steady and we are ready to commit to it,
not before. A Stable level on the
[capability matrix](docs/capabilities.md) reports the past, and is not this
promise.

After `1.0`, standard semver applies: breaking changes wait for the
next `MAJOR`, and still warn one release ahead first. A feature marked
Experimental on the [capability matrix](docs/capabilities.md) is the one
exception: it can break in a minor, and it always warns first. There is no fixed
schedule for major versions, and a major version is never bumped just
because time has passed.

### Deprecations

A changed default or behavior warns before it lands: the warning ships in one
minor (`0.44.0`), and the switch ships in a later minor at least 4 weeks
after it. A rename or removal fails at import, so it may switch in the next
minor. A fix for wrong behavior or a security fix may break at once, in the
next minor. A patch never adds a warning, because a test suite that turns
warnings into errors would fail on a patch upgrade. Declare
it in `grelmicro/_deprecation.py` and add it to `PENDING`.

- **A changed default** is a `FutureChange`. Call its `warn()` only while the
  setting is left at its default, so choosing a value silences it. Give it
  `verb="Set"` when the setting is an environment variable, and `keep=None`
  when no value keeps the current behavior. Give it `remedy=` only when no
  single setting names the fix. There is no global flag to opt into future
  behavior.
- **A rename** is a `Rename`. Ship the new name beside the old one, and call
  `warn()` where the old name is used. Remove the old name in the next minor.
- **A removal** is a `Removal`, for a name that goes with no one-to-one
  replacement, such as an enum replaced by string literals. Keep the old name
  importable, call `warn()` where it is read, and remove it in the next minor.
- **Names a module served without listing them** are a `Moved`, one per
  module, with each name's home. The module `__getattr__` calls its `load()`,
  and the names stay out of `__all__` and `dir()`.
- Mark a removed class, or the overload that takes an old argument, with
  `@deprecated(..., category=None)` so type checkers report it too. The
  `warn()` call stays the runtime warning.
- Each entry warns with the category of its release, such as
  `Grelmicro045Warning` for 0.45.0. The class name is the major plus a
  two-digit minor: 0.45 is `Grelmicro045Warning`, 1.0 is
  `Grelmicro100Warning` and 1.2 is `Grelmicro102Warning`. The first entry for
  a new release adds that class to `grelmicro/errors.py`, exports it from
  `grelmicro`, and lists it in `RELEASE_WARNINGS`. A release's warning class
  ships in the minor before that release. It stays importable after that
  release, so a `filterwarnings` line that names it keeps working, and
  `__all__` grows by one class per switching release.
- Give a `FutureChange` its own `narrow=` subclass of the release's category
  only when a user would silence that one change and keep the others.
- Test each entry with `tests._future.assert_future_warning`: the default
  call warns and the explicit call emits nothing.
- Put the entry under `### Deprecated` in the minor that adds the warning,
  and under `### Breaking` with a note in
  [`docs/migration.md`](docs/migration.md) in the minor that switches.

A test fails once the changelog reaches the release named on an entry, so a
stale warning or alias cannot ship. Switch the default or remove the old name,
then delete the entry.

## Issues and releases

grelmicro ships continuously: a PR merges, a release follows when
it makes sense. There is no project board and no per-release
milestone.

The full workflow uses **GitHub issue state plus two labels**:

| State | Meaning |
|---|---|
| Open, no label | Backlog. Anyone can propose work here. |
| `next` label | Picked for the next release. Short list. |
| `v1.0` label | Targeted for the 1.0 milestone, not the next release. |
| Assigned to someone | In progress. |
| Closed | Done. |

Useful filters:

```text
is:open is:issue label:next                 # next up
is:open is:issue assignee:@me               # in progress
is:open is:issue no:label                   # groomable backlog
is:open is:issue label:v1.0                 # 1.0 scope
```

A release happens when one or more `next`-labeled issues are
closed and the changelog has enough to ship. There is no
fixed cadence.

An issue title starts with an emoji for its kind and reads as a
sentence that describes the problem, not the fix. No trailing period.

| Kind | Emoji | Example |
|---|---|---|
| Bug | 🐛 | 🐛 A Litestar ASGI mount records an empty http.route |
| Feature | ✨ | ✨ Verify signed webhooks |
| Cosmetic | 🎨 | 🎨 One concept, several names across the API |
| Docs | 📝 | 📝 Write the docs rules down and enforce them in CI |
| Tests | ✅ | ✅ Run a long-lived soak test for memory growth and latency drift |

## Pull requests

`main` is protected, so every change lands through a pull request.

- **No direct pushes.** Branch from `main`, push your branch, and open
  a pull request.
- **CI must be green.** A single `CI Green` check rolls up lint, types,
  docs, and tests. It is the only required status check.
- **One approving review** is required, and a new push dismisses a
  stale approval.
- **Resolve every conversation** before merge.
- Merges are **squash** only, so `main` keeps a linear history.

CI is tiered to keep feedback fast, and a pull request runs only the jobs
its paths call for:

| A pull request that changes | Runs |
| --- | --- |
| Python only | Lint, the docs build, then the unit, slow and integration tiers with the 100 % coverage total |
| `rust/` only | Rust formatting and clippy, then the unit tier against the crate built from the change |
| Python and `rust/` | All of the above |
| Docs only | The docs build |
| A workflow or `.github/actions/` | Every job |

A Python change runs the docs build because the API reference is rendered
from its docstrings, so a broken cross-reference fails the pull request
rather than `main`.

An untouched crate is never compiled. When `rust/grelmicro-core` is
identical to the sdist PyPI holds for its version, CI installs that
published wheel. Any edit, or a version bump that has no release yet, builds
it from the checkout instead.

A change to a published crate needs the next version. Bump it in
`rust/grelmicro-core/Cargo.toml` and in the `jwt` extra in `pyproject.toml`
together, once: later changes land on the same unreleased version. The next
release publishes that core before `grelmicro`.

Pushes to `main`, the nightly schedule and every release run every job
whatever the paths. The nightly and releases also add the Python matrix and
the demo tier, so a release is always tested against everything before it
publishes.

### When a required check is missing

Sometimes a pull request stays blocked while `gh pr checks` shows only
passing rows. `CI Green` never appeared at all, and a check that never
reports looks nothing like one that failed.

GitHub runs `pull_request` workflows against a temporary merge commit.
When it cannot create that commit, no run is created at all. A merge
conflict is the documented cause.

Update the branch. `main` requires branches to be up to date anyway,
and the new head commit triggers a fresh run:

```bash
gh pr update-branch <number>
```

On a Dependabot pull request, comment `@dependabot recreate` instead.

If neither fits, dispatch the workflow by hand:

```bash
gh workflow run ci.yml --ref <branch>
```

Dispatch after your last push, because a later push needs a new
dispatch. A dispatched run also executes the full test tier instead of
the light one, so expect it to take much longer.

## Before opening a PR

- All pre-commit gates pass locally
  (`uv run pre-commit run --all-files`).
- Coverage stays at 100 %.
- Every new public symbol has a docstring and a test.
- `docs/` is updated if user-facing behaviour changed.
- `docs/changelog.md` has an entry under `## Unreleased`.
- Commit titles follow the gitmoji convention (one emoji and an
  imperative sentence, no type keyword or scope).

Thanks for reading. If a convention in this document surprised
you, open an issue: either the rule is wrong or the rationale
isn't written down yet.
