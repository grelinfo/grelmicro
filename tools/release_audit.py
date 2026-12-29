"""Print the Markdown report the maintainer reads before approving a release.

The report has seven checks and a summary. Each check opens with a PASS,
WARN or FAIL line. A check whose input cannot be read or parsed fails with
the error, and the other checks still run:

1. Version and changelog. Runs `tools/changelog.py check`, counts the
   entries per section, and holds a patch to changes that never break. A
   patch with any Breaking or Deprecated entry fails. An entry left under
   `## Unreleased` after the cut fails, and so does a `💥` entry outside
   `### Breaking`.
2. Public API diff. Builds the public surface the way
   `tests/test_public_api.py` does and compares it with the snapshot at the
   last released tag. A patch that removes or changes a name fails. A
   minor that removes a name fails unless a `Rename`, `Removal` or `Moved`
   entry at the last tag retires it. A new keyword-only parameter with a
   default is an addition, and a change to an annotation alone warns.
3. Deprecations. Reads `PENDING` in `grelmicro/_deprecation.py` at `HEAD`
   and at each release tag as data, without running the file. An entry due
   at this version fails, and so does a patch that adds an entry. An entry
   is known by the constant that declares it, and one gone since the last
   tag fails unless a `### Breaking` line names its full retired name,
   module or setting. A changed default that switches less than
   `WARNING_WINDOW` after the oldest release whose `PENDING` held it fails.
4. Python versions. Compares the `requires-python` floor, the lowest
   Python minor the specifier allows, with the last tag. A floor raised
   in a patch, or above the newest supported Python minus two, fails.
5. CI health. Reads the latest nightly `ci.yml` run on `main`, or for a
   version cut from a release branch the `ci.yml` push run of `HEAD` on
   that branch, and the successful `release.yml` dry runs for `HEAD` from
   the public GitHub REST API. Only a completed, successful run passes,
   and only a dry run named for this version. It sends no token, makes one call per check
   and reports a rate limit as such rather than retrying.
6. Commit and tag. Fails a working tree with uncommitted changes, a
   `HEAD` that is not the tip of the branch the version is cut from on
   GitHub, and a version already tagged or not above the newest release
   tag. That branch is `release/X.Y` while GitHub has it, `main` otherwise.
7. Known advisories. Asks the public OSV database about the minimum of
   every requirement in `pyproject.toml`, extras, groups and the build
   system included, and about every package in `uv.lock` and in the
   `Cargo.lock` of the JWT core. Any advisory fails, and so does a
   requirement with no minimum, which allows every old version. It sends
   package names and versions, and nothing else.

Missing evidence fails: no release tag to compare against, a git call that
fails, a file at the tag that cannot be read, or a GitHub or OSV answer
that cannot be had. A file that did not exist at the tag is read as empty where
that has a meaning, such as no `PENDING` entries.

The summary says READY or NOT READY and names every failure. The exit code
is 0 when READY and 1 otherwise.

Run via `just release-audit <version>`.

`release_audit.py api`, or `just api-check`, runs check 2 alone, for a
branch before its pull request: it reads only the local tags and needs no
network. It compares the public surface with the snapshot at the newest
release tag `HEAD` contains, as the release that `## Unreleased` makes: the
next minor when it holds a Breaking entry, else the next patch. A clone with
no release tag fails with an error, since a missing baseline proves nothing.
"""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import datetime as dt
import http.client
import io
import json
import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from packaging.requirements import Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import changelog  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from grelmicro._deprecation import FutureChange, Moved, Removal, Rename

    type Entry = FutureChange | Rename | Removal | Moved
    """A `PENDING` entry, from this tree or from the last tag's file."""

REPO = "grelinfo/grelmicro"
API = f"https://api.github.com/repos/{REPO}"
SNAPSHOT = (
    "tests/__snapshots__/test_public_api/test_public_api_matches_snapshot.json"
)
DEPRECATION = "grelmicro/_deprecation.py"
PYPROJECT = "pyproject.toml"
UV_LOCK = "uv.lock"
CARGO_LOCK = "rust/grelmicro-core/Cargo.lock"

OSV = "https://api.osv.dev/v1/querybatch"
"""The public vulnerability database, asked about many packages at once."""

SEMVER = re.compile(r"(\d+)\.(\d+)\.(\d+)")
CLASSIFIER = re.compile(r"^Programming Language :: Python :: 3\.(\d+)$")

WARNING_WINDOW = dt.timedelta(weeks=4)
"""How long a changed default warns before the release that switches it."""

PYTHON_MINORS = 100
"""How many Python 3 minors, and patches of each, the floor search tries."""

SUPPORTED_PYTHONS = 3
"""How many Python versions are kept, counted back from the newest."""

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
"""The changelog headings counted, in the order the report lists them."""

ALIASES = {"Breaking Changes": "Breaking"}
"""Older heading spellings, counted under the current name."""

NOT_IN_PATCH = ("Breaking", "Deprecated")
"""The sections a patch release may not carry: a break or a new warning."""

KINDS = frozenset({"FutureChange", "Rename", "Removal", "Moved"})
"""The `PENDING` entry classes the deprecation file declares."""

Status = Literal["PASS", "WARN", "FAIL"]
Kind = Literal["patch", "minor", "major"]


class GitHubError(Exception):
    """A GitHub REST call that returned no usable answer."""


class OSVError(Exception):
    """An OSV call that returned no usable answer."""


class GitError(Exception):
    """A git call that failed."""


@dataclass
class Check:
    """One report section and its findings."""

    title: str
    """The section heading."""

    lines: list[str] = field(default_factory=list)
    """Detail lines, rendered as Markdown under the status line."""

    failures: list[str] = field(default_factory=list)
    """What fails the release."""

    warnings: list[str] = field(default_factory=list)
    """What the maintainer should look at but does not block the release."""

    def fail(self, message: str) -> None:
        """Record a failure."""
        self.failures.append(message)

    def warn(self, message: str) -> None:
        """Record a warning."""
        self.warnings.append(message)

    @property
    def status(self) -> Status:
        """FAIL with any failure, WARN with any warning, PASS otherwise."""
        if self.failures:
            return "FAIL"
        if self.warnings:
            return "WARN"
        return "PASS"

    def render(self) -> str:
        """Return the section as Markdown."""
        out = [f"## {self.title}", "", f"**{self.status}**", ""]
        out += [f"- FAIL: {message}" for message in self.failures]
        out += [f"- WARN: {message}" for message in self.warnings]
        if self.failures or self.warnings:
            out.append("")
        out += self.lines
        return "\n".join(out).rstrip() + "\n"


def parse_version(version: str) -> tuple[int, int, int] | None:
    """Return `(major, minor, patch)`, or None for anything but `X.Y.Z`."""
    match = SEMVER.fullmatch(version)
    if not match:
        return None
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def release_kind(version: str) -> Kind:
    """Return whether `version` is a patch, a minor or a major release."""
    parsed = parse_version(version)
    if parsed is None:
        msg = f"{version!r} is not MAJOR.MINOR.PATCH"
        raise ValueError(msg)
    _, minor, patch = parsed
    if patch:
        return "patch"
    if minor:
        return "minor"
    return "major"


def last_release(version: str, tags: Iterable[str]) -> str | None:
    """Return the newest `X.Y.Z` tag below `version`, or None."""
    target = parse_version(version)
    if target is None:
        return None
    found = [
        (parsed, tag)
        for tag in tags
        if (parsed := parse_version(tag)) is not None and parsed < target
    ]
    return max(found)[1] if found else None


def _section(heading: str | None) -> str | None:
    """Return the counted name of a `###` heading line, an alias resolved."""
    if heading is None:
        return None
    name = heading[4:].strip()
    return ALIASES.get(name, name)


