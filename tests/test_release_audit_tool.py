"""The release audit reports what would make a release wrong.

A release tag is immutable, so the audit is read before one is cut. These
hold its pure parts to the release policy: a patch never breaks and keeps
the public API, a deprecation due at the version blocks it, a changed
default waits four weeks after its first warning, the Python floor keeps
three versions, and the CI checks read the GitHub answers they are given.
"""

import datetime as dt
import http.client
import io
import json
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from grelmicro import _deprecation
from grelmicro._deprecation import FutureChange, Moved, Removal, Rename
from tools import changelog, release_audit
from tools.release_audit import GitHubError

TODAY = dt.datetime.now(tz=dt.UTC).date().isoformat()

BODY = """### Breaking Changes
* 💥 `OldName` is removed. Use `NewName`.

### Added
* ✨ One.
* ✨ Two.

### Fixed
* 🐛 A fix.

### Docs
* 📝 A page.
"""

OLD_API = {
    "grelmicro": {
        "Gone": None,
        "Kept": {"()": "(a) -> None"},
        "Lock": {"()": "(name, *, timeout=1.0) -> None"},
    },
    "grelmicro.cache": {"Cache": {"()": "() -> None"}},
}

NEW_API = {
    "grelmicro": {
        "Kept": {"()": "(a) -> None"},
        "Lock": {
            "()": "(name, *, timeout=2.0) -> None",
            ".from_url": "(url) -> Lock",
        },
        "New": None,
    },
    "grelmicro.cache": {"Cache": {"()": "() -> None"}},
}

ENUM = Removal(old="OldEnum", use="the string", removed_in="0.44.0")
NAME = Rename(old="auto_health=True", new="checks=", removed_in="0.45.0")
GATE = FutureChange(
    change="`Cron(gate=)` defaults to `leader`",
    switch_in="0.44.0",
    keep="gate=None",
    adopt="gate=leader",
)


@pytest.mark.parametrize(
    ("version", "kind"),
    [("0.43.1", "patch"), ("0.44.0", "minor"), ("1.0.0", "major")],
)
def test_release_kind_reads_the_version(version: str, kind: str) -> None:
    """A non-zero patch number is a patch, else the minor decides."""
    assert release_audit.release_kind(version) == kind


def test_last_release_is_the_newest_tag_below_the_version() -> None:
    """Tags that are not `X.Y.Z` and tags at or above the version are skipped."""
    tags = ["0.42.7", "0.43.1", "0.43.0", "core-0.1.0", "0.44.0", "0.9.0"]
    assert release_audit.last_release("0.44.0", tags) == "0.43.1"
    assert release_audit.last_release("0.1.0", tags) is None


def test_count_entries_counts_every_section() -> None:
    """Every counted heading is present, and an old spelling counts too."""
    counts = release_audit.count_entries(BODY)
    assert counts == {
        "Breaking": 1,
        "Added": 2,
        "Changed": 0,
        "Deprecated": 0,
        "Fixed": 1,
        "Security": 0,
        "Docs": 1,
        "Internal": 0,
    }


def test_count_entries_keeps_an_unexpected_heading() -> None:
    """A heading outside the list is counted, so the report can name it."""
    counts = release_audit.count_entries("### Removed\n* 🔥 A drop.\n")
    assert counts["Removed"] == 1


def test_patch_refusals_hold_a_patch_to_no_break() -> None:
    """A patch may not carry Breaking or Deprecated entries."""
    assert changelog.patch_refusals(BODY) == {"Breaking": 1}


def test_a_patch_of_features_and_fixes_passes_the_policy() -> None:
    """Added, Changed, Fixed, Security, Docs and Internal may ship in a patch."""
    assert (
        changelog.patch_refusals(
            "### Added\n* ✨ w\n### Changed\n* ⚡️ v\n### Fixed\n* 🐛 x\n"
            "### Security\n* 🔒 s\n### Internal\n* y\n"
        )
        == {}
    )


def test_a_patch_with_a_new_warning_fails_the_policy() -> None:
    """A Deprecated entry announces a change, so it waits for a minor."""
    assert changelog.patch_refusals("### Deprecated\n* 🗑️ x\n") == {
        "Deprecated": 1
    }


@pytest.fixture
def changelog_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Point the changelog tool at a throwaway changelog."""
    text = f"# Changelog\n\n## 0.43.2 - {TODAY}\n\n{BODY}\n## 0.43.1 - 2026-10-25\n"
    path = tmp_path / "changelog.md"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(changelog, "CHANGELOG", path)
    return text


def test_changelog_check_fails_a_patch_with_breaking_entries(
    changelog_file: str,
) -> None:
    """The cut section passes the date check and still fails the policy."""
    check = release_audit.changelog_check(
        "0.43.2", "0.43.1", changelog_file, TODAY
    )
    assert check.status == "FAIL"
    assert [message.split()[4] for message in check.failures] == ["Breaking"]
    assert any("changelog ready" in line for line in check.lines)


def test_changelog_check_fails_an_uncut_changelog(changelog_file: str) -> None:
    """A version with no section fails with what `check` said."""
    check = release_audit.changelog_check(
        "0.44.0", "0.43.1", changelog_file, TODAY
    )
    assert "no section for 0.44.0" in check.failures[0]


def _patch_changelog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> str:
    """Point the changelog tool at `text` and return it."""
    path = tmp_path / "changelog.md"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(changelog, "CHANGELOG", path)
    return text


def test_changelog_check_fails_entries_left_under_unreleased(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entry merged after the cut ships in the tag, so it fails."""
    text = _patch_changelog(
        tmp_path,
        monkeypatch,
        f"# Changelog\n\n## Unreleased\n\n### Breaking\n\n* 💥 Late.\n\n"
        f"## 0.43.2 - {TODAY}\n\n### Fixed\n\n* 🐛 A fix.\n",
    )
    check = release_audit.changelog_check("0.43.2", "0.43.1", text, TODAY)
    assert check.status == "FAIL"
    assert "under `## Unreleased`" in check.failures[0]


def test_changelog_check_passes_an_empty_unreleased_heading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An Unreleased heading with no entry ships nothing."""
    text = _patch_changelog(
        tmp_path,
        monkeypatch,
        f"# Changelog\n\n## Unreleased\n\n### Fixed\n\n"
        f"## 0.43.2 - {TODAY}\n\n### Fixed\n\n* 🐛 A fix.\n",
    )
    check = release_audit.changelog_check("0.43.2", "0.43.1", text, TODAY)
    assert check.status == "PASS"


def test_changelog_check_fails_a_breaking_entry_filed_outside_breaking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `💥` entry under Changed is still a break, which a patch may not ship."""
    text = _patch_changelog(
        tmp_path,
        monkeypatch,
        f"# Changelog\n\n## 0.43.2 - {TODAY}\n\n### Changed\n\n"
        f"* 💥 A break filed as a change.\n\n## 0.43.1 - 2026-10-25\n\n"
        f"### Fixed\n\n* 💥 An old misfiled entry.\n",
    )
    check = release_audit.changelog_check("0.43.2", "0.43.1", text, TODAY)
    assert check.failures == [
        (
            "a `💥` entry sits outside `### Breaking`: "
            "`* 💥 A break filed as a change.`"
        ),
        (
            "a patch carries 1 Breaking entries. A patch never breaks or "
            "announces a change (docs/versioning.md)."
        ),
    ]


