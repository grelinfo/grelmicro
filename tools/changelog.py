"""Read and write a version's section in `docs/changelog.md`.

Three release steps need the same parsing. `release` renames the
`Unreleased` heading to the version being cut, which was the one manual
step in the procedure and the easiest to get wrong. `check` then gates the
release on that section existing and carrying a date from the newest
released section up to today, so a tag is never cut against a changelog
that still says `Unreleased`. A date before today passes only while the
version is untagged, since the changelog pull request may merge days after
the cut. `notes` prints the section body, which is what the GitHub
Release description should hold. `misfiled_breaking` lists every `💥` entry
outside a breaking heading, which a test holds at none.

The writer and the checker live together on purpose: one parser, so they
cannot disagree about the format.

Run via `just release`, `just release-check` and `just release-notes`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import re
import subprocess
import sys
from pathlib import Path

CHANGELOG = Path(__file__).resolve().parent.parent / "docs" / "changelog.md"

HEADING = re.compile(
    r"^## (?P<version>\S+)(?: - (?P<date>\d{4}-\d{2}-\d{2}))?\s*$"
)


def sections(text: str) -> dict[str, tuple[str | None, str]]:
    """Return `{version: (date, body)}` for every section in the changelog."""
    found: dict[str, tuple[str | None, str]] = {}
    version: str | None = None
    date: str | None = None
    body: list[str] = []
    for line in text.splitlines():
        match = HEADING.match(line)
        if match:
            if version is not None:
                found[version] = (date, "\n".join(body).strip())
            version = match["version"]
            date = match["date"]
            body = []
            continue
        if version is not None:
            body.append(line)
    if version is not None:
        found[version] = (date, "\n".join(body).strip())
    return found


BREAKING_HEADINGS = frozenset({"### Breaking", "### Breaking Changes"})
"""The headings a `💥` entry may sit under. `Breaking Changes` is the older spelling."""


def misfiled_entries(body: str) -> list[tuple[str | None, str]]:
    """Return `(heading, line)` for each `💥` entry of `body` outside a breaking heading."""
    found: list[tuple[str | None, str]] = []
    heading: str | None = None
    for line in body.splitlines():
        if line.startswith("### "):
            heading = line.strip()
        elif line.startswith("* 💥") and heading not in BREAKING_HEADINGS:
            found.append((heading, line))
    return found


def misfiled_breaking(text: str) -> list[str]:
    """Return every `💥` entry that sits outside a breaking heading."""
    return [
        f"{version}, {heading}: {line}"
        for version, (_, body) in sections(text).items()
        for heading, line in misfiled_entries(body)
    ]


def _parse_date(date: str | None) -> dt.date | None:
    """Return `date` as a date, or None when it is missing or not a real day."""
    try:
        return dt.date.fromisoformat(date) if date else None
    except ValueError:
        return None


def _date_problem(
    found: dict[str, tuple[str | None, str]],
    version: str,
    date: str,
    today: str,
) -> str | None:
    """Return why `version`'s section date cannot be tagged today, or None.

    A section dated today passes. An earlier date passes while the version
    is untagged, since the changelog pull request may merge days after the
    cut. The date is never after today and never before the newest other
    dated section.
    """
    if date == today:
        return None
    day = _parse_date(date)
    if day is None:
        return "which is not a valid date"
    if day > dt.date.fromisoformat(today):
        return f"after today ({today})"
    released = [
        (parsed, other)
        for other, (other_date, _) in found.items()
        if other != version and (parsed := _parse_date(other_date))
    ]
    if released and day < max(released)[0]:
        return (
            f"before the newest released section, {max(released)[1]} "
            f"({max(released)[0].isoformat()})"
        )
    if is_tagged(version):
        return f"not today ({today}), and {version} is already tagged"
    return None


def check(version: str, today: str) -> int:
    """Report whether `version` is ready to tag. Returns an exit code."""
    found = sections(CHANGELOG.read_text(encoding="utf-8"))
    if version not in found:
        print(f"changelog has no section for {version}", file=sys.stderr)
        released = [v for v, (d, _) in found.items() if d]
        if released:
            print(f"latest released section: {released[0]}", file=sys.stderr)
        if "Unreleased" in found:
            print(
                f"rename the 'Unreleased' heading to '## {version} - {today}'",
                file=sys.stderr,
            )
        return 1
    date, body = found[version]
    if date is None:
        print(f"section for {version} carries no date", file=sys.stderr)
        return 1
    problem = _date_problem(found, version, date, today)
    if problem:
        print(
            f"section for {version} is dated {date}, {problem}", file=sys.stderr
        )
        return 1
    if not body:
        print(f"section for {version} is empty", file=sys.stderr)
        return 1
    print(f"changelog ready: {version} dated {date}")
    return 0


VERSION = re.compile(r"^\d+\.\d+\.\d+(?:[abrc]\w*|\.dev\d+|\.post\d+)?$")
"""A bare release version, matching how this project's tags are written.

