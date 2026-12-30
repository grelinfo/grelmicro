"""The date half of conditional requests: `Last-Modified` and its two checks.

RFC 9110 section 13: `If-Modified-Since` on a read, `If-Unmodified-Since`
on a write, each ignored when its entity tag twin was sent.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient as StarletteTestClient

from grelmicro import Grelmicro
from grelmicro.http import (
    ConditionalRequests,
    ConditionalRequestsMiddleware,
    ErrorResponses,
    check_freshness,
    check_precondition,
)
from grelmicro.http._conditional import (
    _CHANGED_SINCE,
    _check_sent_precondition,
    _full_year,
    _modified_at,
    _parse_http_date,
)
from grelmicro.http.errors import PreconditionFailedError
from grelmicro.integrations.fastapi import Conditional

MODIFIED = datetime(2026, 8, 20, 10, 0, tzinfo=UTC)
"""When the resource last changed."""

AT = "Thu, 20 Aug 2026 10:00:00 GMT"
"""`MODIFIED` as an HTTP-date."""

BEFORE = "Thu, 20 Aug 2026 09:59:59 GMT"
"""One second before the resource changed."""

AFTER = "Thu, 20 Aug 2026 10:00:01 GMT"
"""One second after the resource changed."""

VERSION = 7
"""The version the resource carries."""

TAG = f'"{VERSION}"'
"""The entity tag of `VERSION`."""


def _client(*routes: Route, **options: Any) -> StarletteTestClient:  # noqa: ANN401
    """Return a client of a Starlette app with the component registered."""
    micro = Grelmicro(uses=[ErrorResponses(), ConditionalRequests(**options)])
    app = Starlette(routes=list(routes))
    micro.install(app)
    return StarletteTestClient(app)


seen: list[bool] = []
"""What each `check_freshness` call of a test endpoint answered."""


async def dated(request: Request) -> JSONResponse:  # noqa: ARG001
    """Record the version and the date, and answer the resource."""
    seen.append(check_freshness(VERSION, last_modified=MODIFIED))
    return JSONResponse({"version": VERSION})


async def date_only(request: Request) -> JSONResponse:  # noqa: ARG001
    """Record the date alone."""
    seen.append(check_freshness(last_modified=MODIFIED))
    return JSONResponse({"version": VERSION})


async def write(request: Request) -> JSONResponse:
    """Check the write against the version and the date."""
    require = request.query_params.get("require", "1") == "1"
    dates = request.query_params.get("dates", "1") == "1"
    check_precondition(
        VERSION,
        require=require,
        last_modified=MODIFIED if dates else None,
    )
    return JSONResponse({"version": VERSION})


@pytest.fixture(autouse=True)
def _forget() -> None:
    """Start each test with no recorded answer."""
    seen.clear()


class TestRead:
    """`check_freshness(last_modified=...)` on a read."""

    def test_sends_last_modified_as_an_imf_fixdate(self) -> None:
        """A read carries the date, beside the entity tag."""
        # Arrange
        client = _client(Route("/carts/1", dated))

        # Act
        response = client.get("/carts/1")

        # Assert
        assert response.status_code == 200  # noqa: PLR2004
        assert response.headers["last-modified"] == AT
        assert response.headers["etag"] == TAG
        assert seen == [False]

    @pytest.mark.parametrize(("since", "fresh"), [(AT, True), (AFTER, True)])
    def test_answers_304_when_unchanged_since(
        self, since: str, *, fresh: bool
    ) -> None:
        """A date not older than the change is answered `304`."""
        # Arrange
        client = _client(Route("/carts/1", dated))

        # Act
        response = client.get("/carts/1", headers={"If-Modified-Since": since})

        # Assert
        assert response.status_code == 304  # noqa: PLR2004
        assert response.content == b""
        assert response.headers["etag"] == TAG
        assert seen == [fresh]

    def test_answers_the_body_when_changed_since(self) -> None:
        """A date older than the change reads the resource again."""
        # Arrange
        client = _client(Route("/carts/1", dated))

        # Act
        response = client.get("/carts/1", headers={"If-Modified-Since": BEFORE})

        # Assert
        assert response.status_code == 200  # noqa: PLR2004
        assert response.json() == {"version": VERSION}
        assert seen == [False]

    def test_an_entity_tag_beats_the_date(self) -> None:
        """A stale tag reads afresh, whatever date came beside it."""
        # Arrange
        client = _client(Route("/carts/1", dated))

        # Act
        response = client.get(
            "/carts/1",
            headers={"If-None-Match": '"6"', "If-Modified-Since": AFTER},
        )

        # Assert
        assert response.status_code == 200  # noqa: PLR2004
        assert seen == [False]

    def test_a_matching_tag_beats_an_old_date(self) -> None:
        """A current tag answers `304`, whatever date came beside it."""
        # Arrange
        client = _client(Route("/carts/1", dated))

        # Act
        response = client.get(
            "/carts/1",
            headers={"If-None-Match": TAG, "If-Modified-Since": BEFORE},
        )

        # Assert
        assert response.status_code == 304  # noqa: PLR2004
        assert seen == [True]

    @pytest.mark.parametrize(
        "headers",
        [
            [("If-Modified-Since", "yesterday")],
            [("If-Modified-Since", "Thu, 31 Feb 2026 10:00:00 GMT")],
            [("If-Modified-Since", AT), ("If-Modified-Since", AT)],
        ],
        ids=["not-a-date", "no-such-day", "sent-twice"],
    )
    def test_ignores_a_date_that_is_not_one_http_date(
        self, headers: list[tuple[str, str]]
    ) -> None:
        """RFC 9110 ignores a date it cannot read as one HTTP-date."""
        # Arrange
        client = _client(Route("/carts/1", dated))

        # Act
        response = client.get("/carts/1", headers=headers)

        # Assert
        assert response.status_code == 200  # noqa: PLR2004

    def test_ignores_the_date_on_a_write(self) -> None:
        """`If-Modified-Since` is a read's header, so a `POST` runs."""
        # Arrange
        client = _client(Route("/carts", dated, methods=["POST"]))

        # Act
        response = client.post("/carts", headers={"If-Modified-Since": AT})

        # Assert
        assert response.status_code == 200  # noqa: PLR2004
        assert response.headers["last-modified"] == AT
        assert seen == [False]

    def test_a_date_alone_answers_304_with_its_date(self) -> None:
        """With no tag at all, the `304` carries the date instead."""
        # Arrange
        client = _client(Route("/carts/1", date_only), etag_responses=False)

        # Act
        fresh = client.get("/carts/1", headers={"If-Modified-Since": AT})
        full = client.get("/carts/1")

        # Assert
        assert fresh.status_code == 304  # noqa: PLR2004
        assert fresh.headers["last-modified"] == AT
        assert "etag" not in fresh.headers
        assert full.headers["last-modified"] == AT
        assert "etag" not in full.headers
        assert seen == [True, False]

    def test_a_date_alone_leaves_the_body_hash_to_decide_a_tag(self) -> None:
        """A tag sent beside a date-only handler meets the hashed body."""
        # Arrange
        client = _client(Route("/carts/1", date_only))
        tag = client.get("/carts/1").headers["etag"]

        # Act
        response = client.get(
            "/carts/1",
            headers={"If-None-Match": tag, "If-Modified-Since": BEFORE},
        )

        # Assert
        assert response.status_code == 304  # noqa: PLR2004
        assert response.headers["etag"] == tag
        assert seen == [False, False]

    def test_keeps_a_date_the_handler_set_and_compares_none(self) -> None:
        """A handler's own `Last-Modified` stays, and decides nothing."""

        # Arrange
        async def own(request: Request) -> Response:  # noqa: ARG001
            return JSONResponse(
                {"version": VERSION}, headers={"Last-Modified": BEFORE}
            )

        client = _client(Route("/carts/1", own))

        # Act
        response = client.get("/carts/1", headers={"If-Modified-Since": AT})

        # Assert
        assert response.status_code == 200  # noqa: PLR2004
        assert response.headers.get_list("last-modified") == [BEFORE]

    def test_a_recorded_date_never_replaces_the_handlers_own(self) -> None:
        """The handler's header wins over the date it recorded."""

        # Arrange
        async def both(request: Request) -> Response:  # noqa: ARG001
            check_freshness(VERSION, last_modified=MODIFIED)
            return JSONResponse(
                {"version": VERSION}, headers={"Last-Modified": BEFORE}
            )

        client = _client(Route("/carts/1", both))

        # Act
        response = client.get("/carts/1")

        # Assert
        assert response.headers.get_list("last-modified") == [BEFORE]

    def test_a_304_the_handler_answers_carries_the_date(self) -> None:
        """A handler that answers `304` itself gets the date on it."""

        # Arrange
        async def early(request: Request) -> Response:  # noqa: ARG001
            if check_freshness(last_modified=MODIFIED):
                return Response(status_code=304)
            return JSONResponse({"version": VERSION})  # pragma: no cover

        client = _client(Route("/carts/1", early), etag_responses=False)

        # Act
        response = client.get("/carts/1", headers={"If-Modified-Since": AT})

        # Assert
        assert response.status_code == 304  # noqa: PLR2004
        assert response.headers["last-modified"] == AT

    def test_a_failure_carries_no_date(self) -> None:
        """A `404` describes no representation, so it gets no date."""

        # Arrange
        async def missing(request: Request) -> Response:  # noqa: ARG001
            check_freshness(VERSION, last_modified=MODIFIED)
            return JSONResponse({"detail": "gone"}, status_code=404)

        client = _client(Route("/carts/1", missing))

        # Act
        response = client.get("/carts/1", headers={"If-Modified-Since": AT})

        # Assert
        assert response.status_code == 404  # noqa: PLR2004
        assert "last-modified" not in response.headers

    def test_a_stream_is_answered_304_before_its_first_byte(self) -> None:
        """A recorded date decides a stream without holding it back."""
        # Arrange
        sent: list[bytes] = []

        async def chunks() -> AsyncIterator[bytes]:
            for chunk in (b"a", b"b"):
                sent.append(chunk)
                yield chunk

        async def stream(request: Request) -> Response:  # noqa: ARG001
            check_freshness(last_modified=MODIFIED)
            return StreamingResponse(chunks())

        client = _client(Route("/feed", stream))

        # Act
        fresh = client.get("/feed", headers={"If-Modified-Since": AT})
        full = client.get("/feed", headers={"If-Modified-Since": BEFORE})

        # Assert
        assert fresh.status_code == 304  # noqa: PLR2004
        assert fresh.content == b""
        assert full.status_code == 200  # noqa: PLR2004
        assert full.content == b"ab"
        assert full.headers["last-modified"] == AT
        assert "etag" not in full.headers

    def test_the_hand_added_middleware_answers_the_same(self) -> None:
        """No component, the same `304` from the middleware alone."""
        # Arrange
        app = Starlette(routes=[Route("/carts/1", dated)])
        app.add_middleware(ConditionalRequestsMiddleware)
        client = StarletteTestClient(app)

        # Act
        response = client.get("/carts/1", headers={"If-Modified-Since": AT})

        # Assert
        assert response.status_code == 304  # noqa: PLR2004


