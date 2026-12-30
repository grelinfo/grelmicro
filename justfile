# Build documentation
docs-build:
    uv run mkdocs build

# Start documentation dev server
docs-serve:
    uv run mkdocs serve

# Run the FastAPI demo (Redis + Postgres + app) via Docker Compose.
# Refuses to start when the port is taken, because the demo would come up
# healthy while another service answers on the URL this prints.
demo:
    #!/usr/bin/env bash
    set -euo pipefail
    port="${DEMO_PORT:-8000}"
    uv run --no-project -- python tools/demo_port.py --check "$port"
    DEMO_PORT="$port" docker compose -f examples/fastapi-demo/compose.yml \
        up --build --wait
    echo "Demo running: open http://127.0.0.1:${port}/docs"

# Stop and clean up the demo stack
demo-down:
    docker compose -f examples/fastapi-demo/compose.yml down -v

# Mutation-test the files in [tool.mutmut] only_mutate (set the target there).
# String-literal mutations (almost all log and exception message text here)
# are off through disable_mutation_types in [tool.mutmut]. tools/run_mutmut.py
# runs as `python -m mutmut` so the mutants/ copy shadows the editable install.
[doc("Mutation-test the files listed in [tool.mutmut] only_mutate")]
mutation:
    uv run python tools/run_mutmut.py run
    uv run python -m mutmut results

# List surviving mutants from the last mutation run.
mutation-results:
    uv run python -m mutmut results

# Check the compiled JWT core the way the Python gates check the package.
# clippy runs with pedantic and nursery on and warnings denied, which is the
# Rust equivalent of ruff with every rule selected.
[doc("Format-check and lint the Rust JWT core")]
rust-check:
    cargo fmt --manifest-path rust/grelmicro-core/Cargo.toml --check
    cargo clippy --manifest-path rust/grelmicro-core/Cargo.toml --release --all-targets -- -D warnings

# Run the full test tier the Release workflow runs, the way it runs it.
# The PR tier skips the slow marker, so this is the first place it runs
# locally. Coverage is appended across the three tiers because the 100%
# total is a claim about all of them together.
[doc("Run the full test tier the Release workflow runs")]
test-full:
    #!/usr/bin/env bash
    set -euo pipefail
    uv run pytest -x -m "not integration and not slow" --cov
    # Exit 5 is "no tests collected", which is fine while the tier is empty.
    uv run pytest -x -m "slow and not integration" --cov --cov-append || [ $? -eq 5 ]
    # Container tests wait on the Docker daemon rather than on cores, so a
    # worker per core only means more images starting at once. That is what
    # leaves a Sentinel pair unable to converge, which no wait can fix.
    uv run pytest -x -m integration --cov --cov-append -n "${GREL_INTEGRATION_WORKERS:-4}"
    uv run coverage report --fail-under=100

# Bring the demo stack up, probe it the way CI does, and tear it down.
# Publishes a free port rather than 8000, so a port-forward or another
# local service never answers the probes in the demo's place.
[doc("Bring the demo stack up, probe it the way CI does, tear it down")]
demo-smoke:
    #!/usr/bin/env bash
    set -euo pipefail
    compose="examples/fastapi-demo/compose.yml"
    export DEMO_PORT="${DEMO_PORT:-$(uv run --no-project -- python tools/demo_port.py)}"
    trap 'docker compose -f "$compose" down -v >/dev/null 2>&1 || true' EXIT
    docker compose -f "$compose" up --build --wait --wait-timeout 240
    for path in livez readyz healthz; do
        curl -fsS "http://127.0.0.1:${DEMO_PORT}/${path}" > /dev/null
    done
    # The demo is the only service serving this path, so a probe that
    # reached something else fails here instead of reporting a pass.
    curl -fsS "http://127.0.0.1:${DEMO_PORT}/product/42" | grep -q '"Product 42"'
    echo "demo smoke passed on port ${DEMO_PORT}"

# Run the unit and integration tiers on every Python the release matrix uses.
# The version list comes from the workflow, so this cannot drift away from
# what CI runs. `test-full` already covers the primary Python with coverage,
# so this skips it and spends the time on the others.
[doc("Run the tests on every Python in the release matrix")]
test-matrix:
    #!/usr/bin/env bash
    set -euo pipefail
    primary="$(uv run python -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
    for version in $(uv run --no-project -- python tools/matrix_versions.py); do
        if [ "$version" = "$primary" ]; then
            echo "== Python $version covered by test-full, skipping"
            continue
        fi
        echo "== Python $version"
        # CI runs the stock interpreter, so the matrix has to as well. uv
        # prefers a managed build, and a free-threaded one is the only
        # managed build on some machines, which silently tests an ABI no
        # wheel is published for: orjson then builds from Rust and fails.
        uv python install "$version" >/dev/null
        if uv run --isolated --python "$version" --no-project python -c \
            'import sysconfig, sys; sys.exit(sysconfig.get_config_var("Py_GIL_DISABLED") == 1)'; then
            :
        else
            echo "Python $version resolved to a free-threaded build." >&2
            echo "The matrix mirrors CI, which runs the stock one." >&2
            echo "Run 'uv python install $version' and try again." >&2
            exit 1
        fi
        uv run --isolated --python "$version" --all-extras --group dev \
            pytest -x -m "not integration and not slow"
        uv run --isolated --python "$version" --all-extras --group dev \
            pytest -x -m integration -n "${GREL_INTEGRATION_WORKERS:-4}"
    done