def count_entries(body: str) -> dict[str, int]:
    """Return the number of entries under each `###` heading of `body`.

    Entries are read by `changelog.entries`, the scanner the cut uses.
    Every heading in `SECTIONS` is present, at zero when absent. Other
    headings appear only when they hold an entry.
    """
    counts = dict.fromkeys(SECTIONS, 0)
    for heading, _ in changelog.entries(body):
        name = _section(heading)
        if name is not None:
            counts[name] = counts.get(name, 0) + 1
    return counts


def entries_under(body: str, section: str) -> list[str]:
    """Return the entry lines under `section`, an aliased name included."""
    return [
        line
        for heading, line in changelog.entries(body)
        if _section(heading) == section
    ]


def patch_violations(kind: Kind, counts: Mapping[str, int]) -> list[str]:
    """Return the sections a patch release carries but may not.

    Empty for a minor or a major, which may carry any section.
    """
    if kind != "patch":
        return []
    return [name for name in NOT_IN_PATCH if counts.get(name)]


def release_body(version: str, text: str) -> tuple[str, str]:
    """Return `(heading, body)` of the section that ships as `version`.

    The version's own section when the changelog is cut, else `Unreleased`.
    """
    found = changelog.sections(text)
    for heading in (version, "Unreleased"):
        if heading in found:
            return heading, found[heading][1]
    return version, ""


def changelog_check(
    version: str, last: str | None, text: str, today: str
) -> Check:
    """Check the version against the changelog and the patch policy."""
    check = Check("1. Version and changelog")
    output = io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
        code = changelog.check(version, today)
    result = ". ".join(
        line.strip() for line in output.getvalue().splitlines() if line.strip()
    )
    if code:
        check.fail(f"`changelog.py check {version}`: {result}")
    else:
        check.lines.append(f"- `changelog.py check {version}`: {result}")
    kind = release_kind(version)
    check.lines.append(f"- Version {version} is a {kind} release.")
    if last is None:
        check.fail(f"no release tag below {version} to compare against")
    else:
        check.lines.append(f"- Last released tag: {last}.")
    found = changelog.sections(text)
    heading, body = release_body(version, text)
    if version in found:
        check.lines.append(
            f"- Section dated {found[version][0]}, today is {today}."
        )
    counts = count_entries(body)
    check.lines += ["", f"Entries under `## {heading}`:", ""]
    check.lines += [
        "| Section | Entries |",
        "| --- | ---: |",
        *(f"| {name} | {count} |" for name, count in counts.items()),
    ]
    extra = [name for name in counts if name not in SECTIONS]
    if extra:
        check.warn(f"unexpected changelog headings: {', '.join(extra)}")
    leftover = found.get("Unreleased", (None, ""))[1]
    if version in found and changelog.has_entries(leftover):
        check.fail(
            "entries sit under `## Unreleased` after the cut. They ship in "
            "this tag and are held to no rule. Move them into the version "
            "section."
        )
    for _, line in changelog.misfiled_entries(body):
        check.fail(f"a `💥` entry sits outside `### Breaking`: `{line}`")
    for name in patch_violations(kind, counts):
        check.fail(
            f"a patch carries {counts[name]} {name} entries. "
            f"A patch never breaks or announces a change "
            f"(docs/versioning.md)."
        )
    return check


@dataclass
class ApiDiff:
    """The difference between two public API surfaces."""

    added: list[str] = field(default_factory=list)
    """New names and new members, one line each."""

    removed: list[str] = field(default_factory=list)
    """Names and members gone, one line each."""

    changed: list[str] = field(default_factory=list)
    """Signatures that differ, as `old -> new`."""

    annotated: list[str] = field(default_factory=list)
    """Signatures whose parameters are kept and whose annotations differ."""


ParameterKind = Literal["positional", "either", "args", "keyword", "kwargs"]
SignatureChange = Literal["added", "annotated", "changed"]


@dataclass(frozen=True)
class Parameter:
    """One parameter of a signature string."""

    name: str
    kind: ParameterKind
    default: str | None
    annotation: str | None


@dataclass(frozen=True)
class Signature:
    """A signature string, parsed."""

    parameters: tuple[Parameter, ...]
    returns: str | None


def _scan(text: str) -> Iterator[tuple[int, str, int]]:
    """Yield `(index, char, depth)` for each char of `text` outside a string.

    `depth` counts the brackets open after the char.
    """
    depth = 0
    quote: str | None = None
    escaped = False
    for index, char in enumerate(text):
        if quote is not None:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in "'\"":
            quote = char
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        yield index, char, depth


def _cut(text: str, separator: str) -> tuple[str, str | None]:
    """Split `text` at its first `separator` outside brackets and strings."""
    for index, char, depth in _scan(text):
        if char == separator and depth == 0:
            return text[:index].strip(), text[index + 1 :].strip()
    return text.strip(), None


def _split(text: str) -> list[str]:
    """Split `text` at each comma outside brackets and strings."""
    parts: list[str] = []
    start = 0
    for index, char, depth in _scan(text):
        if char == "," and depth == 0:
            parts.append(text[start:index].strip())
            start = index + 1
    parts.append(text[start:].strip())
    return [part for part in parts if part]


def parse_signature(signature: str) -> Signature | None:
    """Parse a snapshot signature such as `(a, *, b=1) -> None`.

    None when `signature` is not shaped like one.
    """
    if not signature.startswith("("):
        return None
    end = next(
        (i for i, char, depth in _scan(signature) if char == ")" and not depth),
        None,
    )
    if end is None:
        return None
    rest = signature[end + 1 :].strip()
    if rest and not rest.startswith("->"):
        return None
    parameters: list[Parameter] = []
    kind: ParameterKind = "either"
    for text in _split(signature[1:end]):
        if text == "/":
            parameters = [
                Parameter(
                    item.name, "positional", item.default, item.annotation
                )
                for item in parameters
            ]
            continue
        if text == "*":
            kind = "keyword"
            continue
        stars = len(text) - len(text.lstrip("*"))
        head, default = _cut(text.lstrip("*"), "=")
        name, annotation = _cut(head, ":")
        own: ParameterKind = kind
        if stars == 1:
            own, kind = "args", "keyword"
        elif stars:
            own = "kwargs"
        parameters.append(Parameter(name, own, default, annotation))
    return Signature(tuple(parameters), rest[2:].strip() or None)


def signature_change(old: str, new: str) -> SignatureChange:
    """Return how the signature string `old` became `new`.

    `added` when the only new parameters are keyword-only with a default,
    and when a required keyword-only parameter gained a default, since no
    call breaks either way. `annotated` when every parameter keeps its name,
    kind, position and default, but an annotation differs. `changed`
    otherwise, and whenever a string does not parse.
    """
    before, after = parse_signature(old), parse_signature(new)
    if before is None or after is None:
        return "changed"
    names = {parameter.name for parameter in before.parameters}
    added = [p for p in after.parameters if p.name not in names]
    if any(p.kind != "keyword" or p.default is None for p in added):
        return "changed"
    kept = [p for p in after.parameters if p.name in names]

    def shape(parameters: Iterable[Parameter]) -> list[tuple[str, str]]:
        return [(p.name, p.kind) for p in parameters]

    if shape(kept) != shape(before.parameters):
        return "changed"
    relaxed = False
    for was, now in zip(before.parameters, kept, strict=True):
        if now.default == was.default:
            continue
        if now.kind == "keyword" and was.default is None:
            relaxed = True
            continue
        return "changed"
    unchanged = all(
        (now.annotation, now.default) == (was.annotation, was.default)
        or (relaxed and now.annotation == was.annotation)
        for was, now in zip(before.parameters, kept, strict=True)
    )
    if (added or relaxed) and unchanged and after.returns == before.returns:
        return "added"
    return "annotated"


def _symbols(surface: Mapping[str, Any]) -> dict[str, Any]:
    """Flatten `{module: {symbol: members}}` to `{module.symbol: members}`."""
    return {
        f"{module}.{symbol}": members
        for module, symbols in surface.items()
        for symbol, members in symbols.items()
    }


