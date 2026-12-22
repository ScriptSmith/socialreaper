"""The command line, driven against the made-up API in ``toy.py``."""

from __future__ import annotations

import csv
import inspect
import io
import json
import logging
import os
import re
import select
import shlex
import signal
import subprocess
import sys
import threading
import time
import types
import warnings
from collections.abc import Callable, Iterable, Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, Optional, Union, Unpack

import pytest

from socialreaper import (
    BlockedError,
    ClientOptions,
    ConfigurationError,
    GitHub,
    Item,
    NotFoundError,
    Query,
    QuotaExceededError,
    Request,
    Response,
    Retry,
    SchemaError,
    cli,
    tools,
    util,
)
from socialreaper.cli import main
from socialreaper.query import Common, Limited, Page, Paged
from socialreaper.redact import BY_NAME
from socialreaper.testing import MockTransport, instant, json_response
from socialreaper.transport import TransportError
from socialreaper.util import takes_dates

from .test_openapi import DOCUMENT
from .toy import OnePost, Posts, Toy, ToyServer

SERVERS: list[ToyServer] = []


class CliToy(Toy):
    """Toy API client for testing the command line.

    :param region: Where the made-up API lives.
    """

    openapi_url = "https://specs.test/toy.json"
    #: Tests set this to adjust each client the command line creates.
    on_create: ClassVar[Callable[[CliToy], None] | None] = None

    def _source(self) -> str:
        return f"{super()._source()}?region={self.region}"

    def __init__(
        self,
        token: str = "good-token",
        region: str | None = None,
        *,
        sandbox: bool = False,
        **options: Unpack[ClientOptions],
    ) -> None:
        server = ToyServer(posts=5, comments=3, page_size=2)
        SERVERS.append(server)

        def handle(request: Request):
            if request.url == self.openapi_url:
                return json_response(DOCUMENT)
            return server(request)

        super().__init__(token, region, transport=MockTransport(handle), **options)
        instant(self)
        self.server = server
        self.sandbox = sandbox
        if CliToy.on_create is not None:
            CliToy.on_create(self)

    def search(
        self,
        query: str,
        *tags: str,
        limit: int | None = None,
        exact: bool = False,
        sort: str = "new",
        **params: Any,
    ) -> Posts:
        """Posts that match a search.

        :param query: What to look for.
        :param limit: Most posts to return, which can be
            written over two lines.
        :param exact: Match the whole phrase.
        :param sort: ``new`` or ``top``.
        """
        self.searched = {"query": query, "tags": tags, "exact": exact, "sort": sort, **params}
        request = Request.get("posts", per_page=self._page_size(limit, 3))
        return Posts(self, Limited(Paged(request, self._page), limit))

    def refresh(self) -> dict[str, Any]:
        """Not a step: it returns no query, so the command line leaves it out."""
        return {}

    def user_posts(self, user_id: int, *, limit: int | None = None) -> Query[Item]:
        """Posts by one user."""
        self.searched = {"user_id": user_id}
        return Query(self, Limited(Paged(Request.get("posts"), self._page), limit))


class Users(Query[Item]):
    def posts(self, *, limit: int | None = None) -> Posts:
        """Posts by each user."""
        client = self._client
        return self._each(
            lambda user: Limited(Paged(Request.get("posts"), client._page), limit), Posts
        )


class Locked(CliToy):
    """Toy API client that needs a token from the environment."""

    name = "locked"
    env = ("token",)

    def __init__(self, token: str, region: str | None = None, **options: Any) -> None:
        super().__init__(token, region, **options)


ROOT = Path(__file__).parent.parent


@pytest.fixture(autouse=True)
def _in_tmp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("TOY_TOKEN", "TOY_REGION", "TOY_SANDBOX", "LOCKED_TOKEN"):
        monkeypatch.delenv(f"SOCIALREAPER_{name}", raising=False)
    monkeypatch.setattr(CliToy, "on_create", None)
    SERVERS.clear()


