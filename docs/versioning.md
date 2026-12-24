# Versions and upgrades

grelmicro is in `0.x`. Every release says in the [changelog](changelog.md) what
changes for you, and this page says what each kind of release may change.

## Pin the minor

Pin grelmicro to the minor you use:

```toml
dependencies = ["grelmicro~=0.44.0"]
```

`~=0.44.0` takes every `0.44.x` release and never `0.45.0`. Every upgrade it
allows is safe. When you are ready for the next minor, read its section of the
[migration guide](migration.md), run your tests, and move the pin.

## Patch releases

A patch release, such as `0.44.1`, brings fixes and new features. It never
removes anything and never changes a default or a behavior you rely on. Code
that works keeps working, with no new error or warning.

A fix can refuse input that never worked as documented, such as a value that
corrupted data or bypassed a check. A security fix can change behavior at once.
Each one is listed under **Changed** in the [changelog](changelog.md). Read it
before you upgrade.

## Minor releases

A minor release, such as `0.45.0`, may break your code. Every break is listed
under **Breaking** in the [changelog](changelog.md), with what to change in the
[migration guide](migration.md).

A fix that would break code that works waits for the next minor. A removed or
renamed name fails at import, so you see it right away.

## Fixes land on the newest release

Every release is cut from `main`. There are no maintenance branches. So a fix,
a security fix included, ships in the next release and nowhere else. An older
minor gets no new patch.

If your pin takes the newest minor, the next patch brings the fix. Upgrade as
usual.

If you pin an older minor, you get a security fix only by moving to the minor
that has it, and taking the breaks on the way:

1. Read the advisory on the [security advisories](https://github.com/grelinfo/grelmicro/security/advisories)
   page. It names the affected versions and the first version with the fix.
2. Read the **Security** section of that release in the
   [changelog](changelog.md). It lists the security fixes the release brings.
3. Follow the section of the [migration guide](migration.md) for each minor
   between yours and that one, run your tests, and move the pin.

## Changed defaults warn first

A change you could miss, such as a new default or a value that now reads
differently, warns before it ships. The warning shows at the line that uses
it, and names what changes, the release it lands in, and the line to change.

The change ships at least 4 weeks after the release that first warned. Until
then, your code keeps working as it does today. This window grows as the API
settles, and never shrinks.

Each release that switches has its own warning class, such as
`Grelmicro047Warning` for `0.47.0`. Turn it into an error in your tests to find
the lines to change before you upgrade:

```toml
[tool.pytest.ini_options]
filterwarnings = ["error::grelmicro.Grelmicro047Warning"]
```

The filter catches the affected behavior your tests run, and only that. Make
your tests start the app, open its providers and load its configuration. Do not
ignore this warning class anywhere else. A misspelled class name stops pytest
with an error, so a passing run means the filter is active.

A JSON log line is the one exception. A log call must never lose its line, so
a warning that a log line raises, such as `Grelmicro047Warning` for a value
written differently from 0.47.0, cannot be turned into an error. The line is
written as before and the error filter does not catch it. With the default
filter, the warning still prints once per kind of value. To see it in a test
run that turns the class into an error, run that once with
`-W default::grelmicro.Grelmicro047Warning`, or wrap the first log call of that
kind in `pytest.warns(Grelmicro047Warning)`.

## Python versions

grelmicro supports up to three Python versions at once, counted back from the
newest stable release. A new Python is supported when it is released. A version
is dropped only when it is no longer one of the three, and only in a minor.

Today grelmicro supports Python 3.14 and 3.15. Python 3.14 stays supported at
least until Python 3.17 is released.

## Maturity levels

The [capability matrix](capabilities.md) gives each feature a level. A level reports the past. Every level follows the rules on this page.

## After 1.0

From `1.0`, nothing breaks before `2.0`, except a feature marked
[🧪 Experimental](capabilities.md). A 🧪 feature can still break in a minor,
and it always warns first. `1.0` does not need every feature to be ✅ Stable,
only the [core features](capabilities.md#core-features). `1.0` comes when the
API has held still, not on a date.