class TestWrite:
    """`check_precondition(last_modified=...)` on a write."""

    def test_refuses_a_write_changed_since(self) -> None:
        """A resource changed after the client's date is refused `412`."""
        # Arrange
        client = _client(Route("/carts/1", write, methods=["PUT"]))

        # Act
        response = client.put(
            "/carts/1", headers={"If-Unmodified-Since": BEFORE}
        )

        # Assert
        assert response.status_code == 412  # noqa: PLR2004

    def test_says_why_it_refused(self) -> None:
        """The error names the date, not an entity tag."""
        with pytest.raises(PreconditionFailedError) as caught:
            _check_sent_precondition(
                None,
                None,
                VERSION,
                if_unmodified_since=BEFORE,
                last_modified=MODIFIED,
            )
        assert str(caught.value) == _CHANGED_SINCE

    @pytest.mark.parametrize("since", [AT, AFTER])
    def test_lets_a_write_unchanged_since_through(self, since: str) -> None:
        """A date the resource has not moved past counts as a precondition."""
        # Arrange
        client = _client(Route("/carts/1", write, methods=["PUT"]))

        # Act
        response = client.put(
            "/carts/1", headers={"If-Unmodified-Since": since}
        )

        # Assert
        assert response.status_code == 200  # noqa: PLR2004

    def test_if_match_beats_the_date(self) -> None:
        """A current tag writes, whatever date came beside it."""
        # Arrange
        client = _client(Route("/carts/1", write, methods=["PUT"]))

        # Act
        current = client.put(
            "/carts/1",
            headers={"If-Match": TAG, "If-Unmodified-Since": BEFORE},
        )
        stale = client.put(
            "/carts/1",
            headers={"If-Match": '"6"', "If-Unmodified-Since": AFTER},
        )

        # Assert
        assert current.status_code == 200  # noqa: PLR2004
        assert stale.status_code == 412  # noqa: PLR2004

    def test_a_date_without_one_to_compare_is_no_precondition(self) -> None:
        """A handler that gave no date ignores the header, and needs one."""
        # Arrange
        client = _client(Route("/carts/1", write, methods=["PUT"]))

        # Act
        required = client.put(
            "/carts/1?dates=0", headers={"If-Unmodified-Since": BEFORE}
        )
        optional = client.put(
            "/carts/1?dates=0&require=0",
            headers={"If-Unmodified-Since": BEFORE},
        )

        # Assert
        assert required.status_code == 428  # noqa: PLR2004
        assert optional.status_code == 200  # noqa: PLR2004

    def test_an_unreadable_date_is_no_precondition(self) -> None:
        """A date RFC 9110 ignores does not satisfy `require`."""
        # Arrange
        client = _client(Route("/carts/1", write, methods=["PUT"]))

        # Act
        response = client.put(
            "/carts/1", headers={"If-Unmodified-Since": "soon"}
        )

        # Assert
        assert response.status_code == 428  # noqa: PLR2004

    def test_the_app_wide_rule_still_asks_for_an_entity_tag(self) -> None:
        """`require_precondition` runs before a handler gives its date."""
        # Arrange
        client = _client(
            Route("/carts/1", write, methods=["PUT"]),
            require_precondition=("PUT",),
        )

        # Act
        response = client.put("/carts/1", headers={"If-Unmodified-Since": AT})

        # Assert
        assert response.status_code == 428  # noqa: PLR2004

    def test_the_fastapi_guard_reads_the_date_it_declares(self) -> None:
        """`Conditional.check(last_modified=...)` answers from its header."""
        # Arrange
        app = FastAPI()

        @app.put("/carts/1")
        async def replace(conditional: Conditional) -> dict[str, int]:
            conditional.check(VERSION, last_modified=MODIFIED)
            return {"version": VERSION}

        @app.get("/carts/1")
        async def read(conditional: Conditional) -> dict[str, int]:
            conditional.fresh(VERSION, last_modified=MODIFIED)
            return {"version": VERSION}

        Grelmicro(uses=[ErrorResponses(), ConditionalRequests()]).install(app)
        client = TestClient(app)

        # Act
        stale = client.put("/carts/1", headers={"If-Unmodified-Since": BEFORE})
        current = client.put("/carts/1", headers={"If-Unmodified-Since": AT})
        fresh = client.get("/carts/1", headers={"If-Modified-Since": AT})

        # Assert
        assert stale.status_code == 412  # noqa: PLR2004
        assert current.status_code == 200  # noqa: PLR2004
        assert fresh.status_code == 304  # noqa: PLR2004