def run(*argv: str, platforms: dict[str, type[CliToy]] | None = None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    status = main(list(argv), platforms=platforms or {"toy": CliToy}, stdout=out, stderr=err)
    return status, out.getvalue(), err.getvalue()


def lines(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines()]


def fail_on_request(number: int) -> Callable[[CliToy], None]:
    """Make each client the command line creates answer 500 to its request ``number``."""

    def on_create(client: CliToy) -> None:
        client.retry = Retry(attempts=0)
        server = client.server

        def handle(request: Request):
            if len(server.paths) == number - 1:
                server.failures.append(500)
            return server(request)

        client._transport._handler = handle

    return on_create


ALL_COMMENTS = [f"p{p}c{c}" for p in range(5) for c in range(3)]


def test_a_chain_of_steps_prints_json_lines():
    status, out, err = run("toy", "posts", "--limit", "2", "comments", "--limit=1")
    assert status == 0
    assert [item["id"] for item in lines(out)] == ["p0c0", "p1c0"]
    assert err == ""


def test_total_limits_the_whole_run_and_options_go_anywhere():
    status, out, _ = run("--total", "3", "toy", "posts", "comments")
    assert status == 0
    assert len(lines(out)) == 3
    _, again, _ = run("toy", "posts", "comments", "--total=3")
    assert again == out


def test_output_to_csv_and_json_files(tmp_path):
    status, out, err = run("toy", "posts", "-o", "posts.csv")
    assert (status, out) == (0, "")
    assert "wrote 5 items to posts.csv" in err
    with (tmp_path / "posts.csv").open(newline="") as file:
        assert [row["id"] for row in csv.DictReader(file)] == ["p0", "p1", "p2", "p3", "p4"]

    run("toy", "posts", "--limit", "2", "--output", "out/posts.json")
    assert [p["id"] for p in json.loads((tmp_path / "out" / "posts.json").read_text())] == [
        "p0",
        "p1",
    ]

    run("toy", "posts", "--limit", "1", "-o", "data.txt", "-f", "json")
    assert json.loads((tmp_path / "data.txt").read_text()) == [{"id": "p0", "title": "Post 0"}]


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def run_on_terminal(*argv: str) -> str:
    out = Terminal()
    assert main(list(argv), platforms={"toy": CliToy}, stdout=out, stderr=io.StringIO()) == 0
    return out.getvalue()


def test_a_terminal_gets_indented_coloured_json(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    out = run_on_terminal("toy", "posts", "--limit", "2")
    assert '\x1b[1;34m"id"\x1b[0m: \x1b[32m"p0"\x1b[0m' in out
    plain = re.sub(r"\x1b\[[0-9;]*m", "", out)
    assert (
        plain
        == '{\n  "id": "p0",\n  "title": "Post 0"\n}\n{\n  "id": "p1",\n  "title": "Post 1"\n}\n'
    )


def test_no_color_and_the_options_turn_styling_off_or_on(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    out = run_on_terminal("toy", "posts", "--limit", "1")
    assert "\x1b" not in out
    assert out.startswith("{\n")
    out = run_on_terminal("toy", "posts", "--limit", "1", "--pretty", "never", "--color=always")
    assert (
        out
        == '{\x1b[1;34m"id"\x1b[0m: \x1b[32m"p0"\x1b[0m, \x1b[1;34m"title"\x1b[0m: \x1b[32m"Post 0"\x1b[0m}\n'
    )
    status, out, _ = run("toy", "posts", "--limit", "1", "--pretty", "always")
    assert (status, out) == (0, '{\n  "id": "p0",\n  "title": "Post 0"\n}\n')
    status, _, err = run("toy", "posts", "--color", "sometimes")
    assert status == 2
    assert "--color is one of auto, always, never" in err


UNKIND = {"id": "p0", "\x9b2Jkey\x7f": "\x1b[2Jgone\r\x9b\x80\ttab \u00a0\u00e9"}


@pytest.fixture
def unkind(monkeypatch):
    """Make the first post hold control characters, in a key as well as in a value."""

    def on_create(client: CliToy) -> None:
        client.server.posts[0] = dict(UNKIND)

    monkeypatch.setattr(CliToy, "on_create", on_create)


@pytest.mark.usefixtures("unkind")
@pytest.mark.parametrize("command", ["posts --total 1", "posts --total 1 -f json", "fetch posts"])
@pytest.mark.parametrize("style", ["", "--color always", "--color never --pretty never"])
def test_json_on_a_terminal_holds_no_control_characters(command, style):
    out = plain(run_on_terminal("toy", *command.split(), *style.split()))
    assert not re.search(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]", out)
    assert "\\u009b2Jkey\\u007f" in out
    assert "\u00a0\u00e9" in out
    data = json.loads(out)
    items = data["items"] if command == "fetch posts" else data
    assert (items if isinstance(items, dict) else items[0]) == UNKIND


@pytest.mark.usefixtures("unkind")
@pytest.mark.parametrize("style", ["", "--color always", "--pretty always"])
def test_json_in_a_pipe_or_a_file_holds_the_text_as_it_came(tmp_path, style):
    for output in ([], ["-o", "p.jsonl"]):
        _, out, _ = run("toy", "posts", "--total", "1", *style.split(), *output)
        text = plain((tmp_path / "p.jsonl").read_text(encoding="utf-8") if output else out)
        assert "\x9b2Jkey\x7f" in text
        assert json.loads(text) == UNKIND


def test_a_pretty_json_array_still_parses():
    status, out, _ = run("-f", "json", "--pretty", "always", "toy", "posts", "--limit", "2")
    assert status == 0
    assert [p["id"] for p in json.loads(out)] == ["p0", "p1"]
    assert '\n  {\n    "id": "p0",' in out


def test_pretty_and_color_always_reach_a_file(tmp_path):
    run("toy", "posts", "--limit", "2", "-o", "plain.json")
    assert (tmp_path / "plain.json").read_text() == (
        '[\n  {"id": "p0", "title": "Post 0"},\n  {"id": "p1", "title": "Post 1"}\n]\n'
    )
    run("toy", "posts", "--limit", "2", "-o", "pretty.json", "--pretty", "always")
    text = (tmp_path / "pretty.json").read_text()
    assert [p["id"] for p in json.loads(text)] == ["p0", "p1"]
    assert '\n  {\n    "id": "p0",' in text
    run("toy", "posts", "--limit", "1", "-o", "p.jsonl", "--pretty", "always")
    assert (tmp_path / "p.jsonl").read_text() == '{\n  "id": "p0",\n  "title": "Post 0"\n}\n'
    run("toy", "posts", "--limit", "1", "-o", "p.jsonl", "--append", "--color", "always")
    text = (tmp_path / "p.jsonl").read_text()
    assert text.startswith('{\n  "id": "p0",\n  "title": "Post 0"\n}\n{\x1b[1;34m"id"\x1b[0m: ')
    assert text.endswith('\x1b[1;34m"title"\x1b[0m: \x1b[32m"Post 0"\x1b[0m}\n')


def test_json_array_on_standard_output_and_append():
    _, out, _ = run("-f", "json", "toy", "posts", "--limit", "2")
    assert [p["id"] for p in json.loads(out)] == ["p0", "p1"]
    assert json.loads(run("-f", "json", "toy", "posts", "--limit", "0")[1]) == []

    run("toy", "posts", "--limit", "1", "-o", "posts.jsonl")
    run("toy", "posts", "--limit", "2", "-o", "posts.jsonl", "--append")
    with open("posts.jsonl") as file:
        assert [p["id"] for p in lines(file.read())] == ["p0", "p0", "p1"]


def test_flatten():
    _, out, _ = run("toy", "posts", "--limit", "1", "comments", "--limit", "1", "--flatten")
    assert lines(out) == [{"id": "p0c0", "post": "p0"}]


def test_a_global_flag_can_be_given_as_true_or_false(monkeypatch):
    monkeypatch.setattr(
        CliToy, "on_create", lambda client: client.server.posts[0].update(by={"n": 1})
    )
    _, out, _ = run("toy", "posts", "--limit", "1", "--flatten=yes")
    assert lines(out) == [{"id": "p0", "title": "Post 0", "by.n": 1}]
    _, out, _ = run("toy", "posts", "--limit", "1", "--flatten=no")
    assert lines(out) == [{"id": "p0", "title": "Post 0", "by": {"n": 1}}]

    run("toy", "posts", "--limit", "2", "-o", "posts.jsonl")
    run("toy", "posts", "--limit", "1", "-o", "posts.jsonl", "--append=false")
    assert file_ids(Path("posts.jsonl")) == ["p0"]
    run("toy", "posts", "--limit", "1", "-o", "posts.jsonl", "--append=1")
    assert file_ids(Path("posts.jsonl")) == ["p0", "p0"]


def test_arguments_and_options_reach_the_method():
    status, _, _ = run(
        "toy", "search", "cats and dogs", "pets", "cute", "--exact", "--sort", "top", "-P", "lang=en",
        "-P", "tweet.fields=a", "--limit", "1",
    )  # fmt: skip
    assert status == 0
    status, _, err = run("toy", "search", "cats", "--no-exact", "--limit=1")
    assert status == 0, err
    status, _, err = run("toy", "user-posts", "42", "--limit", "1")
    assert status == 0, err
    status, out, err = run("toy", "user-posts", "42", "--limit", "none")
    assert status == 0, err
    assert len(lines(out)) == 5


def test_values_are_converted_to_the_parameter_type(monkeypatch):
    seen: dict[str, Any] = {}
    original = CliToy.search

    def spy(self, *args, **kwargs):
        seen.update(args=args, kwargs=kwargs)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(CliToy, "search", spy)
    monkeypatch.setattr(
        spy, "__signature__", __import__("inspect").signature(original), raising=False
    )
    run("toy", "search", "q", "t1", "--limit", "2", "--exact", "false", "-P", "n=5")
    assert seen["args"] == ("q", "t1")
    assert seen["kwargs"] == {"limit": 2, "exact": False, "n": "5"}


Many = str | Iterable[str] | None
When = datetime | date | str | None


class Tagging(CliToy):
    """Toy API client whose search takes any number of tags and one date."""

    def search(
        self, query: str, *, tag: Many = None, since: When = None, limit: int | None = None
    ) -> Posts:
        """Posts that match a search."""
        self.searched = {"query": query, "tag": tag, "since": since}
        return Posts(self, Limited(Paged(Request.get("posts"), self._page), limit))


def test_only_an_option_that_takes_several_values_can_be_repeated(monkeypatch):
    clients: list[CliToy] = []
    monkeypatch.setattr(CliToy, "on_create", clients.append)
    tagging: dict[str, type[CliToy]] = {"toy": Tagging}
    argv = ["toy", "search", "x", "--tag", "a", "--tag", "b", "--limit", "1"]
    status, _, err = run(*argv, platforms=tagging)
    assert status == 0, err
    assert clients[-1].searched["tag"] == ["a", "b"]
    # A type alias that names only types of one value is one value.
    argv = ["toy", "search", "x", "--since", "2026-01-01", "--since", "2026-02-01"]
    status, out, err = run(*argv, platforms=tagging)
    assert (status, out) == (2, "")
    assert "--since takes one value" in err
    assert clients[-1].server.paths == []


class Several(CliToy):
    """Toy API client with steps whose last argument takes any number of values."""

    def items(self, ids: Many, *, limit: int | None = None) -> Posts:
        """Posts by id.

        :param ids: One id or more.
        """
        self.searched = {"ids": ids}
        return self.posts(limit=limit)

    def tagged(self, sort: str, tags: Iterable[str | int] | str | None = None) -> Posts:
        """Posts with a tag."""
        self.searched = {"sort": sort, "tags": tags}
        return self.posts()

    def listed(self, ids: Many = None) -> Posts:
        """Posts by id, or every post."""
        self.searched = {"ids": ids}
        return self.posts()

    def item(self, post_id) -> Posts:
        """One post."""
        self.searched = {"post_id": post_id}
        return self.posts(limit=1)


@pytest.mark.parametrize(
    ("words", "searched", "expected"),
    [
        (["items", "1"], {"ids": "1"}, "p0"),
        (["items", "1", "2", "3"], {"ids": ["1", "2", "3"]}, "p0"),
        (["items", "1", "2", "comments"], {"ids": ["1", "2"]}, "p0c0"),
        (["items", "1", "--limit", "2", "2", "comments"], {"ids": ["1", "2"]}, "p0c0"),
        # The first is required, so it is not read as a step.
        (["items", "comments", "comments"], {"ids": "comments"}, "p0c0"),
        (["items", "1", "--", "comments", "--", "-2"], {"ids": ["1", "comments", "-2"]}, "p0"),
        (["items", "1,2", "3"], {"ids": ["1,2", "3"]}, "p0"),
        (["items", "--ids", "1", "--ids", "2"], {"ids": ["1", "2"]}, "p0"),
        (["tagged", "new"], {"sort": "new", "tags": None}, "p0"),
        (["tagged", "new", "a", "b"], {"sort": "new", "tags": ["a", "b"]}, "p0"),
        (["tagged", "new", "comments"], {"sort": "new", "tags": None}, "p0c0"),
        (["tagged", "new", "--tags", "a", "comments"], {"sort": "new", "tags": "a"}, "p0c0"),
    ],
)
def test_a_step_takes_several_values_as_words(monkeypatch, words, searched, expected):
    clients: list[CliToy] = []
    monkeypatch.setattr(CliToy, "on_create", clients.append)
    status, out, err = run("toy", *words, platforms={"toy": Several})
    assert status == 0, err
    assert clients[-1].searched == searched
    assert lines(out)[0]["id"] == expected


@pytest.mark.parametrize(
    ("words", "message"),
    [
        (["items", "1", "--ids", "2"], "items: '1' already gives the IDS, so --ids cannot; give"),
        (["items", "--ids", "1", "2", "3"], "'2' would add to the IDS that --ids already gives"),
        (["search", "--query", "cats", "pets"], "search: 'pets' would be the QUERY that --query"),
        (["search", "--query=cats", "--", "comments"], "'comments' would be the QUERY that"),
        (["search", "cats", "pets", "--query", "x"], "'cats' already gives the QUERY, so --query"),
        (["tagged", "--sort", "new", "a"], "tagged: 'a' would be the SORT that --sort already"),
        (["tagged", "new", "--tags", "a", "b"], "'b' would add to the TAGS that --tags already"),
        (["user-posts", "1", "--user-id", "2"], "'1' already gives the USER_ID, so --user-id"),
        (["items"], "items needs a value for IDS"),
        (["item", "1", "2"], "item has no place for '2'; a step would be one of: comments"),
        (["user-posts", "1", "2"], "user-posts has no place for '2'"),
    ],
)
def test_words_a_step_has_no_place_for_are_refused(words, message):
    status, out, err = run("toy", *words, platforms={"toy": Several})
    assert (status, out) == (2, "")
    assert message in err
    assert SERVERS[-1].paths == []


def test_help_shows_which_steps_take_several_values():
    several: dict[str, type[CliToy]] = {"toy": Several}
    usage = {
        "items": "usage: ... items IDS ... [options]",
        "tagged": "usage: ... tagged SORT [TAGS ...] [options]",
        "item": "usage: ... item POST_ID [options]",
    }
    for step, line in usage.items():
        assert run("toy", step, "--help", platforms=several)[1].splitlines()[0] == line
    _, out, _ = run("toy", "items", "1", "2", "--help", platforms=several)
    assert "can be followed by:\n  comments\n" in out


class Described(CliToy):
    """Toy API client with every kind of argument."""

    def ranked(
        self, post: str, region: str = "US", *more: str, size: int, least: int = 0, tag: Many = ()
    ) -> Posts:
        """Posts by rank.

        :param post: The post to start from,
            by its address.
        :param region: Where to look.
        :param more: Other places.
        :param size: How many.
        :param least: Lowest rank.
        :param tag: Only this tag.
        """
        return self.posts()


def test_help_describes_every_argument_once():
    described: dict[str, type[CliToy]] = {"toy": Described}
    _, out, _ = run("toy", "ranked", "--help", platforms=described)
    assert out == (
        "usage: ... ranked POST [REGION] [MORE ...] [options]\n"
        "\n"
        "Posts by rank.\n"
        "\n"
        "arguments (or as options, such as --post POST):\n"
        "  POST      The post to start from, by its address.\n"
        "  REGION    Where to look. Default: US.\n"
        "  MORE ...  Other places.\n"
        "\n"
        "Put -- before a word that starts with - or names a step: ranked -- WORD\n"
        "\n"
        "options:\n"
        "  --size SIZE    How many. Required.\n"
        "  --least LEAST  Lowest rank. Default: 0.\n"
        "  --tag TAG      Only this tag.\n"
        "\n"
        "can be followed by:\n"
        "  comments\n"
        "\n"
        "socialreaper --help lists the options that go anywhere, such as -o and --total.\n"
    )
    # An argument without a description is there too, and a step without any has no table.
    _, out, _ = run("toy", "tagged", "--help", platforms={"toy": Several})
    assert "arguments (or as options, such as --sort SORT):\n  SORT\n  TAGS ...\n\nPut" in out
    _, out, _ = run("toy", "posts", "--help")
    assert "arguments" not in out


class ByPosition(CliToy):
    """Toy API client with arguments that can only be given by position."""

    def items(self, ids: Many, /, *, limit: int | None = None, **params: Any) -> Posts:
        """Posts by id."""
        self.searched = {"ids": ids, **params}
        return self.posts(limit=limit)

    def listed(self, ids: Many = None, /, **params: Any) -> Posts:
        """Posts by id, or every post."""
        self.searched = {"ids": ids, **params}
        return self.posts()

    def nearest(self, place: int, /, region: str = "US") -> Posts:
        """Posts near a place."""
        self.searched = {"place": place, "region": region}
        return self.posts()


@pytest.mark.parametrize(
    ("words", "searched"),
    [
        (["items", "1", "2"], {"ids": ["1", "2"]}),
        (["listed"], {"ids": None}),
        (["nearest", "1", "--region", "GB"], {"place": 1, "region": "GB"}),
        (["nearest", "1", "GB"], {"place": 1, "region": "GB"}),
    ],
)
def test_an_argument_without_a_name_is_given_as_a_word(monkeypatch, words, searched):
    clients: list[CliToy] = []
    monkeypatch.setattr(CliToy, "on_create", clients.append)
    status, _, err = run("toy", *words, platforms={"toy": ByPosition})
    assert status == 0, err
    assert clients[-1].searched == searched


def test_a_parameter_can_have_the_name_of_an_argument_without_one(monkeypatch):
    seen: list[dict[str, Any]] = []

    class Seen(ByPosition):
        def items(self, ids: Many, /, **params: Any) -> Posts:
            seen.append({"given": ids, **params})
            return self.posts()

    for words in (["1", "2", "-P", "ids=3"], ["-P", "ids=3", "1", "2"]):
        status, _, err = run("toy", "items", *words, platforms={"toy": Seen})
        assert status == 0, err
        assert seen.pop() == {"given": ["1", "2"], "ids": "3"}


@pytest.mark.parametrize(
    ("words", "message"),
    [
        (["items", "--ids", "1"], "items has no option --ids: IDS is given as a word"),
        (["items", "1", "--ids=2"], "items has no option --ids: IDS is given as a word"),
        (["listed", "--ids", "1"], "listed has no option --ids: IDS is given as a word"),
        (["items", "-P", "ids=1"], "items: IDS is given as a word, so -P cannot give it"),
        (["listed", "-P", "ids=1"], "listed: IDS is given as a word, so -P cannot give it"),
        (["items"], "items needs a value for IDS"),
        (["nearest", "--region", "GB"], "nearest needs a value for PLACE"),
        (["nearest", "here"], "PLACE needs a whole number, not 'here'"),
        (["nearest", "1", "GB", "--region", "US"], "'GB' already gives the REGION, so --region"),
        (["nearest", "--region", "GB", "1", "US"], "'US' would be the REGION that --region"),
    ],
)
def test_an_argument_without_a_name_has_no_option(words, message):
    status, out, err = run("toy", *words, platforms={"toy": ByPosition})
    assert (status, out) == (2, "")
    assert message in err
    assert SERVERS[-1].paths == []


@pytest.mark.parametrize("words", [["--tags", "a"], ["a", "--tags=b"], ["--tags", "a", "comments"]])
def test_an_option_named_like_more_words_does_not_go_to_the_api(words):
    # Python would put tags= among the **params of a step with *tags.
    status, out, err = run("toy", "search", "x", *words)
    assert (status, out) == (2, "")
    assert "search has no option --tags: TAGS is given as a word" in err
    assert SERVERS[-1].paths == []


def test_help_offers_no_option_for_an_argument_without_a_name():
    platforms: dict[str, type[CliToy]] = {"toy": ByPosition}
    _, out, _ = run("toy", "items", "--help", platforms=platforms)
    assert out.startswith("usage: ... items IDS ... [options]\n")
    assert "\narguments:\n  IDS ...\n\nPut --" in out
    assert "\n\noptions:\n  --limit LIMIT\n" in out
    assert "--ids" not in out
    _, out, _ = run("toy", "nearest", "--help", platforms=platforms)
    assert "\narguments (also as --region REGION):\n  PLACE\n  REGION  Default: US.\n" in out


Ranking = Literal["new", "top"]
MaybeRanking = Literal["new", "top"] | None


class Choosy(CliToy):
    """Toy API client with arguments that take fixed values.

    :param mode: How it runs.
    """

    env = ("token",)

    def __init__(self, token: str = "good-token", mode: Ranking = "new", **options: Any) -> None:
        super().__init__(token, **options)
        self.mode = mode

    def ranked(
        self,
        by: Ranking = "new",
        *,
        shown: Literal["none", "true", "5", "all"] | None = None,
        kinds: Ranking | Iterable[Ranking] = "new",
        **params: Any,
    ) -> Posts:
        """Posts by rank.

        :param by: ``new`` (latest first) or ``top``.
        :param shown: What to show.
        """
        self.searched = {"by": by, "shown": shown, "kinds": kinds, **params}
        return self.posts()

    def plain(self, *, by: Ranking = "new") -> Posts:
        """Posts by rank, for an API without other parameters."""
        return self.posts()


@pytest.mark.parametrize(
    ("words", "searched"),
    [
        (["top"], {"by": "top"}),
        (["--by", "top"], {"by": "top"}),
        # What reads as another type elsewhere stays text.
        (["--shown", "none"], {"shown": "none"}),
        (["--shown", "true"], {"shown": "true"}),
        (["--shown=5"], {"shown": "5"}),
        (["--kinds", "top", "--kinds", "new"], {"kinds": ["top", "new"]}),
        # A value of the API that the library does not know takes the place of the default.
        (["-P", "by=hot"], {"by": "hot"}),
        (["-P", "shown=TRUE", "-P", "other=1"], {"shown": "TRUE", "other": "1"}),
    ],
)
def test_an_option_takes_its_choices_as_they_are(monkeypatch, words, searched):
    clients: list[Any] = []
    monkeypatch.setattr(CliToy, "on_create", clients.append)
    status, _, err = run("toy", "ranked", *words, platforms={"toy": Choosy})
    assert status == 0, err
    assert clients[-1].searched == {"by": "new", "shown": None, "kinds": "new", **searched}


@pytest.mark.parametrize(
    ("words", "message"),
    [
        (
            ["ranked", "--by", "hot"],
            "--by is one of new, top, not 'hot'; -P by=hot sends it as it is\n",
        ),
        (["ranked", "old one"], "--by is one of new, top, not 'old one'; -P 'by=old one' sends"),
        (["ranked", "--by=TOP"], "--by is one of new, top, not 'TOP'; did you mean top?\n"),
        (["ranked", "--by", "none"], "--by is one of new, top, not 'none'"),
        (["ranked", "--shown", "false"], "--shown is one of none, true, 5, all, not 'false'"),
        (["ranked", "--shown", "None"], "not 'None'; did you mean none?"),
        (["ranked", "--kinds", "top", "--kinds", "x"], "--kinds is one of new, top, not 'x'"),
        (["plain", "--by", "hot"], "--by is one of new, top, not 'hot'\n"),
        (["ranked", "--by", "new", "--by", "top"], "--by takes one value"),
        (["ranked", "--by", "new", "-P", "by=hot"], "--by takes one value"),
        (["ranked", "-P", "by=hot", "--by", "new"], "--by takes one value"),
        (["ranked", "new", "-P", "by=hot"], "ranked: 'new' already gives the BY, so -P cannot"),
        (["ranked", "-P", "by=top"], "ranked has an option for by: use --by top instead of -P"),
        (["--mode", "hot", "posts"], "--mode is one of new, top, not 'hot'\n"),
    ],
)
def test_a_value_that_is_not_a_choice_is_refused(words, message):
    status, out, err = run("toy", *words, platforms={"toy": Choosy})
    assert (status, out) == (2, "")
    assert message in err
    assert all(server.paths == [] for server in SERVERS)


def test_an_unlisted_value_goes_to_the_api_in_place_of_the_default():
    transport = MockTransport([json_response([])])

    class Mocked(GitHub):
        def __init__(self, token: str | None = None) -> None:
            super().__init__(token, transport=transport)

    platforms: Any = {"github": Mocked}
    status, _, err = run(
        "github", "repo", "a/b", "issues", "-P", "state=triaged", platforms=platforms
    )
    assert status == 0, err
    assert transport.requests[0].params["state"] == "triaged"


class KeyedPosts(CliToy):
    """Toy API client with a step that takes a key and any parameter of the API."""

    def keyed(self, *, api_key: str | None = None, **params: Any) -> Posts:
        """Posts behind a key."""
        return self.posts(limit=1)


class Misread(CliToy):
    """Toy API client with steps that take any parameter of the API."""

    def newest(self, ids: str | None = None, /, *, page_from: int = 0, **params: Any) -> Posts:
        """The newest posts."""
        warnings.warn("something else", DeprecationWarning, stacklevel=1)
        return self.posts(limit=1)

    @takes_dates("start_time", "end_time")
    def dated(self, **params: Any) -> Posts:
        """Posts by date."""
        return self.posts(limit=1)


@pytest.mark.parametrize(
    ("words", "said"),
    [
        ("newest -P page_form=2", "newest sends page_form to the API as it is; did you mean --page-from?"),
        ("newest -P idss=2", "newest sends idss to the API as it is; did you mean newest IDS?"),
        ("newest -P limit=2", "newest has no --limit, so limit goes to the API as a parameter; use --total N to stop after N items"),
        ("dated -P since=2030-01-01", "dated sends since to the API as it is; did you mean -P start_time=VALUE?"),
        ("newest -P page_form=2 -P page_form=3", "newest sends page_form to the API as it is; did you mean --page-from?"),
        ("newest -P since=2030-01-01", None),
        ("newest -P page=2", None),
    ],
)  # fmt: skip
@pytest.mark.parametrize("action", ["default", "ignore", "error"])
def test_a_misspelt_parameter_is_one_line_in_the_words_of_the_command(words, said, action):
    with warnings.catch_warnings():
        warnings.simplefilter(action, UserWarning)
        warnings.simplefilter("ignore", DeprecationWarning)
        status, out, err = run("toy", *words.split(), platforms={"toy": Misread})
    assert (status, len(lines(out))) == (0, 1)
    assert err == (f"socialreaper: {said}\n" if said else "")


def test_a_parameter_that_a_platform_has_no_option_for_is_one_line():
    words = "github user octocat repos -P start_time=2030-01-01 -P sorted=x --total 0"
    out, err = io.StringIO(), io.StringIO()
    assert main(words.split(), stdout=out, stderr=err) == 0
    assert err.getvalue() == (
        "socialreaper: repos has no option for start_time, so it goes to the API as a parameter\n"
        "socialreaper: repos sends sorted to the API as it is; did you mean --sort?\n"
    )


@pytest.mark.parametrize(
    ("words", "said"),
    [
        ("github search-repos x -P direction=asc", "search-repos sends direction to the API as it is; did you mean --order?"),
        ("stackexchange questions -P sort_order=votes", "questions sends sort_order to the API as it is; did you mean --sort?"),
        ("bluesky search x -P order=asc", "search has no option for order, so it goes to the API as a parameter"),
        ("github repo a/b issues -P direction=asc", None),
    ],
)  # fmt: skip
def test_another_platforms_word_for_sorting_is_one_line(words, said):
    out, err = io.StringIO(), io.StringIO()
    assert main([*words.split(), "--total", "0"], stdout=out, stderr=err) == 0
    assert err.getvalue() == (f"socialreaper: {said}\n" if said else "")


def test_a_misspelt_parameter_does_not_show_a_credential():
    _, _, err = run("toy", "keyed", "-P", "api_kye=SECRET", platforms={"toy": KeyedPosts})
    assert err == "socialreaper: keyed sends api_kye to the API as it is; did you mean --api-key?\n"


def test_other_warnings_get_out_of_a_step():
    with pytest.warns(DeprecationWarning, match="something else") as caught:
        _, _, err = run("toy", "newest", "-P", "page_form=2", platforms={"toy": Misread})
    assert [(one.category, one.filename) for one in caught] == [(DeprecationWarning, __file__)]
    assert err.count("\n") == 1


def test_help_lists_the_choices_that_the_description_does_not_name():
    platforms: dict[str, type[CliToy]] = {"toy": Choosy}
    _, out, _ = run("toy", "ranked", "--help", platforms=platforms)
    assert "  BY  new (latest first) or top. Default: new.\n" in out
    assert "  --shown SHOWN  What to show. One of none, true, 5, all.\n" in out
    assert "  --kinds KINDS  One of new, top. Default: new.\n" in out
    _, out, _ = run("toy", "--help", platforms=platforms)
    assert "  --mode MODE    How it runs. One of new, top.\n" in out


@pytest.mark.parametrize(
    ("annotation", "choices"),
    [
        ("Ranking", True),
        ("Ranking | None", True),
        ("MaybeRanking", True),
        ("Literal['new', 'top'] | None", True),
        ("Iterable[Ranking]", True),
        (Ranking, True),
        (MaybeRanking, True),
        # These take other values too.
        ("Ranking | int", False),
        ("Ranking | str", False),
        ("Many", None),
        ("Unheard | Ranking", None),
        (inspect.Parameter.empty, None),
    ],
)
def test_choices_are_read_from_the_annotation(annotation, choices):
    kind = inspect.Parameter.KEYWORD_ONLY
    parameter = inspect.Parameter("by", kind, annotation=annotation)
    record = cli._Parameter.of(parameter, sys.modules[__name__])
    expected = ([] if choices is None else ["new", "top"], bool(choices))
    assert (list(record.choices), record.fixed) == expected
    assert record.convert("top") == "top"


def test_none_leaves_out_a_choice_that_is_optional():
    kind = inspect.Parameter.KEYWORD_ONLY
    parameter = inspect.Parameter("by", kind, annotation="MaybeRanking")
    record = cli._Parameter.of(parameter, sys.modules[__name__])
    assert [record.convert(text) for text in ("none", "None")] == [None, None]


@pytest.mark.parametrize(
    ("annotation", "several"),
    [
        ("Many", True),
        ("Literal['a', 'b'] | Iterable[Literal['a', 'b']]", True),
        ("Literal['a', 'b'] | None", False),
        ("Many | None", True),
        ("str | Iterable[str]", True),
        ("Iterable[str | int] | None", True),
        ("list[str]", True),
        # Names that this module does not have, as when they are imported for a type checker only.
        ("Sequence[str]", True),
        ("collections.abc.Iterable[str]", True),
        (Many, True),
        (list[str], True),
        ("str", False),
        ("int | str | None", False),
        ("When", False),
        ("Mapping[str, list[str] | None]", False),
        ("Unheard", False),
        (str, False),
        (inspect.Parameter.empty, False),
    ],
)
def test_annotations_say_whether_a_step_takes_several_values(annotation, several):
    kind = inspect.Parameter.POSITIONAL_OR_KEYWORD
    parameter = inspect.Parameter("ids", kind, annotation=annotation)
    assert cli._Parameter.of(parameter, sys.modules[__name__]).takes_rest == several


Flag = bool
MaybeNumber = Union[int, None]  # noqa: UP007 - as others write it
#: One that names itself.
Json = str | list["Json"] | dict[str, "Json"]

REFUSED = "refused"
FLAG, MAYBE_FLAG = [REFUSED, True, REFUSED, REFUSED], [REFUSED, True, REFUSED, None]
NUMBER, MAYBE_NUMBER = [5, REFUSED, REFUSED, REFUSED], [5, REFUSED, REFUSED, None]
TEXT, MAYBE_TEXT = ["5", "true", "a", "None"], ["5", "true", "a", None]


@pytest.mark.parametrize(
    ("annotation", "read"),
    [
        ("bool", FLAG),
        ("Flag", FLAG),
        ("Annotated[bool, 'a note']", FLAG),
        ("bool | None", MAYBE_FLAG),
        ("Optional[bool]", MAYBE_FLAG),
        ("Flag | None", MAYBE_FLAG),
        ("int", NUMBER),
        ("'int'", NUMBER),
        ("Annotated[int, 3]", NUMBER),
        ("int | None", MAYBE_NUMBER),
        ("Optional[int]", MAYBE_NUMBER),
        ("Union[int, None]", MAYBE_NUMBER),
        ("Annotated[Optional[int], 3]", MAYBE_NUMBER),
        ("MaybeNumber", MAYBE_NUMBER),
        ("MaybeNumber | None", MAYBE_NUMBER),
        ("str", TEXT),
        ("Json", TEXT),
        ("Optional[str]", MAYBE_TEXT),
        ("Union[int, str]", [5, "true", "a", "None"]),
        # What only a type checker knows does not get in the way of the rest.
        ("Region", TEXT),
        ("Region | None", MAYBE_TEXT),
        ("Optional[Region]", MAYBE_TEXT),
        ("'Region' | None", MAYBE_TEXT),
        ("Annotated[int, Region(3)]", NUMBER),
        ("not a type", TEXT),
    ],
)
@pytest.mark.parametrize("as_type", [False, True])
def test_words_are_read_by_the_type_of_the_annotation(annotation, read, as_type):
    names = {**vars(sys.modules[__name__]), "Annotated": Annotated, "Optional": Optional}
    if as_type:
        try:
            annotation = eval(annotation, names)  # noqa: S307 - one from the table above
        except (NameError, SyntaxError, TypeError):
            return
    parameter = cli._Parameter.of(
        inspect.Parameter("x", inspect.Parameter.KEYWORD_ONLY, annotation=annotation),
        types.SimpleNamespace(**names),
    )

    def converted(text: str) -> Any:
        try:
            return parameter.convert(text)
        except cli.UsageError:
            return REFUSED

    assert [converted(text) for text in ("5", "true", "a", "None")] == read
    assert parameter.is_flag == (read in (FLAG, MAYBE_FLAG))


@pytest.mark.parametrize("annotation", ["util.When", "When | int", "util.When | None", util.When])
def test_a_date_stays_as_it_is_typed(annotation):
    # As a number, 20260101 is a time in 1970.
    kind = inspect.Parameter.KEYWORD_ONLY
    parameter = inspect.Parameter("since", kind, annotation=annotation)
    record = cli._Parameter.of(parameter, sys.modules[__name__])
    for text in ("20260101", "1700000000", "2026-01-01"):
        assert record.convert(text) == text


def test_a_positional_that_looks_like_a_step_is_an_argument_when_one_is_required():
    status, out, _ = run("toy", "search", "comments", "--limit", "1")
    assert status == 0
    assert lines(out)[0]["id"] == "p0"
    status, out, _ = run("toy", "search", "x", "--limit", "1", "comments", "--limit", "1")
    assert lines(out)[0]["id"] == "p0c0"


def test_settings_after_the_platform_and_credentials_from_env(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text("SOCIALREAPER_TOY_TOKEN=wrong-token\n")
    status, _, err = run("toy", "posts")
    assert status == 4
    assert "bad token" in err
    assert run("toy", "--token", "good-token", "posts", "--limit", "1")[0] == 0
    (tmp_path / "other.env").write_text("SOCIALREAPER_TOY_TOKEN=good-token\n")
    assert run("--env-file", "other.env", "toy", "posts", "--limit", "1")[0] == 0
    assert "SOCIALREAPER_TOY_TOKEN" not in os.environ
    status, _, err = run("--env-file", "missing.env", "toy", "posts")
    assert status == 2
    assert "no env file at missing.env" in err


def test_generic_commands():
    status, out, _ = run("toy", "fetch", "posts", "cursor=2")
    assert status == 0
    assert [p["id"] for p in json.loads(out)["items"]] == ["p2", "p3"]
    _, out, _ = run("toy", "paginate", "posts/p1/comments", "--total", "2")
    assert [c["id"] for c in lines(out)] == ["p1c0", "p1c1"]
    _, out, _ = run("toy", "call", "posts/list-comments", "post_id=p2")
    assert [c["id"] for c in lines(out)] == ["p2c0", "p2c1", "p2c2"]
    _, out, _ = run("toy", "operations", "comments")
    assert out.split()[0] == "posts/list-comments"
    assert "List the comments on a post" in out


def describe(monkeypatch, *operations: tuple[str, str, str]) -> None:
    """Give each client the command line creates a description of these ids, paths and summaries."""
    index = {
        "socialreaper_index": 1,
        "operations": {
            id: {"method": "GET", "path": path, "summary": summary}
            for id, path, summary in operations
        },
    }
    monkeypatch.setattr(CliToy, "on_create", lambda client: setattr(client, "_spec_source", index))


def test_operations_on_a_terminal_hold_no_control_characters(monkeypatch):
    describe(monkeypatch, ("a", "/a", "Plain"), ("b\x1b[2J", "/b\x9b", "In \x1b[31mred\x07"))
    # The columns are as wide as what the terminal shows.
    assert run_on_terminal("toy", "operations") == (
        "a         GET /a  Plain\n" + r"b\x1b[2J  GET /b\x9b  In \x1b[31mred\x07" + "\n"
    )
    # A file or a pipe gets the text as it came.
    assert run("toy", "operations")[1] == (
        "a      GET /a  Plain\nb\x1b[2J  GET /b\x9b  In \x1b[31mred\x07\n"
    )
    err = Terminal()
    argv = ["toy", "call", "b2", "--progress", "never"]
    assert main(argv, platforms={"toy": CliToy}, stdout=io.StringIO(), stderr=err) == 2
    assert err.getvalue() == "socialreaper: no operation called 'b2'; closest: b\\x1b[2J\n"


def test_each_operation_has_one_line(monkeypatch):
    describe(monkeypatch, ("a\nb", "/a\tb", "Two\r\nlines"), ("c", "/c", ""))
    table = "a b  GET /a b  Two lines\nc    GET /c\n"
    assert run_on_terminal("toy", "operations") == table
    assert run("toy", "operations")[1] == table


def test_fetch_writes_to_a_file_and_follows_pretty(tmp_path):
    status, out, err = run("toy", "fetch", "posts", "-o", "out/r.json")
    assert (status, out, err) == (0, "", "")
    text = (tmp_path / "out" / "r.json").read_text()
    assert [p["id"] for p in json.loads(text)["items"]] == ["p0", "p1"]
    assert text.count("\n") == 1
    assert run("toy", "fetch", "posts", "-o", "r.json", "--pretty", "always")[0] == 0
    assert (tmp_path / "r.json").read_text().startswith('{\n  "items": [\n    {\n')
    _, out, _ = run("toy", "fetch", "posts", "--pretty", "never")
    assert out.count("\n") == 1
    assert run_on_terminal("toy", "fetch", "posts", "--color", "never").startswith('{\n  "items"')


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (("fetch", "posts", "--checkpoint", "s.json"), "fetch writes one response, so it has no --checkpoint"),
        (("fetch", "posts", "--total", "2"), "fetch writes one response, so it has no --total"),
        (("--select", "id", "fetch", "posts"), "so it has no --select"),
        (("fetch", "posts", "-o", "r.jsonl", "--append"), "so it has no --append"),
        (("fetch", "posts", "--common"), "fetch writes one response, so it has no --common"),
        (("operations", "--common"), "operations lists operations, so it has no --common"),
        (("paginate", "posts", "--common"), "paginate cannot tell what its items are, so it has no --common"),
        (("--common", "call", "posts/list"), "call cannot tell what its items are, so it has no --common"),
        (("fetch", "posts", "--page-size=5"), "fetch sets no page size, so it has no --page-size; give"),
        (("paginate", "posts", "--page-size", "5"), "paginate sets no page size, so it has no --page-size"),
        (("--page-size=5", "call", "posts/list"), "give the API's own parameter for it as name=value"),
        (("fetch", "posts", "-o", "r.csv"), "fetch writes one response as JSON, so it cannot write CSV"),
        (("operations", "comments", "extra"), "operations has no place for 'extra'"),
        (("operations", "comments", "-o", "ops.txt"), "operations lists operations, so it has no --output"),
        (("operations", "--page-size", "5"), "operations lists operations, so it has no --page-size"),
    ],
)  # fmt: skip
def test_endpoint_commands_refuse_options_they_have_no_use_for(
    tmp_path, monkeypatch, argv, message
):
    clients: list[CliToy] = []
    monkeypatch.setattr(CliToy, "on_create", clients.append)
    status, out, err = run("toy", *argv)
    assert (status, out) == (2, "")
    assert message in err
    assert list(tmp_path.iterdir()) == []
    assert all(not client._transport.requests for client in clients)


@pytest.mark.parametrize("option", ["--progress=never", "--skip-errors", "--append=false"])
@pytest.mark.parametrize("command", [("fetch", "posts"), ("operations", "comments")])
def test_fetch_and_operations_take_options_that_change_nothing(command, option):
    assert run("toy", *command, option) == run("toy", *command)
    assert run(option, "toy", *command)[0] == 0


def test_operations_takes_the_options_that_style_json():
    plain = run("toy", "operations")
    assert run("toy", "operations", "--color", "never", "--pretty=always") == plain


def test_checkpoint_resumes_after_a_failure(tmp_path, monkeypatch):
    def fail_on_the_fifth_request(client: CliToy) -> None:
        client.retry = Retry(attempts=0)
        server = client.server

        def handle(request: Request):
            if len(server.paths) == 4:
                server.failures.append(500)
            return server(request)

        client._transport._handler = handle

    argv = ["toy", "posts", "comments", "-o", "c.jsonl", "--checkpoint", "state.json"]
    monkeypatch.setattr(CliToy, "on_create", fail_on_the_fifth_request)
    status, _, err = run(*argv)
    assert status == 3
    assert "checkpoint saved to state.json" in err
    saved = json.loads((tmp_path / "state.json").read_text())
    assert saved["items"] > 0
    assert saved["checkpoint"]

    monkeypatch.setattr(CliToy, "on_create", None)
    status, _, err = run(*argv)
    assert status == 0
    assert "continuing from state.json" in err
    assert re.search(r"wrote \d+ more items to c.jsonl, 15 in all", err)
    ids = [c["id"] for c in lines((tmp_path / "c.jsonl").read_text())]
    assert ids == [f"p{p}c{c}" for p in range(5) for c in range(3)]
    assert json.loads((tmp_path / "state.json").read_text())["checkpoint"] == {"done": True}


OUTPUTS = [("p.jsonl",), ("p.json",), ("p.csv",), ("p.txt", "--pretty", "always")]


def saved_ids(path: Path) -> list[str]:
    text = path.read_text()
    if path.suffix == ".csv":
        return [row["id"] for row in csv.DictReader(text.splitlines())]
    return re.findall(r'"id": "(\w+)"', text)


def stop_on_request(number: int, how: str) -> Callable[[CliToy], None]:
    """Fail, or be stopped by Ctrl-C or ``kill``, at request ``number``."""
    if how == "error":
        return fail_on_request(number)

    def on_create(client: CliToy) -> None:
        server = client.server

        def handle(request: Request):
            if len(server.paths) == number - 1:
                if how == "terminate":
                    signal.raise_signal(signal.SIGTERM)
                    time.sleep(5)
                raise KeyboardInterrupt
            return server(request)

        client._transport._handler = handle

    return on_create


@pytest.mark.parametrize("output", OUTPUTS)
@pytest.mark.parametrize(("how", "expected"), [("error", 3), ("ctrl-c", 130), ("terminate", 130)])
def test_a_run_that_fails_before_its_first_item_leaves_the_output(
    tmp_path, monkeypatch, output, how, expected
):
    argv = ["toy", "posts", "-o", *output]
    path = tmp_path / output[0]
    assert run(*argv)[0] == 0
    before = path.read_bytes()
    monkeypatch.setattr(CliToy, "on_create", stop_on_request(1, how))
    status, out, err = run(*argv)
    assert (status, out) == (expected, "")
    assert err.endswith(f"no items to write, so {output[0]} is as it was\n")
    assert "wrote" not in err
    assert path.read_bytes() == before
    if output[0] != "p.json":
        assert run(*argv, "--append")[0] == expected
        assert path.read_bytes() == before
    # A file that was not there is not made.
    path.unlink()
    status, _, err = run(*argv)
    assert status == expected
    assert err.endswith(f"no items to write, so {output[0]} was not created\n")
    assert list(tmp_path.iterdir()) == []


def test_an_expired_token_leaves_the_output(tmp_path):
    for name in ("p.jsonl", "p.json", "p.csv"):
        assert run("toy", "posts", "-o", name)[0] == 0
        before = (tmp_path / name).read_bytes()
        status, _, err = run("toy", "--token", "expired", "posts", "-o", name)
        assert status == 4
        assert "bad token" in err
        assert (tmp_path / name).read_bytes() == before


def test_a_run_stopped_by_an_unexpected_error_says_that_it_left_the_output(tmp_path, monkeypatch):
    (tmp_path / "p.jsonl").write_text("old")
    monkeypatch.setattr(CliToy, "on_create", odd_response_on_request(1))
    err = io.StringIO()
    argv = ["toy", "posts", "-o", "p.jsonl"]
    with pytest.raises(KeyError):
        main(argv, platforms={"toy": CliToy}, stdout=io.StringIO(), stderr=err)
    assert err.getvalue() == "no items to write, so p.jsonl is as it was\n"
    assert (tmp_path / "p.jsonl").read_text() == "old"


@pytest.mark.parametrize("output", OUTPUTS)
def test_a_run_that_fails_after_some_items_writes_them(tmp_path, monkeypatch, output):
    argv = ["toy", "posts", "comments", "-o", *output]
    assert run(*argv)[0] == 0
    monkeypatch.setattr(CliToy, "on_create", fail_on_request(5))
    status, _, err = run(*argv)
    assert status == 3
    assert err.endswith(f"wrote 5 items to {output[0]}\n")
    assert saved_ids(tmp_path / output[0]) == ALL_COMMENTS[:5]


@pytest.mark.parametrize("output", OUTPUTS)
def test_a_run_that_ends_without_items_empties_the_output(tmp_path, monkeypatch, output):
    argv = ["toy", "posts", "-o", *output]
    assert run(*argv)[0] == 0
    monkeypatch.setattr(CliToy, "on_create", lambda client: client.server.posts.clear())
    status, _, err = run(*argv)
    assert (status, err) == (0, f"wrote 0 items to {output[0]}\n")
    empty = {"p.json": "[]\n", "p.csv": "\n"}.get(output[0], "")
    assert (tmp_path / output[0]).read_text() == empty


@pytest.mark.parametrize("name", ["c.jsonl", "c.csv"])
def test_a_run_adds_to_the_output_only_once_earlier_runs_gave_items(tmp_path, monkeypatch, name):
    argv = ["toy", "posts", "comments", "-o", name]
    assert run("toy", "posts", "-o", name)[0] == 0
    before = (tmp_path / name).read_bytes()
    argv += ["--checkpoint", "state.json"]
    monkeypatch.setattr(CliToy, "on_create", fail_on_request(1))
    for _ in range(2):
        status, _, err = run(*argv)
        assert status == 3
        assert f"no items to write, so {name} is as it was" in err
        assert (tmp_path / name).read_bytes() == before
        assert json.loads((tmp_path / "state.json").read_text())["items"] == 0

    monkeypatch.setattr(CliToy, "on_create", fail_on_request(5))
    status, _, err = run(*argv)
    assert status == 3
    assert f"wrote 5 items to {name}\n" in err
    assert saved_ids(tmp_path / name) == ALL_COMMENTS[:5]

    # Another failure before a new item changes nothing.
    before = (tmp_path / name).read_bytes()
    monkeypatch.setattr(CliToy, "on_create", fail_on_request(1))
    status, _, err = run(*argv)
    assert status == 3
    assert f"wrote 0 more items to {name}, 5 in all" in err
    assert (tmp_path / name).read_bytes() == before

    monkeypatch.setattr(CliToy, "on_create", None)
    status, _, err = run(*argv)
    assert status == 0, err
    assert f"wrote 10 more items to {name}, 15 in all" in err
    assert saved_ids(tmp_path / name) == ALL_COMMENTS


@pytest.mark.parametrize("name", ["c.jsonl", "c.csv"])
def test_a_checkpoint_without_items_is_resumed_and_the_output_replaced(tmp_path, monkeypatch, name):
    argv = ["toy", "posts", "comments", "-o", name, "--checkpoint", "state.json"]
    state = tmp_path / "state.json"
    monkeypatch.setattr(CliToy, "on_create", fail_on_request(5))
    assert run(*argv)[0] == 3
    # A checkpoint can move on without items, such as past parents that have none.
    state.write_text(json.dumps({**json.loads(state.read_text()), "items": 0}))
    before = (tmp_path / name).read_bytes()
    monkeypatch.setattr(CliToy, "on_create", fail_on_request(1))
    assert run(*argv)[0] == 3
    assert (tmp_path / name).read_bytes() == before
    monkeypatch.setattr(CliToy, "on_create", None)
    status, _, err = run(*argv)
    assert status == 0, err
    assert err == f"continuing from state.json\nwrote 10 items to {name}\n"
    assert saved_ids(tmp_path / name) == ALL_COMMENTS[5:]


def test_a_checkpoint_belongs_to_one_command(tmp_path):
    argv = ["toy", "posts", "--limit", "2", "-o", "p.jsonl", "--checkpoint", "state.json"]
    assert run(*argv)[0] == 0
    status, _, err = run("toy", "posts", "-o", "p.jsonl", "--checkpoint=state.json")
    assert status == 2
    assert "holds the checkpoint of another command (socialreaper toy posts --limit 2)" in err
    # Output options are not part of what the command collects.
    status, _, err = run(
        "-v",
        *argv[:4],
        "--total",
        "9",
        "--page-size",
        "5",
        "-o",
        "q.jsonl",
        "--checkpoint",
        "state.json",
    )
    assert status == 0
    assert "records a finished run of this command" in err
    assert not (tmp_path / "q.jsonl").exists()


KILL_SCRIPT = """
import os
import sys

from socialreaper import cli
from tests.test_cli import CliToy

when, number = sys.argv[1], int(sys.argv[2])
items = []


def on_create(client):
    server = client.server

    def handle(request):
        if when == "request" and len(server.paths) == number - 1:
            os._exit(9)
        return server(request)

    client._transport._handler = handle


def flatten(item):
    items.append(item)
    if when == "item" and len(items) == number:
        os._exit(9)
    return item


write_line = cli.JsonlWriter.write
written = []


def write(self, item):
    write_line(self, item)
    written.append(item)
    if when == "write" and len(written) == number:
        os._exit(9)


CliToy.on_create = on_create
cli.flatten = flatten
cli.JsonlWriter.write = write
cli.main(sys.argv[3:], platforms={"toy": CliToy})
"""


def run_until_killed(tmp_path: Path, when: str, number: int, *argv: str) -> None:
    """Run the command in another process and kill it outright at request, item or write ``number``."""
    result = subprocess.run(  # noqa: S603 - runs this interpreter
        [sys.executable, "-c", KILL_SCRIPT, when, str(number), *argv],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 9, result.stderr


@pytest.mark.parametrize(("when", "number"), [("request", 5), ("item", 5), ("item", 7)])
def test_a_killed_run_leaves_nothing_its_checkpoint_does_not_cover(tmp_path, when, number):
    argv = ["toy", "posts", "comments", "-o", "c.jsonl", "--checkpoint", "state.json", "--flatten"]
    run_until_killed(tmp_path, when, number, *argv)
    saved = json.loads((tmp_path / "state.json").read_text())
    assert saved["items"] == len(file_ids(tmp_path / "c.jsonl"))
    status, _, err = run(*argv)
    assert status == 0, err
    assert file_ids(tmp_path / "c.jsonl") == ALL_COMMENTS


@pytest.mark.parametrize("number", [3, 5])
def test_a_run_killed_while_it_writes_a_page_writes_that_page_again(tmp_path, number):
    argv = ["toy", "posts", "comments", "-o", "c.jsonl", "--checkpoint", "state.json"]
    run_until_killed(tmp_path, "write", number, *argv)
    recorded = json.loads((tmp_path / "state.json").read_text())["items"]
    written = file_ids(tmp_path / "c.jsonl")
    assert written == ALL_COMMENTS[:number]
    # The toy API's pages hold two items.
    assert 0 < number - recorded <= 2
    status, _, err = run(*argv)
    assert status == 0, err
    ids = file_ids(tmp_path / "c.jsonl")
    assert ids == written + ALL_COMMENTS[recorded:]
    assert list(dict.fromkeys(ids)) == ALL_COMMENTS


def test_a_checkpoint_needs_output_that_can_be_added_to():
    status, _, err = run("toy", "posts", "-o", "p.json", "--checkpoint", "state.json")
    assert status == 2
    assert "--checkpoint needs jsonl or csv output" in err


@pytest.mark.parametrize(
    ("output", "checkpoint"),
    [("p.jsonl", "p.jsonl"), ("p.csv", "./p.csv"), ("out/p.jsonl", "out/../out/p.jsonl")],
)
def test_a_checkpoint_cannot_be_the_output_file(tmp_path, output, checkpoint):
    status, _, err = run("toy", "posts", "-o", output, "--checkpoint", checkpoint)
    assert status == 2
    assert "-o and --checkpoint name the same file" in err
    assert list(tmp_path.iterdir()) == []


def test_a_checkpoint_cannot_be_a_link_to_the_output_file(tmp_path):
    (tmp_path / "p.jsonl").write_text('{"id": "earlier"}\n')
    os.link(tmp_path / "p.jsonl", tmp_path / "p.state")
    status, _, err = run("toy", "posts", "-o", "p.jsonl", "--checkpoint", "p.state")
    assert status == 2
    assert "-o and --checkpoint name the same file" in err
    assert file_ids(tmp_path / "p.jsonl") == ["earlier"]


def test_skip_errors(monkeypatch):
    monkeypatch.setattr(CliToy, "on_create", lambda client: client.server.broken.add("p1"))
    argv = ["toy", "posts", "--limit", "3", "comments", "--limit", "1"]
    status, _, err = run(*argv)
    assert status == 1
    assert "no such post" in err
    status, out, err = run(*argv, "--skip-errors")
    ended = "skipped 1 item with an error; there may be more past --limit\n"
    assert (status, err) == (0, f"wrote 2 items; {ended}")
    assert [c["id"] for c in lines(out)] == ["p0c0", "p2c0"]
    status, _, err = run(*argv, "--skip-errors", "-o", "c.jsonl")
    assert (status, err) == (0, f"wrote 2 items to c.jsonl; {ended}")
    # Nothing was wrong with a run that had nothing to skip.
    monkeypatch.setattr(CliToy, "on_create", lambda client: client.server.posts.clear())
    assert run(*argv, "--skip-errors") == (0, "", "")


def test_skip_errors_covers_what_the_steps_start_from():
    class Single(OnePost, CliToy):
        """The toy API, with a method that gets one post."""

    argv = ["toy", "post", "gone", "comments"]
    status, _, err = run(*argv, platforms={"toy": Single})
    assert (status, "no such route" in err) == (1, True)
    said = "wrote 0 items; skipped 1 item with an error\n"
    assert run(*argv, "--skip-errors", platforms={"toy": Single}) == (1, "", said)


@pytest.mark.parametrize("name", ["c.jsonl", "c.csv", "c.json"])
def test_a_run_that_skipped_everything_has_failed(tmp_path, monkeypatch, name):
    def all_broken(client: CliToy) -> None:
        client.server.broken.update(post["id"] for post in client.server.posts)

    argv = ["toy", "posts", "comments", "--skip-errors"]
    monkeypatch.setattr(CliToy, "on_create", all_broken)
    assert run(*argv) == (1, "", "wrote 0 items; skipped 5 items with errors\n")
    (tmp_path / name).write_text("old")
    status, _, err = run(*argv, "-o", name)
    assert status == 1
    assert err == f"no items to write, so {name} is as it was; skipped 5 items with errors\n"
    assert (tmp_path / name).read_text() == "old"


@pytest.mark.parametrize("name", ["c.jsonl", "c.csv"])
def test_a_checkpoint_does_not_get_past_a_run_that_skipped_everything(tmp_path, monkeypatch, name):
    def break_from(first: int, stop: int | None = None) -> Callable[[CliToy], None]:
        def on_create(client: CliToy) -> None:
            client.server.broken.update(f"p{number}" for number in range(first, 5))
            for number in range(first):
                client.server.comments[f"p{number}"].clear()
            if stop:
                fail_on_request(stop)(client)

        return on_create

    argv = ["toy", "posts", "comments", "--skip-errors", "-o", name, "--checkpoint", "state.json"]
    state = tmp_path / "state.json"
    monkeypatch.setattr(CliToy, "on_create", break_from(0))
    for _ in range(2):
        status, _, err = run(*argv)
        assert status == 1
        assert "state.json is no further; run the same command to try again\n" in err
        assert "skipped 5 items with errors\n" in err
        assert "checkpoint saved" not in err
        assert json.loads(state.read_text())["checkpoint"] is None

    # A checkpoint that an earlier run saved without items is kept.
    monkeypatch.setattr(CliToy, "on_create", break_from(2, stop=5))
    assert run(*argv)[0] == 3
    place = json.loads(state.read_text())["checkpoint"]
    assert place is not None
    monkeypatch.setattr(CliToy, "on_create", break_from(2))
    status, _, err = run(*argv)
    assert status == 1
    assert json.loads(state.read_text())["checkpoint"] == place
    assert not (tmp_path / name).exists()

    monkeypatch.setattr(CliToy, "on_create", None)
    status, _, err = run(*argv)
    assert status == 0, err
    assert saved_ids(tmp_path / name) == ALL_COMMENTS[6:]


def test_skipping_the_rest_after_earlier_items_finishes_the_collection(tmp_path, monkeypatch):
    argv = ["toy", "posts", "comments", "-o", "c.jsonl", "--checkpoint", "state.json"]
    monkeypatch.setattr(CliToy, "on_create", fail_on_request(4))
    assert run(*argv, "--skip-errors")[0] == 3
    written = file_ids(tmp_path / "c.jsonl")
    assert written == ALL_COMMENTS[:3]
    monkeypatch.setattr(
        CliToy, "on_create", lambda client: client.server.broken.update(["p1", "p2", "p3", "p4"])
    )
    status, _, err = run(*argv, "--skip-errors")
    assert status == 0, err
    assert err.endswith("wrote 0 more items to c.jsonl, 3 in all; skipped 4 items with errors\n")
    assert json.loads((tmp_path / "state.json").read_text())["checkpoint"] == {"done": True}


class Capped(CliToy):
    """Toy API client that gives four posts and says that there are more, or so many comments."""

    def _page(self, response: Response) -> Page[Item]:
        page = super()._page(response)
        if page.next is None or page.next.params["cursor"] != "4":
            return page
        return Page(page.items, capped="a list ends at 4 items, and there are more")


@pytest.mark.parametrize(
    ("words", "ended", "last"),
    [
        ((), "complete", "wrote 5 items to p.jsonl"),
        (("--limit", "3"), "limit", "wrote 3 items to p.jsonl; there may be more past --limit"),
        (("--total=3",), "limit", "wrote 3 items to p.jsonl; there may be more past --total 3"),
        (("--total=5",), "complete", "wrote 5 items to p.jsonl"),
        # The limit of the step is reached first.
        (("--limit", "2", "--total", "9"), "limit", None),
        (("--limit", "0"), "limit", "wrote 0 items to p.jsonl; there may be more past --limit"),
        (("comments", "--limit=1"), "limit", None),
        (("comments", "--limit=3"), "complete", "wrote 15 items to p.jsonl"),
    ],
)
def test_the_last_line_and_the_checkpoint_say_why_a_run_ended(tmp_path, words, ended, last):
    argv = ["toy", "posts", *words, "-o", "p.jsonl"]
    status, _, err = run(*argv, "--checkpoint", "state.json")
    assert status == 0
    assert json.loads((tmp_path / "state.json").read_text())["ended"] == ended
    assert err == f"{last}\n" if last else err.endswith("; there may be more past --limit\n")
    # It is no reason to print something where nothing else is.
    assert run(*argv[:-2])[2] == ""
    assert run(*argv, "-q")[2] == ""


def test_a_platforms_cap_is_in_the_last_line_also_when_quiet(tmp_path, caplog):
    argv = ["toy", "posts", "--checkpoint", "state.json"]
    platforms: Any = {"toy": Capped}
    for words, to in (((), ""), (("-q", "-o", "p.jsonl"), " to p.jsonl")):
        caplog.clear()
        status, _, err = run(*argv, *words, platforms=platforms)
        assert (status, err) == (0, f"wrote 4 items{to}; Toy may have more than it gives\n")
        assert "a list ends at 4 items" in caplog.text
        saved = json.loads((tmp_path / "state.json").read_text())
        assert (saved["ended"], saved["capped"]) == ("cap", True)
        (tmp_path / "state.json").unlink()
    # The cap of a list that an earlier run went past still counts in the end.
    argv = ["toy", "posts", "comments", "-o", "c.jsonl", "--checkpoint", "state.json"]
    status, _, err = run(*argv, "--total", "3", platforms=platforms)
    assert err == "wrote 3 items to c.jsonl; there may be more past --total 3\n"
    err = run(*argv, platforms=platforms)[2]
    assert err.endswith("9 more items to c.jsonl, 12 in all; Toy may have more than it gives\n")


class Slow(CliToy):
    """Toy API client whose second page of posts says that the list ran out of time."""

    def _page(self, response: Response) -> Page[Item]:
        page = super()._page(response)
        late = str(response.request.params.get("cursor")) == "2"
        return Page(page.items, page.next, partial="a list ran out of time" if late else "")


def test_a_list_that_ran_out_of_time_is_in_the_last_line_of_each_run(tmp_path, caplog):
    argv = ["toy", "posts", "-o", "p.jsonl", "--checkpoint", "state.json"]
    platforms: Any = {"toy": Slow}
    for total, last in (
        (2, "wrote 2 items to p.jsonl; there may be more past --total 2"),
        (3, "wrote 1 more item to p.jsonl, 3 in all; Toy may have more than it gives"),
        # What an earlier run came to still counts.
        (9, "wrote 2 more items to p.jsonl, 5 in all; Toy may have more than it gives"),
    ):
        _, _, err = run(*argv, "--total", str(total), platforms=platforms)
        assert err.endswith(f"{last}\n")
        ended = json.loads((tmp_path / "state.json").read_text())["ended"]
        assert ended == ("limit" if total == 2 else "cap")
    # The page was asked for by the second run, and by the third for the rest of it.
    assert caplog.text.count("a list ran out of time") == 2


@pytest.mark.parametrize(
    ("how", "ended"), [("error", "error"), ("interrupt", "stopped"), ("terminate", "stopped")]
)
def test_the_checkpoint_says_what_stopped_a_run(tmp_path, monkeypatch, how, ended):
    monkeypatch.setattr(CliToy, "on_create", stop_on_request(3, how))
    argv = ["toy", "posts", "comments", "-o", "c.jsonl", "--checkpoint", "state.json"]
    assert run(*argv)[0] != 0
    assert json.loads((tmp_path / "state.json").read_text())["ended"] == ended
    monkeypatch.setattr(CliToy, "on_create", None)
    assert run(*argv)[0] == 0
    assert json.loads((tmp_path / "state.json").read_text())["ended"] == "complete"


def test_the_checkpoint_does_not_say_why_a_run_ended_before_it_has(tmp_path, monkeypatch):
    seen = []

    def on_create(client: CliToy) -> None:
        def handle(request: Request) -> Any:
            state = tmp_path / "state.json"
            seen.append(json.loads(state.read_text())["ended"] if state.exists() else "no file")
            return client.server(request)

        client._transport._handler = handle

    monkeypatch.setattr(CliToy, "on_create", on_create)
    run("toy", "posts", "-o", "p.jsonl", "--checkpoint", "state.json")
    assert seen == ["no file", None, None]


def test_a_reader_that_stops_early_stops_the_run(tmp_path):
    argv = ["toy", "posts", "--limit", "1", "--checkpoint", "state.json"]
    streams = {"stdout": ClosedPipe(0), "stderr": io.StringIO()}
    assert main(argv, platforms={"toy": CliToy}, **streams) == 141
    assert json.loads((tmp_path / "state.json").read_text())["ended"] == "stopped"


@pytest.mark.parametrize("name", ["c.jsonl", "c.csv"])
def test_the_checkpoint_names_what_was_skipped_once(tmp_path, monkeypatch, name):
    """Stops the command at each request, and goes on."""

    def broken(stop: int | None) -> Callable[[CliToy], None]:
        def on_create(client: CliToy) -> None:
            client.server.broken.update(["p1", "p3"])
            if stop:
                fail_on_request(stop)(client)

        return on_create

    argv = ["toy", "posts", "comments", "--skip-errors", "-o", name, "--checkpoint", "state.json"]
    state = tmp_path / "state.json"
    names = {}
    for post in ("p1", "p3"):
        error = f"toy: no such post (HTTP 404) [GET posts/{post}/comments]"
        names[post] = {"step": "comments", "parent": post, "error": error}
    said = set()
    for stop in range(1, 13):
        for file in (state, tmp_path / name):
            file.unlink(missing_ok=True)
        monkeypatch.setattr(CliToy, "on_create", broken(stop))
        assert run(*argv)[0] == (3 if stop < 12 else 0)
        saved = json.loads(state.read_text())
        assert saved["skipped"] == len(saved["first_skipped"])
        earlier = saved["skipped"]
        monkeypatch.setattr(CliToy, "on_create", broken(None))
        status, _, err = run(*argv)
        assert status == 0
        saved = json.loads(state.read_text())
        assert (saved["ended"], saved["skipped"]) == ("complete", 2), stop
        assert saved["first_skipped"] == list(names.values()), stop
        if stop < 12:
            said.add((earlier, err.partition("skipped ")[2]))
    assert said == {
        (0, "2 items with errors\n"),
        (1, "1 more item with an error, 2 in all\n"),
        (2, "0 more items with errors, 2 in all\n"),
    }


def test_a_checkpoint_without_what_was_skipped_still_loads(tmp_path, monkeypatch):
    argv = ["toy", "posts", "comments", "--skip-errors", "-o", "c.jsonl", "--checkpoint", "s.json"]
    assert run(*argv, "--total", "4")[0] == 0
    state = tmp_path / "s.json"
    saved = json.loads(state.read_text())
    for field in ("ended", "capped", "skipped", "first_skipped"):
        del saved[field]
    state.write_text(json.dumps(saved))
    monkeypatch.setattr(CliToy, "on_create", lambda client: client.server.broken.add("p4"))
    err = run(*argv)[2]
    assert err.endswith("8 more items to c.jsonl, 12 in all; skipped 1 item with an error\n")


def test_a_run_that_skipped_everything_leaves_the_count_of_its_checkpoint(tmp_path, monkeypatch):
    argv = ["toy", "posts", "comments", "--skip-errors", "--checkpoint", "state.json"]
    broken = [f"p{number}" for number in range(5)]
    monkeypatch.setattr(CliToy, "on_create", lambda client: client.server.broken.update(broken))
    for _ in range(2):
        assert run(*argv)[2].endswith("wrote 0 items; skipped 5 items with errors\n")
        saved = json.loads((tmp_path / "state.json").read_text())
        assert (saved["ended"], saved["skipped"], saved["first_skipped"]) == ("error", 0, [])


def test_a_step_that_skips_an_error_by_itself_counts_it(monkeypatch):
    class Lenient(CliToy):
        def posts(self, *, limit: int | None = None) -> Posts:
            """Posts, whose comments can be turned off."""
            query = super().posts(limit=limit)
            query._skip = (NotFoundError,)
            return query

    monkeypatch.setattr(CliToy, "on_create", lambda client: client.server.broken.add("p1"))
    status, _, err = run("toy", "posts", "comments", platforms={"toy": Lenient})
    assert (status, err) == (0, "wrote 12 items; skipped 1 item with an error\n")
    # With nothing to write it has still finished, as no --skip-errors was needed.
    broken = [f"p{number}" for number in range(5)]
    monkeypatch.setattr(CliToy, "on_create", lambda client: client.server.broken.update(broken))
    status, _, err = run("toy", "posts", "comments", platforms={"toy": Lenient})
    assert (status, err) == (0, "wrote 0 items; skipped 5 items with errors\n")


def answers_with(answer: Any) -> Callable[[CliToy], None]:
    """Make each client the command line creates get ``answer`` for every request."""

    def on_create(client: CliToy) -> None:
        def handle(request: Request):
            client.server.failures.append(answer)
            return client.server(request)

        client._transport._handler = handle

    return on_create


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (500, 3),
        (503, 3),
        ((429, {"Retry-After": "86400"}), 3),
        (429, 3),
        (TransportError("connection refused"), 3),
        (TransportError("a header that cannot be sent", retryable=False), 1),
        (401, 4),
        (403, 1),
        (404, 1),
        (400, 1),
    ],
)
def test_the_exit_status_says_whether_trying_again_later_helps(monkeypatch, answer, expected):
    monkeypatch.setattr(CliToy, "on_create", answers_with(answer))
    for argv in (("posts",), ("posts", "-o", "p.jsonl"), ("fetch", "posts"), ("paginate", "posts")):
        status, _, err = run("toy", *argv)
        assert status == expected, (argv, err)
        assert "error: toy: " in err, argv


def test_the_exit_status_of_each_kind_of_error():
    assert cli._status(QuotaExceededError("used up")) == 3
    assert cli._status(BlockedError("not from here")) == 1
    assert cli._status(SchemaError("no cursor")) == 1
    assert cli._status(ConfigurationError("a wrong argument")) == 2
    assert cli._status(cli.UsageError("a wrong word")) == 2


def test_missing_credentials_have_an_exit_status_of_their_own(monkeypatch):
    for name in [name for name in os.environ if name.startswith("SOCIALREAPER_")]:
        monkeypatch.delenv(name)
    for argv, message in [
        # Found by from_env, by a constructor, by a step and by a header's check.
        (("youtube", "video", "x"), "needs SOCIALREAPER_YOUTUBE_API_KEY to be set"),
        (("twitch", "--client-id", "x", "user", "x"), "needs a client_secret or an access_token"),
        (("github", "search-code", "x"), "Code search needs a token"),
        (("bluesky", "timeline"), "timeline needs an identifier and an app_password"),
        (("github", "--token", "x\u2026", "user", "x"), "has a character outside ASCII"),
    ]:
        out, err = io.StringIO(), io.StringIO()
        assert main(list(argv), stdout=out, stderr=err) == 4, (argv, err.getvalue())
        assert message in err.getvalue()


def test_help_at_every_level():
    status, out, _ = run()
    assert status == 0
    assert "usage: socialreaper" in out
    assert "toy" in out
    assert "--checkpoint FILE" in out
    assert "exit status: 0 success, 1 failed, 2 wrong command line" in out
    assert f"Default: {CliToy().max_wait:.0f}, which is 15 minutes." in " ".join(out.split())
    assert run("--help")[1] == out

    _, out, _ = run("toy", "--help")
    assert "Toy API client for testing the command line." in out
    assert "SOCIALREAPER_TOY_TOKEN" in out
    assert "--region REGION" in out
    assert "Where the made-up API lives." in out
    assert "search" in out
    assert "Posts that match a search." in out
    assert "user-posts" in out
    assert "refresh" not in out
    assert "call OPERATION" in out
    assert run("toy")[1] == out

    _, out, _ = run("toy", "search", "--help")
    assert "usage: ... search QUERY [TAGS ...] [options]" in out
    assert "--limit LIMIT" in out
    assert "Most posts to return, which can be written over two lines." in " ".join(out.split())
    assert "--exact " in out
    assert "--sort SORT" in out
    assert "Default: new." in out
    assert "-P name=value" in out
    assert "can be followed by:\n  comments\n" in out
    assert ":param" not in out
    _, out, _ = run("toy", "user-posts", "--help")
    assert "usage: ... user-posts USER_ID [options]" in out
    assert "inspect._empty" not in out

    _, out, _ = run("toy", "posts", "--limit", "1", "--help")
    assert "can be followed by:\n  comments\n" in out
    _, out, _ = run("toy", "posts", "comments", "--help")
    assert "usage: ... comments [options]" in out


@pytest.mark.parametrize("words", ["", "posts", "search x", "fetch", "call", "operations"])
def test_only_the_general_help_has_the_options_that_go_anywhere(words):
    _, out, _ = run("toy", *words.split(), "--help")
    assert out.endswith(
        "\nsocialreaper --help lists the options that go anywhere, such as -o and --total.\n"
    )
    assert "--checkpoint" not in out
    assert "--checkpoint FILE" in run("--help")[1]


@pytest.mark.parametrize(
    ("words", "same"),
    [
        ("help", "--help"),
        ("--total 3 help", "--help"),
        ("help help", "--help"),
        ("help toy", "toy --help"),
        ("toy help", "toy --help"),
        ("toy --region eu -v help", "toy --help"),
        ("help toy posts", "toy posts --help"),
        ("toy help posts", "toy posts --help"),
        ("help toy posts comments", "toy posts comments --help"),
        ("help toy fetch", "toy fetch --help"),
        ("help locked", "locked --help"),
        ("locked help", "locked --help"),
        ("help platforms", "platforms"),
    ],
)
def test_help_is_a_word_too(words, same):
    # Nothing here sets the token that the second one needs.
    platforms: dict[str, type[CliToy]] = {"toy": CliToy, "locked": Locked}
    shown = run(*words.split(), platforms=platforms)
    assert shown == run(*same.split(), platforms=platforms)
    assert (shown[0], shown[2]) == (0, "")
    assert SERVERS == []


def test_help_as_a_word_reports_mistakes():
    for line, message in (
        ("help nowhere", "no platform called 'nowhere'; choose from: toy"),
        ("toy help pots", "'pots' is not a starting point"),
        ("toy posts help", "posts has no place for 'help'"),
    ):
        status, out, err = run(*line.split())
        assert (status, out) == (2, "")
        assert message in err


def test_a_step_or_a_platform_called_help_comes_first():
    class Helping(CliToy):
        """Toy API client with a step called help."""

        def help(self, *, limit: int | None = 1) -> Posts:
            """Posts that ask for help."""
            return self.posts(limit=limit)

    status, out, _ = run("toy", "help", platforms={"toy": Helping})
    assert (status, [post["id"] for post in lines(out)]) == (0, ["p0"])
    assert "Posts that ask for help." in run("help", "toy", "help", platforms={"toy": Helping})[1]
    status, out, _ = run("help", "posts", "--limit", "1", platforms={"help": CliToy})
    assert (status, [post["id"] for post in lines(out)]) == (0, ["p0"])


def test_a_platform_called_platforms_comes_first():
    listing: dict[str, type[CliToy]] = {"platforms": CliToy}
    status, out, _ = run("platforms", "posts", "--limit", "1", platforms=listing)
    assert (status, [post["id"] for post in lines(out)]) == (0, ["p0"])
    assert "starting points:" in run("platforms", platforms=listing)[1]
    assert "platforms:\n  platforms  Toy\n" in run(platforms=listing)[1]


@pytest.mark.parametrize("words", ["posts", "toy", "-v posts", "--nope", "posts --help", "-- toy"])
def test_the_list_of_platforms_takes_no_words(words):
    status, out, err = run("platforms", *words.split())
    word = next(word for word in words.split() if word != "-v")
    assert (status, out) == (2, "")
    assert err == (
        f"socialreaper: platforms has no place for {word!r}; it only prints the list of platforms\n"
    )


@pytest.mark.parametrize("words", ["--help", "-h", "-v", "--color never", "-v --help"])
def test_the_list_of_platforms_takes_options_that_change_nothing(words):
    assert run("platforms", *words.split()) == (0, "toy  Toy\n", "")


def test_the_general_help_names_the_list_of_platforms():
    text = " ".join(run("--help")[1].split())
    assert "'socialreaper platforms' prints the list of platforms alone." in text
    assert "'socialreaper help PLATFORM'" in text


def module(*argv: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    words = [sys.executable, "-m", *argv]
    return subprocess.run(words, capture_output=True, text=True, env=env, check=False)  # noqa: S603


def test_the_package_runs_as_a_module():
    program = f"{Path(sys.executable).name} -m socialreaper"
    shown = module("socialreaper", "--help")
    assert (shown.returncode, shown.stderr) == (0, "")
    assert shown.stdout.startswith(f"usage: {program} [options] PLATFORM STEP")
    for page in (shown.stdout, module("socialreaper", "twitch", "--help").stdout):
        text = " ".join(page.split())
        assert text.count(program) >= 3
        # No command is shown in the other form.
        assert "socialreaper " not in text.replace(program, "")
    failed = module("socialreaper", "nowhere", "posts")
    assert (failed.returncode, failed.stdout) == (2, "")
    assert failed.stderr.startswith("socialreaper: no platform called 'nowhere'")
    shown = module("socialreaper.cli", "twitch", "--help")
    assert shown.stdout.startswith(f"usage: {program}.cli [options] twitch ")


def test_help_says_when_a_word_needs_a_double_dash():
    class Numbered(Several):
        def numbered(self, id: int | str, /) -> Posts:
            return Posts(self, Paged(Request.get(f"posts/{id}"), self._page))

    platforms: dict[str, type[CliToy]] = {"toy": Numbered}
    for step, said in [
        ("search", "starts with - or names a step: search -- WORD"),
        ("listed", "starts with - or names a step: listed -- WORD"),
        # The one word of this step is required, so it is never read as a step.
        ("item", "Put -- before a word that starts with -: item -- WORD"),
    ]:
        assert said in run("toy", step, "--help", platforms=platforms)[1], step
    # A number that starts with a dash is a value as it is.
    assert "Put --" not in run("toy", "numbered", "--help", platforms=platforms)[1]
    assert "Put --" not in run("toy", "user-posts", "--help")[1]
    assert "Put --" not in run("toy", "posts", "--help")[1]


def test_help_shows_how_to_turn_an_option_off():
    class Switches(CliToy):
        def found(
            self, *, drafts: bool = True, answered: bool | None = None, exact: bool = False
        ) -> Users:
            """Posts, found by :meth:`user_posts`, ``.posts()`` and :meth:`~x.Query.with_parent`.

            :param drafts: Include drafts.
            :param answered: Only answered posts (true) or only the others (false).
            :param exact: Match the whole phrase.
            """
            return Users(self, Paged(Request.get("posts"), self._page))

    _, out, _ = run("toy", "found", "--help", platforms={"toy": Switches})
    assert "\nPosts, found by user-posts, posts and --with-parent.\n" in out
    assert (
        "options:\n"
        "  --drafts                   Include drafts. On by default; --no-drafts turns\n"
        "                             it off.\n"
        "  --answered, --no-answered  Only answered posts (true) or only the others\n"
        "                             (false).\n"
        "  --exact                    Match the whole phrase.\n"
        "\n"
        "can be followed by:\n"
        "  posts  Posts by each user.\n"
    ) in out


def test_help_wraps_to_the_terminal(monkeypatch):
    words = ["toy", "search", "--help"]
    # Where there is no terminal, the size of the one around it does not count.
    monkeypatch.setenv("COLUMNS", "200")
    piped = run(*words)[1]
    assert max(map(len, piped.splitlines())) == 79
    for columns in (60, 200):
        monkeypatch.setenv("COLUMNS", str(columns))
        shown = run_on_terminal(*words)
        assert max(map(len, shown.splitlines())) < columns
        assert shown.split() == piped.split()
    assert "Most posts to return, which can be written over two lines.\n" in shown


def test_help_gives_a_long_name_a_line_of_its_own():
    rows = [
        ("--short", "What it does."),
        ("--a-name-that-is-very-long NAME", "What it does."),
        ("--x", ""),
    ]
    assert cli._table(rows, width=40) == [
        "  --short  What it does.",
        "  --a-name-that-is-very-long NAME",
        "           What it does.",
        "  --x",
    ]
    assert cli._usage("... step ONE [TWO ...] [options]", 25) == [
        "usage: ... step ONE",
        "       [TWO ...]",
        "       [options]",
    ]


def test_help_of_a_platform_shows_the_example_in_its_docstring():
    class Shown(CliToy):
        """Toy API client.

        On the command line::

            socialreaper toy posts --limit 2

        :param region: Where the made-up API lives.
        """

    _, out, _ = run("toy", "--help", platforms={"toy": Shown})
    assert "\n\nToy API client.\n\nexample:\n  socialreaper toy posts --limit 2\n\n" in out
    # Only the built-in platforms have a page in the documentation.
    assert "readthedocs" not in out
    assert "example:" not in run("toy", "--help")[1]


def test_step_help_wraps_prose_again_once_markup_is_gone():
    prose = """Posts that match a search. Without credentials the query stops with an
    :class:`~socialreaper.exceptions.AuthenticationError`. With credentials the
    client logs in at that point and carries on, like this::

        toy.search("cats")
          .comments()
    """
    assert cli._prose(inspect.cleandoc(prose)) == [
        "Posts that match a search. Without credentials the query stops with an",
        "AuthenticationError. With credentials the client logs in at that point and",
        "carries on, like this:",
        "",
        '    toy.search("cats")',
        "      .comments()",
    ]


def test_usage_errors_exit_with_2():
    for argv, message in [
        (("nowhere", "posts"), "no platform called 'nowhere'; choose from: toy"),
        (("toy", "pots"), "'pots' is not a starting point; choose from: posts, search, user-posts"),
        (
            ("toy", "posts", "likes"),
            "posts has no place for 'likes'; a step would be one of: comments",
        ),
        (("toy", "posts", "--colour", "red"), "posts has no option --colour"),
        (("toy", "posts", "--no-limit"), "--no-limit: --limit is not a yes-or-no option"),
        (("toy", "search", "x", "--no-sort"), "search has no option --no-sort"),
        (("toy", "search", "x", "--no-exact=true"), "--no-exact takes no value"),
        (("toy", "search"), "search needs a value for QUERY"),
        (("toy", "search", "x", "--zzz", "1"), "use -P name=value for raw API parameters"),
        (("toy", "posts", "--limit", "1", "--limit", "2"), "--limit takes one value"),
        (("toy", "paginate", "posts", "--limit", "2", "--limit", "1"), "--limit takes one value"),
        (("toy", "call", "posts/list", "--limit=1", "--limit=2"), "--limit takes one value"),
        (("toy", "search", "x", "--sort", "new", "--sort", "top"), "--sort takes one value"),
        (("toy", "posts", "--total", "1", "--total", "2"), "--total takes one value"),
        (("-o", "a.jsonl", "toy", "posts", "--output=b.jsonl"), "--output takes one value"),
        (("-f", "json", "toy", "--format", "json", "posts"), "--format takes one value"),
        (("toy", "fetch", "posts", "--max-wait=1", "--max-wait=1"), "--max-wait takes one value"),
        (("toy", "posts", "--progress", "auto", "--progress=never"), "--progress takes one value"),
        (("toy", "posts", "-o"), "-o needs a value"),
        (("toy", "posts", "-o", "--total", "3"), "-o needs a value; write -o=VALUE for one"),
        (("toy", "paginate", "posts", "-o", "--limit", "2"), "-o needs a value"),
        (("toy", "search", "x", "--sort", "--limit", "1"), "--sort needs a value"),
        (("toy", "--region", "--sandbox", "posts"), "--region needs a value"),
        (("toy", "posts", "--append=maybe"), "--append is true or false, not 'maybe'"),
        (("toy", "posts", "--verbose=0"), "--verbose takes no value"),
        (("--version=x", "toy", "posts"), "--version takes no value"),
        (("toy", "posts", "--total", "many"), "--total needs a number"),
        (("toy", "posts", "--page-size", "many"), "--page-size needs a number"),
        (("toy", "posts", "--page-size=0"), "--page-size needs a number of 1 or more, not '0'"),
        (("toy", "posts", "-f", "xml"), "--format is one of jsonl, json, csv"),
        (("toy", "posts", "-f", "csv", "--append"), "--append needs -o FILE, the file to add to"),
        (("toy", "posts", "--append"), "--append needs -o FILE, the file to add to"),
        (("toy", "posts", "-f", "json", "--append"), "--append needs -o FILE"),
        (("toy", "paginate", "posts", "--append", "-o", "-"), "--append needs -o FILE"),
        (("toy", "--colour", "red", "posts"), "toy has no setting --colour"),
        (("toy", "fetch"), "fetch needs a path"),
        (("toy", "call", "posts/list", "oops"), "expected name=value, got 'oops'"),
        (("toy", "call", "posts/create"), "only reads"),
    ]:
        status, out, err = run(*argv)
        assert (status, out) == (2, ""), argv
        assert message in err, (argv, err)


class Priced(CliToy):
    """Toy API client with steps that have to be given a limit, as X's have."""

    def bought(self, *, limit: int | None) -> Posts:
        """Posts that cost something."""
        return self.posts(limit=limit)

    def few(self, *, limit: int = 2) -> Posts:
        """A few posts."""
        return self.posts(limit=limit)


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("toy posts --limit -1", "--limit needs a number of 0 or more, not '-1'; leave it out to get every item"),
        ("toy posts comments --limit=-5", "--limit needs a number of 0 or more, not '-5'; leave it out to get every item"),
        ("toy bought --limit -1", "--limit needs a number of 0 or more, not '-1'; --limit none gets every item"),
        ("toy few --limit -1", "--limit needs a number of 0 or more, not '-1'"),
        ("toy posts --total -1", "--total needs a number of 0 or more, not '-1'; leave it out to get every item"),
        ("--total=-1 toy fetch posts", "--total needs a number of 0 or more, not '-1'; leave it out to get every item"),
        ("toy paginate posts --limit -1", "--limit needs a number of 0 or more, not '-1'; leave it out to get every item"),
        ("toy call posts/list --limit=-1", "--limit needs a number of 0 or more, not '-1'; leave it out to get every item"),
    ],
)  # fmt: skip
def test_a_negative_limit_is_refused(line, message):
    assert run(*line.split(), platforms={"toy": Priced}) == (2, "", f"socialreaper: {message}\n")
    assert all(server.paths == [] for server in SERVERS)