def test_changelog_check_lets_a_patch_list_a_changed_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A patch may refuse input that never worked, listed under Changed."""
    text = _patch_changelog(
        tmp_path,
        monkeypatch,
        f"# Changelog\n\n## 0.43.2 - {TODAY}\n\n### Changed\n\n"
        f"* 🔒️ Refuse a key that bypassed the check.\n",
    )
    check = release_audit.changelog_check("0.43.2", "0.43.1", text, TODAY)
    assert check.status == "PASS"


def test_api_diff_lists_added_removed_and_changed() -> None:
    """A new member is an addition, and only a differing value is a change."""
    diff = release_audit.api_diff(OLD_API, NEW_API)
    assert diff.added == [
        "`grelmicro.New`",
        "`grelmicro.Lock` `.from_url`: `(url) -> Lock`",
    ]
    assert diff.removed == ["`grelmicro.Gone`"]
    assert diff.changed == [
        (
            "`grelmicro.Lock` `()`: `(name, *, timeout=1.0) -> None` -> "
            "`(name, *, timeout=2.0) -> None`"
        )
    ]


def test_api_diff_of_a_removed_module_removes_its_names() -> None:
    """Every name of a module that is gone is reported removed."""
    diff = release_audit.api_diff(OLD_API, {"grelmicro": OLD_API["grelmicro"]})
    assert diff.removed == ["`grelmicro.cache.Cache`"]


def test_api_diff_of_equal_surfaces_is_empty() -> None:
    """The same surface twice reports nothing."""
    diff = release_audit.api_diff(OLD_API, OLD_API)
    assert (diff.added, diff.removed, diff.changed) == ([], [], [])


def test_api_check_fails_a_patch_that_changes_the_api() -> None:
    """A patch that removes or changes a name fails."""
    check = release_audit.api_check(
        "0.43.2", "0.43.1", OLD_API, NEW_API, NEW_API, breaking=0
    )
    assert check.status == "FAIL"


def test_api_check_lets_a_minor_change_the_api_with_a_breaking_entry() -> None:
    """A minor may break a warned name, as long as the changelog says so."""
    check = release_audit.api_check(
        "0.44.0",
        "0.43.1",
        OLD_API,
        NEW_API,
        NEW_API,
        breaking=1,
        retired=[Removal(old="Gone", use="`New`", removed_in="0.44.0")],
    )
    assert check.status == "PASS"


def test_api_check_warns_on_a_stale_snapshot() -> None:
    """A live surface that differs from the committed snapshot is named."""
    check = release_audit.api_check(
        "0.44.0", "0.43.1", NEW_API, NEW_API, OLD_API, breaking=0
    )
    assert check.status == "WARN"


@pytest.mark.parametrize(
    ("version", "expected"),
    [("0.43.9", []), ("0.44.0", [ENUM, GATE]), ("0.45.0", [ENUM, NAME, GATE])],
)
def test_due_flags_entries_at_or_before_the_version(
    version: str, expected: list[FutureChange | Rename | Removal]
) -> None:
    """An entry is due from the release it names onward."""
    assert release_audit.due([ENUM, NAME, GATE], version) == expected


def test_switched_lists_the_entries_gone_since_the_tag() -> None:
    """An entry in the old `PENDING` and not in the new one switched."""
    assert release_audit.switched(
        release_audit.keyed([ENUM, NAME, GATE]), release_audit.keyed([NAME])
    ) == [ENUM, GATE]


@pytest.mark.parametrize(
    ("entry", "line"),
    [
        (ENUM, "* 💥 `OldEnum` is removed."),
        (NAME, "* 💥 `auto_health=True` is removed."),
        (GATE, "* 💥 `Cron` gates on the leader. Pass `gate=None` to opt out."),
    ],
)
def test_has_breaking_line_finds_the_retired_name(
    entry: FutureChange | Rename | Removal, line: str
) -> None:
    """A Breaking line naming what the entry retires counts."""
    assert release_audit.has_breaking_line(entry, [line])


def test_has_breaking_line_finds_the_module_a_moved_entry_leaves() -> None:
    """A Breaking line naming the module the names leave counts."""
    # Arrange
    moved = Moved(
        module="grelmicro.security.bans",
        homes={"AdmissionError": "grelmicro.errors"},
        removed_in="0.45.0",
    )
    line = "* 💥 `grelmicro.security.bans` no longer serves `AdmissionError`."

    # Act / Assert
    assert release_audit.has_breaking_line(moved, [line])


def test_has_breaking_line_ignores_an_unrelated_line() -> None:
    """A Breaking line about something else does not count."""
    assert not release_audit.has_breaking_line(ENUM, ["* 💥 Other."])


def test_deprecation_check_fails_on_a_due_entry() -> None:
    """A version that should switch an entry cannot ship while it warns."""
    check = release_audit.deprecation_check(
        "0.44.0",
        "0.43.1",
        release_audit.keyed([ENUM, NAME]),
        release_audit.keyed([ENUM, NAME]),
        [],
    )
    assert check.failures == [
        (
            "1 entries are due at 0.44.0. Switch each one and drop it from "
            "`PENDING` first."
        )
    ]


def test_deprecation_check_fails_a_switch_with_no_breaking_entry() -> None:
    """An entry gone since the tag needs a Breaking line."""
    pending, previous = (
        release_audit.keyed([NAME]),
        release_audit.keyed([ENUM, NAME]),
    )
    check = release_audit.deprecation_check(
        "0.44.0", "0.43.1", pending, previous, []
    )
    assert check.status == "FAIL"
    named = release_audit.deprecation_check(
        "0.44.0", "0.43.1", pending, previous, ["* 💥 `OldEnum` is gone."]
    )
    assert named.status == "PASS"


def test_a_default_switched_within_four_weeks_of_its_warning_fails() -> None:
    """A changed default ships at least four weeks after its first warning."""
    failures = release_audit.window_failures(
        [(GATE, dt.date(2026, 10, 27))], dt.date(2026, 11, 23)
    )
    assert len(failures) == 1
    assert "`Cron(gate=)` defaults to `leader`" in failures[0]
    assert "2026-11-24" in failures[0]


def test_a_default_switched_four_weeks_after_its_warning_passes() -> None:
    """Four weeks to the day is enough."""
    assert (
        release_audit.window_failures(
            [(GATE, dt.date(2026, 10, 27))], dt.date(2026, 11, 24)
        )
        == []
    )


def test_a_rename_or_removal_is_not_held_to_the_window() -> None:
    """A removed name fails loudly at import, so it may ship in the next minor."""
    assert (
        release_audit.window_failures(
            [(NAME, dt.date(2026, 11, 1)), (ENUM, dt.date(2026, 11, 1))],
            dt.date(2026, 11, 2),
        )
        == []
    )


def test_a_default_with_no_known_warning_release_fails() -> None:
    """A changed default whose first warning cannot be dated is not trusted."""
    failures = release_audit.window_failures(
        [(GATE, None)], dt.date(2026, 12, 1)
    )
    assert len(failures) == 1
    assert "first warned" in failures[0]


@pytest.mark.parametrize(
    ("requires", "expected"),
    [(">=3.14", (3, 14)), (">=3.14,<4", (3, 14)), ("<4", None), ("", None)],
)
def test_python_floor_reads_requires_python(
    requires: str, expected: tuple[int, int] | None
) -> None:
    """The floor is the lowest `>=3.N` bound."""
    assert release_audit.python_floor(requires) == expected


PYPROJECT = """[project]
requires-python = ">=3.14"
classifiers = [
    "Programming Language :: Python :: 3 :: Only",
    "Programming Language :: Python :: 3.14",
    "Programming Language :: Python :: 3.15",
]
"""


def test_pyproject_python_reads_the_floor_and_the_newest_classifier() -> None:
    """The floor comes from `requires-python`, the newest from the classifiers."""
    assert release_audit.pyproject_python(PYPROJECT) == ((3, 14), (3, 15))


@pytest.mark.parametrize(
    ("kind", "old", "new", "newest", "fails"),
    [
        ("minor", (3, 14), (3, 14), (3, 15), False),
        ("minor", (3, 14), (3, 15), (3, 15), True),
        ("minor", (3, 14), (3, 15), (3, 16), True),
        ("minor", (3, 14), (3, 15), (3, 17), False),
        ("patch", (3, 14), (3, 15), (3, 17), True),
    ],
)
def test_python_failures_keep_three_versions_from_the_newest(
    kind: release_audit.Kind,
    old: tuple[int, int],
    new: tuple[int, int],
    newest: tuple[int, int],
    *,
    fails: bool,
) -> None:
    """The floor rises only in a minor, and never above the newest minus two."""
    failures = release_audit.python_failures(kind, old, new, newest)
    assert bool(failures) is fails


def test_python_check_fails_a_patch_that_raises_the_floor() -> None:
    """The section reads both pyproject files and names the raised floor."""
    raised = PYPROJECT.replace(">=3.14", ">=3.15")
    check = release_audit.python_check("patch", "0.44.0", PYPROJECT, raised)
    assert check.status == "FAIL"
    assert check.lines == ["- Floor 3.15, newest classifier 3.15."]


def test_python_check_passes_a_kept_floor() -> None:
    """The same floor as the last tag passes."""
    check = release_audit.python_check("minor", "0.44.0", PYPROJECT, PYPROJECT)
    assert check.status == "PASS"


def test_python_check_fails_without_the_tag_file() -> None:
    """No pyproject at the tag leaves nothing to compare."""
    check = release_audit.python_check("minor", None, None, PYPROJECT)
    assert check.status == "FAIL"


def test_python_check_fails_without_a_floor() -> None:
    """A pyproject with no floor or no classifier cannot be held to the policy."""
    check = release_audit.python_check(
        "minor", "0.44.0", PYPROJECT, "[project]\n"
    )
    assert check.status == "FAIL"


def _fetch(answers: dict[str, Any]) -> Any:  # noqa: ANN401
    """Return a fetch that answers by path prefix, raising for an error."""

    def fetch(path: str) -> Any:  # noqa: ANN401
        for prefix, answer in answers.items():
            if path.startswith(prefix):
                if isinstance(answer, Exception):
                    raise answer
                return answer
        msg = "HTTP 401"
        raise GitHubError(msg)

    return fetch


def _runs(*conclusions: str) -> dict[str, list[dict[str, str]]]:
    """Return a workflow runs payload with one completed run per conclusion."""
    return {
        "workflow_runs": [
            {
                "status": "completed",
                "conclusion": conclusion,
                "display_title": f"Release {AUDITED} dry run",
                "head_sha": "a" * 40,
                "html_url": "https://example.invalid/run",
                "created_at": "2026-10-26T03:00:00Z",
            }
            for conclusion in conclusions
        ]
    }


NIGHTLY = "/actions/workflows/ci.yml"
DRY_RUN = "/actions/workflows/release.yml"


def test_ci_check_passes_a_green_nightly_and_dry_run() -> None:
    """A green nightly and a green dry run at HEAD pass."""
    fetch = _fetch(
        {NIGHTLY: _runs("success"), DRY_RUN: _runs("failure", "success")}
    )
    check = release_audit.ci_check(fetch, "a" * 40, AUDITED)
    assert check.status == "PASS"


def test_ci_check_fails_a_red_nightly_and_a_missing_dry_run() -> None:
    """A failed nightly and no green dry run each fail."""
    fetch = _fetch({NIGHTLY: _runs("failure"), DRY_RUN: _runs()})
    check = release_audit.ci_check(fetch, "a" * 40, AUDITED)
    assert check.failures == [
        "the latest nightly concluded failure",
        f"no successful `release.yml` dry run of {AUDITED} at `{'a' * 8}`",
    ]


def test_ci_check_reports_a_rate_limit_without_passing() -> None:
    """An unreachable API never reads as a green dry run."""
    limited = GitHubError("rate limited until 04:00 UTC")
    fetch = _fetch({NIGHTLY: limited, DRY_RUN: limited})
    check = release_audit.ci_check(fetch, "a" * 40, AUDITED)
    assert check.status == "FAIL"
    assert all("rate limited" in failure for failure in check.failures)


BRANCH_CI = "/actions/workflows/ci.yml/runs?branch=release/0.43&event=push"


def test_ci_check_reads_the_push_run_of_head_on_a_release_branch() -> None:
    """A release branch has no nightly, so its run for `HEAD` stands in."""
    fetch = _fetch(
        {
            BRANCH_CI: _runs("success"),
            NIGHTLY: _runs("failure"),
            DRY_RUN: _runs("success"),
        }
    )
    check = release_audit.ci_check(fetch, SHA, AUDITED, "release/0.43")
    assert check.status == "PASS"


@pytest.mark.parametrize(
    ("conclusions", "message"),
    [
        (
            ("failure",),
            "the `ci.yml` run of `aaaaaaaa` on `release/0.43` concluded failure",
        ),
        ((), "no `ci.yml` push run of `aaaaaaaa` on `release/0.43`"),
    ],
)
def test_ci_check_fails_a_release_branch_without_a_green_run_of_head(
    conclusions: tuple[str, ...], message: str
) -> None:
    """A green nightly on `main` says nothing about the release branch."""
    fetch = _fetch(
        {
            BRANCH_CI: _runs(*conclusions),
            NIGHTLY: _runs("success"),
            DRY_RUN: _runs("success"),
        }
    )
    check = release_audit.ci_check(fetch, SHA, AUDITED, "release/0.43")
    assert check.failures == [message]


def test_summary_names_every_failure() -> None:
    """The summary is READY only with no failure, and lists each one."""
    good = release_audit.Check("1. Good")
    good.warn("look at this")
    bad = release_audit.Check("2. Bad")
    bad.fail("broken")
    assert release_audit.summary([good])[0] is True
    ready, text = release_audit.summary([good, bad])
    assert ready is False
    assert "NOT READY" in text
    assert "- 2. Bad: broken" in text


SHA = "a" * 40
MAIN = "/git/ref/heads/main"
RELEASE = "/git/ref/heads/release/0.43"
NO_RELEASE = {"/git/ref/heads/release/": GitHubError("HTTP 404")}
TAGS = ["0.43.0", "0.43.1", "core-0.1.0"]


REMOTE_TAGS = "/tags"


def _tags(*names: str) -> list[dict[str, str]]:
    """Return a GitHub tags page holding `names`."""
    return [{"name": name} for name in names]


def _main_at(sha: str) -> dict[str, dict[str, str]]:
    """Return the GitHub answer for `main` pointing at `sha`."""
    return {"object": {"sha": sha}}


def test_commit_check_passes_a_clean_main_head_and_a_new_version() -> None:
    """A clean tree at main's commit, for a version above every tag, passes."""
    check = release_audit.commit_check(
        "0.43.2",
        SHA,
        "",
        _fetch({**NO_RELEASE, MAIN: _main_at(SHA), REMOTE_TAGS: _tags(*TAGS)}),
        TAGS,
    )
    assert check.status == "PASS"