def api_diff(old: Mapping[str, Any], new: Mapping[str, Any]) -> ApiDiff:
    """Return what changed from the `old` public surface to `new`.

    Both are shaped like the public API snapshot. A member key such as
    `()` or `.current` is diffed on its own, so a new classmethod is an
    addition rather than a change to the class.
    """
    diff = ApiDiff()
    before, after = _symbols(old), _symbols(new)
    diff.added = [f"`{name}`" for name in sorted(after.keys() - before.keys())]
    diff.removed = [
        f"`{name}`" for name in sorted(before.keys() - after.keys())
    ]
    for name in sorted(before.keys() & after.keys()):
        was, now = before[name], after[name]
        if was == now:
            continue
        if not isinstance(was, dict) or not isinstance(now, dict):
            diff.changed.append(f"`{name}`: `{was}` -> `{now}`")
            continue
        for key in sorted(now.keys() - was.keys()):
            diff.added.append(f"`{name}` `{key}`: `{now[key]}`")
        for key in sorted(was.keys() - now.keys()):
            diff.removed.append(f"`{name}` `{key}`: `{was[key]}`")
        for key in sorted(was.keys() & now.keys()):
            if was[key] == now[key]:
                continue
            change = signature_change(str(was[key]), str(now[key]))
            {
                "added": diff.added,
                "annotated": diff.annotated,
                "changed": diff.changed,
            }[change].append(f"`{name}` `{key}`: `{was[key]}` -> `{now[key]}`")
    return diff


def lost_names(old: Mapping[str, Any], new: Mapping[str, Any]) -> list[str]:
    """Return every public name in `old` that `new` no longer serves.

    A symbol gone from its module, and a member such as `.from_url` gone
    from a symbol that stays, as `module.Symbol.from_url`.
    """
    before, after = _symbols(old), _symbols(new)
    lost = sorted(before.keys() - after.keys())
    for name in sorted(before.keys() & after.keys()):
        was, now = before[name], after[name]
        if not isinstance(was, dict):
            continue
        kept = now.keys() if isinstance(now, dict) else set()
        lost += [
            f"{name}{key}"
            for key in sorted(was.keys() - kept)
            if key.startswith(".")
        ]
    return lost


def retires(entry: Entry, name: str) -> bool:
    """Return whether the `PENDING` entry `entry` warned that `name` goes.

    A `Rename` or a `Removal` retires its `old` name, given in full or by
    its last dotted parts. A `Moved` retires every name of its `module`.
    """
    module = getattr(entry, "module", None)
    if isinstance(module, str) and (
        name == module or name.startswith(f"{module}.")
    ):
        return True
    old = getattr(entry, "old", None)
    return isinstance(old, str) and (name == old or name.endswith(f".{old}"))


def _unwarned(
    old: Mapping[str, Any],
    new: Mapping[str, Any],
    retired: Iterable[Entry],
    last: str,
) -> list[str]:
    """Return the failure for public names removed with no warning."""
    entries = list(retired)
    unwarned = [
        name
        for name in lost_names(old, new)
        if not any(retires(entry, name) for entry in entries)
    ]
    if not unwarned:
        return []
    failure = (
        f"{len(unwarned)} public names are removed with no warning at "
        f"{last}: {', '.join(f'`{name}`' for name in unwarned)}. A "
        f"`Rename`, `Removal` or `Moved` entry warns a release first."
    )
    return [failure]


def api_check(
    version: str,
    last: str | None,
    old: Mapping[str, Any] | None,
    new: Mapping[str, Any],
    committed: Mapping[str, Any] | None,
    breaking: int,
    retired: Iterable[Entry] = (),
) -> Check:
    """Check the public API diff against the release kind.

    `retired` holds the `PENDING` entries at the last tag, which may
    retire a name a minor removes.
    """
    check = Check("2. Public API diff")
    if committed is not None and committed != new:
        check.warn(
            "the live surface differs from the committed snapshot, so "
            "`tests/test_public_api.py` fails at HEAD"
        )
    if last is None:
        check.fail(f"no release tag below {version} to compare against")
        return check
    if old is None:
        check.fail(f"no public API snapshot at tag {last}, so nothing to diff")
        return check
    diff = api_diff(old, new)
    check.lines.append(
        f"Since {last}: {len(diff.added)} added, {len(diff.removed)} "
        f"removed, {len(diff.changed)} changed, {len(diff.annotated)} "
        f"annotation only."
    )
    for label, items in (
        ("Added", diff.added),
        ("Removed", diff.removed),
        ("Changed", diff.changed),
        ("Annotation only", diff.annotated),
    ):
        if items:
            check.lines += ["", f"{label}:", ""]
            check.lines += [f"- {item}" for item in items]
    if diff.annotated:
        check.warn(
            f"{len(diff.annotated)} signatures change only an annotation. "
            f"Check each one by hand."
        )
    kind = release_kind(version)
    if kind == "patch":
        if diff.removed or diff.changed:
            check.fail(
                f"a patch removes {len(diff.removed)} and changes "
                f"{len(diff.changed)} public names or signatures"
            )
        return check
    if (diff.removed or diff.changed) and not breaking:
        check.warn(
            "public names are removed or changed, and the changelog has "
            "no Breaking entry"
        )
    check.failures += _unwarned(old, new, retired, last)
    return check


def public_api_check(
    version: str,
    last: str | None,
    breaking: int,
    pending_at: Callable[[str], Mapping[str, Entry]],
) -> Check:
    """Return check 2 for `version` against the snapshot at the `last` tag.

    `breaking` is the number of Breaking entries `version` ships, and
    `pending_at` reads the `PENDING` entries at a tag.
    """
    from tests.test_public_api import build_public_api  # noqa: PLC0415

    old = _at_tag(last, SNAPSHOT)
    committed = (ROOT / SNAPSHOT).read_text(encoding="utf-8")
    return api_check(
        version,
        last,
        json.loads(old) if old else None,
        build_public_api(),
        json.loads(committed),
        breaking,
        pending_at(last).values() if last else (),
    )


def next_release(last: str, body: str) -> str:
    """Return the version the `## Unreleased` `body` ships as after `last`.

    A Breaking entry takes the next minor before 1.0 and the next major
    from 1.0, as the contributing guide picks the version. Anything else
    takes the next patch.
    """
    parsed = parse_version(last)
    if parsed is None:
        msg = f"{last!r} is not MAJOR.MINOR.PATCH"
        raise ValueError(msg)
    major, minor, patch = parsed
    if not entries_under(body, "Breaking"):
        return f"{major}.{minor}.{patch + 1}"
    if major == 0:
        return f"0.{minor + 1}.0"
    return f"{major + 1}.0.0"


def contained_release() -> str:
    """Return the newest `X.Y.Z` tag that `HEAD` contains.

    Raises `GitError` when git cannot list the tags, or when the clone
    holds no release tag, which a shallow or tagless clone does not.
    """
    listed = _git("tag", "--list", "--merged", "HEAD")
    if listed.returncode != 0:
        msg = f"git could not list the tags: {listed.stderr.strip()}"
        raise GitError(msg)
    released = [
        (parsed, tag)
        for tag in listed.stdout.split()
        if (parsed := parse_version(tag)) is not None
    ]
    if not released:
        msg = (
            "no release tag in this clone, so there is no public API to "
            "compare with. Fetch the tags with `git fetch --tags origin`, "
            "or in CI check out with `fetch-depth: 0`."
        )
        raise GitError(msg)
    return max(released)[1]


