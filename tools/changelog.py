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

VERSION = re.compile(r"\d+\.\d+\.\d+")
"""A release version, matched against the whole string with `fullmatch`.

Tags here are bare `X.Y.Z`. `v0.40.0`, `0.40.0a1` and `0.40.0banana` are
refused at every command, so nothing the cut writes is refused later by
`check` or the release audit.
"""

FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
"""A fence line: up to three spaces, then three or more backticks or tildes.

Four spaces make indented code instead, as in Markdown.
"""

INDENTED_BULLET = re.compile(r"^\s+[*+-] ")
"""A bullet that starts indented."""

type Sections = dict[str, tuple[str | None, str]]
"""`{version: (date, body)}` for every section of the changelog."""


def is_version(version: str) -> bool:
    """Return whether `version` is a bare `X.Y.Z`."""
    return VERSION.fullmatch(version) is not None


def _fence_flags(lines: list[str]) -> tuple[list[bool], bool]:
    """Return, for each line, whether it belongs to a fenced code block.

    Also return whether a fence is still open after the last line. The
    opening and closing fences belong to the block. A backtick fence whose
    info text holds a backtick is no fence. A fence closes only on the same
    character, at least as long, with nothing after it.
    """
    flags: list[bool] = []
    fence: str | None = None
    for line in lines:
        match = FENCE.match(line)
        if fence is None:
            opens = match is not None and not (
                match[1][0] == "`" and "`" in match[2]
            )
            fence = match[1] if match and opens else None
            flags.append(fence is not None)
            continue
        flags.append(True)
        if (
            match
            and match[1][0] == fence[0]
            and len(match[1]) >= len(fence)
            and not match[2].strip()
        ):
            fence = None
    return flags, fence is not None


def _fenced(lines: list[str]) -> list[bool]:
    """Return, for each line, whether it belongs to a fenced code block."""
    return _fence_flags(lines)[0]


def unclosed_fence(body: str) -> bool:
    """Return whether a fence in `body` is still open at its end.

    Everything after such a fence reads as code, so no heading or entry
    after it would be checked.
    """
    return _fence_flags(body.splitlines())[1]


def _structure(text: str) -> list[tuple[str, bool]]:
    """Return each line of `text` and whether it is structure.

    A line inside a fenced code block is content, never structure.
    """
    lines = text.splitlines()
    return [
        (line, not fenced)
        for line, fenced in zip(lines, _fenced(lines), strict=True)
    ]


def _heading(line: str) -> tuple[str, str | None, str | None]:
    """Return the name, date and problem of a `## ` line.

    The problem is None for `## Unreleased` and `## X.Y.Z - YYYY-MM-DD`.
    An undated `## X.Y.Z`, which the cut dates, has no problem either.
    """
    match = HEADING.match(line)
    name = match["version"] if match else line[3:].strip()
    date = match["date"] if match else None
    if match and (is_version(name) or (name == "Unreleased" and not date)):
        return name, date, None
    problem = (
        f"`{line.strip()}` is not `## Unreleased` or `## X.Y.Z - YYYY-MM-DD`"
    )
    return name, date, problem


def _bullet_error(
    line: str, version: str | None, heading: str | None, *, in_entry: bool
) -> str | None:
    """Return why a bullet line breaks the entry rules, or None."""
    if line.startswith("* "):
        if version is None:
            return f"an entry above the first section: `{line}`"
        if heading is None:
            return f"an entry outside a `###` heading in {version}: `{line}`"
        return None
    if line.startswith(("- ", "+ ")):
        return f"a bullet not written `* ` in {version}: `{line}`"
    if INDENTED_BULLET.match(line) and not in_entry:
        return (
            f"an indented bullet with no entry above it in {version}: `{line}`"
        )
    return None


def _continues_entry(line: str, *, in_entry: bool) -> bool:
    """Return whether an entry is open after `line`.

    A `* ` line opens one, and a line of text at the start closes it.
    """
    if line.startswith("* "):
        return True
    return in_entry and not (line.strip() and not line[0].isspace())