def test_what_a_refused_limit_suggests_gets_every_item():
    for line in ("posts", "bought --limit none", "bought --limit=None", "paginate posts"):
        status, out, err = run("toy", *line.split(), platforms={"toy": Priced})
        assert (status, len(lines(out)), err) == (0, 5, ""), line
    for line in ("posts --limit 0", "bought --limit 0", "posts --total 0"):
        assert run("toy", *line.split(), platforms={"toy": Priced}) == (0, "", ""), line


@pytest.mark.parametrize("words", ["user NASA posts", "search cats"])
def test_the_steps_of_x_take_no_limit_as_a_word(monkeypatch, words):
    monkeypatch.setenv("SOCIALREAPER_X_BEARER_TOKEN", "t")
    out, err = io.StringIO(), io.StringIO()
    assert main(["x", *words.split(), "--limit", "-1"], stdout=out, stderr=err) == 2
    assert "; --limit none gets every item\n" in err.getvalue()
    # --total 0 sends no request.
    argv = ["x", *words.split(), "--limit", "none", "--total", "0"]
    err = io.StringIO()
    assert (main(argv, stdout=out, stderr=err), err.getvalue()) == (0, "")


PLATFORM = "It is a setting, and goes right after toy."


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("to posts", "no platform called 'to'; choose from: toy. Did you mean toy?"),
        ("toy post", "'post' is not a starting point; choose from: posts, search, user-posts. Did you mean posts?"),
        ("toy fecth posts", "choose from: posts, search, user-posts. Did you mean fetch?"),
        ("toy posts commnets", "a step would be one of: comments. Did you mean comments?"),
        ("toy posts --limt 5", "posts has no option --limt; did you mean --limit?"),
        ("toy posts --limt=5", "posts has no option --limt; did you mean --limit?"),
        ("toy posts -limit 5", "posts has no option -limit; did you mean --limit?"),
        ("toy posts --ttal 5", "posts has no option --ttal; did you mean --total?"),
        ("toy search x --no-exat", "search has no option --no-exat; did you mean --no-exact?"),
        ("toy posts --regoin x", f"did you mean --region? {PLATFORM}"),
        ("toy --regoin x posts", "toy has no setting --regoin; did you mean --region?"),
        ("toy --chekpoint x posts", "toy has no setting --chekpoint; did you mean --checkpoint?"),
        ("--ttal 5 toy posts", "--ttal cannot come before the platform; did you mean --total?"),
        ("toy fetch posts --ouput x", "fetch has no option --ouput; did you mean --output?"),
        ("toy call posts/list --limt=5", "call has no option --limt; did you mean --limit?"),
        # Nothing is close to these.
        ("toy search x --page 2", "search has no option --page (use -P name=value for raw API parameters)"),
        ("toy likes", "'likes' is not a starting point; choose from: posts, search, user-posts"),
    ],
)  # fmt: skip
def test_an_error_names_a_near_match(line, message):
    status, out, err = run(*line.split())
    assert (status, out) == (2, "")
    assert err.endswith(f"{message}\n")


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("toy posts --sandbox", "posts has no option --sandbox; it is a setting, and goes right after toy"),
        ("toy posts comments --no-sandbox", "it is a setting, and goes right after toy"),
        ("toy fetch posts --region x", "it is a setting, and goes right after toy; write region=x for an API parameter"),
        ("--region x toy posts", "--region cannot come before the platform; it is a setting, and goes right after toy"),
        ("--limit 5 toy posts", "--limit cannot come before the platform; it is an option of posts, and goes after it"),
        ("--limit 5 toy", "it is an option of steps such as posts, and goes after them"),
        ("--limit 5 posts", "--limit cannot come before the platform; socialreaper --help lists the options that can"),
        ("toy --exact search x", "toy has no setting --exact; it is an option of search, and goes after it"),
        ("toy --exct search x", "did you mean --exact? It is an option of search, and goes after it."),
        ("toy person --limit 1 posts", "person has no option --limit; it is an option of posts, and goes after it"),
    ],
)  # fmt: skip
def test_an_error_says_where_an_option_goes(line, message):
    class Scoped(CliToy):
        def person(self) -> Users:
            """One user."""
            return Users(self, Paged(Request.get("posts"), self._page))

    status, out, err = run(*line.split(), platforms={"toy": Scoped})
    assert (status, out) == (2, "")
    assert err.endswith(f"{message}\n")