def api_gate() -> int:
    """Print check 2 for the branch at `HEAD`. Returns an exit code.

    0 when the check passes or warns, 1 when it fails, and 2 when it
    cannot run, such as in a clone without tags.
    """
    try:
        last = contained_release()
        text = changelog.CHANGELOG.read_text(encoding="utf-8")
    except (GitError, OSError) as error:
        print(f"public API check could not run: {error}", file=sys.stderr)
        return 2
    body = changelog.sections(text).get("Unreleased", (None, ""))[1]
    version = next_release(last, body)
    read: dict[str, dict[str, Entry]] = {}

    def pending_at(tag: str) -> dict[str, Entry]:
        if tag not in read:
            read[tag] = load_pending(_at_tag(tag, DEPRECATION))
        return read[tag]

    check = guarded(
        "2. Public API diff",
        lambda: public_api_check(
            version, last, len(entries_under(body, "Breaking")), pending_at
        ),
    )
    print(f"Public API of `HEAD` as {version}, against {last}.\n")
    print(check.render(), end="")
    return 1 if check.status == "FAIL" else 0


def entry_release(entry: Entry) -> str:
    """Return the release a `PENDING` entry switches or removes in."""
    return str(
        getattr(entry, "switch_in", None) or getattr(entry, "removed_in", "")
    )


def entry_label(entry: Entry) -> str:
    """Return what a `PENDING` entry is about, as one short string.

    The retired name for a rename or a removal, the change itself for a
    changed default, and the module a move leaves.
    """
    return str(
        getattr(entry, "old", None)
        or getattr(entry, "change", None)
        or getattr(entry, "module", "")
    )


def _code(text: str) -> str:
    """Return `text` as inline code, or as is when it already holds some."""
    return text if "`" in text else f"`{text}`"


def due(entries: Iterable[Entry], version: str) -> list[Entry]:
    """Return the entries whose release is at or before `version`.

    An entry whose release is not `MAJOR.MINOR.PATCH` is returned too,
    since it cannot be held to any version.
    """
    target = parse_version(version)
    found: list[Entry] = []
    for entry in entries:
        parsed = parse_version(entry_release(entry))
        if parsed is None or target is None or parsed <= target:
            found.append(entry)
    return found


def keyed(
    entries: Iterable[Entry], namespace: Mapping[str, object] | None = None
) -> dict[str, Entry]:
    """Return each entry by the module constant in `namespace` that declares it.

    An entry no upper-case constant declares is keyed by its type and label.
    """
    names = {
        id(value): name
        for name, value in (namespace or {}).items()
        if name.isupper() and name != "PENDING"
    }
    return {
        names.get(id(entry), f"{type(entry).__name__} {entry_label(entry)}"): (
            entry
        )
        for entry in entries
    }


def switched(old: Mapping[str, Entry], new: Mapping[str, Entry]) -> list[Entry]:
    """Return the `old` entries whose key no longer appears in `new`."""
    return [entry for key, entry in old.items() if key not in new]


def _described(entry: Entry) -> tuple[object, ...]:
    """Return the type name and the descriptive fields of `entry`.

    A warning class is left out, and so is the class identity, since an
    entry loaded from a tag's file belongs to classes of its own.
    """
    values = [
        (item.name, getattr(entry, item.name))
        for item in dataclasses.fields(entry)
    ]
    return (
        type(entry).__name__,
        *(
            (name, dict(value) if isinstance(value, Mapping) else value)
            for name, value in values
            if not isinstance(value, type)
        ),
    )


def revised(old: Mapping[str, Entry], new: Mapping[str, Entry]) -> list[str]:
    """Return a line for each entry kept in `new` with new text or release."""
    lines: list[str] = []
    for key in old.keys() & new.keys():
        was, now = old[key], new[key]
        if entry_release(was) != entry_release(now):
            lines.append(
                f"- `{key}`: moved from {entry_release(was)} to "
                f"{entry_release(now)}."
            )
        elif _described(was) != _described(now):
            lines.append(f"- `{key}`: reworded.")
    return sorted(lines)


def _needles(entry: Entry) -> set[str]:
    """Return the strings a Breaking line about `entry` would contain.

    The full retired name, the full module a move leaves, and the full
    `keep` or `adopt` setting. A setting naming two code spans, such as
    ``a=1` or `b=2``, gives each span.
    """
    found: set[str] = set()
    for attribute in ("old", "module", "keep", "adopt"):
        value = getattr(entry, attribute, None)
        if isinstance(value, str):
            found.update(part.strip() for part in value.split("`")[::2])
    return {needle for needle in found if needle}


def _whole(needle: str) -> re.Pattern[str]:
    """Return a pattern that finds `needle` as a whole name or setting.

    An edge that is a name character may not continue into a longer name,
    such as `gate=None` inside `aggregate=None` or `Worker.start` inside
    `Worker.start_all` or `Pool.Worker.start`.
    """
    before = r"(?<![\w.])" if re.match(r"\w", needle) else ""
    after = r"(?!\w|\.\w)" if re.search(r"\w$", needle) else ""
    return re.compile(before + re.escape(needle) + after)


def has_breaking_line(entry: Entry, breaking: Iterable[str]) -> bool:
    """Return whether any Breaking line names what `entry` retires."""
    patterns = [_whole(needle) for needle in _needles(entry)]
    return any(
        pattern.search(line) for line in breaking for pattern in patterns
    )


def window_failures(
    switched_on: Iterable[tuple[Entry, dt.date | None]], today: dt.date
) -> list[str]:
    """Return a failure for each changed default that switches too soon.

    Each pair is an entry that switches in this release and the date of the
    release that first warned about it, or None when no such release was
    found. Only a changed default (a `FutureChange`) is held to
    `WARNING_WINDOW`: a removed name fails at import, so it may switch in
    the next minor.
    """
    failures: list[str] = []
    for entry, warned in switched_on:
        if getattr(entry, "switch_in", None) is None:
            continue
        label = _code(entry_label(entry))
        if warned is None:
            failures.append(
                f"{label} switches, and no release that first warned about "
                f"it was found"
            )
        elif today < warned + WARNING_WINDOW:
            failures.append(
                f"{label} was first warned on {warned.isoformat()}, so it may "
                f"switch from {(warned + WARNING_WINDOW).isoformat()}"
            )
    return failures


def added_in_patch(
    version: str,
    last: str,
    pending: Mapping[str, Entry],
    previous: Mapping[str, Entry],
) -> list[str]:
    """Return the failure for a patch whose `PENDING` adds an entry."""
    added = [key for key in pending if key not in previous]
    if not added or release_kind(version) != "patch":
        return []
    failure = (
        f"a patch adds {len(added)} `PENDING` entries missing at {last}: "
        f"{', '.join(f'`{key}`' for key in added)}. A patch never adds a "
        f"warning."
    )
    return [failure]


def deprecation_check(
    version: str,
    last: str | None,
    pending: Mapping[str, Entry],
    previous: Mapping[str, Entry] | None,
    breaking: list[str],
    *,
    warned_on: Callable[[str], dt.date | None] | None = None,
    today: dt.date | None = None,
) -> Check:
    """Check the pending deprecations against the release.

    `previous` is `PENDING` at the last tag, None when there is no tag. With
    `warned_on`, which dates the first warning of an entry by its key, and
    `today`, a changed default that switched since the last tag is also
    held to `WARNING_WINDOW`.
    """
    check = Check("3. Deprecations")
    overdue = due(pending.values(), version)
    check.lines.append(f"`PENDING` holds {len(pending)} entries:")
    check.lines.append("")
    for entry in pending.values():
        check.lines.append(
            f"- {type(entry).__name__} {_code(entry_label(entry))}, "
            f"in {entry_release(entry)}"
            + (" (due)" if entry in overdue else "")
        )
    if overdue:
        check.fail(
            f"{len(overdue)} entries are due at {version}. Switch each one "
            f"and drop it from `PENDING` first."
        )
    if previous is None or last is None:
        check.fail(f"no release tag below {version} to compare against")
        return check
    check.failures += added_in_patch(version, last, pending, previous)
    gone = switched(previous, pending)
    check.lines += ["", f"Switched since {last}: {len(gone)}."]
    changes = revised(previous, pending)
    if changes:
        check.lines += ["", f"Revised since {last}:", "", *changes]
    if gone:
        check.lines.append("")
    for entry in gone:
        found = has_breaking_line(entry, breaking)
        check.lines.append(
            f"- {type(entry).__name__} {_code(entry_label(entry))}: "
            f"{'named' if found else 'not named'} in a Breaking line"
        )
        if not found:
            check.fail(
                f"{_code(entry_label(entry))} switched, and no Breaking line "
                f"names it"
            )
    if warned_on is not None and today is not None:
        for failure in window_failures(
            [
                (entry, warned_on(key))
                for key, entry in previous.items()
                if key not in pending
            ],
            today,
        ):
            check.fail(failure)
    return check