`v0.40.0` is a natural thing to type and every tag here is bare, so the
prefix is refused rather than written into a heading that `check` would
then accept.
"""


def _git_tags(pattern: str = "") -> str | None:
    """Return matching git tags, or None when git cannot answer."""
    command = ["git", "tag", "--list"] + ([pattern] if pattern else [])
    try:
        result = subprocess.run(  # noqa: S603
            command,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:  # pragma: no cover  # git missing entirely
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def is_tagged(version: str) -> bool:
    """Return whether a git tag exists for `version`.

    A tagged section describes what shipped and is never rewritten. An
    untagged one is still being prepared.

    Fails closed. A shallow clone carries no tags, so asking whether one
    exists answers "no" for a version that shipped months ago, and the
    guard protecting a released section would quietly disappear exactly
    where nobody is watching. When the repository has no tags at all, the
    question is unanswerable rather than answered "no", so a released
    section is treated as released.
    """
    matching = _git_tags(version)
    if matching:
        return True
    return not _git_tags()


def has_entries(body: str) -> bool:
    """Return whether a section holds an entry, not just sub-headings."""
    return any(line.lstrip().startswith("* ") for line in body.splitlines())


def _warn_if_entries_accumulated(
    found: dict[str, tuple[str | None, str]],
) -> None:
    """Report entries added under `Unreleased` after the cut.

    They would ship inside the tag while the release notes, which are the
    cut section, say nothing about them.
    """
    leftover = found.get("Unreleased")
    if leftover and has_entries(leftover[1]):
        print(
            "warning: entries were added under 'Unreleased' after the cut. "
            "They will ship in this tag but not appear in its notes.",
            file=sys.stderr,
        )


def _recut(
    text: str,
    found: dict[str, tuple[str | None, str]],
    version: str,
    today: str,
) -> int:
    """Handle a version whose section already exists. Returns an exit code."""
    date = found[version][0]
    if date != today and is_tagged(version):
        print(
            f"{version} is already tagged, and a tagged section describes "
            f"what shipped. Pick the next version.",
            file=sys.stderr,
        )
        return 1
    if date is not None:
        # Cut but not tagged, so this is the same release. The changelog
        # pull request routinely merges the day after the cut, and `check`
        # accepts an earlier date until the tag exists, so the date stays.
        print(f"changelog already cut: {version} dated {date}")
        _warn_if_entries_accumulated(found)
        return 0
    # Through the parser's pattern, so an undated heading added by hand is
    # dated rather than silently skipped.
    updated, count = re.subn(
        rf"^## {re.escape(version)}[ \t]*$",
        f"## {version} - {today}",
        text,
        count=1,
        flags=re.MULTILINE,
    )
    if not count:  # pragma: no cover  # `sections` already found the heading
        print(f"could not date the {version} heading", file=sys.stderr)
        return 1
    CHANGELOG.write_text(updated, encoding="utf-8")
    print(f"changelog dated: {version} now {today}")
    _warn_if_entries_accumulated(found)
    return 0


def release(version: str, today: str) -> int:
    """Rename the `Unreleased` heading to `version`. Returns an exit code.

    Idempotent while the version is untagged: a section already cut keeps
    its date, so re-running after the changelog pull request merges, even
    on a later day, changes nothing. Refuses a tagged version on a later
    day, since its section describes what shipped.
    """
    if not VERSION.match(version):
        print(
            f"{version!r} is not a release version. Tags here are bare, so "
            f"write 0.40.0 rather than v0.40.0.",
            file=sys.stderr,
        )
        return 1
    text = CHANGELOG.read_text(encoding="utf-8")
    found = sections(text)
    if version in found:
        return _recut(text, found, version, today)
    if "Unreleased" not in found:
        print(
            "changelog has no 'Unreleased' section to cut. Add entries "
            "under '## Unreleased' first.",
            file=sys.stderr,
        )
        return 1
    if not has_entries(found["Unreleased"][1]):
        print(
            "the 'Unreleased' section holds no entries, only headings",
            file=sys.stderr,
        )
        return 1
    # Rewritten through the pattern `sections` matches, not a literal
    # string. A literal replace missed `## Unreleased ` while the parser
    # found it, so the cut reported success and changed nothing.
    updated, count = re.subn(
        r"^## Unreleased[ \t]*$",
        f"## {version} - {today}",
        text,
        count=1,
        flags=re.MULTILINE,
    )
    if not count:  # pragma: no cover  # `sections` already found it
        print("could not rewrite the 'Unreleased' heading", file=sys.stderr)
        return 1
    CHANGELOG.write_text(updated, encoding="utf-8")
    print(f"changelog cut: {version} dated {today}")
    return 0


def notes(version: str) -> int:
    """Print the body of `version`'s section. Returns an exit code."""
    found = sections(CHANGELOG.read_text(encoding="utf-8"))
    if version not in found:
        print(f"changelog has no section for {version}", file=sys.stderr)
        return 1
    print(found[version][1])
    return 0


def main() -> int:
    """Parse arguments and dispatch."""
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("release", "check", "notes"):
        item = sub.add_parser(name)
        item.add_argument("version")
    args = parser.parse_args()
    today = dt.datetime.now(tz=dt.UTC).date().isoformat()
    if args.command == "release":
        return release(args.version, today)
    if args.command == "check":
        return check(args.version, today)
    return notes(args.version)


if __name__ == "__main__":
    raise SystemExit(main())
