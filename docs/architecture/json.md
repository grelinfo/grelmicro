# JSON

This page documents how grelmicro reads and writes JSON.

## One Engine

grelmicro reads and writes JSON with `pydantic_core`, the engine behind pydantic's `model_dump_json()`. Cached values, health and error bodies, job arguments and results, outbox payloads and config files all go through it. Text that an earlier release wrote still reads back.

A few places keep the standard library on purpose, where the bytes themselves are an identity: a cache key, an ETag, a lock owner, the input of a signed token. Changing those bytes would change the identity.

## Writing, in Three Steps

The written form of a few values changes with the engine. To keep stored data readable during an upgrade, the switch happens over three releases:

- **0.46** writes every value so that it reads back as 0.45.7 wrote it. The text itself can differ: a small float such as `1e-05` is written as `0.00001`, a DEL character is not escaped, and job arguments and results have no spaces. An int with more than 4300 digits, which 0.45.7 refused, is written. A value whose form changes later is still written the old way and warns with `Grelmicro047Warning`, once for each line of code that writes it. A value 0.45.7 refused still raises.
- **0.47** writes those values as `pydantic_core` writes them, with no warning.
- **0.48** removes the code that kept the old form.

The values that change are a UTC `datetime` or `time`, a UTC offset with seconds, a `None` dict key and a pydantic dataclass. [Write plain JSON data](../migration.md#0-46-json-writes) to keep what reads back.

## Private Fields

A dataclass field whose name starts with `_`, such as a lock or a token, is never written to a log line. JSON that grelmicro builds from a plain dataclass leaves it out too, at any depth. A pydantic object is written as its own serializer writes it.