def test_commit_check_fails_a_dirty_tree() -> None:
    """Uncommitted files are not what the tag would hold."""
    check = release_audit.commit_check(
        "0.43.2",
        SHA,
        " M docs/changelog.md\n?? notes.md\n",
        _fetch({**NO_RELEASE, MAIN: _main_at(SHA), REMOTE_TAGS: _tags(*TAGS)}),
        TAGS,
    )
    assert check.failures == [
        (
            "the working tree has uncommitted changes: "
            "`docs/changelog.md`, `notes.md`"
        )
    ]


def test_commit_check_fails_a_head_that_is_not_main() -> None:
    """A branch commit with its own green dry run is still not main."""
    check = release_audit.commit_check(
        "0.43.2",
        SHA,
        "",
        _fetch(
            {**NO_RELEASE, MAIN: _main_at("b" * 40), REMOTE_TAGS: _tags(*TAGS)}
        ),
        TAGS,
    )
    assert check.failures == [
        f"`HEAD` is `{SHA[:8]}`, but `main` is `{'b' * 8}` on GitHub"
    ]


@pytest.mark.parametrize(
    "answer", [GitHubError("HTTP 404"), {"object": {}}, ["not", "a", "ref"]]
)
def test_commit_check_fails_when_main_cannot_be_read(answer: object) -> None:
    """An unknown main never reads as a match."""
    check = release_audit.commit_check(
        "0.43.2",
        SHA,
        "",
        _fetch({**NO_RELEASE, MAIN: answer, REMOTE_TAGS: _tags(*TAGS)}),
        TAGS,
    )
    assert check.status == "FAIL"
    assert "could not read `main`" in check.failures[0]


@pytest.mark.parametrize(
    ("version", "message"),
    [
        ("0.43.1", "0.43.1 is already tagged"),
        ("0.42.9", "0.42.9 is not above the newest release, 0.43.1"),
    ],
)
def test_commit_check_fails_a_version_that_will_not_be_tagged(
    version: str, message: str
) -> None:
    """A tagged version or one below the newest release cannot be cut."""
    check = release_audit.commit_check(
        version,
        SHA,
        "",
        _fetch({**NO_RELEASE, MAIN: _main_at(SHA), REMOTE_TAGS: _tags(*TAGS)}),
        TAGS,
    )
    assert check.failures == [message]


def test_commit_check_passes_a_head_at_the_release_branch_of_its_line() -> None:
    """A patch of a line with a release branch is cut from that branch."""
    check = release_audit.commit_check(
        "0.43.2",
        SHA,
        "",
        _fetch(
            {
                RELEASE: _main_at(SHA),
                MAIN: _main_at("b" * 40),
                REMOTE_TAGS: _tags(*TAGS),
            }
        ),
        TAGS,
    )
    assert check.status == "PASS"
    assert f"- `release/0.43` on GitHub is `{SHA}`." in check.lines


@pytest.mark.parametrize("head", ["b" * 40, "d" * 40])
def test_commit_check_fails_a_head_off_the_release_branch(head: str) -> None:
    """While `release/0.43` exists, neither `main` nor another commit passes."""
    check = release_audit.commit_check(
        "0.43.2",
        head,
        "",
        _fetch(
            {
                RELEASE: _main_at("c" * 40),
                MAIN: _main_at("b" * 40),
                REMOTE_TAGS: _tags(*TAGS),
            }
        ),
        TAGS,
    )
    assert check.failures == [
        (
            f"`HEAD` is `{head[:8]}`, but `release/0.43` is `{'c' * 8}` on"
            " GitHub. GitHub has `release/0.43`: delete it if the breaking"
            " window is closed"
        )
    ]


def test_commit_check_fails_when_the_release_branch_cannot_be_read() -> None:
    """Only a missing release branch falls back to `main`."""
    check = release_audit.commit_check(
        "0.43.2",
        SHA,
        "",
        _fetch(
            {
                RELEASE: GitHubError("HTTP 500"),
                MAIN: _main_at(SHA),
                REMOTE_TAGS: _tags(*TAGS),
            }
        ),
        TAGS,
    )
    assert check.failures == [
        "could not read `release/0.43` on GitHub: HTTP 500"
    ]


def test_release_recipe_targets_the_checked_commit() -> None:
    """The printed tag command names a full commit, never a moving branch."""
    justfile = (release_audit.ROOT / "justfile").read_text(encoding="utf-8")
    assert "--target main" not in justfile
    assert 'sha="$(git rev-parse HEAD)"' in justfile
    assert "--target $sha" in justfile