@pytest.mark.parametrize(
    "line",
    [
        "--token=SECRET toy posts",
        "--tokn=SECRET toy posts",
        "--token SECRET posts",
        "token=SECRET posts",
        "toy --tokn SECRET posts",
        "toy --access-token=SECRET posts",
        "toy token=SECRET posts",
        "toy posts token=SECRET",
        "toy posts --token SECRET",
        "toy posts comments https://me:SECRET@toy.test/",
        "toy search x --query token=SECRET",
        "toy fetch posts --token SECRET",
        "toy fetch posts --acess_token SECRET",
        "toy fetch posts --acess-token=SECRET",
        "toy operations x api_key=SECRET",
        "toy keyed -P api_key=SECRET",
    ],
)
def test_an_error_shows_no_credential(line):
    class Keyed(CliToy):
        def keyed(self, *, api_key: str | None = None, **params: Any) -> Posts:
            """Posts behind a key."""
            return self.posts()

    status, out, err = run(*line.split(), platforms={"toy": Keyed})
    assert (status, out) == (2, "")
    assert err
    assert "SECRET" not in err


def test_an_error_names_every_value_that_is_missing():
    described: dict[str, type[CliToy]] = {"toy": Described}
    status, _, err = run("toy", "ranked", platforms=described)
    assert (status, err) == (2, "socialreaper: ranked needs a value for POST and --size\n")
    assert "for --size\n" in run("toy", "ranked", "x", "--region", "GB", platforms=described)[2]


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("github graphql q", "API needs a token: set SOCIALREAPER_GITHUB_TOKEN or give"),
        ("tumblr blog staff posts --filter text", "so npf has to be false with it"),
        ("youtube video abcdefghijk comments --search-terms a --sort relevance", "with sorting by"),
        ("hackernews call x", "Use fetch or paginate with a path, or give the client a"),
    ],
)
def test_errors_of_the_library_read_well_on_the_command_line(monkeypatch, line, message):
    monkeypatch.delenv("SOCIALREAPER_GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("SOCIALREAPER_TUMBLR_API_KEY", "k")
    monkeypatch.setenv("SOCIALREAPER_YOUTUBE_API_KEY", "k")
    out, err = io.StringIO(), io.StringIO()
    assert main(line.split(), stdout=out, stderr=err) in (2, 4)
    assert message in err.getvalue()
    assert not re.search(r"\(\)|\w=", err.getvalue())


def test_a_wait_that_is_too_long_reads_well_on_the_command_line(monkeypatch):
    def empty_window(client: CliToy) -> None:
        reset = str(client._time() + 60)
        client.server.failures.append((429, {"x-remaining": "0", "x-reset": reset}))

    monkeypatch.setattr(CliToy, "on_create", empty_window)
    status, _, err = run("toy", "posts", "--max-wait", "30")
    assert status == 3
    assert "the wait is longer than the max wait of 30 seconds (retry after 60s)" in err
    assert not re.search(r"\(\)|\w=|max_wait", err)


SKIP = "--skip-errors to go past an item like this one"
CONTINUE = "--checkpoint FILE to continue where a run stopped"


@pytest.mark.parametrize(
    ("words", "status", "advice"),
    [
        ("", 1, f"next time, give {SKIP}, or {CONTINUE}\n"),
        ("--checkpoint s.json", 1, f"next time, give {SKIP}\n"),
        # A JSON array in a file cannot be continued.
        ("-o c.json", 1, f"next time, give {SKIP}\n"),
        ("--skip-errors", 0, ""),
    ],
)
def test_a_failure_below_an_item_names_the_options_that_help(monkeypatch, words, status, advice):
    monkeypatch.setattr(CliToy, "on_create", lambda client: client.server.broken.add("p1"))
    result, _, err = run("toy", "posts", "comments", *words.split())
    assert result == status
    assert "".join(f"{line}\n" for line in err.splitlines() if "next time" in line) == advice


def test_a_failure_part_way_names_the_checkpoint_option(monkeypatch):
    # The third request is for the comments of the second post, and the server is down.
    monkeypatch.setattr(CliToy, "on_create", fail_on_request(4))
    _, _, err = run("toy", "posts", "comments")
    assert err.endswith(f"\nnext time, give {CONTINUE}\n")
    # Nothing is lost when no item came.
    monkeypatch.setattr(CliToy, "on_create", fail_on_request(1))
    assert "next time" not in run("toy", "posts")[2]
    monkeypatch.setattr(CliToy, "on_create", lambda client: client.server.broken.add("p0"))
    assert "next time" not in run("toy", "posts", "comments")[2]


def test_version_and_platform_list():
    status, out, _ = run("--version")
    assert status == 0
    assert out.startswith("socialreaper ")
    # Anywhere on the line, before anything else is read or any client is made.
    for argv in (("toy", "posts", "--version"), ("toy", "fetch", "posts", "--help", "--version")):
        assert run(*argv) == (0, out, ""), argv
    assert SERVERS == []
    assert run("platforms")[1].split() == ["toy", "Toy"]


class DevTo(CliToy):
    """Toy API client whose name has capitals."""

    name = "DevTo"


@pytest.mark.parametrize("name", ["DevTo", "devto", "DEVTO"])
def test_a_platform_is_found_by_its_name_in_any_case(name):
    platforms: dict[str, type[CliToy]] = {"DevTo": DevTo}
    status, out, err = run(name, "posts", "--limit", "1", platforms=platforms)
    assert (status, [item["id"] for item in lines(out)]) == (0, ["p0"]), err
    assert run(name, "--help", platforms=platforms)[1].startswith("usage: socialreaper [options] D")
    _, _, err = run("--limit", "5", name, "posts", platforms=platforms)
    assert "it is an option of posts, and goes after it" in err
    _, _, err = run(f"{name}o", "posts", platforms=platforms)
    assert err.endswith("choose from: DevTo. Did you mean DevTo?\n")
    assert run(name.replace("o", "a"), "posts")[0] == 2


def test_the_platform_in_another_case_continues_the_same_checkpoint(tmp_path):
    platforms: dict[str, type[CliToy]] = {"DevTo": DevTo}
    options = ["posts", "-o", "p.jsonl", "--checkpoint", "state.json"]
    assert run("devto", *options, "--total", "1", platforms=platforms)[0] == 0
    assert json.loads((tmp_path / "state.json").read_text())["command"] == ["DevTo", "posts"]
    status, _, err = run("DEVTO", *options, "--total", "3", platforms=platforms)
    assert status == 0
    assert "continuing from state.json" in err
    assert file_ids(tmp_path / "p.jsonl") == ["p0", "p1", "p2"]
    status, _, err = run("DevTo", *options, platforms=platforms)
    assert status == 0
    assert file_ids(tmp_path / "p.jsonl") == ["p0", "p1", "p2", "p3", "p4"]


def test_of_two_names_that_differ_only_in_case_each_is_found_as_written():
    platforms: dict[str, type[CliToy]] = {"DevTo": DevTo, "devto": CliToy}
    for name, cls in platforms.items():
        page = run(name, "--help", platforms=platforms)[1]
        assert page.startswith(f"usage: socialreaper [options] {cls.name} ")


def test_max_wait_and_verbose():
    status, _, err = run("toy", "posts", "--limit", "1", "--max-wait", "-1", "-vv")
    assert status == 0
    assert "toy: GET posts" in err
    status, _, err = run("-v", "toy", "posts", "--limit", "1")
    assert (status, err) == (0, "")


def test_verbose_leaves_the_logger_as_it_was():
    log = logging.getLogger("socialreaper")
    level, handlers = log.level, list(log.handlers)
    log.setLevel(logging.WARNING)
    try:
        assert run("toy", "posts", "--limit", "1", "-vv")[0] == 0
        assert log.level == logging.WARNING
        assert log.handlers == handlers
    finally:
        log.setLevel(level)


@pytest.mark.parametrize("option", ["-q", "--quiet"])
def test_quiet_says_nothing_when_all_is_well(tmp_path, monkeypatch, caplog, option):
    # A long wait and a request that is sent again, before the first item.
    answers = ((429, {"Retry-After": "760"}), 500)
    monkeypatch.setattr(CliToy, "on_create", wait_first(*answers))
    for fmt in ("jsonl", "csv"):
        assert run("toy", "posts", "-o", f"p.{fmt}", option) == (0, "", "")
    assert file_ids(tmp_path / "p.jsonl") == ["p0", "p1", "p2", "p3", "p4"]
    status, _, err = run(option, "toy", "fetch", "posts")
    assert (status, err) == (0, "")
    # Python prints warnings of the log to standard error too.
    assert caplog.messages == []
    # Without it there is something to say, also after a quiet run.
    _, _, err = run("toy", "posts", "-o", "p.jsonl", "--quiet=false")
    assert err == ANNOUNCED.format("12m 40s") + "wrote 5 items to p.jsonl\n"
    assert caplog.messages == ["toy: failed with 500; retrying in 1.0s"]


def test_quiet_says_nothing_of_a_checkpoint_that_goes_well(tmp_path):
    argv = ["toy", "posts", "-o", "p.jsonl", "--checkpoint", "state.json"]
    for more, count in ((["--total", "2"], 2), (["--total", "2"], 2), ([], 5), ([], 5)):
        assert run(*argv, *more, "-q") == (0, "", "")
        assert len(file_ids(tmp_path / "p.jsonl")) == count


def test_quiet_still_says_what_is_odd_about_the_result(monkeypatch):
    argv = ("toy", "posts", "comments", "-q", "-o", "c.jsonl")
    monkeypatch.setattr(CliToy, "on_create", lambda client: client.server.broken.add("p1"))
    _, _, err = run(*argv, "--skip-errors")
    assert err == "wrote 12 items to c.jsonl; skipped 1 item with an error\n"
    # A run that fails says all that it says without -q.
    failed = run(*argv)
    assert failed[0] == 1
    assert failed[2].endswith("wrote 3 items to c.jsonl\n")
    assert failed == run(*(word for word in argv if word != "-q"))
    monkeypatch.setattr(CliToy, "on_create", None)
    _, _, err = run("toy", "posts", "-q", "-o", "p.jsonl", "--select", "id,titel")
    assert err == (
        "no item written had anything at titel; check the path. The last one had: id, title\n"
    )
    _, _, err = run("toy", "dated", "-q", "-P", "since=2030", platforms={"toy": Misread})
    assert "did you mean -P start_time=VALUE?" in err


def test_quiet_leaves_what_is_asked_for_by_name(monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(CliToy, "on_create", wait_first(500, (429, {"Retry-After": "760"})))
    _, _, err = run("toy", "posts", "-q", "-v", "-o", "p.jsonl")
    assert "retrying in" in err
    assert "toy: throttled; waiting 760s" in err
    assert "wrote" not in err
    monkeypatch.setattr(CliToy, "on_create", None)
    argv = ["toy", "posts", "-q", "-o", "p.jsonl"]
    for more, shows in (([], False), (["--progress", "always"], True)):
        err = Terminal()
        words = [*argv, *more]
        assert main(words, platforms={"toy": CliToy}, stdout=Terminal(), stderr=err) == 0
        assert ("5 items" in plain(err.getvalue())) == shows
        assert "wrote" not in err.getvalue()


def test_quiet_does_without_the_note_that_progress_needs_rich(monkeypatch):
    monkeypatch.setattr(cli, "_rich_installed", lambda: False)
    monkeypatch.setenv("TERM", "xterm-256color")
    argv, err = ["toy", "posts", "-q", "-o", "p.jsonl"], Terminal()
    assert main(argv, platforms={"toy": CliToy}, stdout=Terminal(), stderr=err) == 0
    assert err.getvalue() == ""


def test_page_size_reaches_the_client_before_any_step_is_called(monkeypatch):
    clients: list[CliToy] = []
    monkeypatch.setattr(CliToy, "on_create", clients.append)
    for argv, size in [
        (("toy", "search", "x"), "3"),
        (("--page-size", "2", "toy", "search", "x"), "2"),
        (("toy", "--page-size", "2", "search", "x"), "2"),
        # Written after a later step, it still covers the first request.
        (("toy", "search", "x", "comments", "--limit", "1", "--page-size=1"), "1"),
    ]:
        assert run(*argv)[0] == 0, argv
        (client,) = clients
        clients.clear()
        assert client._transport.requests[0].params["per_page"] == size, argv
        assert client.page_size == (None if size == "3" else int(size))


def test_the_installed_platforms_are_found():
    out = io.StringIO()
    assert main(["platforms"], stdout=out) == 0
    assert "twitch" in out.getvalue()


@pytest.mark.parametrize("command", ["fetch", "paginate", "call", "operations"])
def test_help_on_any_endpoint_command_sends_nothing(command, monkeypatch):
    monkeypatch.setattr(CliToy, "on_create", lambda client: setattr(client, "server", None))
    status, out, _ = run("toy", command, "--help")
    assert status == 0
    assert out.startswith(f"usage: socialreaper [options] toy {command}")


def test_call_sends_api_parameters_named_like_its_own_arguments(monkeypatch):
    document = json.loads(json.dumps(DOCUMENT))
    document["paths"]["/posts"]["get"]["parameters"] += [
        {"name": "limit", "in": "query"},
        {"name": "params", "in": "query"},
    ]
    monkeypatch.setitem(globals(), "DOCUMENT", document)
    clients: list[CliToy] = []
    monkeypatch.setattr(CliToy, "on_create", clients.append)
    status, out, _ = run("toy", "call", "posts/list", "limit=7", "params=x", "--limit", "1")
    assert status == 0
    assert len(lines(out)) == 1
    (client,) = clients
    request = client._transport.requests[-1]
    assert (request.params["limit"], request.params["params"]) == ("7", "x")


def test_any_endpoint_commands_take_a_limit():
    _, out, _ = run("toy", "paginate", "posts", "--limit", "2")
    assert len(lines(out)) == 2
    _, out, _ = run("toy", "call", "posts/list-comments", "post_id=p2", "--limit=1")
    assert len(lines(out)) == 1
    # Either limit applies, whichever comes first.
    for both in (("--total", "1", "--limit", "4"), ("--limit", "4", "--total", "1")):
        assert len(lines(run("toy", "paginate", "posts", *both)[1])) == 1, both
    _, out, _ = run("toy", "call", "posts/list-comments", "post_id=p2", "--total", "1", "--limit=3")
    assert len(lines(out)) == 1
    status, _, err = run("toy", "fetch", "posts", "--limit", "2")
    assert status == 2
    assert "no --limit" in err


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (("paginate", "posts", "--sort=top"), "paginate has no option --sort; write sort=top for"),
        (("paginate", "posts", "--sort", "top"), "write sort=top for an API parameter"),
        (("paginate", "--sort=top", "posts"), "paginate has no option --sort; write sort=top for"),
        (("paginate", "posts", "--sort", "--limit", "1"), "write sort=VALUE for an API parameter"),
        (("fetch", "posts", "--q=a b"), "fetch has no option --q; write 'q=a b' for an API"),
        (("fetch", "posts", "--access_token=SECRET"), "write access_token=REDACTED for an API"),
        (("call", "posts/list", "-x"), "call has no option -x; write name=value for an API"),
        (("operations", "--limit", "2"), "operations has no option --limit; put -- before"),
        (("operations", "--", "comments", "extra"), "operations has no place for 'extra'"),
        (("fetch", "--limit", "2", "posts"), "fetch makes one request, so it has no --limit"),
        (("paginate", "--limit", "2"), "paginate needs a path"),
        (("paginate", "posts", "--limit"), "--limit needs a value"),
        (("paginate", "posts", "--limit", "-o", "x.jsonl"), "--limit needs a value; write"),
        (("paginate", "posts", "--"), "-- needs a value after it"),
    ],
)
def test_any_endpoint_commands_refuse_options_they_do_not_have(argv, message):
    status, out, err = run("toy", *argv)
    assert (status, out) == (2, ""), argv
    assert message in err
    assert "SECRET" not in err
    assert SERVERS[-1].paths == []