def python_floor(requires: str) -> tuple[int, int] | None:
    """Return the lowest Python minor the `requires` specifier allows.

    None when `requires` is not a specifier, allows no Python 3, or allows
    3.0, which is no floor at all.
    """
    try:
        specifier = SpecifierSet(requires)
    except InvalidSpecifier:
        return None
    for minor in range(PYTHON_MINORS):
        if any(
            specifier.contains(f"3.{minor}.{patch}")
            for patch in range(PYTHON_MINORS)
        ):
            return (3, minor) if minor else None
    return None


def pyproject_python(
    text: str,
) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    """Return `(floor, newest)`: the `requires-python` floor and newest classifier."""
    project = tomllib.loads(text).get("project", {})
    minors = [
        int(match[1])
        for classifier in project.get("classifiers", [])
        if (match := CLASSIFIER.match(classifier))
    ]
    newest = (3, max(minors)) if minors else None
    return python_floor(project.get("requires-python", "")), newest


def python_failures(
    kind: Kind,
    old: tuple[int, int],
    new: tuple[int, int],
    newest: tuple[int, int],
) -> list[str]:
    """Return why a raised Python floor may not ship, empty when it may.

    The floor rises only in a minor or a major, and only while the newest
    supported Python and the two before it stay supported.
    """
    if new <= old:
        return []
    failures: list[str] = []
    if kind == "patch":
        failures.append(
            f"a patch raises the Python floor from {old[0]}.{old[1]} to "
            f"{new[0]}.{new[1]}"
        )
    lowest = (newest[0], newest[1] - SUPPORTED_PYTHONS + 1)
    if new > lowest:
        failures.append(
            f"the Python floor rises to {new[0]}.{new[1]}, but "
            f"{lowest[0]}.{lowest[1]} is one of the {SUPPORTED_PYTHONS} newest "
            f"Python versions up to {newest[0]}.{newest[1]}"
        )
    return failures


def python_check(
    kind: Kind, last: str | None, old: str | None, new: str
) -> Check:
    """Check the Python floor at HEAD against the one at the last tag."""
    check = Check("4. Python versions")
    floor, newest = pyproject_python(new)
    if floor is None or newest is None:
        check.fail(
            f"`{PYPROJECT}` names no `requires-python` floor or no "
            f"Python classifier"
        )
        return check
    check.lines.append(
        f"- Floor {floor[0]}.{floor[1]}, newest classifier "
        f"{newest[0]}.{newest[1]}."
    )
    if last is None:
        check.fail("no release tag to compare the Python floor against")
        return check
    previous = pyproject_python(old)[0] if old is not None else None
    if previous is None:
        check.fail(f"could not read the Python floor at tag {last}")
        return check
    for failure in python_failures(kind, previous, floor, newest):
        check.fail(failure)
    return check