def test_changelog_check_prints_the_section_date_beside_today(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cut from an earlier day passes, and the report shows both dates."""
    monkeypatch.setattr(changelog, "is_tagged", lambda _version: False)
    text = _patch_changelog(
        tmp_path,
        monkeypatch,
        "# Changelog\n\n## 0.43.2 - 2026-10-26\n\n### Fixed\n\n* 🐛 A fix.\n\n"
        "## 0.43.1 - 2026-10-25\n\n### Fixed\n\n* 🐛 Old.\n",
    )
    check = release_audit.changelog_check(
        "0.43.2", "0.43.1", text, "2026-10-27"
    )
    assert check.status == "PASS"
    assert "- Section dated 2026-10-26, today is 2026-10-27." in check.lines


@pytest.mark.parametrize(
    ("requires", "expected"),
    [
        (">=3.12,>=3.14", (3, 14)),
        ("~=3.14", (3, 14)),
        ("~=3.14.1", (3, 14)),
        (">=3.14.2,<4", (3, 14)),
        ("==3.15.*", (3, 15)),
        ("<3", None),
        ("not a specifier", None),
    ],
)
def test_python_floor_reads_a_version_specifier(
    requires: str, expected: tuple[int, int] | None
) -> None:
    """The floor is the lowest Python minor the specifier allows."""
    assert release_audit.python_floor(requires) == expected


CHECKS = 7
"""The number of checks the audit report holds, before its summary."""

AUDITED = "0.45.3"
RELEASED = "0.45.2"
GATED = "_release_audit_previous_deprecation"


def _audit_git(
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, str],
    *,
    listed: bool = True,
) -> None:
    """Answer the audit's git calls for a clean `HEAD` one patch after a tag.

    `files` maps a path to its content at the tag. Any other file is read
    from the working tree. With `listed` false, git fails to list the tags.
    """

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        out = ""
        if args[:2] == ("tag", "--list"):
            if not listed:
                return subprocess.CompletedProcess(args, 128, "", "fatal")
            out = f"0.45.1\n{RELEASED}\ncore-0.1.0\n"
        elif args == ("rev-parse", "HEAD"):
            out = SHA
        elif args[0] == "ls-tree":
            out = args[-1]
        elif args[0] == "show":
            path = args[1].split(":", 1)[1]
            out = files.get(path) or (release_audit.ROOT / path).read_text(
                encoding="utf-8"
            )
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(release_audit, "_git", git)


def _no_advisory(queries: list[dict[str, Any]]) -> dict[str, Any]:
    """Answer as OSV does when it knows nothing about any package."""
    return {"results": [{} for _ in queries]}


def _audit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    released_on: str,
    files: dict[str, str],
    listed: bool = True,
    ask: Any = None,  # noqa: ANN401
) -> tuple[int, str]:
    """Run the whole audit for a patch and return its exit code and report."""
    _patch_changelog(
        tmp_path,
        monkeypatch,
        f"# Changelog\n\n## {AUDITED} - {TODAY}\n\n### Fixed\n\n* 🐛 A fix.\n\n"
        f"## {RELEASED} - 2026-12-06\n\n### Fixed\n\n* 🐛 Old.\n\n"
        f"## 0.45.1 - {released_on}\n\n### Fixed\n\n* 🐛 Older.\n",
    )
    monkeypatch.setattr(changelog, "is_tagged", lambda _version: False)
    _audit_git(monkeypatch, files, listed=listed)
    fetch = _fetch(
        {
            NIGHTLY: _runs("success"),
            DRY_RUN: _runs("success"),
            **NO_RELEASE,
            MAIN: _main_at(SHA),
            REMOTE_TAGS: _tags("0.45.1", RELEASED),
        }
    )
    code = release_audit.audit(AUDITED, fetch, ask or _no_advisory)
    return code, capsys.readouterr().out


def _statuses(report: str) -> list[str]:
    """Return the status line of every check in `report`, in order."""
    return re.findall(
        r"^\*\*(PASS|WARN|FAIL|READY|NOT READY)\*\*$", report, re.MULTILINE
    )


CURRENT = (release_audit.ROOT / release_audit.DEPRECATION).read_text(
    encoding="utf-8"
)

SWITCHED = re.sub(
    r"^PENDING\b.*= \(",
    "SWITCHED = FutureChange(change='`x` changes', switch_in='0.46.0',"
    " keep='x=1', adopt='x=2')\n\\g<0>\n    SWITCHED,",
    CURRENT,
    count=1,
    flags=re.MULTILINE,
)
"""The deprecation file at the tags, with one entry gone at `HEAD`."""


def test_audit_reports_every_check_of_a_clean_patch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A clean patch at main's commit prints seven checks and READY."""
    code, report = _audit(
        tmp_path, monkeypatch, capsys, released_on="2026-11-25", files={}
    )
    assert "FAIL" not in _statuses(report)
    assert _statuses(report)[-1] == "READY"
    assert code == 0


def test_audit_reports_a_bad_heading_date_as_one_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A heading date that is no real day fails its check, and the rest run."""
    code, report = _audit(
        tmp_path,
        monkeypatch,
        capsys,
        released_on="2026-02-31",
        files={release_audit.DEPRECATION: SWITCHED},
    )
    assert code == 1
    assert _statuses(report).count("FAIL") == 1
    assert len(_statuses(report)) == CHECKS + 1
    assert "## 3. Deprecations\n\n**FAIL**" in report
    assert "2026-02-31" in report


def test_audit_reports_a_malformed_snapshot_as_one_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A snapshot at the tag that is not JSON fails the API check only."""
    code, report = _audit(
        tmp_path,
        monkeypatch,
        capsys,
        released_on="2026-11-25",
        files={release_audit.SNAPSHOT: "{not json"},
    )
    assert code == 1
    assert _statuses(report).count("FAIL") == 1
    assert len(_statuses(report)) == CHECKS + 1
    assert "## 2. Public API diff\n\n**FAIL**" in report


def test_first_warned_is_unknown_without_a_dated_section() -> None:
    """A warning release with no dated section cannot date the warning."""
    text = "# Changelog\n\n## 0.45.1\n\n### Fixed\n\n* 🐛 Undated.\n"
    warned = release_audit.first_warned(
        "GATE", GATE, text, ["0.45.1"], lambda _tag: {"GATE": GATE}
    )
    assert warned is None


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ("(job) -> None", "(job, *, trace=False) -> None", "added"),
        ("(job, *, a=1) -> None", "(job, *, a=1, b=None) -> None", "added"),
        ("(job) -> None", "(job) -> 'Job'", "annotated"),
        ("(job) -> None", "(job: int) -> None", "annotated"),
        ("(job) -> None", "(job, *, trace=False) -> 'Job'", "annotated"),
        ("(job, trace) -> None", "(job) -> None", "changed"),
        ("(job) -> None", "(task) -> None", "changed"),
        (
            "(job, *, trace=False) -> None",
            "(job, *, trace=True) -> None",
            "changed",
        ),
        ("(job) -> None", "(job, *, trace) -> None", "changed"),
        ("(job) -> None", "(job, trace=False) -> None", "changed"),
        ("(a, b) -> None", "(b, a) -> None", "changed"),
        ("(a, b) -> None", "(a, *, b) -> None", "changed"),
        ("(a, /) -> None", "(a) -> None", "changed"),
        ("(*args) -> None", "(*rest) -> None", "changed"),
        ("(*args) -> None", "(*args: int) -> None", "annotated"),
        ("(**kwargs) -> None", "(**options) -> None", "changed"),
        (
            "(*, d=<factory>, t=datetime.timedelta(seconds=1)) -> None",
            "(*, d=<factory>, t=datetime.timedelta(seconds=1), x={'a': 1}) -> None",
            "added",
        ),
        ("(a=',') -> None", "(a=',', *, b=')') -> None", "added"),
        ("(a='\\'') -> None", "(a='\\'', *, b=1) -> None", "added"),
        ("(job, *, key) -> None", "(job, *, key=None) -> None", "added"),
        (
            "(idempotency, *, key, fingerprint=None) -> Any",
            "(idempotency, *, key=None, key_template=None, fingerprint=None) -> Any",
            "added",
        ),
        ("(job, key) -> None", "(job, key=None) -> None", "changed"),
        ("(job, *, key=1) -> None", "(job, *, key) -> None", "changed"),
        ("(a) -> None", "not a signature", "changed"),
        ("(a) -> None", "(a) None", "changed"),
        ("(a", "(a) -> None", "changed"),
    ],
)
def test_signature_change_compares_parameters(
    old: str, new: str, expected: str
) -> None:
    """A new optional keyword-only parameter, or one gaining a default, is an addition."""
    assert release_audit.signature_change(old, new) == expected


OPTIONAL_KEYWORD = {
    "grelmicro": {
        "run": {"()": "(job, *, trace=False) -> None", ".of": "(name) -> Run"},
        "stop": {"()": "(job) -> 'None'"},
    }
}


def test_api_check_lets_a_patch_add_an_optional_keyword() -> None:
    """A new optional keyword-only parameter breaks no caller."""
    old = {
        "grelmicro": {
            "run": {"()": "(job) -> None", ".of": "(name) -> Run"},
            "stop": {"()": "(job) -> 'None'"},
        }
    }
    check = release_audit.api_check(
        "0.43.2", "0.43.1", old, OPTIONAL_KEYWORD, OPTIONAL_KEYWORD, breaking=0
    )
    assert check.status == "PASS"
    assert "- `grelmicro.run` `()`: `(job) -> None` -> " in "\n".join(
        check.lines
    )


def test_api_check_warns_on_an_annotation_only_change() -> None:
    """An annotation-only change is listed for the maintainer to check."""
    old = {
        "grelmicro": {
            "run": {
                "()": "(job, *, trace=False) -> None",
                ".of": "(name) -> Run",
            },
            "stop": {"()": "(job) -> None"},
        }
    }
    check = release_audit.api_check(
        "0.43.2", "0.43.1", old, OPTIONAL_KEYWORD, OPTIONAL_KEYWORD, breaking=0
    )
    assert check.status == "WARN"
    assert check.warnings == [
        "1 signatures change only an annotation. Check each one by hand."
    ]
    assert "Annotation only:" in check.lines


@pytest.mark.parametrize(
    ("entry", "line"),
    [
        (
            Removal(old="Worker.start", use="`run`", removed_in="0.45.0"),
            "* 💥 `Worker.stop` is removed.",
        ),
        (GATE, "* 💥 `Cron(gate=)` gates on something else."),
        (NAME, "* 💥 `auto_health=False` is removed."),
    ],
)
def test_has_breaking_line_needs_the_full_name(
    entry: FutureChange | Rename | Removal, line: str
) -> None:
    """A sibling name or a bare argument name does not count."""
    assert not release_audit.has_breaking_line(entry, [line])


def test_has_breaking_line_finds_each_part_of_a_compound_setting() -> None:
    """A setting naming two code spans matches on either one."""
    entry = FutureChange(
        change="`Lock()` needs a coordination provider",
        switch_in="0.44.0",
        keep=None,
        adopt='uses=[Coordination(redis)]` or `lock="process"',
    )
    assert release_audit.has_breaking_line(
        entry, ['* 💥 `Lock()` refuses to start. Pass `lock="process"`.']
    )


def test_deprecation_check_fails_a_switch_with_only_an_unrelated_line() -> None:
    """Another Breaking line does not cover an entry it does not name."""
    check = release_audit.deprecation_check(
        "0.44.0",
        "0.43.1",
        release_audit.keyed([NAME]),
        release_audit.keyed([ENUM, NAME]),
        ["* 💥 `Other` is gone."],
    )
    assert check.failures == [
        "`OldEnum` switched, and no Breaking line names it"
    ]


def test_a_reworded_entry_is_not_reported_as_switched() -> None:
    """An entry is known by its constant, so new wording is not a switch."""
    reworded = FutureChange(
        change="`Cron(gate=)` now defaults to `leader`",
        switch_in="0.44.0",
        keep="gate=None",
        adopt="gate=leader",
    )
    check = release_audit.deprecation_check(
        "0.43.2",
        "0.43.1",
        release_audit.keyed([reworded], {"GATE": reworded}),
        release_audit.keyed([GATE], {"GATE": GATE}),
        [],
    )
    assert check.status == "PASS"
    assert "Switched since 0.43.1: 0." in check.lines
    assert "- `GATE`: reworded." in check.lines


def test_an_entry_moved_to_another_release_is_listed() -> None:
    """A release moved for the same constant is listed, not switched."""
    later = FutureChange(
        change=GATE.change, switch_in="0.45.0", keep=GATE.keep, adopt=GATE.adopt
    )
    check = release_audit.deprecation_check(
        "0.43.2",
        "0.43.1",
        release_audit.keyed([later], {"GATE": later}),
        release_audit.keyed([GATE], {"GATE": GATE}),
        [],
    )
    assert "- `GATE`: moved from 0.44.0 to 0.45.0." in check.lines


def test_keyed_names_each_entry_by_its_constant() -> None:
    """An entry no constant declares is keyed by its type and label."""
    assert release_audit.keyed([GATE, ENUM], {"GATE": GATE, "PENDING": ()}) == {
        "GATE": GATE,
        "Removal OldEnum": ENUM,
    }


@pytest.mark.parametrize(
    "line",
    [
        "* 💥 `Worker.start_all` is removed.",
        "* 💥 `Pool.Worker.start` is removed.",
        "* 💥 `Worker.start.later` is removed.",
    ],
)
def test_has_breaking_line_ignores_a_longer_name(line: str) -> None:
    """A name that only contains the retired one does not count."""
    entry = Removal(old="Worker.start", use="`run`", removed_in="0.45.0")
    assert not release_audit.has_breaking_line(entry, [line])


def test_has_breaking_line_ignores_a_longer_setting() -> None:
    """`aggregate=None` is not `gate=None`, and `gate=leader2` is not `gate=leader`."""
    assert not release_audit.has_breaking_line(
        GATE, ["* 💥 Pass `aggregate=None` or `gate=leader2`."]
    )


@pytest.mark.parametrize(
    "line",
    [
        "* 💥 `Worker.start` is removed.",
        "* 💥 Worker.start is removed.",
        "* 💥 Removed Worker.start, use `run`.",
    ],
)
def test_has_breaking_line_finds_the_name_before_punctuation(line: str) -> None:
    """The full name counts at the end of a sentence or a code span."""
    entry = Removal(old="Worker.start", use="`run`", removed_in="0.45.0")
    assert release_audit.has_breaking_line(entry, [line])


