"""Exact values for client address resolution, pinned by mutation testing.

The adversarial suite checks which address wins. These tests also pin
what it left unchecked: the port and hop count each result carries, the
documented default caps, the exact byte and port boundaries, and the
zone and IPv4-mapped folding, so an off-by-one or a dropped value fails.
"""

from __future__ import annotations

from ipaddress import ip_address
from typing import TYPE_CHECKING, Any

from grelmicro.security import (
    ClientAddressMiddleware,
    ClientAddressReason,
    TrustedProxies,
    resolve_client_address,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, MutableMapping

    Scope = MutableMapping[str, Any]
    Message = MutableMapping[str, Any]
    Receive = Callable[[], Awaitable[Message]]
    Send = Callable[[Message], Awaitable[None]]

TRUSTED = ["10.0.0.0/8"]
PEER = "10.0.0.5"
PEER_PORT = 1234
DEFAULT_MAX_ENTRIES = 64
DEFAULT_MAX_HEADER_BYTES = 8192
FIVE_DIGIT_PORT = 54321
MAX_PORT = 65535
ONE_HOP = 1
TWO_HOPS = 2
THREE = 3


def scope(
    forwarded: str | None = None,
    *,
    client: tuple[Any, ...] | None = (PEER, PEER_PORT),
) -> dict[str, Any]:
    """Build an http scope with one forwarded header value."""
    headers = (
        [] if forwarded is None else [(b"x-forwarded-for", forwarded.encode())]
    )
    built: dict[str, Any] = {"type": "http", "headers": headers}
    if client is not None:
        built["client"] = client
    return built


def resolve(forwarded: str | None = None, **kwargs: Any) -> Any:  # noqa: ANN401
    """Resolve from the default trusted peer against `TRUSTED`."""
    return resolve_client_address(
        scope(forwarded), TrustedProxies(TRUSTED, **kwargs)
    )


class TestPeerResult:
    """A result built from the transport peer carries its port and hops."""

    def test_untrusted_peer_keeps_its_port_and_zero_hops(self) -> None:
        """The peer's own port is reported and no proxy was walked past."""
        # Arrange
        trusted = TrustedProxies([])
        # Act
        result = resolve_client_address(
            scope(client=("9.9.9.9", PEER_PORT)), trusted
        )
        # Assert
        assert result is not None
        assert result.reason is ClientAddressReason.UNTRUSTED_PEER
        assert result.port == PEER_PORT
        assert result.hops == 0

    def test_a_client_without_a_port_reports_none(self) -> None:
        """A one-item client tuple resolves with no port instead of failing."""
        # Act
        result = resolve_client_address(
            scope(client=("9.9.9.9",)), TrustedProxies(TRUSTED)
        )
        # Assert
        assert result is not None
        assert result.port is None

    def test_zone_id_is_dropped_from_the_address_and_key(self) -> None:
        """A scoped peer resolves to its plain address, one bucket per host."""
        # Act
        result = resolve_client_address(
            scope(client=("fe80::1%eth0", PEER_PORT)), TrustedProxies([])
        )
        # Assert
        assert result is not None
        assert result.ip == ip_address("fe80::1")
        assert result.key == "fe80::1"


class TestHopCounts:
    """Each way the walk stops reports how many proxies it passed."""

    def test_unparsable_port_counts_the_hops_before_it(self) -> None:
        """A malformed entry behind one proxy reports one hop."""
        # Act
        result = resolve("1.2.3.4:abc, 10.0.0.1")
        # Assert
        assert result.reason is ClientAddressReason.MALFORMED_ENTRY
        assert result.hops == ONE_HOP
        assert result.port == PEER_PORT

    def test_non_ip_entry_counts_the_hops_before_it(self) -> None:
        """Text that is no address, behind one proxy, reports one hop."""
        # Act
        result = resolve("garbage, 10.0.0.1")
        # Assert
        assert result.reason is ClientAddressReason.MALFORMED_ENTRY
        assert result.hops == ONE_HOP

    def test_hop_limit_reports_the_hops_walked(self) -> None:
        """Passing the limit reports the hop that crossed it."""
        # Act
        result = resolve("1.2.3.4, 10.0.0.2, 10.0.0.1", max_hops=1)
        # Assert
        assert result.reason is ClientAddressReason.HOP_LIMIT
        assert result.hops == TWO_HOPS

    def test_exhausted_chain_reports_every_hop(self) -> None:
        """An all-trusted chain reports each entry it walked past."""
        # Act
        result = resolve("10.0.0.1, 10.0.0.2")
        # Assert
        assert result.reason is ClientAddressReason.CHAIN_EXHAUSTED
        assert result.hops == TWO_HOPS
        assert result.port == PEER_PORT


class TestCaps:
    """The caps keep exactly the rightmost entries and bytes, by default too."""

    def test_entry_cap_keeps_the_rightmost_entries(self) -> None:
        """One entry over the cap drops only the leftmost one."""
        # Act
        result = resolve(
            "1.1.1.1, 2.2.2.2, 10.0.0.1, 10.0.0.2", max_entries=THREE
        )
        # Assert
        assert result.reason is ClientAddressReason.RESOLVED
        assert result.key == "2.2.2.2"
        assert result.hops == TWO_HOPS

    def test_default_entry_cap_is_64(self) -> None:
        """64 trusted entries are all read; 65 hit the cap."""
        # Arrange
        at_cap = ", ".join(["10.0.0.1"] * DEFAULT_MAX_ENTRIES)
        over_cap = ", ".join(["10.0.0.1"] * (DEFAULT_MAX_ENTRIES + 1))
        # Act
        read = resolve(at_cap)
        capped = resolve(over_cap)
        # Assert
        assert read.reason is ClientAddressReason.CHAIN_EXHAUSTED
        assert capped.reason is ClientAddressReason.TOO_MANY_ENTRIES
        assert capped.hops == DEFAULT_MAX_ENTRIES

    def test_default_byte_cap_is_8192(self) -> None:
        """A header of exactly 8192 bytes is whole; one byte more is cut."""
        # Arrange
        entry = "10.0.0.1"
        at_cap = " " * (DEFAULT_MAX_HEADER_BYTES - len(entry)) + entry
        # Act
        whole = resolve(at_cap)
        cut = resolve(" " + at_cap)
        # Assert
        assert whole.reason is ClientAddressReason.CHAIN_EXHAUSTED
        assert cut.reason is ClientAddressReason.HEADER_TOO_LARGE
        assert cut.hops == ONE_HOP

    def test_values_joined_at_the_byte_cap_are_not_cut(self) -> None:
        """Two values whose join is exactly the cap, comma counted, stay whole."""
        # Arrange
        headers = [
            (b"x-forwarded-for", b"1.2.3.4"),
            (b"x-forwarded-for", b"10.0.0.1"),
        ]
        limit = len(b"1.2.3.4,10.0.0.1")
        built = {
            "type": "http",
            "headers": headers,
            "client": (PEER, PEER_PORT),
        }
        # Act
        result = resolve_client_address(
            built, TrustedProxies(TRUSTED, max_header_bytes=limit)
        )
        # Assert
        assert result is not None
        assert result.reason is ClientAddressReason.RESOLVED
        assert result.key == "1.2.3.4"

    def test_cut_after_leading_space_keeps_the_whole_entry(self) -> None:
        """A cut that removes only leading space keeps the entry after it."""
        # Arrange
        header = " 1.2.3.4,10.0.0.1"
        # Act
        result = resolve(header, max_header_bytes=len(header) - 1)
        # Assert
        assert result.reason is ClientAddressReason.RESOLVED
        assert result.key == "1.2.3.4"


class TestPorts:
    """Every valid port is kept and the first invalid one refused."""

    def test_five_digit_port_is_kept(self) -> None:
        """A five-digit port resolves with that port."""
        # Act
        result = resolve(f"1.2.3.4:{FIVE_DIGIT_PORT}")
        # Assert
        assert result.reason is ClientAddressReason.RESOLVED
        assert result.port == FIVE_DIGIT_PORT

    def test_highest_port_is_kept(self) -> None:
        """Port 65535 is valid."""
        # Act
        result = resolve(f"1.2.3.4:{MAX_PORT}")
        # Assert
        assert result.port == MAX_PORT

    def test_port_past_the_highest_is_malformed(self) -> None:
        """Port 65536 makes the entry malformed."""
        # Act
        result = resolve(f"1.2.3.4:{MAX_PORT + 1}")
        # Assert
        assert result.reason is ClientAddressReason.MALFORMED_ENTRY


class TestMappedNetworks:
    """An IPv4-mapped network folds at its exact prefix boundary."""

    def test_the_whole_mapped_range_trusts_every_ipv4_peer(self) -> None:
        """`::ffff:0.0.0.0/96` is the IPv4 space and matches an IPv4 peer."""
        # Act
        trusted = TrustedProxies(["::ffff:0.0.0.0/96"])
        # Assert
        assert ip_address("1.2.3.4") in trusted


class TestMiddlewarePassThrough:
    """The middleware hands the request body channel on unchanged."""

    async def test_receive_reaches_the_app(self) -> None:
        """The app reads the body through the same receive callable."""
        # Arrange
        body = {"type": "http.request", "body": b"payload"}
        seen: list[Message] = []

        async def receive() -> Message:
            return body

        async def send(message: Message) -> None:
            """Discard the message."""

        async def app(scope: Scope, receive: Receive, send: Send) -> None:  # noqa: ARG001
            seen.append(await receive())

        middleware = ClientAddressMiddleware(
            app, trusted=TrustedProxies(TRUSTED)
        )
        # Act
        await middleware(scope("1.2.3.4"), receive, send)
        # Assert
        assert seen == [body]