def github(path: str) -> Any:  # noqa: ANN401
    """Return the parsed JSON of one unauthenticated GitHub REST call.

    Raises `GitHubError` on any failure. A rate limit names when it resets.
    """
    request = urllib.request.Request(  # noqa: S310  # fixed https host
        f"{API}{path}",
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "grelmicro-release-audit",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return json.load(response)
    except urllib.error.HTTPError as error:
        if error.headers.get("X-RateLimit-Remaining") == "0":
            reset = dt.datetime.fromtimestamp(
                int(error.headers.get("X-RateLimit-Reset", "0")), tz=dt.UTC
            )
            msg = f"rate limited until {reset:%H:%M} UTC"
            raise GitHubError(msg) from error
        msg = f"HTTP {error.code}"
        raise GitHubError(msg) from error
    except (OSError, ValueError, http.client.HTTPException) as error:
        msg = f"unreachable: {error}"
        raise GitHubError(msg) from error


def _run_line(run: Mapping[str, Any]) -> str:
    """Return one workflow run as a Markdown bullet."""
    return (
        f"[{run.get('conclusion') or run.get('status')}]"
        f"({run.get('html_url')}), {run.get('created_at')}, "
        f"`{str(run.get('head_sha'))[:8]}`"
    )


def _workflow_runs(
    fetch: Callable[[str], Any], path: str
) -> list[dict[str, Any]]:
    """Return the `workflow_runs` of one runs listing."""
    answer = fetch(path)
    if not isinstance(answer, dict) or "workflow_runs" not in answer:
        msg = "the answer holds no workflow runs"
        raise GitHubError(msg)
    return answer["workflow_runs"]


def _check_nightly(check: Check, fetch: Callable[[str], Any]) -> None:
    """Record the latest scheduled `ci.yml` run on `main`.

    Only a completed, successful run passes.
    """
    try:
        runs = _workflow_runs(
            fetch,
            "/actions/workflows/ci.yml/runs"
            "?branch=main&event=schedule&per_page=1",
        )
    except GitHubError as error:
        check.fail(f"nightly not checked: {error}")
        return
    if not runs:
        check.fail("no scheduled `ci.yml` run on `main`")
        return
    nightly = runs[0]
    check.lines.append(f"- Latest nightly: {_run_line(nightly)}")
    if nightly.get("status") != "completed":
        check.fail("the latest nightly is still running")
    elif nightly.get("conclusion") != "success":
        check.fail(f"the latest nightly concluded {nightly.get('conclusion')}")


def dry_run_title(version: str) -> str:
    """Return the run name `release.yml` gives a dry run of `version`."""
    return f"Release {version} dry run"


def _check_dry_runs(
    check: Check, fetch: Callable[[str], Any], sha: str, version: str
) -> None:
    """Record the successful manual `release.yml` runs at `sha`.

    Only a run named `dry_run_title(version)` counts, since `release.yml`
    names each run after its version and its dry-run input.
    """
    try:
        runs = _workflow_runs(
            fetch,
            "/actions/workflows/release.yml/runs"
            f"?event=workflow_dispatch&status=success&head_sha={sha}"
            f"&per_page=100",
        )
    except GitHubError as error:
        check.fail(f"dry runs not checked: {error}")
        return
    title = dry_run_title(version)
    matching = [
        run
        for run in runs
        if run.get("display_title") == title
        and run.get("conclusion") == "success"
    ]
    check.lines.append(
        f"- Successful `{title}` runs at `{sha[:8]}`: {len(matching)}"
    )
    check.lines += [f"  - {_run_line(run)}" for run in matching]
    if not matching:
        check.fail(
            f"no successful `release.yml` dry run of {version} at `{sha[:8]}`"
        )


def _check_branch_run(
    check: Check, fetch: Callable[[str], Any], branch: str, sha: str
) -> None:
    """Record the `ci.yml` push run of `sha` on `branch`.

    A release branch has no nightly, so the run CI made for the commit to
    be tagged stands in. Only a completed, successful run passes.
    """
    try:
        runs = _workflow_runs(
            fetch,
            f"/actions/workflows/ci.yml/runs?branch={branch}&event=push"
            f"&head_sha={sha}&per_page=1",
        )
    except GitHubError as error:
        check.fail(f"CI on `{branch}` not checked: {error}")
        return
    if not runs:
        check.fail(f"no `ci.yml` push run of `{sha[:8]}` on `{branch}`")
        return
    run = runs[0]
    check.lines.append(f"- CI on `{branch}`: {_run_line(run)}")
    if run.get("status") != "completed":
        check.fail(f"the `ci.yml` run of `{sha[:8]}` is still running")
    elif run.get("conclusion") != "success":
        check.fail(
            f"the `ci.yml` run of `{sha[:8]}` on `{branch}` concluded "
            f"{run.get('conclusion')}"
        )


def ci_check(
    fetch: Callable[[str], Any], sha: str, version: str, branch: str = "main"
) -> Check:
    """Check the CI of `branch` and the dry runs of `version` at `sha`.

    On `main` that is the latest nightly. On a release branch it is the
    push run of `sha`. Makes one `fetch` call for each.
    """
    check = Check("5. CI health")
    if branch == "main":
        _check_nightly(check, fetch)
    else:
        _check_branch_run(check, fetch, branch, sha)
    _check_dry_runs(check, fetch, sha, version)
    check.lines.append(
        "- Dependabot alerts are checked on GitHub, not by this audit, "
        "since reading them needs a token."
    )
    return check


MISSING = "HTTP 404"
"""The error GitHub gives for a branch that does not exist."""


def release_branch(version: str) -> str:
    """Return the release branch of the line of `version`, `release/X.Y`."""
    major, minor, _ = parse_version(version) or (0, 0, 0)
    return f"release/{major}.{minor}"


def fallback_note(version: str, branch: str) -> str | None:
    """Return why a patch is cut from `main`, or None.

    A patch of a line whose release branch is missing or misnamed falls
    back to `main`, so the preflight and the audit say so.
    """
    if branch != "main" or release_kind(version) != "patch":
        return None
    return f"no {release_branch(version)}, so {version} is cut from main"


STALE = "delete it if the breaking window is closed"
"""What to do with a release branch that outlived its window."""


def _branch_sha(fetch: Callable[[str], Any], branch: str) -> str:
    """Return the commit `branch` points at on GitHub."""
    answer = fetch(f"/git/ref/heads/{branch}")
    sha = (
        answer.get("object", {}).get("sha")
        if isinstance(answer, dict)
        else None
    )
    if not isinstance(sha, str):
        msg = "the answer holds no commit"
        raise GitHubError(msg)
    return sha


def cut_branch(version: str, fetch: Callable[[str], Any]) -> tuple[str, str]:
    """Return the branch `version` is cut from on GitHub, and its commit.

    That is the release branch of its line while GitHub has one, and `main`
    otherwise. Raises `GitHubError` naming the branch it could not read.
    """
    branch = release_branch(version)
    try:
        return branch, _branch_sha(fetch, branch)
    except GitHubError as error:
        if str(error) != MISSING:
            msg = f"could not read `{branch}` on GitHub: {error}"
            raise GitHubError(msg) from error
    try:
        return "main", _branch_sha(fetch, "main")
    except GitHubError as error:
        msg = f"could not read `main` on GitHub: {error}"
        raise GitHubError(msg) from error


TAG_PAGES = 20
"""How many pages of 100 tags the audit reads from GitHub at most."""


def _remote_tags(fetch: Callable[[str], Any]) -> list[str]:
    """Return every tag name on GitHub, page by page."""
    names: list[str] = []
    for page in range(1, TAG_PAGES + 1):
        answer = fetch(f"/tags?per_page=100&page={page}")
        if not isinstance(answer, list) or not all(
            isinstance(tag, dict) and isinstance(tag.get("name"), str)
            for tag in answer
        ):
            msg = "the answer holds no tag list"
            raise GitHubError(msg)
        names += [tag["name"] for tag in answer]
        if len(answer) < 100:  # noqa: PLR2004
            return names
    msg = f"more than {TAG_PAGES * 100} tags"
    raise GitHubError(msg)


def commit_check(
    version: str,
    sha: str,
    status: str,
    fetch: Callable[[str], Any],
    local: Iterable[str],
) -> Check:
    """Check that `HEAD` is what the tag would hold.

    `status` is the output of `git status --porcelain`, and `local` the
    local tags. The tree must be clean, `HEAD` must be the branch `version`
    is cut from on GitHub (see `cut_branch`),
    `version` must be untagged and above every release tag on GitHub, and
    the local tags must reach the last release on GitHub.
    """
    check = Check("6. Commit and tag")
    check.lines.append(f"- `HEAD` is `{sha}`.")
    changed = [line[3:] for line in status.splitlines() if line.strip()]
    if changed:
        check.fail(
            "the working tree has uncommitted changes: "
            + ", ".join(f"`{path}`" for path in changed)
        )
    try:
        branch, tip = cut_branch(version, fetch)
    except GitHubError as error:
        check.fail(str(error))
    else:
        check.lines.append(f"- `{branch}` on GitHub is `{tip}`.")
        if note := fallback_note(version, branch):
            check.lines.append(f"- GitHub has {note}.")
        if tip != sha:
            stale = (
                f". GitHub has `{branch}`: {STALE}" if branch != "main" else ""
            )
            check.fail(
                f"`HEAD` is `{sha[:8]}`, but `{branch}` is `{tip[:8]}` on GitHub"
                + stale
            )
    try:
        tags = _remote_tags(fetch)
    except GitHubError as error:
        check.fail(f"could not read the tags on GitHub: {error}")
        return check
    remote, here = last_release(version, tags), last_release(version, local)
    if remote != here:
        check.fail(
            f"the local tags end at {here}, but the last release on GitHub "
            f"is {remote}. Run `git fetch --tags`."
        )
    released = [(parsed, tag) for tag in tags if (parsed := parse_version(tag))]
    target = parse_version(version)
    if version in {tag for _, tag in released}:
        check.fail(f"{version} is already tagged")
    elif released and target is not None and target <= max(released)[0]:
        check.fail(
            f"{version} is not above the newest release, {max(released)[1]}"
        )
    return check


@dataclass(frozen=True, order=True)
class Package:
    """One version of a package, as OSV knows it."""

    ecosystem: Literal["PyPI", "crates.io"]
    name: str
    version: str

    def query(self) -> dict[str, Any]:
        """Return the OSV query for this version."""
        return {
            "package": {"ecosystem": self.ecosystem, "name": self.name},
            "version": self.version,
        }


def declared_minimums(pyproject: str) -> tuple[set[Package], list[str]]:
    """Return the minimum of each requirement, and the ones that have none.

    Reads the dependencies, every extra, every group and the build system. A
    package built from this repository is left out, since a checkout never
    reads its version.
    """
    data = tomllib.loads(pyproject)
    project = data["project"]
    declared = [
        *data["build-system"]["requires"],
        *project["dependencies"],
        *(
            requirement
            for extra in project.get("optional-dependencies", {}).values()
            for requirement in extra
        ),
    ]
    local = data.get("tool", {}).get("uv", {}).get("sources", {})
    declared += [
        requirement
        for group in data.get("dependency-groups", {}).values()
        for requirement in group
        # A table includes another group, which is read on its own.
        if isinstance(requirement, str)
        and Requirement(requirement).name not in local
    ]
    minimums: set[Package] = set()
    missing: set[str] = set()
    for text in declared:
        requirement = Requirement(text)
        found = [
            specifier.version
            for specifier in requirement.specifier
            if specifier.operator in {">=", "~=", "=="}
        ]
        if not found:
            missing.add(text)
        minimums.update(
            Package("PyPI", canonicalize_name(requirement.name), version)
            for version in found
        )
    return minimums, sorted(missing)


def locked_packages(uv_lock: str, cargo_lock: str) -> set[Package]:
    """Return every package the two lock files take from a registry."""
    python = {
        Package("PyPI", package["name"], package["version"])
        for package in tomllib.loads(uv_lock)["package"]
        if "registry" in package["source"]
    }
    rust = {
        Package("crates.io", package["name"], package["version"])
        for package in tomllib.loads(cargo_lock)["package"]
        if package.get("source", "").startswith("registry+")
    }
    return python | rust


def osv(queries: list[dict[str, Any]]) -> Any:  # noqa: ANN401
    """Return the parsed JSON of one OSV batch query.

    Raises `OSVError` on any failure.
    """
    request = urllib.request.Request(  # fixed https host
        OSV,
        data=json.dumps({"queries": queries}).encode(),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "release-audit",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return json.load(response)
    except (OSError, ValueError, http.client.HTTPException) as error:
        msg = f"unreachable: {error}"
        raise OSVError(msg) from error


def _advisories(
    packages: list[Package], ask: Callable[[list[dict[str, Any]]], Any]
) -> dict[Package, list[str]]:
    """Return the advisory names of each package that has any.

    Raises `OSVError` unless OSV answers for every package.
    """
    answer = ask([package.query() for package in packages])
    results = answer.get("results") if isinstance(answer, dict) else None
    if not isinstance(results, list) or len(results) != len(packages):
        msg = "the answer does not cover every package"
        raise OSVError(msg)
    found: dict[Package, list[str]] = {}
    for package, result in zip(packages, results, strict=True):
        names = [advisory["id"] for advisory in result.get("vulns", ())]
        if result.get("next_page_token"):
            names.append("and more")
        if names:
            found[package] = names
    return found


def advisory_check(
    pyproject: str,
    uv_lock: str,
    cargo_lock: str,
    ask: Callable[[list[dict[str, Any]]], Any],
) -> Check:
    """Fail a minimum or a locked package with a known advisory."""
    check = Check("7. Known advisories")
    minimums, missing = declared_minimums(pyproject)
    locked = locked_packages(uv_lock, cargo_lock)
    for requirement in missing:
        check.fail(f"`{requirement}` declares no minimum version")
    for kind, packages in (
        ("minimum", minimums),
        ("locked version", locked),
    ):
        if not packages:
            check.fail(f"no {kind} was read, so none was checked")
            continue
        try:
            found = _advisories(sorted(packages), ask)
        except OSVError as error:
            check.fail(f"could not ask OSV about each {kind}: {error}")
            continue
        for package, names in found.items():
            check.fail(
                f"the {kind} {package.name} {package.version} "
                f"({package.ecosystem}) has {', '.join(names)}"
            )
        check.lines.append(f"- Asked OSV about {len(packages)} {kind}s.")
    return check


def summary(checks: Iterable[Check]) -> tuple[bool, str]:
    """Return whether the release is ready, and the summary as Markdown."""
    failures = [
        f"- {check.title}: {message}"
        for check in checks
        for message in check.failures
    ]
    if not failures:
        return True, "## Summary\n\n**READY**\n"
    return False, "## Summary\n\n**NOT READY**\n\n" + "\n".join(failures) + "\n"


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    """Run git in the repository and return the result."""
    return subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
    )


def _at_tag(tag: str | None, path: str) -> str | None:
    """Return `path` as it was at `tag`, or None when it did not exist.

    Raises `GitError` when git cannot answer.
    """
    if tag is None:
        return None
    listed = _git("ls-tree", "--name-only", tag, "--", path)
    if listed.returncode != 0:
        msg = f"`git ls-tree {tag} -- {path}` failed: {listed.stderr.strip()}"
        raise GitError(msg)
    if not listed.stdout.strip():
        return None
    shown = _git("show", f"{tag}:{path}")
    if shown.returncode != 0:
        msg = f"`git show {tag}:{path}` failed: {shown.stderr.strip()}"
        raise GitError(msg)
    return shown.stdout


@dataclass(frozen=True)
class Source:
    """An argument of a `PENDING` entry that is not a literal, as written."""

    text: str


def _argument(node: ast.expr) -> object:
    """Return the value of a literal argument, else its `Source`."""
    try:
        return ast.literal_eval(node)
    except ValueError, TypeError, SyntaxError, MemoryError, RecursionError:
        return Source(ast.unparse(node))


def _entry(node: ast.expr | None) -> Entry | None:
    """Return the entry a `Kind(name=value, ...)` call declares, or None.

    The entry is a frozen dataclass named after its kind, with one field
    per keyword, so it reads like the class it was declared with.
    """
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in KINDS
        and not node.args
        and all(keyword.arg for keyword in node.keywords)
    ):
        return None
    values = {
        str(keyword.arg): _argument(keyword.value) for keyword in node.keywords
    }
    kind = dataclasses.make_dataclass(node.func.id, list(values), frozen=True)
    return cast("Entry", kind(**values))