def test_has_breaking_line_matches_a_setting_ending_in_a_symbol() -> None:
    """A setting such as `checks=` counts when a value follows it."""
    entry = Rename(old="auto_health=", new="checks=", removed_in="0.45.0")
    assert release_audit.has_breaking_line(
        entry, ["* 💥 `auto_health=True` is removed."]
    )


def test_commit_check_reads_the_tags_on_github() -> None:
    """A clone with no tags still fails a version GitHub already tagged."""
    check = release_audit.commit_check(
        "0.43.2",
        SHA,
        "",
        _fetch(
            {
                **NO_RELEASE,
                MAIN: _main_at(SHA),
                REMOTE_TAGS: _tags("0.43.1", "0.43.2"),
            }
        ),
        [],
    )
    assert "0.43.2 is already tagged" in check.failures


@pytest.mark.parametrize(
    "answer", [GitHubError("HTTP 500"), {"name": "0.43.1"}, [{"tag": "x"}]]
)
def test_commit_check_fails_when_the_tags_cannot_be_read(
    answer: object,
) -> None:
    """Unknown tags never read as untagged."""
    check = release_audit.commit_check(
        "0.43.2",
        SHA,
        "",
        _fetch({**NO_RELEASE, MAIN: _main_at(SHA), REMOTE_TAGS: answer}),
        TAGS,
    )
    assert check.status == "FAIL"
    assert "could not read the tags on GitHub" in check.failures[0]


def test_commit_check_fails_stale_local_tags() -> None:
    """A local baseline older than GitHub's last release compares the wrong tag."""
    check = release_audit.commit_check(
        "0.43.2",
        SHA,
        "",
        _fetch(
            {
                **NO_RELEASE,
                MAIN: _main_at(SHA),
                REMOTE_TAGS: _tags("0.43.0", "0.43.1"),
            }
        ),
        ["0.43.0"],
    )
    assert check.failures == [
        (
            "the local tags end at 0.43.0, but the last release on GitHub "
            "is 0.43.1. Run `git fetch --tags`."
        )
    ]


def test_remote_tags_reads_every_page() -> None:
    """A full page asks for the next one, and a short page ends the list."""
    full = _tags(*(f"core-0.{n}.0" for n in range(100)))
    pages = {"1": full, "2": _tags("0.43.1")}

    def fetch(path: str) -> Any:  # noqa: ANN401
        return pages[path.rsplit("page=", 1)[1]]

    assert release_audit._remote_tags(fetch)[-1] == "0.43.1"
    with pytest.raises(GitHubError, match="more than"):
        release_audit._remote_tags(lambda _path: full)


def test_load_pending_reads_the_entries_the_module_declares() -> None:
    """Read as data, the file gives each entry its constant and its text."""
    loaded = release_audit.load_pending(CURRENT)
    imported = release_audit.keyed(_deprecation.PENDING, vars(_deprecation))
    assert list(loaded) == list(imported)
    for key, entry in loaded.items():
        assert type(entry).__name__ == type(imported[key]).__name__
        assert release_audit.entry_label(entry) == release_audit.entry_label(
            imported[key]
        )
        assert release_audit.entry_release(
            entry
        ) == release_audit.entry_release(imported[key])
    assert (
        release_audit.revised(loaded, release_audit.load_pending(CURRENT)) == []
    )


def test_audit_reports_an_unreadable_changelog_as_one_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A changelog that is not UTF-8 fails its check, and the rest run."""
    path = tmp_path / "changelog.md"
    path.write_bytes(b"# Changelog\n\n## 0.45.3 - \xff\n")
    monkeypatch.setattr(changelog, "CHANGELOG", path)
    _audit_git(monkeypatch, {})
    fetch = _fetch(
        {
            NIGHTLY: _runs("success"),
            DRY_RUN: _runs("success"),
            **NO_RELEASE,
            MAIN: _main_at(SHA),
            REMOTE_TAGS: _tags("0.45.1", RELEASED),
        }
    )
    code = release_audit.audit(AUDITED, fetch, _no_advisory)
    report = capsys.readouterr().out
    assert code == 1
    assert len(_statuses(report)) == CHECKS + 1
    assert "## 1. Version and changelog\n\n**FAIL**" in report
    assert "could not read `docs/changelog.md`" in report


@pytest.mark.parametrize(
    "breaking",
    [
        "### Breaking\n\n- 💥 Dashed.",
        "### Breaking\n\n  * 💥 Indented.",
    ],
)
def test_changelog_check_fails_a_patch_with_an_entry_it_cannot_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, breaking: str
) -> None:
    """An entry the cut would refuse is never counted as zero in a patch."""
    monkeypatch.setattr(changelog, "is_tagged", lambda _version: False)
    text = _patch_changelog(
        tmp_path,
        monkeypatch,
        f"# Changelog\n\n## 0.43.2 - {TODAY}\n\n{breaking}\n\n"
        "### Fixed\n\n* 🐛 A fix.\n\n## 0.43.1 - 2026-10-25\n\n### Fixed\n\n* 🐛 Old.\n",
    )
    check = release_audit.changelog_check("0.43.2", "0.43.1", text, TODAY)
    assert check.status == "FAIL"


def test_changelog_check_passes_a_docs_patch_with_a_fenced_example(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `### Breaking` inside a fenced example is content, not a section."""
    monkeypatch.setattr(changelog, "is_tagged", lambda _version: False)
    text = _patch_changelog(
        tmp_path,
        monkeypatch,
        f"# Changelog\n\n## 0.43.2 - {TODAY}\n\n### Docs\n\n* 📝 A page.\n\n"
        "```markdown\n### Breaking\n* 💥 Example.\n```\n\n"
        "## 0.43.1 - 2026-10-25\n\n### Fixed\n\n* 🐛 Old.\n",
    )
    check = release_audit.changelog_check("0.43.2", "0.43.1", text, TODAY)
    assert check.status == "PASS"


@pytest.mark.parametrize("version", ["0.46.0\n", "0.46.0banana", "v0.46.0"])
def test_parse_version_matches_the_whole_string(version: str) -> None:
    """A trailing newline or extra text is not a version."""
    assert release_audit.parse_version(version) is None


LATER = FutureChange(
    change="`Cache(ttl=)` defaults to `60`",
    switch_in="0.47.0",
    keep="ttl=None",
    adopt="ttl=60",
)


def test_a_patch_that_adds_a_warning_fails() -> None:
    """A patch never adds a `PENDING` entry, whatever heading lists it."""
    check = release_audit.deprecation_check(
        "0.45.6",
        "0.45.5",
        release_audit.keyed([LATER], {"LATER": LATER}),
        {},
        [],
    )
    assert check.status == "FAIL"
    assert "`LATER`" in check.failures[0]
    minor = release_audit.deprecation_check(
        "0.46.0",
        "0.45.5",
        release_audit.keyed([LATER], {"LATER": LATER}),
        {},
        [],
    )
    assert minor.status == "PASS"


def test_a_minor_that_removes_an_unwarned_name_fails() -> None:
    """A name leaves the public API only after a release warned about it."""
    check = release_audit.api_check(
        "0.44.0", "0.43.1", OLD_API, NEW_API, NEW_API, breaking=1
    )
    assert check.status == "FAIL"
    assert "`grelmicro.Gone`" in check.failures[0]


@pytest.mark.parametrize(
    "entry",
    [
        Removal(old="Gone", use="`New`", removed_in="0.44.0"),
        Rename(old="grelmicro.Gone", new="New", removed_in="0.44.0"),
        Moved(module="grelmicro", homes={"Gone": "x"}, removed_in="0.44.0"),
    ],
)
def test_a_minor_removes_a_name_a_pending_entry_retired(
    entry: Removal | Rename | Moved,
) -> None:
    """A `Rename`, `Removal` or `Moved` at the last tag retires the name."""
    check = release_audit.api_check(
        "0.44.0",
        "0.43.1",
        OLD_API,
        NEW_API,
        NEW_API,
        breaking=1,
        retired=[entry],
    )
    assert check.status == "PASS"


def test_a_removed_member_needs_a_warning_too() -> None:
    """A classmethod gone from a kept class is a lost name."""
    check = release_audit.api_check(
        "0.44.0", "0.43.1", NEW_API, OLD_API, OLD_API, breaking=1
    )
    assert any("`grelmicro.Lock.from_url`" in f for f in check.failures)


DEPRECATION_AT = """
from grelmicro._gone import RemovedName

class FutureChange:
    '''Such as FutureChange(change="`Cron(gate=)` defaults to `leader`").'''

OLDER = Removal(old="OldEnum", use=RemovedName.hint(), removed_in="0.46.0")
{extra}
PENDING: tuple[FutureChange, ...] = (OLDER,{pending})
"""

GATE_AT = (
    'GATE = FutureChange(change="`Cron(gate=)` defaults to `leader`", '
    'switch_in="0.44.0", keep="gate=None", adopt="gate=leader")'
)


def test_load_pending_reads_a_tag_file_as_data() -> None:
    """A file that imports a removed name still loads, and is never run."""
    previous = release_audit.load_pending(
        DEPRECATION_AT.format(extra=GATE_AT, pending=" GATE")
    )
    assert list(previous) == ["OLDER", "GATE"]
    assert release_audit.entry_label(previous["GATE"]) == GATE.change
    assert release_audit.has_breaking_line(
        previous["OLDER"], ["* 💥 `OldEnum` is gone."]
    )
    assert release_audit.load_pending(None) == {}


@pytest.mark.parametrize(
    "source",
    [
        "PENDING = (",
        "PENDING = (*_NOW,)",
        "PENDING = (MISSING,)",
        "ONE = 1\n",
    ],
)
def test_load_pending_refuses_a_file_it_cannot_read(source: str) -> None:
    """A file that is not shaped like a deprecation file is no answer."""
    with pytest.raises(ValueError, match="deprecation"):
        release_audit.load_pending(source)


