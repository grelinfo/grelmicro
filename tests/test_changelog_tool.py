"""The changelog writer produces what the changelog checker demands.

`release` renames the `Unreleased` heading and `check` gates the tag on
that rename having happened. They share one parser so they cannot disagree
about the format, and this holds them to it: whatever the writer emits, the
checker accepts.

The rename was the one manual step in the release procedure, and a release
tag is immutable, so getting it wrong costs a version.
"""

import datetime as dt
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import changelog

TODAY = dt.datetime.now(tz=dt.UTC).date().isoformat()

SAMPLE = """# Changelog

## Unreleased

### Breaking

* 💥 Something that breaks.

## 0.39.0 - 2026-08-16

### Added

* ✨ Something older.
"""


@pytest.fixture
def changelog_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the tool at a throwaway changelog."""
    path = tmp_path / "changelog.md"
    path.write_text(SAMPLE, encoding="utf-8")
    monkeypatch.setattr(changelog, "CHANGELOG", path)
    return path


def test_release_then_check_agree(changelog_file: Path) -> None:
    """Whatever the writer emits, the checker accepts.

    This is the reason both live in one tool. A separate writer could
    format a heading the checker rejects, and the failure would land at
    release time.
    """
    assert changelog.release("0.40.0", TODAY) == 0
    assert f"## 0.40.0 - {TODAY}" in changelog_file.read_text(encoding="utf-8")
    assert changelog.check("0.40.0", TODAY) == 0


def test_release_is_idempotent(changelog_file: Path) -> None:
    """Re-running after a later step failed does not corrupt the file."""
    assert changelog.release("0.40.0", TODAY) == 0
    first = changelog_file.read_text(encoding="utf-8")
    assert changelog.release("0.40.0", TODAY) == 0
    assert changelog_file.read_text(encoding="utf-8") == first


def test_release_refuses_to_rewrite_a_released_section(
    changelog_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version already cut is never rewritten.

    A tag is immutable, so its changelog section is too. Rewriting one
    would describe a release that shipped something else.

    `is_tagged` is pinned rather than left to the clone: CI checks out
    shallow, so the real call answers "not tagged" for a version that
    shipped, and this test passed locally while the guard it covers was
    absent in CI.
    """
    monkeypatch.setattr(changelog, "is_tagged", lambda _version: True)
    assert changelog.release("0.39.0", TODAY) == 1
    assert "## 0.39.0 - 2026-08-16" in changelog_file.read_text(
        encoding="utf-8"
    )


def test_release_refuses_without_an_unreleased_section(
    changelog_file: Path,
) -> None:
    """Nothing to cut is a failure, not a silent success."""
    changelog_file.write_text(
        SAMPLE.replace(
            "## Unreleased\n\n### Breaking\n\n* 💥 Something that breaks.\n\n",
            "",
        ),
        encoding="utf-8",
    )
    assert changelog.release("0.40.0", TODAY) == 1


def test_release_refuses_an_empty_unreleased_section(
    changelog_file: Path,
) -> None:
    """An empty section would cut a release describing nothing."""
    changelog_file.write_text(
        "# Changelog\n\n## Unreleased\n\n## 0.39.0 - 2026-08-16\n\n### Added\n\n* ✨ Old.\n",
        encoding="utf-8",
    )
    assert changelog.release("0.40.0", TODAY) == 1


@pytest.mark.usefixtures("changelog_file")
def test_check_rejects_a_changelog_still_saying_unreleased() -> None:
    """The gate that makes the rename impossible to forget."""
    assert changelog.check("0.40.0", TODAY) == 1


@pytest.mark.usefixtures("changelog_file")
def test_notes_returns_the_body_that_becomes_the_release() -> None:
    """The GitHub Release body is the section, so it must survive the cut."""
    assert changelog.release("0.40.0", TODAY) == 0
    assert changelog.notes("0.40.0") == 0