def parse(text: str) -> tuple[Sections, list[str]]:
    """Return every section of the changelog and every rule the text breaks.

    A section heading is `## Unreleased` or `## X.Y.Z - YYYY-MM-DD`, and no
    name appears twice. An entry is a `* ` bullet at the start of a line
    under a `###` heading. A bullet indented under an entry belongs to it.
    A `- ` bullet, or one indented under no entry, is refused. A line inside
    a fenced code block is content, never structure. With a duplicate
    name, the first section is kept.
    """
    found: Sections = {}
    errors: list[str] = []
    version: str | None = None
    date: str | None = None
    heading: str | None = None
    body: list[str] = []
    in_entry = False

    def close() -> None:
        if version is not None and version not in found:
            found[version] = (date, "\n".join(body).strip())

    for line, structure in _structure(text):
        if structure and line.startswith("## "):
            close()
            version, date, problem = _heading(line)
            errors += [problem] if problem else []
            errors += [f"duplicate section `{version}`"] * (version in found)
            heading, body, in_entry = None, [], False
            continue
        if version is not None:
            body.append(line)
        if not structure:
            continue
        if line.startswith("### "):
            heading, in_entry = line.strip(), False
            continue
        problem = _bullet_error(line, version, heading, in_entry=in_entry)
        errors += [problem] if problem else []
        in_entry = _continues_entry(line, in_entry=in_entry)
    close()
    return found, errors


def sections(text: str) -> Sections:
    """Return `{version: (date, body)}` for every section in the changelog."""
    return parse(text)[0]


def entries(body: str) -> list[tuple[str | None, str]]:
    """Return `(heading, line)` for each entry of a section `body`.

    An entry is a `* ` bullet at the start of a line, outside a fenced code
    block. `heading` is the `###` line above it, or None.
    """
    found: list[tuple[str | None, str]] = []
    heading: str | None = None
    for line, structure in _structure(body):
        if not structure:
            continue
        if line.startswith("### "):
            heading = line.strip()
        elif line.startswith("* "):
            found.append((heading, line))
    return found


SECTIONS = (
    "Breaking",
    "Added",
    "Changed",
    "Deprecated",
    "Fixed",
    "Security",
    "Docs",
    "Internal",
)
"""The changelog headings counted, in the order the audit report lists them."""

ALIASES = {
    "breaking changes": "Breaking",
    "removals": "Breaking",
    "features": "Added",
    "performance": "Changed",
    "deprecations": "Deprecated",
    "fixes": "Fixed",
}
"""Older heading spellings, lowercased, read as the current name.

A removal breaks code, so it counts as Breaking. Performance work may ship
in a patch, so it counts as Changed.
"""

NOT_IN_PATCH = ("Breaking", "Deprecated")
"""The sections a patch release may not carry: a break or a new warning."""

BREAK = "* 💥"
"""How an entry that breaks starts, whatever heading it sits under."""


def section_name(heading: str | None) -> str | None:
    """Return the section a `###` heading line names.

    Read trimmed and case-insensitive, so `###  breaking` and
    `### Breaking changes` both name `Breaking`. A heading outside
    `SECTIONS` keeps its trimmed text. None stands for no heading.
    """
    if heading is None:
        return None
    name = " ".join(heading.removeprefix("###").split())
    key = name.lower()
    if key in ALIASES:
        return ALIASES[key]
    return next((known for known in SECTIONS if known.lower() == key), name)


def is_patch(version: str) -> bool:
    """Return whether `version` is `X.Y.Z` with a patch number above 0."""
    return is_version(version) and int(version.rsplit(".", 1)[1]) > 0


def patch_refusals(body: str) -> dict[str, int]:
    """Return `{section: entries}` only a minor ships, from a section `body`.

    That is every entry under Breaking or Deprecated and every `💥` entry,
    counted as Breaking wherever it sits. The cut, the re-cut and the
    release audit all ask this, so they never disagree on what a patch may
    carry.
    """
    refused: dict[str, int] = {}
    for heading, line in entries(body):
        name = "Breaking" if line.startswith(BREAK) else section_name(heading)
        if name in NOT_IN_PATCH:
            refused[name] = refused.get(name, 0) + 1
    return refused


FENCE_OPEN = (
    "a code fence in '{section}' never closes, so nothing after it would be "
    "read. Close it with the same fence."
)
"""Why a section with an open fence is refused."""


MARKDOWN_HEADING = re.compile(r"^ {0,3}#{1,6}(?:[ \t]|$)")
"""A line Markdown reads as a heading: up to three spaces, then one to six
`#` and a space or the end of the line."""

UNSPACED_HEADING = re.compile(r"^#{1,6}[^#\s]")
"""A heading written with no space after its `#`, such as `###Deprecated`.

The docs site's Python-Markdown renders such a line, `#1590 was the cause.`
included, as a heading.
"""