def test_first_warned_dates_the_entry_not_a_docstring_sharing_its_words() -> (
    None
):
    """The oldest tag whose `PENDING` holds the entry dates its warning."""
    files = {
        "0.43.0": None,
        "0.44.0": DEPRECATION_AT.format(extra="", pending=""),
        "0.44.1": DEPRECATION_AT.format(extra=GATE_AT, pending=" GATE"),
        "0.45.0": DEPRECATION_AT.format(extra=GATE_AT, pending=" GATE"),
    }
    text = (
        "# Changelog\n\n## 0.45.0 - 2026-11-20\n\n"
        "## 0.44.1 - 2026-11-10\n\n## 0.44.0 - 2026-10-01\n\n"
        "## 0.43.0 - 2026-09-01\n"
    )
    warned = release_audit.first_warned(
        "GATE",
        release_audit.load_pending(files["0.45.0"])["GATE"],
        text,
        ["core-0.1.0", *files],
        lambda tag: release_audit.load_pending(files[tag]),
    )
    assert warned == dt.date(2026, 11, 10)


def test_first_warned_stops_at_a_tag_file_it_cannot_read() -> None:
    """An older file that does not read can only date the warning later."""
    files = {
        "0.44.0": "PENDING = (*_BUILT,)",
        "0.44.1": DEPRECATION_AT.format(extra=GATE_AT, pending=" GATE"),
    }
    text = "# Changelog\n\n## 0.44.1 - 2026-11-10\n\n## 0.44.0 - 2026-10-01\n"
    warned = release_audit.first_warned(
        "GATE",
        GATE,
        text,
        list(files),
        lambda tag: release_audit.load_pending(files[tag]),
    )
    assert warned == dt.date(2026, 11, 10)


def test_load_pending_unpacks_a_literal_of_entries() -> None:
    """`*NAME` of a tuple and `*NAME.values()` of a dict read as entries."""
    source = (
        "MOVED = (Moved(module='a.b', homes={'X': 'a'}, removed_in='0.45.0'),)\n"
        "RENAMED = {True: Rename(old='x=True', new='y=1', removed_in='0.45.0')}\n"
        "PENDING = (*MOVED, *RENAMED.values())\n"
    )
    assert list(release_audit.load_pending(source)) == [
        "Moved a.b",
        "Rename x=True",
    ]


def test_deprecation_check_dates_a_switch_by_its_key() -> None:
    """The window reads the first warning of the entry's own constant."""
    asked: list[str] = []

    def warned_on(key: str) -> dt.date:
        asked.append(key)
        return dt.date(2026, 11, 20)

    check = release_audit.deprecation_check(
        "0.46.0",
        "0.45.5",
        {},
        release_audit.keyed([LATER], {"LATER": LATER}),
        ["* 💥 `ttl=None` is gone."],
        warned_on=warned_on,
        today=dt.date(2026, 12, 1),
    )
    assert asked == ["LATER"]
    assert check.status == "FAIL"


def test_every_check_fails_without_a_baseline_tag(changelog_file: str) -> None:
    """With no release tag below the version, nothing was compared."""
    checks = [
        release_audit.changelog_check("0.43.3", None, changelog_file, TODAY),
        release_audit.api_check("0.43.3", None, None, NEW_API, NEW_API, 0),
        release_audit.deprecation_check("0.43.3", None, {}, None, []),
        release_audit.python_check("patch", None, None, PYPROJECT),
    ]
    assert [check.status for check in checks] == ["FAIL"] * 4


def test_api_and_python_checks_fail_without_the_tag_file() -> None:
    """A tag that lacks the file to compare against compares nothing."""
    api = release_audit.api_check("0.43.2", "0.43.1", None, NEW_API, NEW_API, 0)
    python = release_audit.python_check("patch", "0.43.1", None, PYPROJECT)
    assert api.status == python.status == "FAIL"


def test_python_check_fails_an_unreadable_floor_at_the_tag() -> None:
    """A pyproject at the tag with no floor gives nothing to compare."""
    check = release_audit.python_check(
        "patch", "0.43.1", "[project]\n", PYPROJECT
    )
    assert check.status == "FAIL"


def test_at_tag_tells_a_git_error_from_a_missing_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing file is an empty answer, and a git error is no answer."""

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        if args[0] == "ls-tree":
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 0, "x", "")

    monkeypatch.setattr(release_audit, "_git", git)
    assert release_audit._at_tag("0.43.1", "missing.py") is None
    monkeypatch.setattr(
        release_audit,
        "_git",
        lambda *args: subprocess.CompletedProcess(args, 128, "", "fatal"),
    )
    with pytest.raises(release_audit.GitError, match="fatal"):
        release_audit._at_tag("0.43.1", "missing.py")


def _run(
    conclusion: str | None,
    status: str = "completed",
    title: str = f"Release {AUDITED} dry run",
) -> dict[str, Any]:
    """Return one workflow run."""
    return {
        "status": status,
        "conclusion": conclusion,
        "display_title": title,
        "head_sha": "a" * 40,
        "html_url": "https://example.invalid/run",
        "created_at": "2026-10-26T03:00:00Z",
    }


@pytest.mark.parametrize(
    "nightly",
    [
        GitHubError("unreachable: timed out"),
        {"workflow_runs": []},
        {"workflow_runs": [_run(None, "in_progress")]},
        {"workflow_runs": [_run("cancelled")]},
        {"workflow_runs": [_run("skipped")]},
    ],
)
def test_ci_check_fails_without_a_green_nightly(nightly: object) -> None:
    """Only a completed, successful nightly passes."""
    fetch = _fetch(
        {NIGHTLY: nightly, DRY_RUN: {"workflow_runs": [_run("success")]}}
    )
    check = release_audit.ci_check(fetch, "a" * 40, AUDITED)
    assert check.status == "FAIL"
    assert len(check.failures) == 1


@pytest.mark.parametrize(
    "title",
    [
        f"Release {AUDITED}",
        "Release 0.45.9 dry run",
        "Release",
        f"Release {AUDITED}0 dry run",
    ],
)
def test_ci_check_fails_a_dry_run_of_another_version(title: str) -> None:
    """A run at the same commit counts only when it dry runs this version."""
    fetch = _fetch(
        {
            NIGHTLY: _runs("success"),
            DRY_RUN: {"workflow_runs": [_run("success", title=title)]},
        }
    )
    check = release_audit.ci_check(fetch, "a" * 40, AUDITED)
    assert check.status == "FAIL"


def test_ci_check_asks_for_successful_dry_runs_and_no_alerts() -> None:
    """The dry-run query filters on success, and Dependabot is not called."""
    paths: list[str] = []
    answers = {
        NIGHTLY: _runs("success"),
        DRY_RUN: {"workflow_runs": [_run("success")]},
    }

    def fetch(path: str) -> Any:  # noqa: ANN401
        paths.append(path)
        return _fetch(answers)(path)

    check = release_audit.ci_check(fetch, "a" * 40, AUDITED)
    assert check.status == "PASS"
    assert [path.split("?")[0] for path in paths] == [
        f"{NIGHTLY}/runs",
        f"{DRY_RUN}/runs",
    ]
    assert "status=success" in paths[1]
    assert any("Dependabot alerts are checked" in line for line in check.lines)


def test_release_workflow_names_its_version_and_dry_run() -> None:
    """The audit matches a dry run by the run name the workflow sets."""
    workflow = (release_audit.ROOT / ".github/workflows/release.yml").read_text(
        encoding="utf-8"
    )
    assert (
        "run-name: Release ${{ github.event.release.tag_name || inputs.version }}"
        "${{ inputs.dry_run && ' dry run' || '' }}"
    ) in workflow


def test_audit_is_not_ready_when_a_patch_adds_a_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An entry in `PENDING` at `HEAD` and missing at the tag fails a patch."""
    without = re.sub(
        r"(^PENDING\b.*= \(\n)    \w+,\n",
        r"\1",
        CURRENT,
        count=1,
        flags=re.MULTILINE,
    )
    assert without != CURRENT
    code, report = _audit(
        tmp_path,
        monkeypatch,
        capsys,
        released_on="2026-11-25",
        files={release_audit.DEPRECATION: without},
    )
    assert code == 1
    assert "## 3. Deprecations\n\n**FAIL**" in report
    assert "A patch never adds a warning." in report


def test_audit_is_not_ready_when_git_cannot_list_the_tags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No tag list means no baseline, never a quiet pass."""
    code, report = _audit(
        tmp_path,
        monkeypatch,
        capsys,
        released_on="2026-11-25",
        files={},
        listed=False,
    )
    assert code == 1
    assert _statuses(report)[:4] == ["FAIL"] * 4
    assert "git could not list the tags" in report


PROJECT = """
[build-system]
requires = ["builder>=1,<2"]

[project]
dependencies = ["Web_Kit>=2.1"]

[project.optional-dependencies]
db = ["driver[fast]>=3.0; sys_platform != 'win32'", "core>=0.1"]

[dependency-groups]
dev = ["core", "pinned==4.2", "close~=5.1", {include-group = "docs"}]
docs = ["pages>=6"]

[tool.uv.sources]
core = { path = "core" }
"""

UV_LOCK = """
[[package]]
name = "web-kit"
version = "2.5"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "project"
source = { editable = "." }
"""

CARGO_LOCK = """
[[package]]
name = "crate"
version = "1.2.3"
source = "registry+https://github.com/rust-lang/crates.io-index"