def test_any_endpoint_commands_take_words_that_start_with_a_dash_after_a_double_dash(monkeypatch):
    clients: list[CliToy] = []
    monkeypatch.setattr(CliToy, "on_create", clients.append)
    status, _, err = run("toy", "paginate", "--", "-posts", "--", "-sort=top", "a=1")
    assert status == 1
    assert "[GET -posts?-sort=top&a=1]" in err
    status, out, _ = run("toy", "operations", "--", "comments")
    assert status == 0
    assert out.startswith("posts/list-comments")


@pytest.mark.parametrize(
    ("command", "limit"),
    [
        (("paginate", "posts"), ("--limit", "2")),
        (("paginate", "posts"), ("--limit=2",)),
        (("call", "posts/list"), ("--limit", "2")),
    ],
)
def test_an_option_can_come_before_the_path(command, limit):
    name, target = command
    status, out, err = run("toy", name, *limit, target)
    assert status == 0, err
    assert [item["id"] for item in lines(out)] == ["p0", "p1"]
    # It is the same command to a checkpoint, wherever the option is.
    checkpoint = ("-o", "p.jsonl", "--checkpoint", "state.json")
    assert run("toy", name, *limit, target, *checkpoint)[0] == 0
    status, _, err = run("toy", name, target, *limit, *checkpoint)
    assert status == 0
    assert "state.json records 2 items, which reaches --limit 2" in err
    status, _, err = run("toy", name, "--limit", "3", target, *checkpoint)
    assert status == 0, err
    assert file_ids(Path("p.jsonl")) == ["p0", "p1", "p2"]


def test_a_step_option_that_needs_a_number():
    status, _, err = run("toy", "posts", "--limit", "abc")
    assert status == 2
    assert "--limit needs a whole number, not 'abc'" in err
    for argv in (
        ("toy", "posts", "--limit", "1.5"),
        ("toy", "posts", "--limit=nan"),
        ("toy", "search", "x", "--limit", "inf"),
        ("toy", "user-posts", "1.5"),
    ):
        status, out, err = run(*argv)
        assert (status, out) == (2, ""), argv
        assert f"needs a whole number, not '{argv[-1].rpartition('=')[2]}'" in err, (argv, err)
        assert SERVERS[-1].paths == [], argv


def test_an_option_that_takes_a_fraction_refuses_what_is_not_finite():
    kind = inspect.Parameter.KEYWORD_ONLY
    wait = cli._Parameter.of(inspect.Parameter("wait", kind, default=1.0))
    assert wait.convert("1.5") == 1.5
    assert wait.convert("2") == 2
    for text in ("nan", "inf", "-inf", "soon"):
        with pytest.raises(cli.UsageError, match=f"--wait needs a number, not '{text}'"):
            wait.convert(text)
    annotation = "str | int | None"
    since = cli._Parameter.of(inspect.Parameter("since", kind, default=None, annotation=annotation))
    assert since.convert("12") == 12
    assert since.convert("1.5") == "1.5"


class Asking(CliToy):
    """Toy API client with a step that takes a mapping."""

    def ask(self, query: str, variables: Mapping[str, Any] | None = None) -> Posts:
        """Whatever a query asks for.

        :param variables: Its variables.
        """
        self.searched = {"query": query, "variables": variables}
        return self.posts(limit=1)


@pytest.mark.parametrize(
    ("words", "variables"),
    [
        (["--variables", '{"n": "a", "of": [1, null]}'], {"n": "a", "of": [1, None]}),
        (['--variables={"n": 1}'], {"n": 1}),
        (['{"n": 1}'], {"n": 1}),
        (["{}", "comments"], {}),
        (["--variables", "None"], None),
        ([], None),
    ],
)
def test_a_mapping_is_given_as_a_json_object(monkeypatch, words, variables):
    clients: list[CliToy] = []
    monkeypatch.setattr(CliToy, "on_create", clients.append)
    status, _, err = run("toy", "ask", "q", *words, platforms={"toy": Asking})
    assert status == 0, err
    assert clients[-1].searched == {"query": "q", "variables": variables}


@pytest.mark.parametrize("text", ["n=a", "[1]", '"n"', "1", "null", "true", "", '{"n": }'])
def test_a_mapping_refuses_what_is_not_a_json_object(text):
    for words in (["--variables", text], ["--", text]):
        status, out, err = run("toy", "ask", "q", *words, platforms={"toy": Asking})
        assert (status, out) == (2, ""), words
        assert '--variables needs a JSON object, such as \'{"name": "value"}\', not ' in err
        assert SERVERS[-1].paths == []


def test_a_mapping_can_be_given_once():
    argv = ["toy", "ask", "q", "--variables", "{}", "--variables", "{}"]
    status, _, err = run(*argv, platforms={"toy": Asking})
    assert status == 2
    assert "--variables takes one value" in err
    _, out, _ = run("toy", "ask", "--help", platforms={"toy": Asking})
    assert "Its variables. A JSON object." in out


def test_an_argument_that_takes_a_mapping_or_text_keeps_other_text():
    kind = inspect.Parameter.KEYWORD_ONLY
    annotation = "Mapping[str, Any] | str | None"
    session = cli._Parameter.of(inspect.Parameter("session", kind, annotation=annotation))
    assert session.convert('{"a": 1}') == {"a": 1}
    assert session.convert("a.b.c") == "a.b.c"
    assert session.convert("[1]") == "[1]"


def test_with_parent():
    status, out, _ = run(
        "toy", "posts", "--limit", "2", "comments", "--limit", "1", "--with-parent", "post_id"
    )
    assert status == 0
    assert [(c["id"], c["post_id"]) for c in lines(out)] == [("p0c0", "p0"), ("p1c0", "p1")]


@pytest.mark.parametrize(
    ("words", "message"),
    [
        (
            ["posts", "--with-parent", "post_id"],
            "--with-parent needs a step that follows from another",
        ),
        (["posts", "comments", "--with-parent", "id"], "such as 'parent_id'"),
    ],
)
def test_with_parent_that_cannot_add_its_key_leaves_the_output_as_it_was(tmp_path, words, message):
    (tmp_path / "c.jsonl").write_text("earlier\n")
    status, out, err = run("toy", *words, "-o", "c.jsonl")
    assert (status, out) == (2, "")
    assert message in err
    assert (tmp_path / "c.jsonl").read_text() == "earlier\n"


def test_select():
    status, out, _ = run("toy", "posts", "--limit", "2", "--select", "id, name=title ,gone=a.b")
    assert status == 0
    assert lines(out) == [
        {"id": "p0", "name": "Post 0", "gone": None},
        {"id": "p1", "name": "Post 1", "gone": None},
    ]


def test_select_adds_up_when_it_is_given_again(tmp_path):
    argv = ["toy", "posts", "--limit", "1", "--select", "name=title"]
    status, out, _ = run(*argv, "--select=id")
    assert (status, out) == (0, '{"name": "Post 0", "id": "p0"}\n')
    assert run(*argv, "--select", "id", "-o", "p.csv")[0] == 0
    assert (tmp_path / "p.csv").read_text() == "name,id\nPost 0,p0\n"
    status, out, err = run(*argv, "--select", "name=id")
    assert (status, out) == (2, "")
    assert "--select gives two values the name 'name'" in err


@pytest.mark.parametrize(
    ("paths", "said"),
    [
        ("id,title", ""),
        # A null is a value that the item has.
        ("id,by", ""),
        ("titel", "no item written had anything at titel; check the path. TOP"),
        ("id,name=titel", "no item written had anything at titel; check the path. TOP"),
        ("a,b=c.d,by.x", "no item written had anything at a, c.d or by.x; check the paths. TOP"),
        (
            "meta.sise,meta.tags.9,nope",
            "no item written had anything at meta.sise or meta.tags.9; check the paths. "
            "In meta, the last one had: size, tags\n"
            "no item written had anything at nope; check the path. TOP",
        ),
        # The first post has it, though the last does not.
        ("id,only", ""),
    ],
)
@pytest.mark.parametrize("output", [None, "p.csv", "p.json"])
def test_select_says_which_paths_no_item_had(monkeypatch, capfd, paths, said, output):
    def on_create(client: CliToy) -> None:
        for post in client.server.posts:
            post.update(by=None, meta={"size": 1, "tags": ["a"]})
        client.server.posts[0]["only"] = 1

    monkeypatch.setattr(CliToy, "on_create", on_create)
    status, _, err = run("toy", "posts", "--select", paths, *(["-o", output] if output else []))
    expected = said.replace("TOP", "The last one had: id, title, by, meta")
    notices = [f"{line}\n" for line in err.splitlines() if not line.startswith("wrote")]
    assert (status, "".join(notices)) == (0, f"{expected}\n" if said else "")
    # The writer of CSV files has a warning of its own, which would say it twice.
    assert capfd.readouterr().err == ""


def test_select_says_nothing_of_paths_when_no_item_came(monkeypatch):
    assert run("toy", "posts", "--limit", "0", "--select", "nope") == (0, "", "")
    monkeypatch.setattr(CliToy, "on_create", fail_on_request(1))
    status, _, err = run("toy", "posts", "--select", "nope")
    assert (status, "nope" in err) == (3, False)


def test_select_looks_at_the_items_of_each_run(monkeypatch):
    def on_create(client: CliToy) -> None:
        client.server.posts[0]["pinned"] = True
        fail_on_request(2)(client)

    monkeypatch.setattr(CliToy, "on_create", on_create)
    argv = ["toy", "posts", "--select", "id,pinned,nope", "--checkpoint", "s.json", "-o", "p.jsonl"]
    status, _, err = run(*argv)
    assert status == 3
    assert "no item written had anything at nope; check the path. The last one had: id" in err
    monkeypatch.setattr(CliToy, "on_create", None)
    status, _, err = run(*argv)
    assert status == 0
    assert "no item written in this run had anything at pinned or nope; check the paths" in err


def test_select_finds_the_key_that_with_parent_adds():
    argv = ["toy", "posts", "--limit", "1", "comments", "--limit", "1", "--with-parent", "post.id"]
    assert run(*argv, "--select", "id,of=post.id")[2] == ""
    assert run(*argv, "--select", "nope")[2] == (
        "no item written had anything at nope; check the path. "
        "The last one had: id, post, post.id\n"
    )


def test_select_keeps_the_key_that_with_parent_adds():
    argv = ["toy", "posts", "--limit", "2", "comments", "--limit", "1", "--with-parent", "post_id"]
    assert lines(run(*argv, "--select", "id")[1]) == [
        {"id": "p0c0", "post_id": "p0"},
        {"id": "p1c0", "post_id": "p1"},
    ]
    # A value the line names itself keeps the name.
    assert lines(run(*argv, "--select=id,post_id=id")[1])[0] == {"id": "p0c0", "post_id": "p0c0"}
    dotted = [
        "toy",
        "posts",
        "--limit",
        "1",
        "comments",
        "--limit",
        "1",
        "--with-parent",
        "post.id",
    ]
    assert lines(run(*dotted, "--select", "id")[1]) == [{"id": "p0c0", "post.id": "p0"}]


def test_select_into_a_csv_that_continues(tmp_path, monkeypatch):
    argv = ["toy", "posts", "comments", "-o", "c.csv", "--checkpoint", "state.json"]
    monkeypatch.setattr(CliToy, "on_create", fail_on_request(5))
    assert run(*argv, "--select", "id,parent=post")[0] == 3
    monkeypatch.setattr(CliToy, "on_create", None)
    status, _, err = run(*argv, "--select", "id,parent=post")
    assert status == 0, err
    with (tmp_path / "c.csv").open(newline="") as file:
        rows = list(csv.DictReader(file))
    assert [row["id"] for row in rows] == ALL_COMMENTS
    assert {tuple(row) for row in rows} == {("id", "parent")}
    assert all(row["id"].startswith(row["parent"]) for row in rows)


def test_select_gives_csv_one_column_for_each_value_in_order(tmp_path):
    status, _, err = run(
        "toy", "posts", "--limit", "2", "--select", "whole=.,title,id,gone=a", "-o", "p.csv"
    )
    assert status == 2
    assert "empty key" in err
    status, _, err = run(
        "toy", "posts", "--limit", "2", "--select", "title,id,gone=a", "-o", "p.csv"
    )
    assert status == 0, err
    assert (tmp_path / "p.csv").read_text() == "title,id,gone\nPost 0,p0,\nPost 1,p1,\n"


def test_flatten_makes_no_difference_to_csv(tmp_path, monkeypatch):
    def nested(client: CliToy) -> None:
        client.server.posts = [{"id": "p0", "user": {"tags": ["a", "b"]}, "media": [{"n": 1}]}]

    monkeypatch.setattr(CliToy, "on_create", nested)
    argv = ["toy", "posts", "-o", "p.csv"]
    expected = 'id,user.tags,media\np0,"[""a"", ""b""]","[{""n"": 1}]"\n'
    for options in ([], ["--flatten"]):
        status, _, err = run(*argv, *options)
        assert status == 0, err
        assert (tmp_path / "p.csv").read_text() == expected
    status, _, err = run(*argv, "--select", "id,user.tags.0")
    assert status == 0, err
    assert (tmp_path / "p.csv").read_text() == "id,user.tags.0\np0,a\n"
    # JSON and JSON Lines are flattened down to the entries of lists.
    flat = [{"id": "p0", "user.tags.0": "a", "user.tags.1": "b", "media.0.n": 1}]
    assert lines(run("toy", "posts", "--flatten")[1]) == flat
    assert json.loads(run("toy", "posts", "--flatten", "-f", "json")[1]) == flat


def test_flatten_keeps_a_csv_selection_to_one_column_for_each_value(tmp_path, monkeypatch):
    def nested(client: CliToy) -> None:
        for post in client.server.posts:
            post.update(details={"name": "Joe"}, tags=["a", "b"])

    monkeypatch.setattr(CliToy, "on_create", nested)
    argv = ["toy", "posts", "--limit", "1", "--flatten", "-o", "p.csv"]
    status, _, err = run(*argv, "--select", "id,details,tags")
    assert status == 0, err
    assert (tmp_path / "p.csv").read_text() == (
        'id,details,tags\np0,"{""name"": ""Joe""}","[""a"", ""b""]"\n'
    )
    status, _, err = run(*argv, "--select", "id,details.name,tag=tags.1")
    assert status == 0, err
    assert (tmp_path / "p.csv").read_text() == "id,details.name,tag\np0,Joe,b\n"
    # Other output is flattened as asked.
    status, out, _ = run(*argv[:-2], "--select", "id,details,tags")
    assert lines(out) == [{"id": "p0", "details.name": "Joe", "tags.0": "a", "tags.1": "b"}]