def unread_headings(body: str) -> list[str]:
    """Return each heading of a section `body` that no release reads.

    That is a line Markdown reads as a heading but that is not a `### `
    heading at the margin, such as `#### Deprecated` or ` ### Deprecated`,
    and one written with no space, such as `###Deprecated`. Their entries
    would count under the heading above. A wrapped line that starts with an
    issue number, or code indented four spaces, is text, not a heading. So is
    a line in a code block. The list also holds a `### ` heading outside
    `SECTIONS` and `ALIASES` that holds an entry. A patch is held to this, so
    no entry escapes the rule by its spelling.
    """
    unread = [
        line.strip()
        for line, structure in _structure(body)
        if structure
        and not line.startswith("### ")
        and (MARKDOWN_HEADING.match(line) or UNSPACED_HEADING.match(line))
    ]
    unread += [
        heading or "no heading"
        for heading in dict.fromkeys(heading for heading, _ in entries(body))
        if section_name(heading) not in SECTIONS
    ]
    return unread


def _patch_problem(version: str, section: str, body: str) -> str | None:
    """Return why `section` cannot ship as the patch `version`, or None."""
    if not is_patch(version):
        return None
    problems = []
    if refused := patch_refusals(body):
        listed = ", ".join(f"{count} {name}" for name, count in refused.items())
        problems.append(
            f"{version} is a patch, but '{section}' holds entries only a minor "
            f"ships ({listed}). Cut the patch from its release branch, or "
            "release the next minor."
        )
    problems += [
        f"'{section}' has a heading no release reads. Rename `{heading}` to "
        f"`### ` and one of {', '.join(SECTIONS)}."
        for heading in unread_headings(body)
    ]
    return "\n".join(problems) or None


def misfiled_entries(body: str) -> list[tuple[str | None, str]]:
    """Return `(heading, line)` for each `💥` entry of `body` outside a breaking heading."""
    return [
        (heading, line)
        for heading, line in entries(body)
        if line.startswith(BREAK) and section_name(heading) != "Breaking"
    ]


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


def _read(version: str) -> tuple[str, Sections] | None:
    """Return the changelog text and its sections, or None after a refusal.

    Refuses a `version` that is not `X.Y.Z` and a changelog that breaks a
    rule of `parse`, naming each problem.
    """
    if not is_version(version):
        print(
            f"{version!r} is not a release version. Tags here are bare "
            f"X.Y.Z, so write 0.40.0 rather than v0.40.0 or 0.40.0a1.",
            file=sys.stderr,
        )
        return None
    text = CHANGELOG.read_text(encoding="utf-8")
    found, errors = parse(text)
    for error in errors:
        print(f"changelog: {error}", file=sys.stderr)
    return None if errors else (text, found)


def check(version: str, today: str) -> int:
    """Report whether `version` is ready to tag. Returns an exit code."""
    read = _read(version)
    if read is None:
        return 1
    found = read[1]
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
    if not has_entries(body):
        print(f"section for {version} holds no entries", file=sys.stderr)
        return 1
    print(f"changelog ready: {version} dated {date}")
    return 0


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
    where nobody is watching. A failed query and a repository with no tags
    at all are unanswerable rather than answered "no", so a released
    section is treated as released.
    """
    matching = _git_tags(version)
    if matching or matching is None:
        return True
    return not _git_tags()


def has_entries(body: str) -> bool:
    """Return whether a section holds an entry, not just sub-headings."""
    return bool(entries(body))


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
    date, body = found[version]
    if not has_entries(body):
        print(f"section for {version} holds no entries", file=sys.stderr)
        return 1
    if problem := (
        FENCE_OPEN.format(section=version) if unclosed_fence(body) else None
    ) or _patch_problem(version, version, body):
        print(problem, file=sys.stderr)
        return 1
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


def _unreleased_problem(
    version: str, found: dict[str, tuple[str | None, str]]
) -> str | None:
    """Return why `Unreleased` cannot be cut as `version`, or None."""
    if "Unreleased" not in found:
        return (
            "changelog has no 'Unreleased' section to cut. Add entries "
            "under '## Unreleased' first."
        )
    body = found["Unreleased"][1]
    if not has_entries(body):
        return "the 'Unreleased' section holds no entries, only headings"
    if unclosed_fence(body):
        return FENCE_OPEN.format(section="Unreleased")
    return _patch_problem(version, "Unreleased", body)


def release(version: str, today: str) -> int:
    """Rename the `Unreleased` heading to `version`. Returns an exit code.

    Idempotent while the version is untagged: a section already cut keeps
    its date, so re-running after the changelog pull request merges, even
    on a later day, changes nothing. Refuses a tagged version on a later
    day, since its section describes what shipped.
    """
    read = _read(version)
    if read is None:
        return 1
    text, found = read
    if version in found:
        return _recut(text, found, version, today)
    if problem := _unreleased_problem(version, found):
        print(problem, file=sys.stderr)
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
    read = _read(version)
    if read is None:
        return 1
    found = read[1]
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