[[package]]
name = "core"
version = "0.1.0"
"""


def _knows(**advisories: str) -> Any:  # noqa: ANN401
    """Answer as OSV does, with an advisory for `<name>_<version>` keys."""

    def ask(queries: list[dict[str, Any]]) -> dict[str, Any]:
        keys = [
            f"{query['package']['name']}_{query['version']}".replace(
                "-", "_"
            ).replace(".", "_")
            for query in queries
        ]
        return {
            "results": [
                {"vulns": [{"id": advisories[key]}]}
                if key in advisories
                else {}
                for key in keys
            ]
        }

    return ask


def test_declared_minimums_reads_every_table() -> None:
    """Dependencies, extras, groups and the build system all count."""
    minimums, missing = release_audit.declared_minimums(PROJECT)

    assert {(each.name, each.version) for each in minimums} == {
        ("builder", "1"),
        ("web-kit", "2.1"),
        ("driver", "3.0"),
        ("core", "0.1"),
        ("pinned", "4.2"),
        ("close", "5.1"),
        ("pages", "6"),
    }
    assert missing == []


def test_locked_packages_reads_both_registries() -> None:
    """A package built from the repository is in no registry."""
    found = release_audit.locked_packages(UV_LOCK, CARGO_LOCK)

    assert {(each.ecosystem, each.name, each.version) for each in found} == {
        ("PyPI", "web-kit", "2.5"),
        ("crates.io", "crate", "1.2.3"),
    }


def test_advisory_check_passes_with_no_advisory() -> None:
    """The report says how many versions were asked about."""
    check = release_audit.advisory_check(
        PROJECT, UV_LOCK, CARGO_LOCK, _no_advisory
    )

    assert check.status == "PASS"
    assert check.lines == [
        "- Asked OSV about 7 minimums.",
        "- Asked OSV about 2 locked versions.",
    ]


@pytest.mark.parametrize(
    ("known", "failure"),
    [
        (
            {"web_kit_2_1": "GHSA-1"},
            "the minimum web-kit 2.1 (PyPI) has GHSA-1",
        ),
        (
            {"web_kit_2_5": "GHSA-2"},
            "the locked version web-kit 2.5 (PyPI) has GHSA-2",
        ),
        (
            {"crate_1_2_3": "RUSTSEC-3"},
            "the locked version crate 1.2.3 (crates.io) has RUSTSEC-3",
        ),
        ({"pages_6": "GHSA-4"}, "the minimum pages 6 (PyPI) has GHSA-4"),
    ],
    ids=["minimum", "locked-python", "locked-rust", "group"],
)
def test_advisory_check_fails_a_version_with_an_advisory(
    known: dict[str, str], failure: str
) -> None:
    """One advisory on a declared or a locked version blocks the release."""
    check = release_audit.advisory_check(
        PROJECT, UV_LOCK, CARGO_LOCK, _knows(**known)
    )

    assert check.failures == [failure]


def test_advisory_check_fails_a_requirement_with_no_minimum() -> None:
    """With no minimum every old version is allowed."""
    check = release_audit.advisory_check(
        PROJECT.replace("driver[fast]>=3.0", "driver<9"),
        UV_LOCK,
        CARGO_LOCK,
        _no_advisory,
    )

    assert len(check.failures) == 1
    assert "driver<9" in check.failures[0]
    assert "no minimum" in check.failures[0]


def test_advisory_check_fails_a_lock_with_no_package() -> None:
    """Nothing asked is not nothing found."""
    check = release_audit.advisory_check(
        PROJECT, "package = []", "package = []", _no_advisory
    )

    assert check.failures == ["no locked version was read, so none was checked"]


@pytest.mark.parametrize(
    "answer", [None, [], {}, {"results": []}, {"results": [{}]}]
)
def test_advisory_check_fails_an_answer_that_is_not_complete(
    answer: object,
) -> None:
    """An answer short of one package proves nothing about it."""
    check = release_audit.advisory_check(
        PROJECT, UV_LOCK, CARGO_LOCK, lambda _queries: answer
    )

    assert len(check.failures) == 2  # noqa: PLR2004
    assert all("does not cover" in failure for failure in check.failures)


def test_advisory_check_fails_an_answer_with_more_pages() -> None:
    """A page left unread may hold an advisory."""
    check = release_audit.advisory_check(
        PROJECT,
        UV_LOCK,
        CARGO_LOCK,
        lambda queries: {
            "results": [{"next_page_token": "x"} for _ in queries]
        },
    )

    assert check.status == "FAIL"


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.URLError("no route"),
        TimeoutError("timed out"),
        http.client.IncompleteRead(b""),
        ValueError("not JSON"),
    ],
    ids=["unreachable", "timeout", "cut-off", "not-json"],
)
def test_audit_fails_when_osv_cannot_be_reached(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
) -> None:
    """No answer is a failure, and the other checks still run."""

    def refuse(*_args: object, **_options: object) -> None:
        raise error

    monkeypatch.setattr(release_audit.urllib.request, "urlopen", refuse)

    code, report = _audit(
        tmp_path,
        monkeypatch,
        capsys,
        released_on="2026-11-25",
        files={},
        ask=release_audit.osv,
    )

    assert code == 1
    assert _statuses(report)[-2:] == ["FAIL", "NOT READY"]
    assert "could not ask OSV about each minimum: unreachable" in report
    assert "could not ask OSV about each locked version" in report


def test_osv_posts_the_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only names and versions are sent."""
    sent: list[Any] = []

    def answer(request: urllib.request.Request, timeout: float) -> io.BytesIO:
        assert timeout > 0
        assert isinstance(request.data, bytes)
        sent.append((request.full_url, json.loads(request.data)))
        return io.BytesIO(b'{"results": [{}]}')

    monkeypatch.setattr(release_audit.urllib.request, "urlopen", answer)
    query = release_audit.Package("PyPI", "web-kit", "2.1").query()

    assert release_audit.osv([query]) == {"results": [{}]}
    assert sent == [(release_audit.OSV, {"queries": [query]})]


def test_every_requirement_of_this_project_has_a_minimum() -> None:
    """A requirement with none would allow every old version."""
    text = (release_audit.ROOT / release_audit.PYPROJECT).read_text(
        encoding="utf-8"
    )

    minimums, missing = release_audit.declared_minimums(text)

    assert minimums
    assert missing == []


@pytest.mark.parametrize(
    ("last", "body", "expected"),
    [
        ("0.45.9", BODY, "0.46.0"),
        ("0.45.9", "### Fixed\n* 🐛 A fix.\n", "0.45.10"),
        ("0.45.9", "", "0.45.10"),
        ("1.2.3", BODY, "2.0.0"),
    ],
)
def test_next_release_takes_a_minor_for_a_break_before_1_0(
    last: str, body: str, expected: str
) -> None:
    """A Breaking entry takes the next minor before 1.0, else the next patch."""
    assert release_audit.next_release(last, body) == expected


