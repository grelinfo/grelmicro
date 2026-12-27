"""What the installed Starlette router matches."""

from starlette.routing import compile_path

NEWLINE_MATCHES_ROUTE = compile_path("/x")[0].match("/x\n") is not None
"""Whether a route also answers its path with a final newline.

Starlette before 1.11 ends a route pattern with `$`, which matches before a
final newline, so `/private%0A` reaches `/private`. From 1.11 it ends with
`\\Z`, and that request matches another route or none.
"""
