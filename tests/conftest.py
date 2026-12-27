"""Shared fixtures.

Every platform test runs twice, once through the synchronous API and once
through the asynchronous one, against the same recorded cassette. By default
nothing touches the network.

Recordings are never committed: they stay in ``tests/cassettes`` on the
machine that made them. A test without one replays the cassette written by
hand in ``tests/handwritten``, and is skipped if there is none either.
``pytest --record`` calls the real APIs with the credentials in ``.env`` and
rewrites the recordings of the tests that run. ``pytest --live`` calls the
real APIs and leaves the recordings alone. ``pytest --anonymise`` applies each
test's anonymiser to recordings made before it had one. None of them writes to
``tests/handwritten``.
"""

from __future__ import annotations

import asyncio
import errno
import io
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, TypeVar

import pytest

from socialreaper import Client, ConfigurationError, Query, credentials
from socialreaper.testing import (
    Anonymiser,
    Cassette,
    RecordingTransport,
    ReplayTransport,
    Scrubber,
    instant,
)
from socialreaper.transport import HttpxTransport

ROOT = Path(__file__).parent.parent
CASSETTES = Path(__file__).parent / "cassettes"
HANDWRITTEN = Path(__file__).parent / "handwritten"
#: Why a test without a cassette is skipped. The same for each, so that -ra counts them.
NO_CASSETTE = (
    "no cassette for a recorded test; recordings are not in git, "
    'see "Tests" in docs/development/index.md'
)

C = TypeVar("C", bound=Client)
T = TypeVar("T")


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("socialreaper")
    group.addoption(
        "--record",
        action="store_true",
        help="call the real APIs using .env and rewrite the cassettes of the tests that run",
    )
    group.addoption(
        "--live",
        action="store_true",
        help="call the real APIs using .env without touching the cassettes",
    )
    group.addoption(
        "--anonymise",
        action="store_true",
        help="apply each test's anonymiser to cassettes that have not been through it",
    )