def _assigned(statement: ast.stmt) -> tuple[str, ast.expr] | None:
    """Return `(name, value)` of a module-level assignment to one name."""
    if (
        isinstance(statement, ast.Assign)
        and len(statement.targets) == 1
        and isinstance(statement.targets[0], ast.Name)
    ):
        return statement.targets[0].id, statement.value
    if (
        isinstance(statement, ast.AnnAssign)
        and isinstance(statement.target, ast.Name)
        and statement.value is not None
    ):
        return statement.target.id, statement.value
    return None


def _collection(value: ast.expr) -> list[Entry] | None:
    """Return the entries of a tuple, list or dict literal of entries.

    None when `value` is no such literal or holds anything else.
    """
    if isinstance(value, ast.Tuple | ast.List):
        items: list[ast.expr | None] = list(value.elts)
    elif isinstance(value, ast.Dict):
        items = list(value.values)
    else:
        return None
    found = [_entry(item) for item in items]
    entries = [entry for entry in found if entry is not None]
    return entries if len(entries) == len(found) else None


def _starred(node: ast.expr) -> str | None:
    """Return the name a `*NAME` or `*NAME.values()` unpacks, or None."""
    if isinstance(node, ast.Name):
        return node.id
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "values"
        and isinstance(node.func.value, ast.Name)
        and not node.args
    ):
        return node.func.value.id
    return None


def _inline_key(entry: Entry) -> str:
    """Return the key of an entry no constant declares: its kind and label."""
    return f"{type(entry).__name__} {entry_label(entry)}"


def _declarations(
    tree: ast.Module,
) -> tuple[dict[str, Entry], dict[str, list[Entry]], ast.expr | None]:
    """Return the entry constants, entry collections and `PENDING` of a file."""
    constants: dict[str, Entry] = {}
    collections: dict[str, list[Entry]] = {}
    pending: ast.expr | None = None
    for statement in tree.body:
        assigned = _assigned(statement)
        if assigned is None:
            continue
        name, value = assigned
        if name == "PENDING":
            pending = value
        elif (entry := _entry(value)) is not None:
            constants[name] = entry
        elif (entries := _collection(value)) is not None:
            collections[name] = entries
    return constants, collections, pending


def _pending_item(
    element: ast.expr,
    constants: Mapping[str, Entry],
    collections: Mapping[str, list[Entry]],
) -> list[tuple[str, Entry]]:
    """Return the keyed entries one element of `PENDING` declares.

    Raises `ValueError` for an element that declares no entry.
    """
    if isinstance(element, ast.Name) and element.id in constants:
        return [(element.id, constants[element.id])]
    if isinstance(element, ast.Starred):
        name = _starred(element.value)
        if name is not None and name in collections:
            return [(_inline_key(entry), entry) for entry in collections[name]]
    elif (entry := _entry(element)) is not None:
        return [(_inline_key(entry), entry)]
    msg = (
        f"`{DEPRECATION}` holds `{ast.unparse(element)}` in `PENDING`, "
        f"which declares no entry"
    )
    raise ValueError(msg)


def load_pending(source: str | None) -> dict[str, Entry]:
    """Read `PENDING` from a `_deprecation.py` source as data, keyed.

    The file is parsed, never run, so a file that imports a name since
    removed still reads. An entry is keyed by the module constant that
    declares it, or by its kind and label when declared inside `PENDING`
    or in a tuple, list or dict literal that `PENDING` unpacks. An empty
    mapping when the file did not exist. Raises `ValueError` when the
    source does not parse or `PENDING` holds anything else.
    """
    if source is None:
        return {}
    try:
        tree = ast.parse(source, DEPRECATION)
    except SyntaxError as error:
        msg = f"`{DEPRECATION}` does not parse: {error}"
        raise ValueError(msg) from error
    constants, collections, pending = _declarations(tree)
    if not isinstance(pending, ast.Tuple | ast.List):
        msg = f"`{DEPRECATION}` holds no `PENDING` tuple"
        raise ValueError(msg)  # noqa: TRY004  # a malformed file
    found: dict[str, Entry] = {}
    for element in pending.elts:
        found.update(_pending_item(element, constants, collections))
    return found


