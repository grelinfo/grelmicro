"""The release audit reports what would make a release wrong.

A release tag is immutable, so the audit is read before one is cut. These
hold its pure parts to the release policy: a patch never breaks and keeps
the public API, a deprecation due at the version blocks it, a changed
default waits four weeks after its first warning, the Python floor keeps
three versions, and the CI checks read the GitHub answers they are given.
"""

import datetime as dt
import re
import subprocess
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


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("patch", ["Breaking"]),
        ("minor", []),
        ("major", []),
    ],
)
def test_patch_violations_hold_a_patch_to_no_break(
    kind: release_audit.Kind, expected: list[str]
) -> None:
    """A patch may not carry Breaking or Deprecated entries."""
    counts = release_audit.count_entries(BODY)
    assert release_audit.patch_violations(kind, counts) == expected


def test_a_patch_of_features_and_fixes_passes_the_policy() -> None:
    """Added, Changed, Fixed, Security, Docs and Internal may ship in a patch."""
    counts = release_audit.count_entries(
        "### Added\n* ✨ w\n### Changed\n* ⚡️ v\n### Fixed\n* 🐛 x\n"
        "### Security\n* 🔒 s\n### Internal\n* y\n"
    )
    assert release_audit.patch_violations("patch", counts) == []


def test_a_patch_with_a_new_warning_fails_the_policy() -> None:
    """A Deprecated entry announces a change, so it waits for a minor."""
    counts = release_audit.count_entries("### Deprecated\n* 🗑️ x\n")
    assert release_audit.patch_violations("patch", counts) == ["Deprecated"]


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
        )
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


def test_changelog_check_fails_a_dash_breaking_entry_in_a_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `- ` bullet is not an entry, so the changelog does not parse.

    A Breaking entry written with `- ` counted as zero everywhere, so a
    patch could carry a break no reader ever saw.
    """
    text = _patch_changelog(
        tmp_path,
        monkeypatch,
        f"# Changelog\n\n## 0.43.2 - {TODAY}\n\n### Breaking\n\n"
        f"- 💥 A dash break.\n\n### Fixed\n\n* 🐛 A fix.\n",
    )
    check = release_audit.changelog_check("0.43.2", "0.43.1", text, TODAY)
    assert check.status == "FAIL"
    assert "`- ` bullet is not an entry" in check.failures[0]


def test_changelog_check_passes_a_fenced_example_as_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fenced diff block is content, never an entry or a parse error.

    The `- ` and `+ ` lines a fenced diff carries must not trip the rule
    that refuses a `- ` bullet, and must not be counted.
    """
    text = _patch_changelog(
        tmp_path,
        monkeypatch,
        f"# Changelog\n\n## 0.43.2 - {TODAY}\n\n### Changed\n\n"
        f"* ♻️ A change.\n\n```diff\n- old\n+ new\n```\n",
    )
    check = release_audit.changelog_check("0.43.2", "0.43.1", text, TODAY)
    assert check.status == "PASS"
    assert release_audit.count_entries(
        release_audit.release_body("0.43.2", text)[1]
    ) == {
        "Breaking": 0,
        "Added": 0,
        "Changed": 1,
        "Deprecated": 0,
        "Fixed": 0,
        "Security": 0,
        "Docs": 0,
        "Internal": 0,
    }


def test_parse_version_matches_the_whole_string() -> None:
    """A trailing newline or extra text is not a version the audit accepts."""
    assert release_audit.parse_version("0.43.2") == (0, 43, 2)
    assert release_audit.parse_version("0.43.2\n") is None
    assert release_audit.parse_version("0.43.2banana") is None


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
    """A minor may break, as long as the changelog says so."""
    check = release_audit.api_check(
        "0.44.0", "0.43.1", OLD_API, NEW_API, NEW_API, breaking=1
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


def test_python_check_warns_without_the_tag_file() -> None:
    """No pyproject at the tag leaves nothing to compare."""
    check = release_audit.python_check("minor", None, None, PYPROJECT)
    assert check.status == "WARN"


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
    check = release_audit.ci_check(fetch, "a" * 40)
    assert check.status == "PASS"
    assert "- Dependabot alerts: not checked" in check.lines


def test_ci_check_fails_a_red_nightly_and_a_missing_dry_run() -> None:
    """A failed nightly and no green dry run each fail."""
    fetch = _fetch({NIGHTLY: _runs("failure"), DRY_RUN: _runs()})
    check = release_audit.ci_check(fetch, "a" * 40)
    assert check.failures == [
        "the latest nightly concluded failure",
        f"no successful `release.yml` dry run at `{'a' * 8}`",
    ]


def test_ci_check_warns_on_a_cancelled_nightly() -> None:
    """A cancelled nightly proves nothing, which is not a failure."""
    fetch = _fetch({NIGHTLY: _runs("cancelled"), DRY_RUN: _runs("success")})
    assert release_audit.ci_check(fetch, "a" * 40).status == "WARN"


def test_ci_check_reports_a_rate_limit_without_passing() -> None:
    """An unreachable API never reads as a green dry run."""
    limited = GitHubError("rate limited until 04:00 UTC")
    fetch = _fetch({NIGHTLY: limited, DRY_RUN: limited})
    check = release_audit.ci_check(fetch, "a" * 40)
    assert check.status == "FAIL"
    assert "rate limited" in check.warnings[0]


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


def test_load_pending_runs_a_deprecation_file_that_reads_its_own_path() -> None:
    """The file of a release runs with `__file__` set, as an imported module does."""
    source = (
        "from pathlib import Path\n"
        "_PACKAGE_DIR = Path(__file__).parent\n"
        "ONE = 'one'\n"
        "PENDING = (ONE,)\n"
    )

    assert release_audit._load_pending(source) == {"ONE": "one"}
    assert release_audit._load_pending(None) == {}


SHA = "a" * 40
MAIN = "/git/ref/heads/main"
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
        _fetch({MAIN: _main_at(SHA), REMOTE_TAGS: _tags(*TAGS)}),
        TAGS,
    )
    assert check.status == "PASS"