def _tags_merged(
    monkeypatch: pytest.MonkeyPatch, tags: str, snapshot: str | None = None
) -> None:
    """Answer git with `tags` as the tags `HEAD` contains.

    `snapshot` is the public API snapshot at the tag, the committed one when
    None. The deprecation file at the tag is the current one.
    """

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        out = ""
        if args[:2] == ("tag", "--list"):
            out = tags
        elif args[0] == "ls-tree":
            out = args[-1]
        elif args[0] == "show":
            path = args[1].split(":", 1)[1]
            if path == release_audit.SNAPSHOT and snapshot is not None:
                out = snapshot
            else:
                out = (release_audit.ROOT / path).read_text(encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(release_audit, "_git", git)


def test_api_gate_cannot_run_in_a_clone_without_release_tags(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """No release tag means no baseline, so the gate stops, never passes."""
    # Arrange
    _tags_merged(monkeypatch, "core-0.1.0\n")

    # Act
    code = release_audit.api_gate()

    # Assert
    assert code == 2  # noqa: PLR2004
    assert "git fetch --tags origin" in capsys.readouterr().err


def test_api_gate_passes_a_surface_equal_to_the_tag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The committed surface at the tag removes nothing, so the gate passes."""
    # Arrange
    _patch_changelog(
        tmp_path, monkeypatch, f"# Changelog\n\n## Unreleased\n\n{BODY}"
    )
    _tags_merged(monkeypatch, "0.45.1\n0.45.2\ncore-0.1.0\n")

    # Act
    code = release_audit.api_gate()

    # Assert
    assert code == 0
    assert "as 0.46.0, against 0.45.2" in capsys.readouterr().out


def test_api_gate_fails_a_name_removed_with_no_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A name in the tag's snapshot and gone now, unwarned, fails the gate."""
    # Arrange
    surface = json.loads(
        (release_audit.ROOT / release_audit.SNAPSHOT).read_text(
            encoding="utf-8"
        )
    )
    surface["grelmicro"]["NeverWarned"] = None
    _patch_changelog(
        tmp_path, monkeypatch, f"# Changelog\n\n## Unreleased\n\n{BODY}"
    )
    _tags_merged(monkeypatch, "0.45.2\n", json.dumps(surface))

    # Act
    code = release_audit.api_gate()

    # Assert
    assert code == 1
    assert "`grelmicro.NeverWarned`" in capsys.readouterr().out


def _origin(tmp_path: Path) -> tuple[Path, Any]:
    """Return a clone with one commit on `main` at its `origin`, and its git."""
    work = tmp_path / "work"

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            ["git", *args],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
            cwd=work,
        )

    subprocess.run(  # noqa: S603
        ["git", "init", "-q", "--bare", str(tmp_path / "origin.git")],  # noqa: S607
        check=True,
    )
    subprocess.run(  # noqa: S603
        ["git", "init", "-q", "-b", "main", str(work)],  # noqa: S607
        check=True,
    )
    for key, value in (
        ("user.name", "Test"),
        ("user.email", "test@example.invalid"),
        ("commit.gpgsign", "false"),
    ):
        git("config", key, value)
    git("commit", "-q", "--allow-empty", "-m", "first")
    git("remote", "add", "origin", str(tmp_path / "origin.git"))
    git("push", "-q", "origin", "main")
    return work, git


def test_head_check_passes_main_while_its_line_has_no_release_branch(
    tmp_path: Path,
) -> None:
    """With no `release/0.43` on origin, the patch is cut from `main`."""
    _, git = _origin(tmp_path)
    assert release_audit.head_check("0.43.2", git) == ("main", None)


def test_head_check_passes_the_release_branch_of_its_line(
    tmp_path: Path,
) -> None:
    """With `release/0.43` on origin, its tip is what would be tagged."""
    _, git = _origin(tmp_path)
    git("switch", "-q", "-c", "release/0.43")
    git("commit", "-q", "--allow-empty", "-m", "patch")
    git("push", "-q", "origin", "release/0.43")
    assert release_audit.head_check("0.43.2", git) == ("release/0.43", None)


def test_head_check_refuses_main_while_its_line_has_a_release_branch(
    tmp_path: Path,
) -> None:
    """`main` already holds the next minor once the release branch is cut."""
    _, git = _origin(tmp_path)
    git("switch", "-q", "-c", "release/0.43")
    git("commit", "-q", "--allow-empty", "-m", "patch")
    git("push", "-q", "origin", "release/0.43")
    git("switch", "-q", "main")
    assert release_audit.head_check("0.43.2", git) == (
        "release/0.43",
        (
            "HEAD is not origin/release/0.43, so this is not what would be"
            " tagged. origin has release/0.43; delete it if the breaking"
            " window is closed"
        ),
    )


@pytest.mark.parametrize("branch", ["main", "release/0.43"])
def test_head_check_refuses_a_head_on_neither_branch(
    tmp_path: Path, branch: str
) -> None:
    """A commit that no branch on origin points at is never tagged."""
    _, git = _origin(tmp_path)
    if branch != "main":
        git("push", "-q", "origin", f"main:{branch}")
    git("commit", "-q", "--allow-empty", "-m", "local only")
    stale = (
        f". origin has {branch}; delete it if the breaking window is closed"
        if branch != "main"
        else ""
    )
    assert release_audit.head_check("0.43.2", git) == (
        branch,
        f"HEAD is not origin/{branch}, so this is not what would be tagged"
        + stale,
    )


def test_head_check_refuses_when_origin_cannot_be_read(tmp_path: Path) -> None:
    """An unreadable origin never reads as a match."""
    _, git = _origin(tmp_path)
    git("remote", "set-url", "origin", str(tmp_path / "missing.git"))
    branch, problem = release_audit.head_check("0.43.2", git)
    assert branch is None
    assert problem is not None
    assert problem.startswith("could not read origin")


def test_release_recipes_take_the_branch_of_the_version() -> None:
    """The preflight and the printed commands use the branch of the line."""
    justfile = (release_audit.ROOT / "justfile").read_text(encoding="utf-8")
    assert 'tools/release_audit.py head "{{version}}"' in justfile
    assert 'tools/release_audit.py branch "{{version}}"' in justfile
    assert "--ref main" not in justfile
    assert "--ref $branch " in justfile


def test_ci_runs_on_release_branches_with_no_new_right() -> None:
    """A release branch gets CI, and CI never gets a deploy or write right."""
    text = (release_audit.ROOT / ".github/workflows/ci.yml").read_text(
        encoding="utf-8"
    )
    on = text.split("\npermissions:", 1)[0]
    assert on.count("      - release/**") == 2  # noqa: PLR2004
    for right in (r"id-token:", r"pages:", r"contents: write", r"environment:"):
        assert not re.search(rf"^\s*{right}", text, re.MULTILINE), right


NOTE = "origin has no release/0.43, so 0.43.2 is cut from main\n"


@pytest.mark.parametrize(
    ("argv", "result", "code", "out", "err"),
    [
        (["branch", "0.43.2"], ("main", "off"), 0, "main\n", NOTE),
        (["head", "0.43.2"], ("main", None), 0, "main\n", NOTE),
        (["head", "0.44.0"], ("main", None), 0, "main\n", ""),
        (["head", "0.43.2"], ("release/0.43", None), 0, "release/0.43\n", ""),
        (["head", "0.43.2"], ("main", "off"), 1, "", "off\n"),
        (["branch", "0.43.2"], (None, "no origin"), 1, "", "no origin\n"),
        (
            ["branch", "v1"],
            ("main", None),
            2,
            "",
            "'v1' is not a release version.\n",
        ),
    ],
)
def test_branch_commands_print_the_branch_or_why_not(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    result: tuple[str | None, str | None],
    code: int,
    out: str,
    err: str,
) -> None:
    """`branch` prints the branch, and `head` also refuses an off `HEAD`."""
    monkeypatch.setattr(release_audit, "head_check", lambda _version: result)
    monkeypatch.setattr("sys.argv", ["release_audit.py", *argv])
    assert release_audit.main() == code
    assert capsys.readouterr() == (out, err)


@pytest.mark.parametrize(
    ("version", "branch", "note"),
    [
        ("0.43.2", "main", "no release/0.43, so 0.43.2 is cut from main"),
        ("0.44.0", "main", None),
        ("0.43.2", "release/0.43", None),
    ],
)
def test_fallback_note_names_a_patch_cut_from_main(
    version: str, branch: str, note: str | None
) -> None:
    """A patch that finds no release branch says so, a minor never does."""
    assert release_audit.fallback_note(version, branch) == note


def test_commit_check_says_when_a_patch_falls_back_to_main() -> None:
    """A missing or misnamed release branch is named in the report."""
    check = release_audit.commit_check(
        "0.43.2",
        SHA,
        "",
        _fetch({**NO_RELEASE, MAIN: _main_at(SHA), REMOTE_TAGS: _tags(*TAGS)}),
        TAGS,
    )
    assert check.status == "PASS"
    assert (
        "- GitHub has no release/0.43, so 0.43.2 is cut from main."
        in check.lines
    )


@pytest.mark.parametrize(
    ("heading", "entry"),
    [
        ("###  Breaking", "* 💥 A break."),
        ("### breaking", "* 💥 A break."),
        ("### BREAKING", "* 💥 A break."),
        ("### Breaking changes", "* 💥 A break."),
        ("### Deprecations", "* 🗑️ A warning."),
        ("### Removals", "* 🔥 A removal."),
        ("### Changed", "* 💥 A break."),
        ("### Fixed", "* 💥 A break."),
    ],
)
def test_changelog_check_fails_a_patch_by_the_rule_the_cut_uses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, heading: str, entry: str
) -> None:
    """The audit refuses every patch the cut refuses."""
    text = _patch_changelog(
        tmp_path,
        monkeypatch,
        f"# Changelog\n\n## 0.43.2 - {TODAY}\n\n### Fixed\n\n* 🐛 A fix.\n\n"
        f"{heading}\n\n{entry}\n\n## 0.43.1 - 2026-10-25\n",
    )
    check = release_audit.changelog_check("0.43.2", "0.43.1", text, TODAY)
    assert any(
        failure.startswith("a patch carries") for failure in check.failures
    )


@pytest.mark.parametrize(
    ("version", "body"),
    [
        ("0.44.0", "### Breaking\n\n* 💥 A break.\n"),
        (
            "0.43.2",
            (
                "### Fixed\n\n* 🐛 A fix.\n\n```md\n### Breaking\n\n"
                "* 💥 Not an entry.\n```\n\n### Breaking\n"
            ),
        ),
    ],
)
def test_changelog_check_passes_what_the_cut_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str, body: str
) -> None:
    """A minor's break, a code block and an empty heading pass the patch rule."""
    text = _patch_changelog(
        tmp_path,
        monkeypatch,
        f"# Changelog\n\n## {version} - {TODAY}\n\n{body}\n"
        "## 0.43.1 - 2026-10-25\n",
    )
    check = release_audit.changelog_check(version, "0.43.1", text, TODAY)
    assert not [f for f in check.failures if f.startswith("a patch carries")]


@pytest.mark.parametrize(
    ("heading", "named"),
    [
        ("###Deprecated", "`###Deprecated`"),
        ("#### Deprecated", "`#### Deprecated`"),
        ("### Upgrading", "`### Upgrading`"),
    ],
)
def test_changelog_check_fails_a_patch_heading_no_release_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, heading: str, named: str
) -> None:
    """The audit names the heading to rename, as the cut does."""
    text = _patch_changelog(
        tmp_path,
        monkeypatch,
        f"# Changelog\n\n## 0.43.2 - {TODAY}\n\n### Fixed\n\n* 🐛 A fix.\n\n"
        f"{heading}\n\n* 🗑️ An entry.\n\n## 0.43.1 - 2026-10-25\n",
    )
    check = release_audit.changelog_check("0.43.2", "0.43.1", text, TODAY)
    assert any(
        named in failure and "Rename" in failure for failure in check.failures
    )


@pytest.mark.parametrize(
    "heading", ["### Features", "### Fixes", "### Performance"]
)
def test_changelog_check_passes_a_patch_under_an_old_heading_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, heading: str
) -> None:
    """A patch may ship features, fixes and performance work."""
    text = _patch_changelog(
        tmp_path,
        monkeypatch,
        f"# Changelog\n\n## 0.43.2 - {TODAY}\n\n{heading}\n\n* ✨ An entry.\n\n"
        "## 0.43.1 - 2026-10-25\n",
    )
    check = release_audit.changelog_check("0.43.2", "0.43.1", text, TODAY)
    assert check.failures == []


@pytest.mark.parametrize(
    ("line", "refused"),
    [
        (" ### Deprecated", True),
        ("   ### Deprecated", True),
        ("    ### Deprecated", False),
        ("  #1590 and its cousins.", False),
    ],
)
def test_changelog_check_reads_a_patch_heading_as_markdown_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, line: str, *, refused: bool
) -> None:
    """An indented heading fails, a wrapped issue number or code does not."""
    text = _patch_changelog(
        tmp_path,
        monkeypatch,
        f"# Changelog\n\n## 0.43.2 - {TODAY}\n\n### Fixed\n\n* 🐛 A fix.\n"
        f"{line}\n\n## 0.43.1 - 2026-10-25\n",
    )
    check = release_audit.changelog_check("0.43.2", "0.43.1", text, TODAY)
    failed = any("Rename" in failure for failure in check.failures)
    assert failed is refused


HIDDEN = [
    ("#Deprecated\n\n* 🗑️ A warning.\n", "unspaced h1"),
    ("#1590 was the cause.\n\n* 🗑️ A warning.\n", "issue number at the margin"),
    ("```\n### Breaking\n\n* 💥 A break.\n", "fence never closed"),
    (
        "```\ncode\n~~~\n\n### Deprecated\n\n* 🗑️ A warning.\n",
        "backticks closed with tildes",
    ),
    (
        "    ```\n\n### Deprecated\n\n* 🗑️ A warning.\n",
        "four spaces and backticks",
    ),
    (
        "* 🐛 A fix:\n\n    ```py\n    code\n\n### Deprecated\n\n* 🗑️ A warning.\n",
        "fence in a list item",
    ),
    (
        "```py`x\n\n### Deprecated\n\n* 🗑️ A warning.\n",
        "backtick in the info text",
    ),
]
"""Section text that once hid an entry or a heading from the patch rule."""


@pytest.mark.parametrize(
    ("hidden", "case"), HIDDEN, ids=[case for _, case in HIDDEN]
)
def test_changelog_check_fails_a_patch_that_hides_an_entry_from_the_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hidden: str, case: str
) -> None:
    """The audit reads what the cut reads, so it fails the same sections."""
    text = _patch_changelog(
        tmp_path,
        monkeypatch,
        f"# Changelog\n\n## 0.43.2 - {TODAY}\n\n### Fixed\n\n* 🐛 A fix.\n\n"
        f"{hidden}\n## 0.43.1 - 2026-10-25\n",
    )
    check = release_audit.changelog_check("0.43.2", "0.43.1", text, TODAY)
    assert check.status == "FAIL", case