def first_warned(
    key: str,
    entry: Entry,
    text: str,
    tags: Iterable[str],
    pending_at: Callable[[str], Mapping[str, Entry]],
) -> dt.date | None:
    """Return the date of the oldest release that warned about `entry`.

    `entry` is known by `key`, the constant that declares it, and its kind.
    `pending_at` returns the keyed `PENDING` at a tag. Walks back from the
    newest of `tags` while each release's `PENDING` holds the entry, and
    stops at a release whose file does not read, which can only date the
    warning later. The date comes from that release's changelog heading.
    None when the newest release does not hold the entry or its section
    carries no date.
    """
    kind = type(entry).__name__
    released = sorted(
        (
            (parsed, tag)
            for tag in tags
            if (parsed := parse_version(tag)) is not None
        ),
        reverse=True,
    )
    oldest: str | None = None
    for _, tag in released:
        try:
            held = pending_at(tag).get(key)
        except ValueError:
            break
        if held is None or type(held).__name__ != kind:
            break
        oldest = tag
    if oldest is None:
        return None
    date = changelog.sections(text).get(oldest, (None, ""))[0]
    if not date:
        return None
    try:
        return dt.date.fromisoformat(date)
    except ValueError as error:
        msg = f"the `## {oldest}` heading date {date} is not a valid date"
        raise ValueError(msg) from error


READ_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    GitError,
)
"""What reading or parsing a malformed input raises: a bad date, JSON or TOML."""


def guarded(title: str, build: Callable[[], Check]) -> Check:
    """Return `build()`, or a failed `title` check when its input is malformed."""
    try:
        return build()
    except READ_ERRORS as error:
        check = Check(title)
        check.fail(f"could not run: {type(error).__name__}: {error}")
        return check


def audit(  # noqa: C901
    version: str,
    fetch: Callable[[str], Any] = github,
    ask: Callable[[list[dict[str, Any]]], Any] = osv,
) -> int:
    """Print the report for `version`. Returns an exit code."""
    today = dt.datetime.now(tz=dt.UTC).date().isoformat()
    try:
        text, unread = changelog.CHANGELOG.read_text(encoding="utf-8"), None
    except (OSError, ValueError) as error:
        text, unread = "", f"could not read `docs/changelog.md`: {error}"
    listed = _git("tag", "--list")
    tags = listed.stdout.split() if listed.returncode == 0 else None
    last = last_release(version, tags or [])
    ceiling = parse_version(last) if last else None
    released = [
        tag
        for tag in tags or []
        if ceiling and (parsed := parse_version(tag)) and parsed <= ceiling
    ]
    sha = _git("rev-parse", "HEAD").stdout.strip()
    _, body = release_body(version, text)
    breaking = entries_under(body, "Breaking")
    read: dict[str, dict[str, Entry]] = {}

    def pending_at(tag: str) -> dict[str, Entry]:
        if tag not in read:
            read[tag] = load_pending(_at_tag(tag, DEPRECATION))
        return read[tag]

    def api() -> Check:
        return public_api_check(version, last, len(breaking), pending_at)

    def changes() -> Check:
        if unread is None:
            return changelog_check(version, last, text, today)
        check = Check("1. Version and changelog")
        check.fail(unread)
        return check

    def deprecations() -> Check:
        previous = pending_at(last) if last else None
        return deprecation_check(
            version,
            last,
            load_pending((ROOT / DEPRECATION).read_text(encoding="utf-8")),
            previous,
            breaking,
            warned_on=lambda key: first_warned(
                key, (previous or {})[key], text, released, pending_at
            ),
            today=dt.date.fromisoformat(today),
        )

    def commit() -> Check:
        check = commit_check(
            version,
            sha,
            _git("status", "--porcelain").stdout,
            fetch,
            tags or [],
        )
        if tags is None:
            check.fail(f"git could not list the tags: {listed.stderr.strip()}")
        return check

    def health() -> Check:
        try:
            branch, _ = cut_branch(version, fetch)
        except GitHubError as error:
            check = Check("5. CI health")
            check.fail(str(error))
            return check
        return ci_check(fetch, sha, version, branch)

    checks = [
        guarded("1. Version and changelog", changes),
        guarded("2. Public API diff", api),
        guarded("3. Deprecations", deprecations),
        guarded(
            "4. Python versions",
            lambda: python_check(
                release_kind(version),
                last,
                _at_tag(last, PYPROJECT),
                (ROOT / PYPROJECT).read_text(encoding="utf-8"),
            ),
        ),
        guarded("5. CI health", health),
        guarded("6. Commit and tag", commit),
        guarded(
            "7. Known advisories",
            lambda: advisory_check(
                (ROOT / PYPROJECT).read_text(encoding="utf-8"),
                (ROOT / UV_LOCK).read_text(encoding="utf-8"),
                (ROOT / CARGO_LOCK).read_text(encoding="utf-8"),
                ask,
            ),
        ),
    ]
    ready, closing = summary(checks)
    print(f"# Release audit: {version}\n")
    print(f"`HEAD` is `{sha}`, audited on {today}.\n")
    for check in checks:
        print(check.render())
    print(closing, end="")
    return 0 if ready else 1


def head_check(
    version: str,
    git: Callable[..., subprocess.CompletedProcess[str]] = _git,
) -> tuple[str | None, str | None]:
    """Return the branch `version` is cut from on `origin`, and what is wrong.

    The branch is the release branch of its line while `origin` has one,
    and `main` otherwise. The problem is None when `HEAD` is its tip. The
    branch is None when `origin` cannot be read.
    """
    line = release_branch(version)
    listed = git("ls-remote", "origin", f"refs/heads/{line}", "refs/heads/main")
    if listed.returncode != 0:
        return None, f"could not read origin: {listed.stderr.strip()}"
    tips = {
        ref.removeprefix("refs/heads/"): sha
        for sha, ref in (row.split() for row in listed.stdout.splitlines())
    }
    branch = line if line in tips else "main"
    if branch not in tips:
        return None, "could not read origin: it has no `main`"
    if git("rev-parse", "HEAD").stdout.strip() != tips[branch]:
        stale = f". origin has {branch}; {STALE}" if branch != "main" else ""
        return branch, (
            f"HEAD is not origin/{branch}, so this is not what would be tagged"
            + stale
        )
    return branch, None


def _branch_command(command: str, version: str) -> int:
    """Print the branch `version` is cut from. `head` also checks `HEAD`."""
    branch, problem = head_check(version)
    if branch is None or (command == "head" and problem):
        print(problem, file=sys.stderr)
        return 1
    if note := fallback_note(version, branch):
        print(f"origin has {note}", file=sys.stderr)
    print(branch)
    return 0


def main() -> int:
    """Parse arguments and print the report."""
    args = sys.argv[1:]
    if len(args) == 2 and args[0] in {"branch", "head"}:  # noqa: PLR2004
        if parse_version(args[1]) is None:
            print(f"{args[1]!r} is not a release version.", file=sys.stderr)
            return 2
        return _branch_command(*args)
    if len(args) != 1:
        print(
            "usage: release_audit.py <version> | api | branch <version>"
            " | head <version>",
            file=sys.stderr,
        )
        return 2
    version = args[0]
    if version == "api":
        return api_gate()
    if parse_version(version) is None:
        print(
            f"{version!r} is not a release version. Write 0.44.0, not v0.44.0.",
            file=sys.stderr,
        )
        return 2
    return audit(version)


if __name__ == "__main__":
    raise SystemExit(main())