class Told(Query[Item]):
    _common = Common(
        id="id",
        url=lambda item: f"https://talk.test/{item['id']}",
        author="by",
        created_at="at",
        title="title",
        text=None,
    )

    def replies(self, *, limit: int | None = None) -> Told:
        client = self._client
        return self._each(
            lambda post: Limited(
                Paged(Request.get(f"posts/{post['id']}/comments"), client._page), limit
            ),
            Told,
        )


class People(Query[Item]):
    def told_by(self) -> Told:
        """What each of them wrote."""
        client = self._client
        return self._each(lambda person: Paged(Request.get("posts"), client._page), Told)


class Talk(CliToy):
    """A toy whose posts have the values that every platform has."""

    name = "talk"

    def told(self, *, limit: int | None = None) -> Told:
        """What was posted."""
        return Told(self, Limited(Paged(Request.get("posts"), self._page), limit))

    def people(self) -> People:
        """Who posts."""
        return People(self, Paged(Request.get("people"), self._page))


class Chat(Talk):
    name = "chat"


TALKS: dict[str, type[CliToy]] = {"talk": Talk, "chat": Chat}
COMMON = ["platform", "id", "url", "author", "created_at", "text"]


def told(platform: str, id: str, text: str | None = None) -> dict[str, Any]:
    url = f"https://talk.test/{id}"
    return dict(zip(COMMON, [platform, id, url, None, None, text], strict=True))


def test_common():
    expected = [told("talk", "p0", "Post 0"), told("talk", "p1", "Post 1")]
    for argv in (
        ["talk", "told", "--limit", "2", "--common"],
        ["--common", "talk", "told", "--total=2", "--flatten"],
        ["talk", "told", "--common=true", "--limit", "2", "--skip-errors"],
    ):
        status, out, err = run(*argv, platforms=TALKS)
        assert (status, err) == (0, "")
        assert lines(out) == expected
        assert list(lines(out)[0]) == COMMON
    _, out, _ = run("talk", "told", "--limit", "1", "--common=false", platforms=TALKS)
    assert lines(out) == [{"id": "p0", "title": "Post 0"}]


def test_select_picks_from_the_values_of_common(tmp_path):
    for argv in (
        ["--common", "--select", "text,of=platform"],
        ["--select=text,of=platform", "--common"],
    ):
        status, out, err = run("talk", "told", "--limit", "1", *argv, platforms=TALKS)
        assert (status, out, err) == (0, '{"text": "Post 0", "of": "talk"}\n', "")
    status, _, err = run(
        "talk", "told", "--common", "--select", "id,title", "-o", "p.csv", platforms=TALKS
    )
    assert status == 0
    assert (
        "no item written had anything at title; check the path. "
        "The last one had: platform, id, url, author, created_at, text\n"
    ) in err


def test_common_keeps_the_key_that_with_parent_adds():
    argv = ["talk", "told", "--limit", "1", "replies", "--limit", "1", "--common", "--with-parent"]
    status, out, err = run(*argv, "post_id", platforms=TALKS)
    assert (status, err) == (0, "")
    assert lines(out) == [{**told("talk", "p0c0"), "post_id": "p0"}]
    assert list(lines(out)[0]) == [*COMMON, "post_id"]
    _, out, _ = run(*argv, "post_id", "--select", "id", platforms=TALKS)
    assert lines(out) == [{"id": "p0c0", "post_id": "p0"}]
    status, out, err = run(*argv, "author", platforms=TALKS)
    assert (status, out, SERVERS[-1].paths) == (2, "", [])
    assert err == (
        "socialreaper: --common has a value of its own for 'author', which --with-parent was "
        "given. Choose another key, such as 'parent_author'.\n"
    )


def test_common_puts_two_platforms_into_one_csv(tmp_path):
    argv = ["told", "--limit", "1", "--common", "-o", "all.csv"]
    assert run("talk", *argv, platforms=TALKS)[0] == 0
    assert run("chat", *argv, "--append", platforms=TALKS)[0] == 0
    assert (tmp_path / "all.csv").read_text() == (
        "platform,id,url,author,created_at,text\n"
        "talk,p0,https://talk.test/p0,,,Post 0\n"
        "chat,p0,https://talk.test/p0,,,Post 0\n"
    )


@pytest.mark.parametrize(
    ("words", "message"),
    [
        ("talk people", ", not for People: add a step such as told-by"),
        ("talk posts", ", which come from these steps: told, told-by and replies"),
        ("toy posts comments", ", which Toy does not have"),
    ],
)
def test_common_names_the_steps_that_have_the_values(tmp_path, words, message):
    status, out, err = run(
        *words.split(), "--common", "-o", "p.csv", platforms={"toy": CliToy, **TALKS}
    )
    assert (status, out) == (2, "")
    assert err == f"socialreaper: --common is for posts, comments and the like{message}\n"
    assert SERVERS[-1].paths == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("first", [True, False])
def test_a_run_can_continue_with_common_or_without_it(tmp_path, monkeypatch, first):
    for output in ("c.jsonl", "c.csv"):
        argv = ["talk", "told", "-o", output, "--checkpoint", f"{output}.state"]
        monkeypatch.setattr(CliToy, "on_create", fail_on_request(2))
        assert run(*argv, *(["--common"] if first else []), platforms=TALKS)[0] == 3
        saved = json.loads((tmp_path / f"{output}.state").read_text())
        assert saved["command"] == ["talk", "told"]
        monkeypatch.setattr(CliToy, "on_create", None)
        status, _, err = run(*argv, *([] if first else ["--common"]), platforms=TALKS)
        assert status == 0, err
        assert "continuing from" in err
    # As after another --select, each item has the shape that its own run asked for.
    items = lines((tmp_path / "c.jsonl").read_text())
    assert [item["id"] for item in items] == ["p0", "p1", "p2", "p3", "p4"]
    assert ["platform" in item for item in items] == [first] * 2 + [not first] * 3
    with (tmp_path / "c.csv").open(newline="") as file:
        rows = list(csv.DictReader(file))
    assert [row["id"] for row in rows] == ["p0", "p1", "p2", "p3", "p4"]
    assert set(rows[0]) == {*COMMON, "title"}


@pytest.mark.parametrize("text", ["", "id,", "=title", "name=", " , ", "id,id", "a=id,a=title"])
def test_select_refuses_what_it_cannot_read(text):
    status, out, err = run("toy", "posts", "--select", text)
    assert (status, out) == (2, "")
    assert "--select" in err


def plain(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)


def test_progress_shows_when_the_items_go_elsewhere(tmp_path, monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    err = Terminal()
    argv = ["toy", "posts", "comments", "--total", "7", "-o", "c.jsonl"]
    assert main(argv, platforms={"toy": CliToy}, stdout=Terminal(), stderr=err) == 0
    shown = plain(err.getvalue())
    assert "✓ Toy → c.jsonl" in shown
    assert "7/7" in shown
    assert re.search(r"\d+ requests", shown)
    assert shown.rstrip().endswith("wrote 7 items to c.jsonl; there may be more past --total 7")


@pytest.mark.parametrize(
    "name", ["a[/x].jsonl", "a[b].jsonl", r"a\[b].jsonl", "a{b}{0}.jsonl", ":key:"]
)
def test_progress_shows_the_name_of_the_output_as_it_is(name, monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("COLUMNS", "150")
    err = Terminal()
    line = cli._ProgressLine(err, CliToy(), f"Toy \u2192 {name}", None, 0, None)
    line.stop(finished=True)
    assert f"\x1b[1mToy \u2192 {name}\x1b[0m 0 items" in err.getvalue()


def test_a_name_that_looks_like_markup_does_not_stop_a_run_with_progress(tmp_path):
    (tmp_path / "a[").mkdir()
    status, _, err = run("toy", "posts", "-o", "a[/x].jsonl", "--progress", "always")
    assert status == 0
    assert "Toy \u2192 a[/x].jsonl" in err
    assert file_ids(tmp_path / "a[" / "x].jsonl") == ["p0", "p1", "p2", "p3", "p4"]


def test_progress_stays_out_of_the_way(monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    for out, extra in ((Terminal(), []), (io.StringIO(), ["--progress", "never"])):
        err = Terminal()
        main(["toy", "posts", *extra], platforms={"toy": CliToy}, stdout=out, stderr=err)
        assert err.getvalue() == ""


def test_progress_needs_rich(monkeypatch):
    monkeypatch.setattr(cli, "_rich_installed", lambda: False)
    status, _, err = run("toy", "posts", "--progress", "always")
    assert status == 2
    assert "pip install 'socialreaper[cli]'" in err
    assert run("toy", "posts")[0] == 0


def test_progress_that_would_show_says_that_it_needs_rich(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_rich_installed", lambda: False)
    monkeypatch.setenv("TERM", "xterm-256color")
    note = "no progress line, as it needs the rich package: pip install 'socialreaper[cli]', or"
    for argv, out, noted in (
        (["-o", "p.jsonl"], Terminal(), True),
        ([], io.StringIO(), True),
        ([], Terminal(), False),
        (["-o", "p.jsonl", "--progress", "never"], Terminal(), False),
    ):
        err = Terminal()
        assert main(["toy", "posts", *argv], platforms={"toy": CliToy}, stdout=out, stderr=err) == 0
        assert (err.getvalue().count(note) == 1) == noted, argv


ANNOUNCED = "toy: rate limit reached; waiting {} (Ctrl-C to stop, --max-wait to limit)\n"


def wait_first(*answers: Any) -> Callable[[CliToy], None]:
    """Make each client the command line creates get ``answers`` before real data."""
    return lambda client: client.server.failures.extend(answers)


@pytest.mark.parametrize(
    "argv", [("posts",), ("fetch", "posts"), ("paginate", "posts"), ("posts", "--progress=never")]
)
def test_a_long_wait_for_a_rate_limit_is_announced_once(monkeypatch, argv):
    monkeypatch.setattr(CliToy, "on_create", wait_first((429, {"Retry-After": "760"})))
    status, _, err = run("toy", *argv)
    assert (status, err) == (0, ANNOUNCED.format("12m 40s"))


def test_each_long_wait_has_a_line_of_its_own(monkeypatch):
    # The API names no wait, so the client's own grow: 5 seconds, then 10.
    monkeypatch.setattr(CliToy, "on_create", wait_first(429, 429))
    status, _, err = run("toy", "posts")
    assert (status, err) == (0, ANNOUNCED.format("5s") + ANNOUNCED.format("10s"))

    def empty_window(client: CliToy) -> None:
        def handle(request: Request):
            answer = client.server(request)
            assert not isinstance(answer, TransportError)
            headers = {"x-remaining": "0", "x-reset": str(client._time() + 60)}
            return json_response(answer.json(), 200, headers)

        client._transport._handler = handle

    monkeypatch.setattr(CliToy, "on_create", empty_window)
    status, out, err = run("toy", "posts", "--limit", "4")
    assert (status, len(lines(out))) == (0, 4)
    assert err == ANNOUNCED.format("1m 00s")


def test_other_waits_are_not_announced_as_rate_limits(monkeypatch):
    # Too short to notice.
    monkeypatch.setattr(CliToy, "on_create", wait_first((429, {"Retry-After": "4"})))
    status, _, err = run("toy", "posts")
    assert (status, err) == (0, "")
    # A retry, which the client logs as a warning.
    monkeypatch.setattr(CliToy, "on_create", wait_first((500, {"Retry-After": "30"})))
    status, _, err = run("toy", "posts")
    assert (status, err) == (0, "")

    # The usual space between two requests.
    def slow(client: CliToy) -> None:
        client._limiter.min_interval = 10.0

    monkeypatch.setattr(CliToy, "on_create", slow)
    status, _, err = run("toy", "posts")
    assert (status, err) == (0, "")


def test_a_wait_that_shows_already_is_not_announced(tmp_path, monkeypatch):
    monkeypatch.setattr(CliToy, "on_create", wait_first((429, {"Retry-After": "760"})))
    for argv in (("posts",), ("fetch", "posts")):
        status, _, err = run("toy", *argv, "-v")
        assert status == 0
        assert err.count("760s") == 1
        assert "toy: throttled; waiting 760s\n" in err
        assert "rate limit reached" not in err
    monkeypatch.setenv("TERM", "xterm-256color")
    err = Terminal()
    argv = ["toy", "posts", "-o", "p.jsonl"]
    assert main(argv, platforms={"toy": CliToy}, stdout=Terminal(), stderr=err) == 0
    assert "rate limit reached" not in err.getvalue()


def test_messages_go_above_the_progress_line(tmp_path, monkeypatch):
    monkeypatch.setattr(CliToy, "on_create", wait_first(500))
    monkeypatch.setenv("TERM", "xterm-256color")
    # A message longer than the terminal is wide stays in one piece.
    monkeypatch.setenv("COLUMNS", "30")
    err = Terminal()
    argv = ["toy", "posts", "-o", "p.jsonl", "-v"]
    assert main(argv, platforms={"toy": CliToy}, stdout=Terminal(), stderr=err) == 0
    shown = plain(err.getvalue())
    # The message starts where the line that rich clears did, and the line follows below it.
    assert re.search(r"\rtoy: failed with 500; retrying in [\d.]+s\n.*Toy → p", shown)


def test_messages_above_the_progress_line_show_as_they_are(monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    err = Terminal()
    handler = logging.StreamHandler(err)
    line = cli._ProgressLine(err, CliToy(), "Toy", None, 0, handler)
    # An address can have what rich reads as an emoji or as markup.
    message = "GET https://toy.test/did:key:z6Mk?ids[]=1&a[/b]={0}"
    handler.stream.write(f"{message}\n")
    line.stop(finished=True)
    assert f"{message}\n" in err.getvalue()


def test_messages_go_straight_to_the_terminal_after_the_progress_line():
    err = Terminal()
    handler = logging.StreamHandler(err)
    line = cli._ProgressLine(err, CliToy(), "Toy", None, 0, handler)
    assert handler.stream is not err
    line.stop(finished=True)
    assert handler.stream is err


def test_progress_says_what_the_client_is_waiting_for():
    client = CliToy()
    client.stats.requests, client.stats.remaining = 12, 0
    client.stats.waiting, client.stats.waiting_until = "rate limit", time.time() + 42.5
    err = Terminal()
    line = cli._ProgressLine(err, client, "Toy", None, 3, None)
    line.advance()
    line.stop(finished=False)
    shown = plain(err.getvalue())
    assert "✗ Toy 4 items" in shown
    assert re.search(r"waiting 4[23]s for the rate limit  12 requests, 0 left", shown)


# -- checkpoints --------------------------------------------------------------------


def file_ids(path: Path) -> list[str]:
    return [item["id"] for item in lines(path.read_text(encoding="utf-8"))]


def test_resuming_leaves_another_output_file_alone(tmp_path, monkeypatch):
    earlier = "".join(json.dumps({"id": f"earlier-{n}"}) + "\n" for n in range(20))
    (tmp_path / "all.jsonl").write_text(earlier)
    checkpoint = ["--checkpoint", "state.json"]
    monkeypatch.setattr(CliToy, "on_create", fail_on_request(5))
    assert run("toy", "posts", "comments", "-o", "part.jsonl", *checkpoint)[0] == 3
    part = file_ids(tmp_path / "part.jsonl")

    monkeypatch.setattr(CliToy, "on_create", None)
    status, _, err = run("toy", "posts", "comments", "-o", "all.jsonl", *checkpoint)
    assert status == 0, err
    text = (tmp_path / "all.jsonl").read_text()
    assert text.startswith(earlier)
    assert part + [item["id"] for item in lines(text[len(earlier) :])] == ALL_COMMENTS


def test_an_output_file_that_changed_in_between_is_not_cut(tmp_path, monkeypatch):
    argv = ["toy", "posts", "comments", "-o", "c.jsonl", "--checkpoint", "state.json"]
    monkeypatch.setattr(CliToy, "on_create", fail_on_request(5))
    assert run(*argv)[0] == 3
    # Something else rewrote the file in between.
    replaced = json.dumps({"id": "other", "text": "x" * 500}) + "\n"
    (tmp_path / "c.jsonl").write_text(replaced)
    monkeypatch.setattr(CliToy, "on_create", None)
    status, _, err = run(*argv)
    assert status == 0, err
    assert file_ids(tmp_path / "c.jsonl") == ["other", *ALL_COMMENTS[5:]]


@pytest.mark.parametrize("stop", ["error", "kill"])
def test_commands_that_share_an_output_file_keep_each_others_lines(tmp_path, monkeypatch, stop):
    first = ["toy", "posts", "comments", "-o", "all.jsonl", "--checkpoint", "a.state"]
    if stop == "kill":
        run_until_killed(tmp_path, "request", 5, *first)
    else:
        monkeypatch.setattr(CliToy, "on_create", fail_on_request(5))
        assert run(*first)[0] == 3
        monkeypatch.setattr(CliToy, "on_create", None)
    assert file_ids(tmp_path / "all.jsonl") == ALL_COMMENTS[:5]
    second = ["toy", "posts", "-o", "all.jsonl", "--append", "--checkpoint", "b.state"]
    assert run(*second)[0] == 0
    status, _, err = run(*first)
    assert status == 0, err
    posts = ["p0", "p1", "p2", "p3", "p4"]
    assert file_ids(tmp_path / "all.jsonl") == [*ALL_COMMENTS[:5], *posts, *ALL_COMMENTS[5:]]


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ((), ("--total", "100"), ALL_COMMENTS),
        (("--total", "12"), (), ALL_COMMENTS),
        ((), ("--total", "8"), ALL_COMMENTS[:8]),
    ],
)
def test_total_can_change_between_runs(tmp_path, monkeypatch, first, second, expected):
    argv = ["toy", "posts", "comments", "-o", "c.jsonl", "--checkpoint", "state.json"]
    monkeypatch.setattr(CliToy, "on_create", fail_on_request(5))
    assert run(*argv, *first)[0] == 3
    assert len(file_ids(tmp_path / "c.jsonl")) == 5
    monkeypatch.setattr(CliToy, "on_create", None)
    status, _, err = run(*argv, *second)
    assert status == 0, err
    assert file_ids(tmp_path / "c.jsonl") == expected


def test_total_can_be_dropped_from_a_one_step_command(tmp_path, monkeypatch):
    argv = ["toy", "posts", "-o", "p.jsonl", "--checkpoint", "state.json"]
    monkeypatch.setattr(CliToy, "on_create", fail_on_request(2))
    assert run(*argv, "--total", "4")[0] == 3
    monkeypatch.setattr(CliToy, "on_create", None)
    status, _, err = run(*argv)
    assert status == 0, err
    assert file_ids(tmp_path / "p.jsonl") == ["p0", "p1", "p2", "p3", "p4"]


def test_a_checkpoint_from_another_version_is_refused(tmp_path):
    state = tmp_path / "state.json"
    argv = ["toy", "posts", "-o", "p.jsonl", "--checkpoint", "state.json"]
    for version in (1, 2):
        # As 2.0.0b1 wrote it.
        saved = {"version": version, "query": ["toy", "posts"], "source": "", "items": 1}
        state.write_text(json.dumps({**saved, "checkpoint": {"index": 1}}))
        status, _, err = run(*argv)
        assert status == 2
        assert "state.json was written by another version of socialreaper, and this one" in err
    for text in ("not json", "[]", '{"id": "p0"}'):
        state.write_text(text)
        status, _, err = run(*argv)
        assert status == 2, text
        assert "state.json is not a checkpoint; use another --checkpoint file" in err
    assert not (tmp_path / "p.jsonl").exists()


def test_a_command_and_a_query_in_python_refuse_each_others_file(tmp_path):
    state = tmp_path / "state.json"
    argv = ["toy", "posts", "-o", "p.jsonl", "--checkpoint", "state.json"]
    iterator = iter(CliToy().posts().resumable(state))
    next(iterator)
    iterator.save_checkpoint()
    status, _, err = run(*argv)
    assert status == 2
    assert "state.json holds the checkpoint of a query in Python code" in err
    state.unlink()
    assert run(*argv, "--total", "2")[0] == 0
    with pytest.raises(ConfigurationError, match="holds the checkpoint of a socialreaper command"):
        CliToy().posts().resumable(state).collect()


@pytest.mark.parametrize(
    ("first", "second", "platform"),
    [
        ("search cats --limit 12", "search cats --limit=12", CliToy),
        ("search cats --exact --sort top", "search --sort=top --exact=true -- cats", CliToy),
        ("search cats -P a=1 -P b=2", "search --param b=2 cats -P a=1", CliToy),
        ("user-posts 7", "user_posts 07", CliToy),
        ("paginate posts a=1 b=2", "paginate posts?b=2 a=1", CliToy),
        ("call posts/list ids=1 max_results=9", "call posts/list max_results=9 ids=1", CliToy),
        ("posts comments", "--select id posts --with-parent post --skip-errors comments", CliToy),
        ("ranked top", "ranked --by=top", Choosy),
        # A value that is not one of the choices.
        ("ranked -P by=hot", "ranked --param by=hot", Choosy),
        # Words that have no option.
        ("items 1 2 --limit 9", "items --limit 9 1 -- 2", ByPosition),
    ],
)
def test_a_checkpoint_fits_the_same_query_however_it_is_written(first, second, platform):
    options = ("-o", "p.jsonl", "--checkpoint", "state.json")
    platforms = {"toy": platform}
    status, _, err = run("toy", *first.split(), *options, "--total", "1", platforms=platforms)
    assert status == 0, err
    status, _, err = run("toy", *second.split(), *options, "--total", "3", platforms=platforms)
    assert status == 0, err
    want = CliToy().posts().comments() if "comments" in first else CliToy().posts()
    assert file_ids(Path("p.jsonl")) == [item["id"] for item in want][:3]


@pytest.mark.parametrize(
    ("first", "second", "platform"),
    [
        ("search cats", "search cats --exact", CliToy),
        ("search cats dogs", "search dogs cats", CliToy),
        ("paginate posts a=1", "paginate posts a=2", CliToy),
        ("posts comments", "posts comments --limit 9", CliToy),
        ("ranked new", "ranked -P by=hot", Choosy),
        ("items 1 2", "items 1", ByPosition),
    ],
)
def test_a_checkpoint_refuses_another_query(first, second, platform):
    options = ("--checkpoint", "state.json", "--total", "1")
    platforms = {"toy": platform}
    assert run("toy", *first.split(), *options, platforms=platforms)[0] == 0
    status, out, err = run("toy", *second.split(), *options, platforms=platforms)
    assert (status, out) == (2, "")
    assert f"another command (socialreaper toy {first})" in err


def test_the_limit_of_the_first_step_can_be_raised(tmp_path):
    options = ("-o", "c.jsonl", "--checkpoint", "state.json")
    assert run("toy", "posts", "--limit", "2", "comments", "--limit", "1", *options)[0] == 0
    status, _, err = run("toy", "posts", "--limit=2", "comments", "--limit=1", *options)
    assert status == 0
    assert "records a finished run of this command" in err
    status, _, err = run("toy", "posts", "--limit", "3", "comments", "--limit", "1", *options)
    assert status == 0, err
    assert file_ids(tmp_path / "c.jsonl") == ["p0c0", "p1c0", "p2c0"]


@pytest.mark.parametrize("total", [(), ("--total", "3")])
def test_the_limit_of_a_later_step_cannot_leave_a_gap(tmp_path, total):
    options = ("-o", "c.jsonl", "--checkpoint", "state.json")
    assert run("toy", "posts", "comments", "--limit", "1", *options, *total)[0] == 0
    before = {name: (tmp_path / name).read_text() for name in ("c.jsonl", "state.json")}
    for higher in (total, ("--total", "50")):
        status, _, err = run("toy", "posts", "comments", "--limit", "2", *options, *higher)
        assert status == 2
        assert "the --limit of comments was 1 in an earlier run and is 2 now" in err
        assert "Go on with --limit 1, or delete state.json to start again" in err
        assert SERVERS[-1].paths == []
        assert before == {name: (tmp_path / name).read_text() for name in before}
    # The run as a whole can still get more with the limit it had.
    assert run("toy", "posts", "comments", "--limit", "1", *options)[0] == 0
    assert file_ids(tmp_path / "c.jsonl") == ["p0c0", "p1c0", "p2c0", "p3c0", "p4c0"]


def test_the_limit_of_a_later_step_can_be_raised_for_the_first_parent(tmp_path):
    options = ("-o", "c.jsonl", "--checkpoint", "state.json")
    assert run("toy", "posts", "comments", "--limit", "1", *options, "--total", "1")[0] == 0
    status, _, err = run("toy", "posts", "comments", "--limit", "2", *options)
    assert status == 0, err
    want = [f"p{post}c{comment}" for post in range(5) for comment in range(2)]
    assert file_ids(tmp_path / "c.jsonl") == want


class Secretive(CliToy):
    """Toy API client with a yes-or-no option that has the name of a credential."""

    def find(self, text: str, *, secret: bool = False) -> Posts:
        """Posts with a text in them."""
        return self.posts()


def test_the_word_after_a_flag_with_a_credentials_name_counts():
    options = ("--checkpoint", "state.json", "--total", "1")
    platforms: dict[str, type[CliToy]] = {"toy": Secretive}
    assert run("toy", "find", "--secret", "cats", *options, platforms=platforms)[0] == 0
    status, out, err = run("toy", "find", "--secret", "dogs", *options, platforms=platforms)
    assert (status, out) == (2, "")
    assert "holds the checkpoint of another command" in err
    status, _, err = run("toy", "find", "cats", "--secret", *options[:2], platforms=platforms)
    assert status == 0, err


@pytest.mark.parametrize(
    "words",
    [
        "paginate posts key={}",
        "paginate posts?key={}",
        "search x -P key={}",
    ],
)
def test_a_hidden_value_that_has_changed_is_named(tmp_path, words):
    def go(value: str, total: str) -> str:
        argv = ["toy", *words.format(value).split(), "-o", "p.jsonl", "--checkpoint", "state.json"]
        status, _, err = run(*argv, "--total", total)
        assert status == 0, err
        assert value not in err
        assert "hunter" not in (tmp_path / "state.json").read_text()
        return err

    go("Linux-hunter2", "1")
    assert "the value of" not in go("Linux-hunter2", "2")
    assert "state.json: the value of key is not the one of the last run" in go("macOS-hunter3", "3")
    assert "the value of" not in go("macOS-hunter3", "4")
    assert file_ids(tmp_path / "p.jsonl") == ["p0", "p1", "p2", "p3"]


def test_a_checkpoint_keeps_no_credentials(tmp_path, monkeypatch):
    steps = ["posts", "comments", "-o", "c.jsonl", "--checkpoint", "state.json"]
    monkeypatch.setattr(CliToy, "on_create", fail_on_request(5))
    assert run("toy", "--token", "good-token", *steps)[0] == 3
    assert "good-token" not in (tmp_path / "state.json").read_text()

    # Settings, a renewed token among them, can change between runs.
    monkeypatch.setattr(CliToy, "on_create", None)
    status, _, err = run("toy", "--token=good-token", "--sandbox", *steps)
    assert status == 0, err
    assert file_ids(tmp_path / "c.jsonl") == ALL_COMMENTS

    status, _, err = run("toy", "--token", "good-token", "posts", "--checkpoint", "state.json")
    assert status == 2
    assert "another command (socialreaper toy posts comments)" in err
    assert "good-token" not in err


def test_a_checkpoint_belongs_to_where_the_data_came_from(tmp_path, monkeypatch):
    steps = ["posts", "comments", "-o", "c.jsonl", "--checkpoint", "state.json"]
    monkeypatch.setattr(CliToy, "on_create", fail_on_request(5))
    assert run("toy", "--region", "eu", *steps)[0] == 3

    monkeypatch.setattr(CliToy, "on_create", None)
    status, _, err = run("toy", "--region", "us", *steps)
    assert status == 2
    assert "checkpoint of this command against https://toy.test/api?region=eu" in err
    status, _, err = run("toy", "--region", "eu", *steps)
    assert status == 0, err
    assert file_ids(tmp_path / "c.jsonl") == ALL_COMMENTS


def odd_response_on_request(number: int) -> Callable[[CliToy], None]:
    """Answer request ``number`` with JSON of a shape the client does not expect."""

    def on_create(client: CliToy) -> None:
        server = client.server

        def handle(request: Request):
            if len(server.paths) == number - 1:
                server.paths.append("odd")
                return json_response({"data": []})
            return server(request)

        client._transport._handler = handle

    return on_create


def test_the_checkpoint_is_saved_whatever_stops_the_run(tmp_path, monkeypatch):
    argv = ["toy", "posts", "comments", "-o", "c.csv", "--checkpoint", "state.json"]

    def rows() -> list[str]:
        with (tmp_path / "c.csv").open(newline="") as file:
            return [row["id"] for row in csv.DictReader(file)]

    monkeypatch.setattr(CliToy, "on_create", fail_on_request(5))
    assert run(*argv)[0] == 3
    monkeypatch.setattr(CliToy, "on_create", odd_response_on_request(6))
    err = io.StringIO()
    with pytest.raises(KeyError):
        main(argv, platforms={"toy": CliToy}, stdout=io.StringIO(), stderr=err)
    assert "checkpoint saved to state.json" in err.getvalue()
    assert json.loads((tmp_path / "state.json").read_text())["items"] == len(rows())

    monkeypatch.setattr(CliToy, "on_create", None)
    status, _, err_text = run(*argv)
    assert status == 0, err_text
    assert rows() == ALL_COMMENTS


class ClosedPipe(io.StringIO):
    """Standard output read by something that stops after ``room`` writes, like ``head``."""

    def __init__(self, room: int) -> None:
        super().__init__()
        self.room = room

    def write(self, text: str) -> int:
        if self.room <= 0:
            raise BrokenPipeError(32, "Broken pipe")
        self.room -= 1
        return super().write(text)


def test_a_closed_pipe_stops_the_run_quietly(tmp_path):
    out, err = ClosedPipe(2), io.StringIO()
    argv = ["toy", "posts", "--checkpoint", "state.json"]
    assert main(argv, platforms={"toy": CliToy}, stdout=out, stderr=err) == 141
    assert err.getvalue() == ""
    assert [item["id"] for item in lines(out.getvalue())] == ["p0", "p1"]
    # The item the pipe refused is not counted as written.
    status, again, _ = run(*argv)
    assert status == 0
    assert [item["id"] for item in lines(again)] == ["p2", "p3", "p4"]


PIPE_SCRIPT = """
from tests.test_cli import CliToy
from socialreaper.cli import main


def many(client):
    client.server.posts = [{"id": f"p{n}"} for n in range(20000)]
    client.server.page_size = 100


CliToy.on_create = many
raise SystemExit(main(["toy", "posts"], platforms={"toy": CliToy}))
"""


def test_a_closed_pipe_leaves_no_traceback(tmp_path):
    process = subprocess.Popen(  # noqa: S603 - runs this interpreter
        [sys.executable, "-c", PIPE_SCRIPT],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert process.stdout is not None
    assert process.stderr is not None
    first = [json.loads(process.stdout.readline()) for _ in range(2)]
    process.stdout.close()
    errors = process.stderr.read().decode()
    process.stderr.close()
    assert process.wait(timeout=60) == 141
    assert [item["id"] for item in first] == ["p0", "p1"]
    assert errors == ""


SIGNAL_SCRIPT = """
import signal
import sys
import time

from socialreaper import cli
from tests.test_cli import CliToy


def many(client):
    server = client.server
    server.posts = [{"id": f"p{n}"} for n in range(4000)]
    server.page_size = 1000

    def handle(request):
        if len(server.paths) == 3:
            print("collected", flush=True)
            # A signal that comes just before a sleep does not cut it short.
            for _ in range(600):
                time.sleep(0.1)
        return server(request)

    client._transport._handler = handle


finish = cli.CsvWriter._finish


def finish_when_told(self, spool):
    sys.stdin.readline()
    finish(self, spool)


# A shell starts background jobs with Ctrl-C ignored, and nohup ignores a closed
# terminal. The tests may be in either.
signal.signal(signal.SIGINT, signal.default_int_handler)
if hasattr(signal, "SIGHUP"):
    signal.signal(signal.SIGHUP, signal.SIG_DFL)
CliToy.on_create = many
cli.CsvWriter._finish = finish_when_told
raise SystemExit(cli.main(sys.argv[1:], platforms={"toy": CliToy}))
"""


#: What stops a run, the last as a closed terminal or a lost connection does.
SIGNALS = [
    getattr(signal, name) for name in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, name)
]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot send a signal to a process")
@pytest.mark.parametrize("number", SIGNALS)
def test_a_second_signal_does_not_stop_the_output_from_being_written(tmp_path, number):
    argv = ["toy", "posts", "-o", "p.csv", "--checkpoint", "state.json"]
    process = subprocess.Popen(  # noqa: S603 - runs this interpreter
        [sys.executable, "-c", SIGNAL_SCRIPT, *argv],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    assert process.stdout.readline() == "collected\n"
    process.send_signal(number)
    time.sleep(0.1)
    process.send_signal(number)
    # The file is written only now, so the second signal cannot come too late.
    _, err = process.communicate("go\n", timeout=60)
    assert (process.returncode, err) == (
        130,
        "writing 3,000 rows to p.csv\n"
        "interrupted\n"
        "checkpoint saved to state.json; run the same command to continue\n"
        "wrote 3,000 items to p.csv\n",
    )
    assert saved_ids(tmp_path / "p.csv") == [f"p{n}" for n in range(3000)]
    assert json.loads((tmp_path / "state.json").read_text())["items"] == 3000


TERMINAL = """
import fcntl
import termios

fcntl.ioctl(2, termios.TIOCSCTTY, 0)
"""


@pytest.mark.skipif(sys.platform != "linux", reason="closes a terminal the way Linux does")
def test_a_closed_terminal_does_not_stop_the_output_from_being_written(tmp_path):
    screen, terminal = os.openpty()
    argv = ["toy", "posts", "-o", "p.csv", "--checkpoint", "state.json"]
    process = subprocess.Popen(  # noqa: S603 - runs this interpreter
        [sys.executable, "-c", TERMINAL + SIGNAL_SCRIPT, *argv],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT), "TERM": "xterm-256color"},
        stdin=subprocess.DEVNULL,
        stdout=terminal,
        stderr=terminal,
        start_new_session=True,
    )
    os.close(terminal)
    shown = b""
    while b"collected" not in shown:
        shown += os.read(screen, 1024)
    assert "Toy → p.csv".encode() in shown
    # The command gets SIGHUP, and an error for all that it writes to the terminal.
    os.close(screen)
    assert process.wait(timeout=60) == 130
    assert saved_ids(tmp_path / "p.csv") == [f"p{n}" for n in range(3000)]
    assert json.loads((tmp_path / "state.json").read_text())["items"] == 3000


def test_a_signal_during_the_last_write_of_a_finished_run_is_ignored(tmp_path, monkeypatch):
    before = [signal.getsignal(number) for number in SIGNALS]
    finish = cli.CsvWriter._finish

    def stopped(self: Any, spool: Any) -> None:
        for number in SIGNALS:
            signal.raise_signal(number)
        finish(self, spool)

    monkeypatch.setattr(cli.CsvWriter, "_finish", stopped)
    status, _, err = run("toy", "posts", "-o", "p.csv", "--checkpoint", "state.json")
    assert (status, err) == (0, "wrote 5 items to p.csv\n")
    assert saved_ids(tmp_path / "p.csv") == ["p0", "p1", "p2", "p3", "p4"]
    assert json.loads((tmp_path / "state.json").read_text())["checkpoint"] == {"done": True}
    assert [signal.getsignal(number) for number in SIGNALS] == before


# As a shell sets for a job in the background, and nohup for any.
@pytest.mark.parametrize("ignored", [number for number in SIGNALS if number != signal.SIGTERM])
def test_only_the_usual_signal_handlers_are_replaced(monkeypatch, ignored):
    during: list[Any] = []

    def note(client: CliToy) -> None:
        during.append([signal.getsignal(number) for number in (ignored, signal.SIGTERM)])

    monkeypatch.setattr(CliToy, "on_create", note)
    previous = signal.signal(ignored, signal.SIG_IGN)
    try:
        assert run("toy", "posts")[0] == 0
        assert signal.getsignal(ignored) is signal.SIG_IGN
    finally:
        signal.signal(ignored, previous)
    [(left, terminate)] = during
    assert left is signal.SIG_IGN
    assert terminate not in (signal.SIG_DFL, signal.SIG_IGN)
    # Another thread can set no handlers, and runs without them.
    thread = threading.Thread(target=run, args=("toy", "posts", "-o", "p.csv"))
    thread.start()
    thread.join(timeout=60)
    assert len(saved_ids(Path("p.csv"))) == 5
    assert during[1][1] is signal.getsignal(signal.SIGTERM)


def test_a_large_csv_is_announced_before_it_is_written(tmp_path, monkeypatch):
    def many(client: CliToy) -> None:
        client.server.posts = [{"id": f"p{n}"} for n in range(1000)]
        client.server.page_size = 1000

    monkeypatch.setattr(CliToy, "on_create", many)
    _, _, err = run("toy", "posts", "-o", "p.csv")
    assert err == "writing 1,000 rows to p.csv\nwrote 1,000 items to p.csv\n"
    _, _, err = run("toy", "posts", "-o", "p.jsonl")
    assert err == "wrote 1,000 items to p.jsonl\n"
    # The file is written even if nothing reads the messages any more, as after 2>&1 | tee.
    (tmp_path / "p.csv").unlink()
    argv = ["toy", "posts", "-o", "p.csv", "--progress", "always", "-v"]
    out, err = io.StringIO(), ClosedPipe(0)
    assert main(argv, platforms={"toy": CliToy}, stdout=out, stderr=err) == 0
    assert len(saved_ids(tmp_path / "p.csv")) == 1000


def test_text_the_output_cannot_hold_is_escaped(tmp_path, monkeypatch):
    def cut(client: CliToy) -> None:
        client.server.posts[1]["title"] = "cut off \ud83d"

    monkeypatch.setattr(CliToy, "on_create", cut)
    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, encoding="utf-8")
    assert main(["toy", "posts", "--limit", "3"], platforms={"toy": CliToy}, stdout=out) == 0
    out.flush()
    assert [item["title"] for item in lines(raw.getvalue().decode())][1] == "cut off \ud83d"
    for name in ("p.jsonl", "p.json", "p.csv"):
        status, _, err = run("toy", "posts", "-o", name)
        assert status == 0, (name, err)
    assert file_ids(tmp_path / "p.jsonl")[1] == "p1"


# -- where the output goes ----------------------------------------------------------

FORMATTED = {
    "jsonl": '{"id": "p0", "title": "Post 0"}\n{"id": "p1", "title": "Post 1"}\n',
    "json": '[\n  {"id": "p0", "title": "Post 0"},\n  {"id": "p1", "title": "Post 1"}\n]\n',
    "csv": "id,title\np0,Post 0\np1,Post 1\n",
}
every_format = pytest.mark.parametrize("fmt", list(FORMATTED))


@every_format
def test_a_dash_is_standard_output(tmp_path, fmt):
    for output in ([], ["-o", "-"], ["-o", "/dev/stdout"]):
        status, out, err = run("toy", "posts", "--total", "2", "-f", fmt, *output)
        assert (status, out, err) == (0, FORMATTED[fmt], "")
    status, out, _ = run("toy", "fetch", "posts", "-o", "-")
    assert (status, [p["id"] for p in json.loads(out)["items"]]) == (0, ["p0", "p1"])
    assert list(tmp_path.iterdir()) == []


def test_csv_on_standard_output_is_like_that_in_a_file(tmp_path, monkeypatch):
    def unusual(client: CliToy) -> None:
        client.server.posts[0].update(title="cut off \ud83d", tags=["a\nb"], by={"n": "é"})

    monkeypatch.setattr(CliToy, "on_create", unusual)
    for options in ([], ["--flatten"], ["--select", "id,name=by.n,tags"]):
        argv = ["toy", "posts", *options]
        run(*argv, "-o", "p.csv")
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw, encoding="utf-8")
        assert main([*argv, "-f", "csv"], platforms={"toy": CliToy}, stdout=out) == 0
        assert raw.getvalue() == (tmp_path / "p.csv").read_bytes(), options
    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, encoding="ascii")
    main(["toy", "posts", "--total=1", "-f", "csv"], platforms={"toy": CliToy}, stdout=out)
    assert b"cut off \\ud83d" in raw.getvalue()
    assert raw.getvalue().endswith(b"\\xe9\n")