def test_commit_check_fails_a_dirty_tree() -> None:
    """Uncommitted files are not what the tag would hold."""
    check = release_audit.commit_check(
        "0.43.2",
        SHA,
        " M docs/changelog.md\n?? notes.md\n",
        _fetch({MAIN: _main_at(SHA), REMOTE_TAGS: _tags(*TAGS)}),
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
        _fetch({MAIN: _main_at("b" * 40), REMOTE_TAGS: _tags(*TAGS)}),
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
        _fetch({MAIN: answer, REMOTE_TAGS: _tags(*TAGS)}),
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
        _fetch({MAIN: _main_at(SHA), REMOTE_TAGS: _tags(*TAGS)}),
        TAGS,
    )
    assert check.failures == [message]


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


CHECKS = 6
"""The number of checks the audit report holds, before its summary."""

AUDITED = "0.45.3"
RELEASED = "0.45.2"
GATED = "_release_audit_previous_deprecation"


def _audit_git(monkeypatch: pytest.MonkeyPatch, files: dict[str, str]) -> None:
    """Answer the audit's git calls for a clean `HEAD` one patch after a tag.

    `files` maps a path to its content at the tag. Any other file is read
    from the working tree.
    """

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        out = ""
        if args[:2] == ("tag", "--list"):
            out = f"0.45.1\n{RELEASED}\ncore-0.1.0\n"
        elif args == ("rev-parse", "HEAD"):
            out = SHA
        elif args[0] == "show":
            path = args[1].split(":", 1)[1]
            out = files.get(path) or (release_audit.ROOT / path).read_text(
                encoding="utf-8"
            )
        elif args[0] == "log":
            out = "c" * 40
        elif args[:2] == ("tag", "--contains"):
            out = "0.45.1\n"
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(release_audit, "_git", git)


def _audit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    released_on: str,
    files: dict[str, str],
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
    _audit_git(monkeypatch, files)
    fetch = _fetch(
        {
            NIGHTLY: _runs("success"),
            DRY_RUN: _runs("success"),
            MAIN: _main_at(SHA),
            REMOTE_TAGS: _tags("0.45.1", RELEASED),
        }
    )
    code = release_audit.audit(AUDITED, fetch)
    return code, capsys.readouterr().out


def _statuses(report: str) -> list[str]:
    """Return the status line of every check in `report`, in order."""
    return re.findall(
        r"^\*\*(PASS|WARN|FAIL|READY|NOT READY)\*\*$", report, re.MULTILINE
    )


SWITCHED = (
    "from grelmicro._deprecation import *  # noqa: F403\n"
    "from grelmicro._deprecation import PENDING as _NOW, FutureChange\n"
    "PENDING = (*_NOW, FutureChange(change='`x` changes', switch_in='0.46.0',"
    " keep='x=1', adopt='x=2'))\n"
)


def test_audit_reports_every_check_of_a_clean_patch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A clean patch at main's commit prints six checks and READY."""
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


def test_first_warned_is_unknown_without_a_dated_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A warning release with no dated section cannot date the warning."""
    _audit_git(monkeypatch, {})
    text = "# Changelog\n\n## 0.45.1\n\n* 🐛 Undated.\n"
    assert release_audit._first_warned(GATE, text) is None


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
        ("(a) -> None", "not a signature", "changed"),
        ("(a) -> None", "(a) None", "changed"),
        ("(a", "(a) -> None", "changed"),
    ],
)
def test_signature_change_compares_parameters(
    old: str, new: str, expected: str
) -> None:
    """Only a new optional keyword-only parameter is an addition."""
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
        _fetch({MAIN: _main_at(SHA), REMOTE_TAGS: _tags("0.43.1", "0.43.2")}),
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
        _fetch({MAIN: _main_at(SHA), REMOTE_TAGS: answer}),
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
        _fetch({MAIN: _main_at(SHA), REMOTE_TAGS: _tags("0.43.0", "0.43.1")}),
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


def test_unchanged_entry_loaded_from_a_tag_is_not_reworded() -> None:
    """The tag's file runs as its own module, so its classes are new ones."""
    source = (release_audit.ROOT / release_audit.DEPRECATION).read_text(
        encoding="utf-8"
    )
    previous = release_audit._load_pending(source)
    assert previous is not None
    current = release_audit.keyed(_deprecation.PENDING, vars(_deprecation))
    assert release_audit.revised(previous, current) == []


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
            MAIN: _main_at(SHA),
            REMOTE_TAGS: _tags("0.45.1", RELEASED),
        }
    )
    code = release_audit.audit(AUDITED, fetch)
    report = capsys.readouterr().out
    assert code == 1
    assert len(_statuses(report)) == CHECKS + 1
    assert "## 1. Version and changelog\n\n**FAIL**" in report
    assert "could not read `docs/changelog.md`" in report
