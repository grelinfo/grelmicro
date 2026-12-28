"""Tests for the leader election metadata key check."""

import asyncio
import re
import warnings
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import timedelta
from pathlib import Path

import pytest

from grelmicro._deprecation import INVALID_METADATA_KEY, invalid_metadata_keys
from grelmicro.coordination._protocol import LeaderElectionBackend
from grelmicro.coordination.leaderelection import (
    LeaderElection,
    LeaderElectionConfig,
)
from grelmicro.coordination.memory import MemoryLeaderElectionAdapter
from grelmicro.coordination.sqlite import SQLiteLeaderElectionAdapter
from grelmicro.errors import Grelmicro047Warning, GrelmicroFutureWarning
from grelmicro.providers.sqlite import SQLiteProvider
from tests._future import assert_future_warning
from tests._warnings import without_resource_warnings
from tests.task._helpers import cancel_group, start_task

pytestmark = [pytest.mark.timeout(15)]

ELECTION = "worker"
"""The election every `LeaderElection` here stands in."""

LONGEST_KEY = "k" * 63
"""The longest key the rule takes."""

INVALID_KEYS = [
    pytest.param("deployment/region", id="slash"),
    pytest.param("pod name", id="space"),
    pytest.param("", id="empty"),
    pytest.param("k" * 64, id="64-characters"),
    pytest.param("-pod", id="leading-dash"),
    pytest.param("pod.", id="trailing-dot"),
    pytest.param("_pod", id="leading-underscore"),
    pytest.param("pod\n", id="trailing-newline"),
    pytest.param("région", id="non-ascii"),
]
"""Keys the Kubernetes API server refuses as an annotation name."""

VALID_KEYS = [
    pytest.param(LONGEST_KEY, id="63-characters"),
    pytest.param("p", id="one-letter"),
    pytest.param("7", id="one-digit"),
    pytest.param("pod.name_v-1", id="dot-underscore-dash-inside"),
    pytest.param("Pod.Region", id="uppercase"),
]
"""Keys the Kubernetes API server takes as an annotation name."""


def _no_future_warning(build: object) -> None:
    """Assert calling `build` emits no `GrelmicroFutureWarning`."""
    assert callable(build)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        build()
    leaked = [
        str(warning.message)
        for warning in without_resource_warnings(caught)
        if issubclass(warning.category, GrelmicroFutureWarning)
    ]
    assert not leaked, leaked


@pytest.mark.parametrize("key", INVALID_KEYS)
def test_an_invalid_key_warns_at_the_line_that_built_the_election(
    key: str,
) -> None:
    """The warning names the key, the rule and 0.47.0, at the caller's line."""
    expected = invalid_metadata_keys([key]).message

    with pytest.warns(Grelmicro047Warning, match=re.escape(expected)) as caught:
        LeaderElection(ELECTION, metadata={key: "value"})

    assert [
        warning.filename for warning in without_resource_warnings(caught)
    ] == [__file__]


@pytest.mark.parametrize("key", INVALID_KEYS)
def test_an_invalid_key_warns_through_from_config(key: str) -> None:
    """`from_config` checks the keys as the constructor does."""
    expected = invalid_metadata_keys([key]).message

    with pytest.warns(Grelmicro047Warning, match=re.escape(expected)) as caught:
        LeaderElection.from_config(
            ELECTION, LeaderElectionConfig(), metadata={key: "value"}
        )

    assert [
        warning.filename for warning in without_resource_warnings(caught)
    ] == [__file__]


@pytest.mark.parametrize("key", VALID_KEYS)
def test_a_valid_key_builds_without_a_warning(key: str) -> None:
    """A key the annotation rule takes warns nothing, on either path."""
    _no_future_warning(lambda: LeaderElection(ELECTION, metadata={key: "v"}))
    _no_future_warning(
        lambda: LeaderElection.from_config(
            ELECTION, LeaderElectionConfig(), metadata={key: "v"}
        )
    )


def test_the_warning_matches_its_entry() -> None:
    """An invalid key warns with the entry's message, a valid one with nothing."""
    assert_future_warning(
        invalid_metadata_keys(["pod name"]),
        default=lambda: LeaderElection(ELECTION, metadata={"pod name": "v"}),
        explicit=lambda: LeaderElection(ELECTION, metadata={"pod_name": "v"}),
    )


def test_no_metadata_builds_without_a_warning() -> None:
    """An election with no metadata, or an empty one, warns nothing."""
    _no_future_warning(lambda: LeaderElection(ELECTION))
    _no_future_warning(lambda: LeaderElection(ELECTION, metadata={}))


def test_several_invalid_keys_warn_once_naming_each() -> None:
    """One build warns once, naming every invalid key and none of the valid."""
    metadata = {"pod name": "a", "region": "b", "deployment/region": "c"}

    with pytest.warns(Grelmicro047Warning) as caught:
        LeaderElection(ELECTION, metadata=metadata)

    assert [
        str(warning.message) for warning in without_resource_warnings(caught)
    ] == [invalid_metadata_keys(["pod name", "deployment/region"]).message]


def test_the_message_words_the_rule_and_the_switch() -> None:
    """The message names the key, the error to come and the key rule."""
    message = invalid_metadata_keys(["pod name"]).message

    assert message == (
        "`LeaderElection(metadata=)` key 'pod name' is not a Kubernetes "
        "annotation name, and raises `SettingsValidationError` from 0.47.0. "
        "Until then the Kubernetes backend fails every acquire, so the "
        "worker never leads there, and every other backend stores the key. "
        "A key takes 1 to 63 characters: letters, digits, `-`, `_` and `.`, "
        "starting and ending with a letter or a digit."
    )
    assert INVALID_METADATA_KEY.category is Grelmicro047Warning


@asynccontextmanager
async def _memory(_: Path) -> AsyncGenerator[LeaderElectionBackend]:
    """Open a memory leader election adapter."""
    async with MemoryLeaderElectionAdapter() as adapter:
        yield adapter


@asynccontextmanager
async def _sqlite(tmp_path: Path) -> AsyncGenerator[LeaderElectionBackend]:
    """Open a SQLite leader election adapter on a temp file."""
    provider = SQLiteProvider(tmp_path / "leader.db")
    async with (
        provider,
        SQLiteLeaderElectionAdapter(provider=provider) as adapter,
    ):
        yield adapter


@pytest.mark.parametrize(
    "make_backend", [_memory, _sqlite], ids=["memory", "sqlite"]
)
async def test_an_invalid_key_still_leads_and_is_stored_elsewhere(
    make_backend: Callable[
        [Path], AbstractAsyncContextManager[LeaderElectionBackend]
    ],
    tmp_path: Path,
) -> None:
    """Off Kubernetes, the election still leads and stores the key as given."""
    metadata: Mapping[str, str] = {"pod name": "web-1", "a/b": "c"}

    async with make_backend(tmp_path) as backend:
        with pytest.warns(Grelmicro047Warning):
            election = LeaderElection(
                ELECTION,
                backend=backend,
                metadata=metadata,
                lease_duration=timedelta(milliseconds=200),
                renew_deadline=timedelta(milliseconds=150),
                retry_interval=0.02,
                backend_timeout=0.1,
            )
        async with asyncio.TaskGroup() as group:
            await start_task(group, election)
            await election.wait_for_leader()
            record = election.record
            cancel_group(group)

    assert record is not None
    assert dict(record.metadata) == metadata