def test_csv_on_a_terminal_holds_no_control_characters(monkeypatch):
    def unkind(client: CliToy) -> None:
        client.server.posts[0]["title"] = "\x1b[2Jgone\r\x9b\ttab"

    monkeypatch.setattr(CliToy, "on_create", unkind)
    out = run_on_terminal("toy", "posts", "--total=1", "-f", "csv")
    assert out == 'id,title\np0,"\\x1b[2Jgone\\x0d\\x9b\ttab"\n'


UNKIND_TEXT = "\x1b[2Jgone\r\x9bbye"
KIND_TEXT = r"\x1b[2Jgone\x0d\x9bbye"


@pytest.fixture
def unkind_answers(monkeypatch):
    """Answers with control characters in them, which come before those of the made-up API."""
    monkeypatch.setenv("TERM", "xterm-256color")
    answers: dict[str, int] = {}

    def on_create(client: CliToy) -> None:
        server = client.server
        server.posts[-1] = {"id": "p4", UNKIND_TEXT: 1}

        def handle(request: Request):
            status = answers.pop(request.url.removeprefix(f"{client.base_url}/"), None)
            return json_response({"error": UNKIND_TEXT}, status) if status else server(request)

        client._transport._handler = handle

    monkeypatch.setattr(CliToy, "on_create", on_create)
    return answers


@pytest.mark.parametrize(
    ("words", "answers", "said"),
    [
        ("posts", {"posts": 400}, "error: toy: {} (HTTP 400, code {})"),
        ("fetch posts", {"posts": 400}, "error: toy: {} (HTTP 400, code {})"),
        ("posts", {"posts": 500}, "toy: {}; retrying in 1.0s\n"),
        ("posts -v", {"posts": 500}, "toy: {}; retrying in 1.0s\n"),
        ("posts comments --skip-errors", {"posts/p1/comments": 404}, "skipping after error: toy: {}"),
        ("posts --select nope", {}, "The last one had: id, {}\n"),
    ],
)  # fmt: skip
def test_messages_on_a_terminal_hold_no_control_characters(
    monkeypatch, unkind_answers, words, answers, said
):
    # As outside the tests, where nothing handles the log.
    monkeypatch.setattr(logging.getLogger("socialreaper"), "propagate", False)
    monkeypatch.setattr(logging.getLogger("socialreaper"), "handlers", [])

    def shown(err: io.StringIO, *more: str) -> str:
        unkind_answers.update(answers)
        argv = ["toy", *words.split(), *more]
        main(argv, platforms={"toy": CliToy}, stdout=io.StringIO(), stderr=err)
        assert unkind_answers == {}
        return err.getvalue()

    assert said.format(*[KIND_TEXT] * 2) in shown(Terminal(), "--progress", "never")
    # The progress line keeps its colours, and lines above it hold none of the text's.
    text = shown(Terminal(), "--progress", "always")
    assert said.format(*[KIND_TEXT] * 2) in plain(text)
    assert UNKIND_TEXT[:4] not in text
    assert "\x9b" not in text
    assert ("\x1b[" in text) == (words != "fetch posts")
    # A file or a pipe gets the text as it came.
    assert said.format(*[UNKIND_TEXT] * 2) in shown(io.StringIO())


@pytest.mark.skipif(not hasattr(os, "openpty"), reason="needs a terminal")
@pytest.mark.usefixtures("unkind_answers")
@pytest.mark.parametrize(
    ("options", "text"),
    [
        ("", r'"\u001b[2Jgone\r\u009bbye": 1'),
        ("-f json", r'"\u001b[2Jgone\r\u009bbye": 1'),
        ("--pretty never", r'"\u001b[2Jgone\r\u009bbye": 1'),
        ("-f csv", rf'id,title,"{KIND_TEXT}"'),
    ],
)
def test_a_terminal_that_the_output_option_names_is_one_too(options, text):
    ours, theirs = os.openpty()
    try:
        path = os.ttyname(theirs)
        argv = ["toy", "posts", "-o", path, *options.split()]
        assert run(*argv) == (0, "", f"wrote 5 items to {path}\n")
        shown = b""
        while select.select([ours], [], [], 0.2)[0]:
            shown += os.read(ours, 65536)
    finally:
        os.close(ours)
        os.close(theirs)
    assert text in plain(shown.decode())
    assert "\x9b" not in shown.decode()