class TestRefusals:
    """What `last_modified=` refuses, before any header is read."""

    @pytest.mark.parametrize("call", [check_freshness, check_precondition])
    def test_refuses_a_naive_datetime(self, call: Any) -> None:  # noqa: ANN401
        """A date with no timezone names no instant to send in GMT."""
        with pytest.raises(ValueError, match="timezone-aware"):
            call(VERSION, last_modified=datetime(2026, 8, 20))  # noqa: DTZ001

    @pytest.mark.parametrize("call", [check_freshness, check_precondition])
    def test_refuses_what_is_not_a_datetime(self, call: Any) -> None:  # noqa: ANN401
        """A string or a timestamp is refused rather than guessed at."""
        with pytest.raises(TypeError, match="takes a datetime"):
            call(VERSION, last_modified="2026-08-20")

    def test_still_needs_something_to_answer_with(self) -> None:
        """No version, no tag and no date is a mistake."""
        with pytest.raises(TypeError):
            check_freshness()


class TestDates:
    """How a date is normalized, and how an HTTP-date is read."""

    def test_counts_whole_seconds_of_utc(self) -> None:
        """Another zone is converted, and the fraction dropped."""
        # Arrange
        zurich = timezone(timedelta(hours=2))
        stamp = datetime(2026, 8, 20, 12, 0, 0, 999_999, tzinfo=zurich)

        # Act
        result = _modified_at(stamp)

        # Assert
        assert result == MODIFIED
        assert result.tzinfo is UTC

    def test_a_future_date_becomes_now(self) -> None:
        """RFC 9110 never lets `Last-Modified` lie in the future."""
        # Arrange
        future = datetime.now(UTC) + timedelta(days=1)

        # Act
        result = _modified_at(future)

        # Assert
        assert result <= datetime.now(UTC)

    @pytest.mark.parametrize(
        "value",
        [
            "Sun, 06 Nov 1994 08:49:37 GMT",
            "Sunday, 06-Nov-94 08:49:37 GMT",
            "Sun Nov  6 08:49:37 1994",
        ],
        ids=["imf-fixdate", "rfc-850", "asctime"],
    )
    def test_reads_the_three_forms(self, value: str) -> None:
        """A recipient takes every form RFC 9110 lists."""
        assert _parse_http_date(value) == datetime(
            1994, 11, 6, 8, 49, 37, tzinfo=UTC
        )

    @pytest.mark.parametrize(
        "value",
        [
            "",
            "Sun, 06 Nov 1994 08:49:37 UTC",
            "sun, 06 Nov 1994 08:49:37 GMT",
            "Sun, 06 Nov 1994 25:49:37 GMT",
            "Sunday, 31-Feb-94 08:49:37 GMT",
            "Sun Feb 31 08:49:37 1994",
        ],
    )
    def test_reads_no_instant_from_anything_else(self, value: str) -> None:
        """A malformed or impossible date names no instant."""
        assert _parse_http_date(value) is None

    def test_a_two_digit_year_stays_within_fifty_years(self) -> None:
        """A year more than 50 years ahead is the last one with its digits."""
        # Arrange
        this_year = datetime.now(UTC).year
        near = (this_year + 10) % 100
        far = (this_year + 60) % 100

        # Act
        near_year = _full_year(near)
        far_year = _full_year(far)

        # Assert
        assert near_year == this_year + 10
        assert far_year == this_year + 60 - 100