# Everything the Release workflow will run, before the tag exists.
# A release tag is immutable, so a failure found here costs nothing and the
# same failure found after tagging burns the version. The matrix is part of
# that: 0.34.0 passed every check this recipe ran and still failed the
# release, because the only Python it tested was the primary one.
[doc("Run everything the Release workflow will run, before the tag exists")]
release-check version: (release-check-fast version) test-matrix demo-smoke
    @echo "release-check passed for {{version}}. Next: just release-audit {{version}}"

# `release-check` without the demo tier, for iterating.
[doc("release-check without the demo tier, for iterating")]
release-check-fast version:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ -n "$(git status --porcelain)" ]; then
        echo "working tree is not clean" >&2
        exit 1
    fi
    # HEAD must be the tip of what would be tagged: the release branch of
    # the version's line while origin has one, `main` otherwise.
    uv run python tools/release_audit.py head "{{version}}" > /dev/null
    uv run python tools/changelog.py check "{{version}}"
    uv run --no-project python tools/core_release.py plan
    just test-full
    uv run mkdocs build --strict
    echo "release-check-fast passed for {{version}}"

# Everything before the tag, in one command. Stops short of tagging.
# The tag is immutable, so creating it stays a conscious act: this prints the
# command rather than running it. Everything ahead of that line is mechanical
# and is done here, in the order `release-check` requires.
[doc("Cut the changelog and run every preflight, then print the tag command")]
release version:
    #!/usr/bin/env bash
    set -euo pipefail
    branch="$(uv run python tools/release_audit.py branch "{{version}}")"
    uv run python tools/changelog.py release "{{version}}"
    if [ -n "$(git status --porcelain docs/changelog.md)" ]; then
        echo
        echo "The changelog is cut but not merged. release-check runs from"
        echo "origin/$branch, so this needs its own PR to $branch:"
        echo
        echo "  git checkout -b chore/release-{{version}}"
        echo "  git commit -m '🔖 Prepare the {{version}} release' -- docs/changelog.md"
        echo "  gh pr create --fill --base $branch && gh pr merge --squash --admin"
        echo
        echo "Then run 'just release {{version}}' again from $branch."
        exit 1
    fi
    just release-check "{{version}}"
    sha="$(git rev-parse HEAD)"
    echo
    echo "Preflight passed. Dry run the release workflow on $branch, then audit"
    echo "and paste the report into the release discussion:"
    echo
    echo "  gh workflow run release.yml --ref $branch -f version={{version}} -f dry_run=true"
    echo "  just release-audit {{version}}"
    echo
    echo "The tag is immutable, so cutting it is yours:"
    echo
    echo "  just release-notes {{version}} > /tmp/notes-{{version}}.md"
    echo "  gh release create {{version}} --target $sha \\"
    echo "      --title {{version}} --notes-file /tmp/notes-{{version}}.md --latest=false"
    echo
    echo "Then, once the workflow finishes:"
    echo
    echo "  just verify-release {{version}}"

# One Markdown report to read before approving a release: the changelog
# against the patch policy, the public API diff since the last tag, the
# deprecations due, the nightly and dry-run CI results, and the known
# advisories of every declared minimum and locked package. It reaches GitHub
# and OSV through their public APIs with no token, so it runs in a sandbox.
[doc("Print the pre-release report to read before approving a release")]
release-audit version:
    @uv run python tools/release_audit.py "{{version}}"

# Check 2 of the release audit alone, for a branch before its pull request:
# a public name removed or changed since the newest release tag fails unless
# that tag's `PENDING` warned about it. Reads only local tags, no network.
[doc("Check the public API against the last release tag, as the release audit does")]
api-check:
    @uv run python tools/release_audit.py api

# Print a version's changelog section, which is the GitHub Release body.
release-notes version:
    @uv run python tools/changelog.py notes "{{version}}"

# Check a published version against the supply-chain claims in the README.
# The SLSA Build L2 badge is only true while provenance keeps being produced
# and keeps verifying, so this turns the badge into something anyone can
# check rather than something the project asserts.
[doc("Check a published version against the supply-chain claims")]
verify-release version:
    #!/usr/bin/env bash
    set -euo pipefail
    dir="$(mktemp -d)"
    trap 'rm -rf "$dir"' EXIT
    echo "== downloading grelmicro=={{version}} from PyPI"
    uv run --no-project -- python tools/download_release.py "{{version}}" "$dir"
    echo "== verifying build provenance"
    for artifact in "$dir"/*; do
        # `gh` is silent on success, so say what passed. Verification is
        # bound to the file digest: a tampered artifact finds no attestation.
        gh attestation verify "$artifact" --repo grelinfo/grelmicro
        echo "  verified $(basename "$artifact")"
    done
    echo "== verifying the version resolves, imports, and points at its docs"
    # The `exclude-newer` cutoff in pyproject.toml would hide a version
    # published less than 3 days ago, so it does not apply to grelmicro here.
    uv run --refresh --no-project --exclude-newer-package grelmicro=false \
        --with "grelmicro=={{version}}" --with httpx \
        -- python tools/verify_release.py "{{version}}"
    echo "verify-release passed for {{version}}"