def test_progress_shows_for_csv_on_a_terminal_since_it_comes_at_the_end(monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    both = Terminal()
    argv = ["toy", "posts", "--total", "2", "-f", "csv"]
    assert main(argv, platforms={"toy": CliToy}, stdout=both, stderr=both) == 0
    assert "2/2" in plain(both.getvalue())
    assert both.getvalue().endswith(FORMATTED["csv"])


def test_csv_on_standard_output_with_a_checkpoint_has_a_header_in_each_run(tmp_path, monkeypatch):
    argv = ["toy", "posts", "-f", "csv", "--checkpoint", "state.json"]
    monkeypatch.setattr(CliToy, "on_create", fail_on_request(2))
    assert run(*argv)[:2] == (3, FORMATTED["csv"])
    monkeypatch.setattr(CliToy, "on_create", None)
    # The rows of a run that ended because nobody read them any more come again.
    out = ClosedPipe(2)
    assert main(argv, platforms={"toy": CliToy}, stdout=out, stderr=io.StringIO()) == 141
    assert json.loads((tmp_path / "state.json").read_text())["items"] == 2
    status, text, _ = run(*argv)
    assert (status, text) == (0, "id,title\np2,Post 2\np3,Post 3\np4,Post 4\n")


@pytest.mark.parametrize("name", ["x.tsv", "x.XLSX", "out/x.csv.gz", "x.jsonl.zst", "x.parquet"])
def test_a_name_that_asks_for_another_format_is_refused(tmp_path, name):
    suffix = Path(name).suffix.lower()
    for command in ("posts", "paginate posts", "fetch posts"):
        status, out, err = run("toy", *command.split(), "-o", name)
        assert (status, out) == (2, "")
        assert f"-o {name}: there is no {suffix} output, only jsonl, json and csv" in err
        assert SERVERS[-1].paths == []
    assert list(tmp_path.iterdir()) == []
    # With -f nothing is taken from the name.
    assert run("toy", "posts", "--total=2", "-f", "csv", "-o", name)[0] == 0
    assert (tmp_path / name).read_text() == FORMATTED["csv"]


@pytest.mark.parametrize("name", ["p.jsonl", "p.json", "p.csv", "p.txt"])
@pytest.mark.parametrize(
    ("make", "reason"),
    [
        ("directory", "Is a directory"),
        ("in a file", "Not a directory"),
        ("in a read-only directory", "Permission denied"),
        ("in a missing directory of that", "Permission denied"),
        ("read-only", "Permission denied"),
    ],
)
def test_a_file_that_cannot_be_written_stops_the_run_before_any_request(
    tmp_path, name, make, reason
):
    folder = tmp_path / "folder"
    folder.mkdir()
    path = folder / name
    if make == "directory":
        path.mkdir()
    elif make == "in a file":
        path.write_text("old")
        path /= name
    elif make == "read-only":
        path.write_text("old")
        path.chmod(0o400)
    else:
        path = folder / "missing" / name if "missing" in make else path
        folder.chmod(0o500)
    if reason == "Permission denied" and os.access(path if path.exists() else folder, os.W_OK):
        pytest.skip("this user can write anywhere")
    if sys.platform == "win32" and make == "in a file":
        reason = "No such file or directory"
    before = sorted(folder.rglob("*"))
    expected = (2, "", f"socialreaper: cannot write {path}: {reason}\n")
    assert run("toy", "posts", "-o", str(path)) == expected
    assert run("toy", "posts", "--append", "-f", "jsonl", "-o", str(path)) == expected
    if make != "read-only":
        assert run("toy", "posts", "--checkpoint", str(path)) == expected
    if name != "p.csv":
        assert run("toy", "fetch", "posts", "-o", str(path)) == expected
    assert all(server.paths == [] for server in SERVERS)
    folder.chmod(0o700)
    assert sorted(folder.rglob("*")) == before


@pytest.mark.parametrize("rows_before", [0, 3000])
def test_adding_to_a_csv_that_is_not_in_utf_8_stops_the_run_before_any_request(
    tmp_path, temporary, rows_before
):
    path = tmp_path / "p.csv"
    path.write_bytes(("id,title\n" + "p,plain\n" * rows_before + "p,\u00e9\n").encode("cp1252"))
    before = path.read_bytes()
    assert run("toy", "posts", "--append", "-o", "p.csv") == (
        2,
        "",
        "socialreaper: p.csv is not in UTF-8, so no rows can be added to it; convert it to UTF-8, "
        "or give -o another file\n",
    )
    assert SERVERS[-1].paths == []
    assert path.read_bytes() == before
    assert list(temporary.iterdir()) == []


@pytest.mark.parametrize("name", ["p.jsonl", "p.json", "p.csv"])
def test_checking_the_files_changes_nothing(tmp_path, monkeypatch, name):
    path, state = tmp_path / name, tmp_path / "state.json"
    path.write_text("old")
    os.utime(path, (1, 1))
    monkeypatch.setattr(CliToy, "on_create", fail_on_request(1))
    assert run("toy", "posts", "-o", name)[0] == 3
    assert (path.read_text(), path.stat().st_mtime) == ("old", 1)
    assert run("toy", "posts", "-o", f"new/{name}")[0] == 3
    assert run("toy", "fetch", "posts", "-f", "json", "-o", f"new/{name}")[0] == 3
    assert list(tmp_path.iterdir()) == [path]

    def look(client: CliToy) -> None:
        server = client.server

        def handle(request: Request):
            seen.append(state.exists())
            return server(request)

        client._transport._handler = handle

    seen: list[bool] = []
    monkeypatch.setattr(CliToy, "on_create", look)
    assert run("toy", "posts", "--total=1", "--checkpoint", "state.json")[0] == 0
    assert seen == [False]


full = pytest.mark.skipif(not os.path.exists("/dev/full"), reason="needs /dev/full")


@full
@every_format
def test_output_that_runs_out_of_room_is_one_line(tmp_path, temporary, fmt):
    argv = ["toy", "posts", "comments", "-f", fmt, "-o", "/dev/full"]
    status, out, err = run(*argv)
    # The rows of a CSV are the only items that are not written as they come.
    kept = [f" (the rows collected are in {path})" for path in temporary.iterdir()]
    assert len(kept) == (fmt == "csv")
    expected = f"socialreaper: cannot write /dev/full: No space left on device{''.join(kept)}\n"
    assert (status, out, err) == (2, "", expected)
    if kept:
        assert file_ids(next(temporary.iterdir())) == ALL_COMMENTS
    if fmt != "json":
        assert run(*argv, "--checkpoint", "state.json")[0] == 2
        # Nothing was written, so the next run starts from the first item.
        path = tmp_path / f"c.{fmt}"
        assert run(*argv[:-1], str(path), "--checkpoint", "state.json")[0] == 0
        assert saved_ids(path) == ALL_COMMENTS


@pytest.mark.parametrize("option", ["--color=auto", "--color=always", "--pretty=always"])
def test_a_disk_that_fills_up_is_left_with_whole_items(tmp_path, small_disk, option):
    argv = ["toy", "posts", "comments", option]
    room = small_disk.room
    assert run(*argv, "-o", "whole.jsonl")[0] == 0
    whole = (tmp_path / "whole.jsonl").read_text()
    path = tmp_path / "c.jsonl"
    argv += ["-o", "c.jsonl", "--checkpoint", "state.json"]
    small_disk.room = (room - small_disk.room) // 2
    assert run(*argv) == (
        2,
        "",
        "checkpoint saved to state.json\n"
        "socialreaper: cannot write c.jsonl: No space left on device\n",
    )
    found = path.read_text()
    assert whole.startswith(found)
    assert found not in ("", whole)
    small_disk.room = room
    assert run(*argv)[0] == 0
    assert path.read_text() == whole


def test_an_array_is_whole_after_the_disk_fills_up(tmp_path, small_disk):
    small_disk.room = 310
    status, _, err = run("toy", "posts", "comments", "-o", "c.json")
    assert (status, err) == (2, "socialreaper: cannot write c.json: No space left on device\n")
    found = [item["id"] for item in json.loads((tmp_path / "c.json").read_text())]
    assert found
    assert found == ALL_COMMENTS[: len(found)]


def test_a_run_drops_an_item_that_the_last_one_did_not_finish_writing(
    tmp_path, monkeypatch, caplog
):
    argv = ["toy", "posts", "comments", "-o", "c.jsonl", "--checkpoint", "state.json"]
    path = tmp_path / "c.jsonl"
    with monkeypatch.context() as patch:
        patch.setattr(CliToy, "on_create", fail_on_request(4))
        assert run(*argv)[0] == 3
    with path.open("a") as file:
        file.write('{"id": "p2')
    caplog.clear()
    assert run(*argv)[0] == 0
    assert saved_ids(path) == ALL_COMMENTS
    assert caplog.messages == [
        "c.jsonl ended in the middle of a line, as after a crash; dropped its last 10 bytes"
    ]


def test_adding_to_a_file_that_is_not_json_lines_stops_the_run_before_any_request(tmp_path):
    path = tmp_path / "notes.txt"
    path.write_text("Notes\n- one")
    assert run("toy", "posts", "--append", "-o", "notes.txt") == (
        2,
        "",
        "socialreaper: notes.txt ends in a line that is not JSON, so no items can be added to it; "
        "correct or delete that line, or write to another file\n",
    )
    assert (SERVERS[-1].paths, path.read_text()) == ([], "Notes\n- one")


FULL_SCRIPT = """
import sys

from socialreaper.cli import main
from tests.test_cli import CliToy

raise SystemExit(main(sys.argv[1:], platforms={"toy": CliToy}))
"""


@full
@pytest.mark.parametrize("argv", [("posts", "-f", "csv"), ("posts",), ("--help",)])
def test_standard_output_that_runs_out_of_room_is_one_line(tmp_path, temporary, argv):
    with open("/dev/full", "w") as out:
        result = subprocess.run(  # noqa: S603 - runs this interpreter
            [sys.executable, "-c", FULL_SCRIPT, "toy", *argv],
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": str(ROOT)},
            stdout=out,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
            check=False,
        )
    kept = [f" (the rows collected are in {path})" for path in temporary.iterdir()]
    assert len(kept) == ("csv" in argv)
    assert (result.returncode, result.stderr) == (
        2,
        f"socialreaper: cannot write standard output: No space left on device{''.join(kept)}\n",
    )


def test_a_csv_that_cannot_be_written_is_collected_again(tmp_path, monkeypatch, temporary):
    argv = ["toy", "posts", "comments", "-o", "c.csv", "--checkpoint", "state.json"]

    def no_room(*args: object, **options: object) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(tools, "replacing", no_room)
        status, _, err = run(*argv)
    [kept] = temporary.iterdir()
    assert (status, err) == (
        2,
        "socialreaper: cannot write c.csv: No space left on device "
        f"(the rows collected are in {kept})\n",
    )
    assert not (tmp_path / "state.json").exists()
    assert run(*argv)[0] == 0
    assert saved_ids(tmp_path / "c.csv") == ALL_COMMENTS


def test_a_full_temporary_directory_is_named_and_the_run_can_go_on(tmp_path, small_temporary):
    argv = ["toy", "posts", "-o", "p.csv", "--checkpoint", "state.json"]
    status, _, err = run(*argv)
    assert (status, err) == (
        2,
        "checkpoint saved to state.json\n"
        f"socialreaper: cannot write {small_temporary}: No space left on device (the rows for "
        "p.csv wait there until it is written; TMPDIR can name another directory)\n",
    )
    assert saved_ids(tmp_path / "p.csv") == ["p0", "p1"]
    while run(*argv)[0] != 0:
        pass
    assert saved_ids(tmp_path / "p.csv") == [f"p{n}" for n in range(5)]


def test_an_array_holds_every_item_up_to_where_its_run_ended(tmp_path):
    run_until_killed(tmp_path, "request", 5, "toy", "posts", "comments", "-o", "c.json")
    text = (tmp_path / "c.json").read_text()
    # Only the end of the array is missing.
    assert [item["id"] for item in json.loads(text + "]")] == ALL_COMMENTS[:5]


@pytest.mark.parametrize("name", ["c.jsonl", "c.csv"])
def test_a_checkpoint_that_cannot_be_saved_is_one_line(tmp_path, monkeypatch, name):
    def full_from(number: int) -> Callable[..., None]:
        def save(path: Path, **options: Any) -> Any:
            saves.append(path)
            if len(saves) >= number:
                raise OSError(28, "No space left on device")
            return replacing(path, **options)

        saves: list[Path] = []
        return save

    replacing = cli.replacing
    argv = ["toy", "posts", "comments", "-o", name, "--checkpoint", "state.json"]
    monkeypatch.setattr(cli, "replacing", full_from(3 if name == "c.jsonl" else 1))
    status, _, err = run(*argv)
    assert (status, err) == (
        2,
        "socialreaper: cannot write state.json: No space left on device\n",
    )
    # What was collected by then is in the output.
    assert saved_ids(tmp_path / name)


def test_a_checkpoint_that_cannot_be_read_or_written_is_one_line(tmp_path, monkeypatch):
    argv = ["toy", "posts", "--checkpoint", "state.json"]
    monkeypatch.setattr(CliToy, "on_create", fail_on_request(2))
    assert run(*argv)[0] == 3
    path = tmp_path / "state.json"
    path.chmod(0o400)
    if os.access(path, os.W_OK):
        pytest.skip("this user can write anywhere")
    status, out, err = run(*argv)
    assert (status, out) == (2, "")
    assert err.endswith("socialreaper: cannot write state.json: Permission denied\n")
    path.chmod(0)
    if os.access(path, os.R_OK):
        pytest.skip("a file that nobody can read needs POSIX permissions")
    message = "socialreaper: cannot read state.json: Permission denied\n"
    assert run(*argv) == (2, "", message)
    assert SERVERS[-1].paths == SERVERS[-2].paths == []


def test_an_error_of_the_system_from_a_platform_keeps_its_traceback(tmp_path, monkeypatch):
    def broken(client: CliToy) -> None:
        def handle(request: Request):
            raise PermissionError(13, "Permission denied", "/etc/toy")

        client._transport._handler = handle

    monkeypatch.setattr(CliToy, "on_create", broken)
    with pytest.raises(PermissionError, match="/etc/toy"):
        run("toy", "posts", "-o", "p.csv", "--checkpoint", "state.json")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
@every_format
def test_a_named_pipe_takes_every_format(tmp_path, fmt):
    path = tmp_path / "pipe"
    os.mkfifo(path)
    read: list[str] = []
    reader = threading.Thread(target=lambda: read.append(path.read_text()), daemon=True)
    reader.start()
    status, _, err = run("toy", "posts", "--total=2", "-f", fmt, "-o", "pipe")
    reader.join(timeout=10)
    assert (status, err, read) == (
        0,
        "wrote 2 items to pipe; there may be more past --total 2\n",
        [FORMATTED[fmt]],
    )
    assert path.is_fifo()


@every_format
def test_a_device_stays_a_device(tmp_path, fmt):
    argv = ["toy", "posts", "-f", fmt, "-o", os.devnull]
    assert run(*argv) == (0, "", f"wrote 5 items to {os.devnull}\n")
    assert run("toy", "posts", "--checkpoint", os.devnull)[0] == 0
    assert not Path(os.devnull).is_file()


# -- reading the line ------------------------------------------------------------------


def test_env_file_counts_wherever_it_is_on_the_line(tmp_path):
    (tmp_path / ".env").write_text("SOCIALREAPER_TOY_TOKEN=wrong-token\n")
    (tmp_path / "other.env").write_text("SOCIALREAPER_TOY_TOKEN=good-token\n")
    status, _, err = run("toy", "posts", "--limit", "1", "--env-file", "other.env")
    assert status == 0, err
    status, _, err = run("toy", "posts", "comments", "--env-file=missing.env")
    assert status == 2
    assert "no env file at missing.env" in err


def test_a_yes_or_no_setting_is_a_flag(monkeypatch):
    clients: list[CliToy] = []
    monkeypatch.setattr(CliToy, "on_create", clients.append)
    status, out, err = run("toy", "--sandbox", "posts", "--limit", "1", "comments", "--limit=1")
    assert status == 0, err
    assert clients[-1].sandbox is True
    assert [item["id"] for item in lines(out)] == ["p0c0"]
    for argv in (("--sandbox", "false"), ("--no-sandbox",), ("--sandbox=no",)):
        assert run("toy", *argv, "posts", "--limit", "1")[0] == 0, argv
        assert clients[-1].sandbox is False, argv
    status, _, err = run("toy", "--no-sandbox=true", "posts")
    assert status == 2
    assert "--no-sandbox takes no value" in err
    status, _, err = run("toy", "--sandbox=maybe", "posts")
    assert status == 2
    assert "--sandbox is true or false, not 'maybe'" in err
    status, _, err = run("toy", "search", "x", "--exact=maybe")
    assert status == 2
    assert "--exact is true or false, not 'maybe'" in err
    _, out, _ = run("toy", "--help")
    assert "--sandbox" in out
    assert "SANDBOX" not in out


def test_help_needs_no_credentials(monkeypatch):
    made: list[CliToy] = []
    monkeypatch.setattr(CliToy, "on_create", made.append)
    locked = {"locked": Locked}
    status, _, err = run("locked", "posts", platforms=locked)
    assert status == 4
    assert "SOCIALREAPER_LOCKED_TOKEN" in err
    for argv, start in [
        (("locked", "posts", "--help"), "usage: ... posts [options]"),
        (("locked", "search", "--help"), "usage: ... search QUERY"),
        (("locked", "search", "cats", "--limit", "2", "comments", "--help"), "usage: ... comments"),
        (("locked", "--region", "eu", "posts", "comments", "-h"), "usage: ... comments"),
        (("locked", "posts", "--limit", "1", "comments", "--limit", "1", "--help"), "usage: ..."),
        (("--help", "locked", "posts", "comments"), "usage: socialreaper [options] PLATFORM"),
        (("locked", "posts", "--help", "-o", "x.jsonl"), "usage: ... posts"),
        (("locked", "fetch", "posts", "--help"), "usage: socialreaper [options] locked fetch"),
    ]:
        status, out, err = run(*argv, platforms=locked)
        assert status == 0, (argv, err)
        assert out.startswith(start), (argv, out)
    status, out, _ = run("locked", "posts", "comments", "comments", "--help", platforms=locked)
    assert status == 2
    assert made == []
    assert not Path("x.jsonl").exists()


def test_a_value_that_starts_with_a_dash_goes_after_a_double_dash(monkeypatch):
    clients: list[CliToy] = []
    monkeypatch.setattr(CliToy, "on_create", clients.append)
    status, _, err = run("toy", "search", "--", "-cats", "--", "-dogs", "--limit", "1")
    assert status == 0, err
    assert clients[-1].searched["query"] == "-cats"
    assert clients[-1].searched["tags"] == ("-dogs",)

    status, _, err = run("toy", "search", "-cats")
    assert status == 2
    assert "search has no option -cats" in err
    assert "put -- before a value that starts with -" in err
    status, _, err = run("toy", "posts", "-x")
    assert "put --" not in err
    status, _, err = run("toy", "search", "--")
    assert status == 2
    assert "-- needs a value after it" in err

    # A value after -- is never read as an option, by any part of the line.
    argv = ["toy", "search", "--", "-o", "--limit", "1", "--checkpoint", "state.json"]
    status, out, err = run(*argv)
    assert status == 0, err
    assert clients[-1].searched["query"] == "-o"
    assert len(lines(out)) == 1
    saved = json.loads(Path("state.json").read_text())
    assert saved["command"] == ["toy", "search", "--", "-o", "--limit", "1"]


def test_an_option_missing_its_value_does_not_take_the_next_option(monkeypatch):
    clients: list[CliToy] = []
    monkeypatch.setattr(CliToy, "on_create", clients.append)
    for argv in (
        ("toy", "search", "cats", "--sort", "--limit", "1"),
        ("toy", "search", "cats", "--sort", "-o", "x.jsonl"),
        ("toy", "search", "cats", "--sort", "--no-exact"),
        ("toy", "search", "cats", "--sort", "-P", "a=b"),
        ("toy", "search", "cats", "--sort", "--", "x"),
    ):
        status, out, err = run(*argv)
        assert (status, out) == (2, ""), argv
        assert "--sort needs a value; write --sort=VALUE for one that starts with -" in err
        assert clients[-1].server.paths == [], argv
    assert not Path("x.jsonl").exists()
    # A value that starts with a dash but names no option is still a value.
    for argv, sort in (
        (("--sort=--limit", "--limit", "1"), "--limit"),
        (("--sort", "-top", "--limit", "1"), "-top"),
    ):
        status, out, err = run("toy", "search", "cats", *argv)
        assert status == 0, (argv, err)
        assert clients[-1].searched["sort"] == sort
        assert len(lines(out)) == 1
    # Help for the step, rather than a value for the option.
    status, out, _ = run("toy", "search", "cats", "--sort", "--help")
    assert status == 0
    assert out.startswith("usage: ... search QUERY")
    status, out, _ = run("toy", "posts", "-o", "--help")
    assert status == 0
    assert out.startswith("usage: ... posts")


def test_a_total_that_was_reached_can_be_raised(tmp_path, monkeypatch):
    clients: list[CliToy] = []
    monkeypatch.setattr(CliToy, "on_create", clients.append)
    argv = ["toy", "posts", "comments", "-o", "c.jsonl", "--checkpoint", "state.json"]
    assert run(*argv, "--total", "4")[0] == 0
    status, _, err = run(*argv, "--total", "4")
    assert status == 0
    assert "state.json records 4 items, which reaches --total 4" in err
    assert clients[-1].server.paths == []
    status, _, err = run(*argv, "--total", "8")
    assert status == 0, err
    assert file_ids(tmp_path / "c.jsonl") == ALL_COMMENTS[:8]
    assert run(*argv)[0] == 0
    assert file_ids(tmp_path / "c.jsonl") == ALL_COMMENTS
    status, _, err = run(*argv, "--total", "100")
    assert "records a finished run of this command" in err


def test_a_limit_on_paginate_that_was_reached_can_be_raised(tmp_path):
    argv = ["toy", "paginate", "posts", "-o", "p.jsonl", "--checkpoint", "state.json"]
    assert run(*argv, "--limit", "2")[0] == 0
    status, _, err = run(*argv, "--limit", "2")
    assert status == 0
    assert "state.json records 2 items, which reaches --limit 2; give a higher --limit" in err
    status, _, err = run(*argv, "--limit=3", "--total", "4")
    assert status == 0, err
    assert file_ids(tmp_path / "p.jsonl") == ["p0", "p1", "p2"]
    status, _, err = run(*argv, "--total", "4")
    assert status == 0, err
    assert file_ids(tmp_path / "p.jsonl") == ["p0", "p1", "p2", "p3"]
    assert run(*argv)[0] == 0
    assert file_ids(tmp_path / "p.jsonl") == ["p0", "p1", "p2", "p3", "p4"]


def test_param_refuses_a_name_that_the_step_has_an_option_for():
    for argv, message in [
        (("toy", "search", "x", "-P", "limit=5"), "search has an option for limit: use --limit 5"),
        (("toy", "search", "x", "-P", "exact=yes"), "use --exact yes"),
        (("toy", "search", "--param", "query=x"), "use --query x"),
    ]:
        status, out, err = run(*argv)
        assert (status, out) == (2, ""), argv
        assert message in err, (argv, err)


class Searching(CliToy):
    """Toy API client whose search needs no words."""

    def search(
        self, query: str | None = None, *, sort: str = "new", limit: int | None = None
    ) -> Posts:
        """Posts that match a search, or every post."""
        self.searched = {"query": query, "sort": sort}
        return Posts(self, Limited(Paged(Request.get("posts"), self._page), limit))


@pytest.mark.parametrize("before", [(), ("--total", "5")])
def test_a_first_word_that_could_be_a_search_or_a_step_is_refused(monkeypatch, before):
    clients: list[CliToy] = []
    monkeypatch.setattr(CliToy, "on_create", clients.append)
    searching: dict[str, type[CliToy]] = {"toy": Searching}
    argv = ["toy", "search", *before, "comments", "--limit", "1"]
    status, out, err = run(*argv, platforms=searching)
    assert (status, out) == (2, "")
    assert clients[-1].server.paths == []
    assert "search: 'comments' is a step, and could also be the words to search for" in err
    # Both ways to write it that the message gives work.
    for words, searched, first in (
        (["search", "--", "comments"], "comments", "p0"),
        (["search", "--query", "", "comments"], "", "p0c0"),
    ):
        assert shlex.join(words).removeprefix("search ") in err
        status, out, err_again = run("toy", *words, "--limit", "1", platforms=searching)
        assert status == 0, err_again
        assert clients[-1].searched["query"] == searched
        assert lines(out)[0]["id"] == first
    status, out, _ = run(*argv, "--help", platforms=searching)
    assert status == 0
    assert out.startswith("usage: ... comments [options]")


def test_only_the_words_of_a_search_can_be_taken_for_a_step():
    several: dict[str, type[CliToy]] = {"toy": Several}
    status, out, err = run("toy", "listed", "comments", "--limit", "1", platforms=several)
    assert status == 0, err
    assert lines(out)[0]["id"] == "p0c0"


def test_a_word_that_names_a_step_is_the_step_unless_it_follows_a_double_dash(monkeypatch):
    clients: list[CliToy] = []
    monkeypatch.setattr(CliToy, "on_create", clients.append)
    searching: dict[str, type[CliToy]] = {"toy": Searching}
    status, out, err = run("toy", "search", "--", "comments", "--limit", "1", platforms=searching)
    assert status == 0, err
    assert clients[-1].searched == {"query": "comments", "sort": "new"}
    assert [item["id"] for item in lines(out)] == ["p0"]
    argv = ["toy", "search", "--sort", "top", "comments", "--limit", "1", "--total", "2"]
    status, out, err = run(*argv, platforms=searching)
    assert status == 0, err
    assert clients[-1].searched == {"query": None, "sort": "top"}
    assert [item["id"] for item in lines(out)] == ["p0c0", "p1c0"]
    argv = ["toy", "search", "--sort", "top", "--", "comments", "--limit", "1"]
    status, out, err = run(*argv, platforms=searching)
    assert status == 0, err
    assert clients[-1].searched == {"query": "comments", "sort": "top"}


def test_a_checkpoint_keeps_no_credential_parameters(tmp_path, monkeypatch):
    clients: list[CliToy] = []
    for path in ("posts", "posts?access_token=SECRET-1"):
        Path("state.json").unlink(missing_ok=True)
        argv = [
            "toy",
            "paginate",
            path,
            "Key=SECRET-2",
            "refresh_token=SECRET-3",
            "-o",
            "p.jsonl",
            "--checkpoint",
            "state.json",
        ]

        def failing(client: CliToy) -> None:
            fail_on_request(2)(client)
            clients.append(client)

        monkeypatch.setattr(CliToy, "on_create", failing)
        assert run(*argv)[0] == 3
        assert "SECRET" not in (tmp_path / "state.json").read_text()

        # A renewed credential is the same command.
        monkeypatch.setattr(CliToy, "on_create", clients.append)
        status, _, err = run(*[word.replace("SECRET", "RENEWED") for word in argv])
        assert status == 0, err
        assert file_ids(tmp_path / "p.jsonl") == ["p0", "p1", "p2", "p3", "p4"]
        requests = clients[-1]._transport.requests
        assert requests
        assert all(request.params["Key"] == "RENEWED-2" for request in requests)
        assert all(request.params["refresh_token"] == "RENEWED-3" for request in requests)
        assert "SECRET" not in (tmp_path / "state.json").read_text()


class Keyed(CliToy):
    """Toy API client with a step that takes a key of its own."""

    def keyed_posts(self, *, api_key: str = "", limit: int | None = None) -> Posts:
        """Posts that need a key."""
        return Posts(self, Limited(Paged(Request.get("posts", api_key=api_key), self._page), limit))


@pytest.mark.parametrize("given", [("--api-key", "SECRET"), ("--api-key=SECRET",)])
def test_a_checkpoint_keeps_no_credential_options(tmp_path, monkeypatch, given):
    clients: list[CliToy] = []
    keyed: dict[str, type[CliToy]] = {"toy": Keyed}
    argv = ["toy", "keyed-posts", *given, "-o", "p.jsonl", "--checkpoint", "state.json"]

    def failing(client: CliToy) -> None:
        fail_on_request(2)(client)
        clients.append(client)

    monkeypatch.setattr(CliToy, "on_create", failing)
    assert run(*argv, platforms=keyed)[0] == 3
    assert "SECRET" not in (tmp_path / "state.json").read_text()

    monkeypatch.setattr(CliToy, "on_create", clients.append)
    status, _, err = run(*[word.replace("SECRET", "RENEWED") for word in argv], platforms=keyed)
    assert status == 0, err
    assert file_ids(tmp_path / "p.jsonl") == ["p0", "p1", "p2", "p3", "p4"]
    requests = clients[-1]._transport.requests
    assert requests
    assert all(request.params["api_key"] == "RENEWED" for request in requests)


def test_the_words_a_checkpoint_keeps_hide_credential_values():
    words = ["s", "--token", "a", "--api-key=b", "--", "--token", "c", "refresh_token=d", "--key"]
    assert BY_NAME.words(words) == [
        "s",
        "--token",
        "REDACTED",
        "--api-key=REDACTED",
        "--",
        "--token",
        "c",
        "refresh_token=REDACTED",
        "--key",
    ]
    words = [
        "posts",
        "--",
        "token=a",
        "accessToken=b",
        "X-Api-Key=c",
        "https://me:d@host/x?api_key=e&q=1",
    ]
    assert BY_NAME.words(words) == [
        "posts",
        "--",
        "token=REDACTED",
        "accessToken=REDACTED",
        "X-Api-Key=REDACTED",
        "https://REDACTED@host/x?api_key=REDACTED&q=1",
    ]
    words = ["posts?page_token=a", "hide_secret=b", "--", "--"]
    assert BY_NAME.words(words) == words


def test_a_checkpoint_does_not_keep_the_password_of_a_base_url(tmp_path, monkeypatch):
    monkeypatch.setattr(CliToy, "_source", lambda self: "https://me:hunter2@toy.test/api")
    assert run("toy", "posts", "--checkpoint", "state.json", "--total", "1")[0] == 0
    saved = (tmp_path / "state.json").read_text()
    assert "hunter2" not in saved
    assert json.loads(saved)["source"] == "https://REDACTED@toy.test/api"