def test_a_cut_section_keeps_its_date_until_tagged(
    changelog_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cut that merges the next day passes without a new pull request.

    Re-dating the section on the second run left the tree dirty on `main`,
    so `just release` asked for another changelog pull request, every time
    one merged after midnight.
    """
    monkeypatch.setattr(changelog, "is_tagged", lambda _version: False)
    assert changelog.release("0.40.0", "2026-08-17") == 0
    cut = changelog_file.read_text(encoding="utf-8")
    assert changelog.release("0.40.0", "2026-08-18") == 0
    assert changelog_file.read_text(encoding="utf-8") == cut
    assert changelog.check("0.40.0", "2026-08-18") == 0


@pytest.mark.parametrize(
    ("date", "message"),
    [
        ("2026-08-19", "after today"),
        ("2026-08-15", "before the newest released section, 0.39.0"),
        ("2026-02-31", "not a valid date"),
    ],
)
def test_check_refuses_a_date_out_of_range(
    changelog_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    date: str,
    message: str,
) -> None:
    """A future date, a date before the last release or no real date fails."""
    monkeypatch.setattr(changelog, "is_tagged", lambda _version: False)
    changelog_file.write_text(
        SAMPLE.replace("## Unreleased", f"## 0.40.0 - {date}"),
        encoding="utf-8",
    )
    assert changelog.check("0.40.0", "2026-08-18") == 1
    assert message in capsys.readouterr().err


def test_check_accepts_a_cut_dated_the_day_of_the_last_release(
    changelog_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two releases on one day, the second checked days later, pass."""
    monkeypatch.setattr(changelog, "is_tagged", lambda _version: False)
    changelog_file.write_text(
        SAMPLE.replace("## Unreleased", "## 0.40.0 - 2026-08-16"),
        encoding="utf-8",
    )
    assert changelog.check("0.40.0", "2026-08-18") == 0


def test_check_refuses_an_earlier_date_once_tagged(
    changelog_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A tagged version is not cut again on a later day."""
    monkeypatch.setattr(changelog, "is_tagged", lambda _version: True)
    changelog_file.write_text(
        SAMPLE.replace("## Unreleased", "## 0.40.0 - 2026-08-17"),
        encoding="utf-8",
    )
    assert changelog.check("0.40.0", "2026-08-17") == 0
    assert changelog.check("0.40.0", "2026-08-18") == 1
    assert "0.40.0 is already tagged" in capsys.readouterr().err


def test_a_tagged_section_is_never_rewritten(
    changelog_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tag is immutable, so the section describing it is too."""
    monkeypatch.setattr(changelog, "is_tagged", lambda _version: True)
    assert changelog.release("0.40.0", "2026-08-17") == 0
    assert changelog.release("0.40.0", "2026-08-18") == 1
    assert "## 0.40.0 - 2026-08-17" in changelog_file.read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize("version", ["v0.40.0", "0.40", "release-1", "1.0.0.0"])
@pytest.mark.usefixtures("changelog_file")
def test_release_refuses_a_version_that_is_not_a_tag(version: str) -> None:
    """`v0.40.0` is natural to type and every tag here is bare.

    Writing it produced a heading `check` then accepted, so the mistake
    reached the printed `gh release create` line.
    """
    assert changelog.release(version, TODAY) == 1


def test_a_heading_with_trailing_space_is_still_rewritten(
    changelog_file: Path,
) -> None:
    """The writer goes through the pattern the parser matches.

    A literal string replace missed `## Unreleased ` while `sections`
    found it, so the cut reported success and changed nothing, and the
    failure surfaced two steps later as "no section for 0.40.0".
    """
    changelog_file.write_text(
        SAMPLE.replace("## Unreleased", "## Unreleased "), encoding="utf-8"
    )
    assert changelog.release("0.40.0", TODAY) == 0
    assert changelog.check("0.40.0", TODAY) == 0


def test_a_section_of_only_headings_is_not_entries(
    changelog_file: Path,
) -> None:
    """A release body that is a bare sub-heading describes nothing."""
    changelog_file.write_text(
        "# Changelog\n\n## Unreleased\n\n### Added\n\n"
        "## 0.39.0 - 2026-08-16\n\n### Added\n\n* ✨ Old.\n",
        encoding="utf-8",
    )
    assert changelog.release("0.40.0", TODAY) == 1


def test_entries_added_after_the_cut_are_reported(
    changelog_file: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """They ship inside the tag while the notes say nothing about them."""
    monkeypatch.setattr(changelog, "is_tagged", lambda _version: False)
    assert changelog.release("0.40.0", TODAY) == 0
    text = changelog_file.read_text(encoding="utf-8")
    changelog_file.write_text(
        text.replace(
            f"## 0.40.0 - {TODAY}",
            "## Unreleased\n\n### Added\n\n* ✨ Merged after the cut.\n\n## 0.40.0 - "
            + TODAY,
        ),
        encoding="utf-8",
    )
    assert changelog.release("0.40.0", TODAY) == 0
    assert "added under 'Unreleased' after the cut" in capsys.readouterr().err


@pytest.mark.usefixtures("changelog_file")
def test_an_undated_section_is_dated_rather_than_skipped(
    changelog_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A heading added by hand carries no date, and must still be cut.

    Re-dating was built from the date it read, so an undated heading made
    it look for `- None`, match nothing, and report success anyway. The
    failure then surfaced at `check`, two steps from the cause.
    """
    monkeypatch.setattr(changelog, "is_tagged", lambda _version: False)
    changelog_file.write_text(
        "# Changelog\n\n## 0.40.0\n\n### Added\n\n* ✨ Added by hand.\n\n"
        "## 0.39.0 - 2026-08-16\n\n### Added\n\n* ✨ Old.\n",
        encoding="utf-8",
    )
    assert changelog.release("0.40.0", TODAY) == 0
    assert f"## 0.40.0 - {TODAY}" in changelog_file.read_text(encoding="utf-8")
    assert changelog.check("0.40.0", TODAY) == 0


def test_a_clone_without_tags_cannot_answer_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No tags at all means the question is unanswerable, not answered no.

    CI checks out shallow. Answering "not tagged" there would drop the
    guard that stops a released section being rewritten, in the one place
    nobody is watching.
    """
    monkeypatch.setattr(changelog, "_git_tags", lambda _pattern="": "")
    assert changelog.is_tagged("0.39.0") is True

    def _tags(pattern: str = "") -> str:
        return "" if pattern else "0.39.0\n0.38.1"

    monkeypatch.setattr(changelog, "_git_tags", _tags)
    assert changelog.is_tagged("0.40.0") is False


def test_check_reports_each_way_a_section_is_not_ready(
    changelog_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every refusal `check` can make, since each one gates a tag.

    `release` is the writer, but `check` is what runs in the preflight, so
    a branch here that behaves wrongly lets a bad changelog reach a tag.
    """
    assert changelog.check("9.9.9", TODAY) == 1

    changelog_file.write_text(
        "# Changelog\n\n## 0.40.0\n\n### Added\n\n* ✨ Undated.\n",
        encoding="utf-8",
    )
    assert changelog.check("0.40.0", TODAY) == 1
    # The undated branch and the wrong-date branch both return 1, so the
    # message is what distinguishes them.
    assert "carries no date" in capsys.readouterr().err

    changelog_file.write_text(
        "# Changelog\n\n## 0.40.0 - 2020-01-01\n\n### Added\n\n* ✨ Stale.\n\n"
        "## 0.39.0 - 2020-02-01\n\n### Added\n\n* ✨ Older.\n",
        encoding="utf-8",
    )
    assert changelog.check("0.40.0", TODAY) == 1

    changelog_file.write_text(
        f"# Changelog\n\n## 0.40.0 - {TODAY}\n", encoding="utf-8"
    )
    assert changelog.check("0.40.0", TODAY) == 1


@pytest.mark.usefixtures("changelog_file")
def test_notes_refuses_a_version_it_cannot_find() -> None:
    """The release body comes from here, so a miss must not print nothing."""
    assert changelog.notes("9.9.9") == 1


@pytest.mark.parametrize("command", ["release", "check", "notes"])
@pytest.mark.usefixtures("changelog_file")
def test_main_dispatches_every_subcommand(
    command: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The command line is how the justfile drives this."""
    monkeypatch.setattr(changelog, "is_tagged", lambda _version: False)
    monkeypatch.setattr(sys, "argv", ["changelog.py", command, "0.40.0"])
    expected = 1 if command in {"check", "notes"} else 0
    assert changelog.main() == expected
    # The message, not just the code. `main` ends with an unguarded
    # `return notes(...)`, so a broken `check` branch falls through to
    # `notes` and returns 1 either way.
    output = capsys.readouterr()
    marker = {
        "release": "changelog cut",
        "check": "rename the 'Unreleased' heading",
        "notes": "has no section for",
    }[command]
    assert marker in output.out + output.err


def test_git_tags_returns_none_when_git_cannot_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing git or a non-repository is unknown, not an empty answer.

    `is_tagged` treats "no tags at all" as unanswerable and fails closed, so
    this distinction is what keeps a released section from being rewritten
    outside a full clone.
    """

    def _explode(*_args: object, **_kwargs: object) -> object:
        raise OSError

    # Patched on the module's own reference, not on `subprocess` itself.
    # `changelog.subprocess` is the real module, so patching through it
    # would make every `subprocess.run` in the worker raise for the
    # duration of this test, not only the tool's call.
    monkeypatch.setattr(changelog, "subprocess", SimpleNamespace(run=_explode))
    assert changelog._git_tags() is None
    assert changelog.is_tagged("0.39.0") is True


def test_git_tags_returns_none_outside_a_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-zero git exit is unknown too, and also fails closed."""
    monkeypatch.setattr(
        changelog,
        "subprocess",
        SimpleNamespace(
            run=lambda *_a, **_k: SimpleNamespace(returncode=128, stdout="")
        ),
    )
    assert changelog._git_tags() is None
    assert changelog.is_tagged("0.39.0") is True


def test_is_tagged_runs_against_the_real_repository() -> None:
    """Exercise the real git call, without asserting an answer.

    The answer is environment-dependent by design: a full clone knows its
    tags and a shallow CI checkout does not, which is why `is_tagged` fails
    closed. Pinning the result here would recreate the bug that made this
    guard pass locally and vanish in CI, so only the type is asserted.
    """
    assert isinstance(changelog.is_tagged("99.99.99-never-a-tag"), bool)


def test_a_breaking_entry_outside_breaking_is_reported() -> None:
    """A `💥` entry under another heading is reported with its version."""
    text = """# Changelog

## 0.41.0 - 2026-09-12

### Breaking

* 💥 Filed right.

### Added

* 💥 Filed under Added.
* ✨ Something new.
"""
    assert changelog.misfiled_breaking(text) == [
        "0.41.0, ### Added: * 💥 Filed under Added."
    ]


def test_every_breaking_entry_sits_under_breaking() -> None:
    """Every `💥` entry in the changelog sits under `### Breaking`."""
    text = changelog.CHANGELOG.read_text(encoding="utf-8")
    assert changelog.misfiled_breaking(text) == []


def _unreleased(body: str) -> str:
    """Return a changelog whose `Unreleased` section holds `body`."""
    return (
        f"# Changelog\n\n## Unreleased\n\n{body}\n\n"
        "## 0.39.0 - 2026-08-16\n\n### Added\n\n* ✨ Old.\n"
    )


@pytest.mark.parametrize(
    "body",
    [
        "### Fixed\n\n  * 🐛 Indented.",
        "### Fixed\n\n- 🐛 Dashed.",
        "* 🐛 Above the first heading.\n\n### Fixed\n\n* 🐛 Filed.",
    ],
)
def test_the_cut_refuses_an_entry_the_audit_would_not_count(
    changelog_file: Path, body: str
) -> None:
    """An entry is a `* ` bullet at the start of a line under a `###` heading."""
    changelog_file.write_text(_unreleased(body), encoding="utf-8")
    assert changelog.release("0.40.0", TODAY) == 1
    assert "## Unreleased" in changelog_file.read_text(encoding="utf-8")


def test_a_nested_bullet_under_an_entry_is_part_of_it() -> None:
    """A bullet indented under an entry continues it, as in older sections."""
    text = _unreleased("### Breaking\n\n* 💥 Redesigned:\n    * `a` renamed")
    found, errors = changelog.parse(text)
    assert errors == []
    assert changelog.entries(found["Unreleased"][1]) == [
        ("### Breaking", "* 💥 Redesigned:")
    ]


def test_structure_inside_a_fenced_block_is_content() -> None:
    """A heading or an entry inside a fenced example is not structure."""
    example = (
        "```markdown\n## 0.1.0 - 2020-01-01\n### Breaking\n* 💥 Example.\n```"
    )
    text = _unreleased(f"### Docs\n\n* 📝 A page.\n\n{example}")
    found, errors = changelog.parse(text)
    assert errors == []
    assert set(found) == {"Unreleased", "0.39.0"}
    assert example in found["Unreleased"][1]
    assert changelog.entries(found["Unreleased"][1]) == [
        ("### Docs", "* 📝 A page.")
    ]


def test_a_duplicate_section_is_refused(changelog_file: Path) -> None:
    """A keep-both merge leaves two `Unreleased` headings, and the cut stops."""
    text = SAMPLE.replace(
        "## 0.39.0", "## Unreleased\n\n### Fixed\n\n* 🐛 Second.\n\n## 0.39.0"
    )
    changelog_file.write_text(text, encoding="utf-8")
    assert changelog.release("0.40.0", TODAY) == 1
    assert changelog_file.read_text(encoding="utf-8") == text
    assert "duplicate section `Unreleased`" in changelog.parse(text)[1][0]


@pytest.mark.parametrize(
    "heading", ["## 0.46.0banana - 2026-08-17", "## Notes", "## 0.40.0 - x"]
)
def test_a_heading_that_is_no_section_is_refused(heading: str) -> None:
    """A section heading is `## Unreleased` or `## X.Y.Z - YYYY-MM-DD`."""
    assert changelog.parse(f"# Changelog\n\n{heading}\n")[1]


def test_check_refuses_a_section_of_only_headings(
    changelog_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A section that holds only `### Fixed` describes nothing."""
    changelog_file.write_text(
        SAMPLE.replace(
            "## Unreleased\n\n### Breaking\n\n* 💥 Something that breaks.",
            f"## 0.40.0 - {TODAY}\n\n### Fixed",
        ),
        encoding="utf-8",
    )
    assert changelog.check("0.40.0", TODAY) == 1
    assert "holds no entries" in capsys.readouterr().err


def test_a_same_day_recut_of_only_headings_is_refused(
    changelog_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-run of the cut reads the entries too."""
    monkeypatch.setattr(changelog, "is_tagged", lambda _version: False)
    changelog_file.write_text(
        SAMPLE.replace(
            "## Unreleased\n\n### Breaking\n\n* 💥 Something that breaks.",
            f"## 0.40.0 - {TODAY}\n\n### Fixed",
        ),
        encoding="utf-8",
    )
    assert changelog.release("0.40.0", TODAY) == 1


@pytest.mark.parametrize(
    "version",
    ["0.46.0banana", "0.46.0a1", "0.46.0rc1", "0.46.0.dev1", "0.46.0\n"],
)
@pytest.mark.parametrize("command", ["release", "check", "notes"])
@pytest.mark.usefixtures("changelog_file")
def test_every_command_refuses_a_version_that_is_not_x_y_z(
    command: str, version: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a bare `X.Y.Z`, matched against the whole string, is a version."""
    monkeypatch.setattr(changelog, "is_tagged", lambda _version: False)
    run = {
        "release": lambda: changelog.release(version, TODAY),
        "check": lambda: changelog.check(version, TODAY),
        "notes": lambda: changelog.notes(version),
    }[command]
    assert run() == 1


@pytest.mark.usefixtures("changelog_file")
def test_notes_refuses_the_unreleased_section() -> None:
    """The release body is a version's section, never `Unreleased`."""
    assert changelog.notes("Unreleased") == 1


def test_a_failed_tag_query_counts_as_tagged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed question about the version never answers "not tagged"."""

    def _tags(pattern: str = "") -> str | None:
        return None if pattern else "0.39.0\n0.38.1"

    monkeypatch.setattr(changelog, "_git_tags", _tags)
    assert changelog.is_tagged("0.39.0") is True


def test_every_released_section_parses_and_prints_its_notes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The changelog as shipped breaks no rule, and each section has entries."""
    found, errors = changelog.parse(
        changelog.CHANGELOG.read_text(encoding="utf-8")
    )
    assert errors == []
    found.pop("Unreleased", None)
    for version, (date, body) in found.items():
        assert date, version
        assert changelog.has_entries(body), version
        assert changelog.notes(version) == 0, version
    capsys.readouterr()


def test_a_cut_of_the_shipped_changelog_passes_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A normal `Unreleased` section on top of the real changelog cuts."""
    shipped = changelog.CHANGELOG.read_text(encoding="utf-8")
    if "Unreleased" not in changelog.sections(shipped):
        shipped = shipped.replace(
            "# Changelog\n\n",
            "# Changelog\n\n## Unreleased\n\n### Fixed\n\n* 🐛 A fix.\n\n",
            1,
        )
    path = tmp_path / "changelog.md"
    path.write_text(shipped, encoding="utf-8")
    monkeypatch.setattr(changelog, "CHANGELOG", path)
    monkeypatch.setattr(changelog, "is_tagged", lambda _version: False)
    assert changelog.release("99.0.0", TODAY) == 0
    assert changelog.check("99.0.0", TODAY) == 0


REFUSED_IN_A_PATCH = [
    ("### Breaking", "* 💥 A break."),
    ("### Breaking Changes", "* 💥 A break."),
    ("###  Breaking", "* 💥 A break."),
    ("### breaking", "* 💥 A break."),
    ("### BREAKING", "* 💥 A break."),
    ("### Breaking changes", "* 💥 A break."),
    ("### Deprecated", "* 🗑️ A warning."),
    ("### Deprecations", "* 🗑️ A warning."),
    ("### Removals", "* 🔥 A removal."),
    ("### Changed", "* 💥 A break."),
    ("### Fixed", "* 💥 A break."),
]
"""Entries a patch may not ship, as a heading and an entry line."""


@pytest.mark.parametrize(("heading", "entry"), REFUSED_IN_A_PATCH)
def test_release_refuses_a_patch_with_entries_only_a_minor_may_ship(
    changelog_file: Path,
    capsys: pytest.CaptureFixture[str],
    heading: str,
    entry: str,
) -> None:
    """A patch is refused before the cut, so `main`'s next minor stays put."""
    text = (
        "# Changelog\n\n## Unreleased\n\n### Fixed\n\n* 🐛 A fix.\n\n"
        f"{heading}\n\n{entry}\n\n"
        "## 0.39.0 - 2026-08-16\n\n### Added\n\n* ✨ Old.\n"
    )
    changelog_file.write_text(text, encoding="utf-8")
    assert changelog.release("0.39.1", TODAY) == 1
    assert changelog_file.read_text(encoding="utf-8") == text
    assert capsys.readouterr().err.startswith(
        "0.39.1 is a patch, but 'Unreleased' holds entries only a minor ships"
    )


def test_release_refuses_to_date_a_hand_written_patch_with_a_break(
    changelog_file: Path,
) -> None:
    """An undated `## 0.39.1` with a break is held to the same rule."""
    text = (
        "# Changelog\n\n## 0.39.1\n\n### Breaking\n\n* 💥 A break.\n\n"
        "## 0.39.0 - 2026-08-16\n\n### Added\n\n* ✨ Old.\n"
    )
    changelog_file.write_text(text, encoding="utf-8")
    assert changelog.release("0.39.1", TODAY) == 1
    assert changelog_file.read_text(encoding="utf-8") == text


@pytest.mark.usefixtures("changelog_file")
@pytest.mark.parametrize("version", ["0.40.0", "1.0.0"])
def test_release_cuts_a_minor_or_a_major_with_a_break(version: str) -> None:
    """Only a patch is held back: a minor or a major ships its breaks."""
    assert changelog.release(version, TODAY) == 0


@pytest.mark.parametrize(
    ("version", "patch"),
    [("0.46.00", False), ("0.46.0", False), ("0.46.01", True)],
)
def test_a_patch_is_read_from_the_number(version: str, *, patch: bool) -> None:
    """`0.46.00` is the minor `0.46.0`, not a patch."""
    assert changelog.is_patch(version) is patch


def test_release_ignores_a_break_in_a_code_block_or_an_empty_heading(
    changelog_file: Path,
) -> None:
    """Only a real entry counts, as for every other changelog rule."""
    changelog_file.write_text(
        "# Changelog\n\n## Unreleased\n\n### Fixed\n\n* 🐛 A fix.\n\n"
        "```md\n### Breaking\n\n* 💥 Not an entry.\n```\n\n### Breaking\n\n"
        "## 0.39.0 - 2026-08-16\n\n### Added\n\n* ✨ Old.\n",
        encoding="utf-8",
    )
    assert changelog.release("0.39.1", TODAY) == 0


def test_release_cuts_a_patch_of_fixes(changelog_file: Path) -> None:
    """A patch with no Breaking or Deprecated entry is cut as before."""
    changelog_file.write_text(
        "# Changelog\n\n## Unreleased\n\n### Fixed\n\n* 🐛 A fix.\n\n"
        "## 0.39.0 - 2026-08-16\n\n### Added\n\n* ✨ Old.\n",
        encoding="utf-8",
    )
    assert changelog.release("0.39.1", TODAY) == 0


@pytest.mark.parametrize("heading", ["###Deprecated", "#### Deprecated"])
def test_release_refuses_a_patch_with_a_heading_no_release_reads(
    changelog_file: Path, capsys: pytest.CaptureFixture[str], heading: str
) -> None:
    """A malformed heading would file its entries under the heading above."""
    text = (
        "# Changelog\n\n## Unreleased\n\n### Fixed\n\n* 🐛 A fix.\n\n"
        f"{heading}\n\n* 🗑️ A warning.\n\n"
        "## 0.39.0 - 2026-08-16\n\n### Added\n\n* ✨ Old.\n"
    )
    changelog_file.write_text(text, encoding="utf-8")
    assert changelog.release("0.39.1", TODAY) == 1
    assert changelog_file.read_text(encoding="utf-8") == text
    err = capsys.readouterr().err
    assert f"`{heading}`" in err
    assert "Rename" in err


def test_release_says_to_rename_an_unknown_heading(
    changelog_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unknown heading is a spelling to fix, not a reason to branch."""
    text = (
        "# Changelog\n\n## Unreleased\n\n### Upgrading\n\n* 📝 A note.\n\n"
        "## 0.39.0 - 2026-08-16\n\n### Added\n\n* ✨ Old.\n"
    )
    changelog_file.write_text(text, encoding="utf-8")
    assert changelog.release("0.39.1", TODAY) == 1
    err = capsys.readouterr().err
    assert "Rename `### Upgrading`" in err
    assert "release branch" not in err


@pytest.mark.parametrize(
    ("heading", "section"),
    [
        ("### Features", "Added"),
        ("### Fixes", "Fixed"),
        ("### Performance", "Changed"),
        ("### Deprecations", "Deprecated"),
        ("### Removals", "Breaking"),
    ],
)
def test_an_old_heading_spelling_names_its_section(
    heading: str, section: str
) -> None:
    """The headings older releases used read as today's sections."""
    assert changelog.section_name(heading) == section


@pytest.mark.parametrize(
    "heading", ["### Features", "### Fixes", "### Performance"]
)
def test_release_cuts_a_patch_under_an_old_heading_spelling(
    changelog_file: Path, heading: str
) -> None:
    """New features, fixes and performance work may ship in a patch."""
    changelog_file.write_text(
        f"# Changelog\n\n## Unreleased\n\n{heading}\n\n* ✨ An entry.\n\n"
        "```md\n###Deprecated\n```\n\n"
        "## 0.39.0 - 2026-08-16\n\n### Added\n\n* ✨ Old.\n",
        encoding="utf-8",
    )
    assert changelog.release("0.39.1", TODAY) == 0


def test_shipped_patches_pass_the_rule_but_the_two_that_broke() -> None:
    """Only 0.9.1 and 0.42.1 shipped a minor's entries in a patch."""
    text = changelog.CHANGELOG.read_text(encoding="utf-8")
    refused = sorted(
        version
        for version, (_, body) in changelog.sections(text).items()
        if changelog.is_patch(version)
        and (changelog.patch_refusals(body) or changelog.unread_headings(body))
    )
    assert refused == ["0.42.1", "0.9.1"]


@pytest.mark.parametrize("heading", [" ### Deprecated", "   ### Deprecated"])
def test_release_refuses_a_patch_heading_indented_as_markdown_reads_it(
    changelog_file: Path, capsys: pytest.CaptureFixture[str], heading: str
) -> None:
    """Up to three spaces still make a heading, which the cut would not read."""
    text = (
        "# Changelog\n\n## Unreleased\n\n### Fixed\n\n* 🐛 A fix.\n\n"
        f"{heading}\n\n* 🗑️ A warning.\n\n"
        "## 0.39.0 - 2026-08-16\n\n### Added\n\n* ✨ Old.\n"
    )
    changelog_file.write_text(text, encoding="utf-8")
    assert changelog.release("0.39.1", TODAY) == 1
    assert changelog_file.read_text(encoding="utf-8") == text
    assert f"Rename `{heading.strip()}`" in capsys.readouterr().err


def test_release_refuses_to_date_a_patch_with_an_indented_heading(
    changelog_file: Path,
) -> None:
    """The re-cut of a hand-written section is held to the same rule."""
    text = (
        "# Changelog\n\n## 0.39.1\n\n### Fixed\n\n* 🐛 A fix.\n\n"
        "  ### Deprecated\n\n* 🗑️ A warning.\n\n"
        "## 0.39.0 - 2026-08-16\n\n### Added\n\n* ✨ Old.\n"
    )
    changelog_file.write_text(text, encoding="utf-8")
    assert changelog.release("0.39.1", TODAY) == 1
    assert changelog_file.read_text(encoding="utf-8") == text


def test_release_cuts_a_wrapped_issue_number_and_indented_code(
    changelog_file: Path,
) -> None:
    """A line that starts with `#` but that Markdown reads as text passes."""
    body = (
        "### Fixed\n\n* 🐛 A fix for the case in\n  #1590 and its cousins.\n\n"
        "    ### Deprecated\n"
    )
    assert changelog.unread_headings(body) == []
    changelog_file.write_text(
        f"# Changelog\n\n## Unreleased\n\n{body}\n"
        "## 0.39.0 - 2026-08-16\n\n### Added\n\n* ✨ Old.\n",
        encoding="utf-8",
    )
    assert changelog.release("0.39.1", TODAY) == 0


def test_the_changelog_parses_with_no_unread_heading_in_a_patch() -> None:
    """Every shipped section parses, and no shipped patch hides a heading."""
    text = changelog.CHANGELOG.read_text(encoding="utf-8")
    _, problems = changelog.parse(text)
    assert problems == []
    assert not [
        version
        for version, (_, body) in changelog.sections(text).items()
        if changelog.is_patch(version) and changelog.unread_headings(body)
    ]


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
def test_release_refuses_a_patch_that_hides_an_entry_from_the_reader(
    changelog_file: Path, hidden: str, case: str
) -> None:
    """What the page renders as a heading or an entry is what the rule reads."""
    text = (
        "# Changelog\n\n## Unreleased\n\n### Fixed\n\n* 🐛 A fix.\n\n"
        f"{hidden}\n## 0.39.0 - 2026-08-16\n\n### Added\n\n* ✨ Old.\n"
    )
    changelog_file.write_text(text, encoding="utf-8")
    assert changelog.release("0.39.1", TODAY) == 1, case
    assert changelog_file.read_text(encoding="utf-8") == text


def test_release_refuses_a_minor_whose_fence_never_closes(
    changelog_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An open fence hides the rest of the page in any release."""
    text = (
        "# Changelog\n\n## Unreleased\n\n### Added\n\n* ✨ New.\n\n```py\n"
        "## 0.39.0 - 2026-08-16\n\n### Added\n\n* ✨ Old.\n"
    )
    changelog_file.write_text(text, encoding="utf-8")
    assert changelog.release("0.40.0", TODAY) == 1
    assert "never closes" in capsys.readouterr().err