@pytest.fixture(autouse=True)
def _private_cache(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep downloaded OpenAPI descriptions out of the real cache directory."""
    monkeypatch.setenv("SOCIALREAPER_CACHE_DIR", str(tmp_path_factory.mktemp("cache")))


@pytest.fixture
def temporary(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty temporary directory, for this process and those it starts."""
    directory = tmp_path_factory.mktemp("temporary")
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    monkeypatch.setenv("TMPDIR", str(directory))
    return directory


@pytest.fixture
def small_temporary(temporary: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The same, with room for 80 bytes in each file."""

    class Small(io.FileIO):
        def write(self, data: Any) -> int:
            room = 80 - self.seek(0, io.SEEK_END)
            if room <= 0:
                raise OSError(errno.ENOSPC, "No space left on device")
            return super().write(bytes(data)[:room])

    real = Path.open

    def open_file(self: Path, mode: str = "r", buffering: int = -1, **options: Any) -> Any:
        if buffering == 0 and self.parent == temporary:
            return Small(self, mode)
        return real(self, mode, buffering, **options)

    monkeypatch.setattr(Path, "open", open_file)
    return temporary


class Disk:
    """What is left on the disk of ``small_disk``."""

    room = 10**6


@pytest.fixture
def small_disk(monkeypatch: pytest.MonkeyPatch) -> Disk:
    """A disk that is full once ``room`` more bytes have gone to files opened without a buffer."""
    disk = Disk()

    class Small(io.FileIO):
        def write(self, data: Any) -> int:
            data = bytes(data)[: disk.room]
            if not data:
                raise OSError(errno.ENOSPC, "No space left on device")
            disk.room -= len(data)
            return super().write(data)

        def truncate(self, size: int | None = None) -> int:
            before = self.seek(0, io.SEEK_END)
            disk.room += before - super().truncate(size)
            return self.seek(0, io.SEEK_END)

    real = Path.open

    def open_file(self: Path, mode: str = "r", buffering: int = -1, **options: Any) -> Any:
        if buffering == 0:
            return Small(self, mode)
        return real(self, mode, buffering, **options)

    monkeypatch.setattr(Path, "open", open_file)
    return disk


@pytest.fixture(params=["sync", "async"])
def mode(request: pytest.FixtureRequest) -> str:
    """Which API a test goes through."""
    return request.param


@pytest.fixture
def collect(mode: str) -> Callable[[Query[T]], list[T]]:
    """Run a query to a list, synchronously or asynchronously."""

    def collect(query: Query[T]) -> list[T]:
        if mode == "sync":
            return query.collect()
        return asyncio.run(query.acollect())

    return collect


@pytest.fixture
def first(mode: str) -> Callable[[Query[T]], T | None]:
    """Get a query's first item, synchronously or asynchronously."""

    def first(query: Query[T]) -> T | None:
        if mode == "sync":
            return query.first()
        return asyncio.run(query.afirst())

    return first


@pytest.fixture
def one(mode: str) -> Callable[[Query[T]], T]:
    """Get a query's only item, synchronously or asynchronously."""

    def one(query: Query[T]) -> T:
        if mode == "sync":
            return query.one()
        return asyncio.run(query.aone())

    return one


@pytest.fixture
def fetch(mode: str) -> Callable[..., Any]:
    """Call ``client.fetch`` or ``client.afetch``."""

    def fetch(client: Client, url: str, **kwargs: Any) -> Any:
        if mode == "sync":
            return client.fetch(url, **kwargs)
        return asyncio.run(client.afetch(url, **kwargs))

    return fetch


def _secret_values(values: dict[str, Any]) -> list[str]:
    return [
        str(value)
        for name, value in values.items()
        if isinstance(value, str) and not name.endswith("_url")
    ]


PASSED = pytest.StashKey[bool]()


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Any:
    report = yield
    if report.when == "call":
        item.stash[PASSED] = report.passed
    if report.skipped and call.excinfo is not None and str(call.excinfo.value) == NO_CASSETTE:
        # In one place, or -ra has a line for each test.
        report.longrepr = (__file__, 1, NO_CASSETTE)
    return report


@pytest.fixture
def make_client(request: pytest.FixtureRequest, mode: str) -> Iterator[Callable[..., Any]]:
    """Build a platform client wired to this test's cassette.

    ``make_client(YouTube, api_key="test-key")`` replays
    ``tests/cassettes/youtube/<test name>.json``, or the file of that name in
    ``tests/handwritten/youtube`` if there is no recording, with the
    placeholder credentials given. Under ``--record`` or ``--live`` the
    synchronous run uses the real credentials from ``.env`` instead, and is
    skipped if they are not set. ``fixed`` holds constructor arguments that
    are not secret and must be the same in both cases, such as an instance URL.
    ``anonymise`` is the :class:`~socialreaper.testing.Anonymiser` that a
    new recording goes through before it is saved.
    """
    record = bool(request.config.getoption("--record"))
    live = bool(request.config.getoption("--live"))
    anonymise_old = bool(request.config.getoption("--anonymise"))
    node: Any = request.node
    clients: list[Client] = []
    cassettes: list[tuple[Cassette, Anonymiser | None]] = []
    transports: list[Any] = []

    def make(
        cls: type[C],
        *,
        fixed: dict[str, Any] | None = None,
        anonymise: Anonymiser | None = None,
        **placeholders: Any,
    ) -> C:
        name = Path(cls.name) / f"{node.originalname}.json"
        recording = CASSETTES / name
        fixed = fixed or {}
        if (record or live) and mode == "sync":
            # The test credentials are the ones in .env, even if the shell
            # has older values of the same variables.
            credentials.load_env_file(ROOT / ".env", override=True)
            try:
                real = credentials.from_env(cls)
            except ConfigurationError as exc:
                pytest.skip(str(exc))
            secrets = _secret_values(real)
            real.update(fixed)
            transport: Any = HttpxTransport(tls=cls._tls())
            transports.append(transport)
            scrubber = Scrubber(secrets)
            if record:
                cassette = Cassette(recording)
                cassettes.append((cassette, anonymise))
                transport = RecordingTransport(transport, cassette, scrubber)
            client = cls(**real, transport=transport)
            # Tokens the client fetches while recording are secrets too.
            scrubber.more = client._auth.secrets
        elif live:
            pytest.skip("--live runs each test once, synchronously")
        else:
            path = recording if recording.is_file() else HANDWRITTEN / name
            if not path.is_file():
                pytest.skip(NO_CASSETTE)
            arguments = {**placeholders, **fixed}
            scrubber = Scrubber(_secret_values(placeholders))
            cassette = Cassette.load(path)
            if (
                anonymise_old
                and path == recording
                and anonymise is not None
                and not cassette.anonymised
            ):
                anonymise.cassette(cassette)
                cassette.save()
            client = cls(**arguments, transport=ReplayTransport(cassette, scrubber))
            instant(client, start=time.time())
        clients.append(client)
        return client

    yield make

    for client in clients:
        client.close()
    for transport in transports:
        transport.close()
    # A test that failed or skipped while recording would leave a cassette
    # that does not match it, so the one already there is kept.
    passed = request.node.stash.get(PASSED, False)
    for cassette, anonymiser in cassettes:
        if cassette.interactions and passed:
            if anonymiser is not None:
                anonymiser.cassette(cassette)
            cassette.save()
